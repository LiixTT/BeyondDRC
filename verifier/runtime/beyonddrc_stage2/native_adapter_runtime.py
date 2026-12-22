"""Standalone private-bench runtime; copied next to a patched native driver.

Only reviewed native function calls run. Raw observations are retained before
formatting, and missing metrics fail rather than borrowing a check description.
This file uses the standard library so it can run in the native task environment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import uuid

def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def corner_id(corner):
    return f"{corner['name'].upper()}@{corner['voltage_v']:.17g}V@{corner['temperature_c']:.17g}C"


def _reduce(values, rule):
    if not values or not all(finite(v) for v in values):
        raise ValueError('Missing/nonfinite native observable: ' + rule['metric'])
    scale = rule.get('scale', 1.0)
    values = [v * scale for v in values]
    if rule.get('absolute'):
        values = [abs(v) for v in values]
    if rule['direction'] == 'min':
        return min(values)
    if rule['direction'] == 'max':
        return max(values)
    if rule['direction'] == 'band':
        center = (rule['lower'] + rule['upper']) / 2
        return max(values, key=lambda value: abs(value - center))
    raise ValueError('Unknown metric direction')


def export_metrics(plan, raw):
    """Keep every native component as well as the requested scalar reduction."""
    metrics, components = {}, {}
    for corner in plan['selected_corners']:
        cid = corner_id(corner)
        metrics[cid], components[cid] = {}, {}
        for key, rule in plan['metric_rules'].items():
            if corner['name'] not in rule['corners']:
                continue
            if rule.get('gate_from_complete_native_metrics'):
                continue
            values = []
            bindings = rule.get('bindings_by_corner', {}).get(corner['name'], rule['bindings'])
            for binding in bindings:
                data = raw[corner['name']]
                for part in binding:
                    data = data[part]
                if not finite(data):
                    raise ValueError('Missing/non-numerical native metric: ' + key)
                values.append(data)
            metrics[cid][key] = float(_reduce(values, rule))
            # Keep pre-abs signed components in both source and contract units.
            # A scalar already reduced inside a native bench cannot be inverted;
            # do not invent a sign. The evaluator also detects adverse V cusps
            # directly from samples, even when no native sign is recoverable.
            components[cid][key] = {
                'bindings': bindings, 'values': values,
                'scaled_components_before_reduction': [v * rule.get('scale', 1.0) for v in values],
                'absolute': bool(rule.get('absolute')),
                'response_shape': rule.get('response_shape') or (
                    'absolute' if rule.get('absolute') else 'envelope' if len(values) > 1 else 'native_scalar'),
                'reduction': rule['direction'],
                'expression': rule.get('expression'),
            }
        for key, rule in plan['metric_rules'].items():
            if not rule.get('gate_from_complete_native_metrics') or corner['name'] not in rule['corners']:
                continue
            observed = metrics[cid]
            checks = []
            for metric, value in observed.items():
                bound = plan['metric_rules'][metric]
                lower, upper = bound['lower'], bound['upper']
                checks.append((lower is None or (value > lower if bound['kind'] == 'sign_gate' else value >= lower))
                              and (upper is None or value <= upper))
            metrics[cid][key] = float(bool(checks) and all(checks))
    return metrics, components


DEFAULT_MIN_FREE_DISK_BYTES = 512 * 1024 * 1024


def _stream_sha256(path, *, chunk_size=1024 * 1024):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while True:
            block = stream.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _atomic_write_json(path, value):
    target = Path(path)
    payload = json.dumps(value, indent=2, allow_nan=False) + '\n'
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        with tmp.open('w', encoding='utf-8') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def check_free_disk_space(path, *, min_free_bytes=None):
    """Fail-closed pre-flight check ensuring adequate free disk space."""
    if min_free_bytes is None:
        env_bytes = os.environ.get('ALB_MIN_FREE_DISK_BYTES')
        env_mb = os.environ.get('ALB_MIN_FREE_DISK_MB')
        if env_bytes is not None and env_bytes.strip():
            min_free_bytes = int(env_bytes)
        elif env_mb is not None and env_mb.strip():
            min_free_bytes = int(float(env_mb) * 1024 * 1024)
        else:
            min_free_bytes = DEFAULT_MIN_FREE_DISK_BYTES
    if min_free_bytes < 0:
        raise ValueError('min_free_bytes must be non-negative')
    probe = Path(path).resolve()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if usage.free < min_free_bytes:
        raise RuntimeError(
            f'Insufficient free disk space at {probe}: {usage.free} bytes free < '
            f'{min_free_bytes} bytes required'
        )
    return {
        'path': str(probe),
        'free_bytes': usage.free,
        'total_bytes': usage.total,
        'threshold_bytes': min_free_bytes,
    }


def _cleanup_raw_files(root):
    """Hash and remove temporary .raw files under root while keeping logs/decks."""
    root = Path(root)
    cleaned = []
    freed_bytes = 0
    if not root.exists():
        return cleaned, freed_bytes
    for path in sorted(root.rglob('*.raw')):
        if not path.is_file():
            continue
        size = path.stat().st_size
        checksum = _stream_sha256(path)
        path.unlink()
        freed_bytes += size
        cleaned.append({
            'path': str(path),
            'sha256': checksum,
            'size_bytes': size,
            'deleted': True,
        })
    return cleaned, freed_bytes


def cleanup_retained_raws(output, *, retain_raws=None):
    """Release temporary .raw waveforms after structured summaries & checksums are written."""
    output = Path(output)
    if retain_raws is None:
        retain_raws = os.environ.get('ALB_RETAIN_NATIVE_RAWS', '').strip().lower() in ('1', 'true', 'yes')
    if retain_raws:
        manifest = {'retained': True, 'cleaned_count': 0, 'freed_bytes': 0, 'files': []}
    else:
        cleaned, freed = _cleanup_raw_files(output / 'native-work')
        manifest = {
            'retained': False,
            'cleaned_count': len(cleaned),
            'freed_bytes': freed,
            'files': cleaned,
        }
    _atomic_write_json(output / 'alb_raw_cleanup_manifest.json', manifest)
    return manifest


def retain_native_work(native, output):
    """Keep native temporary decks/logs while allowing explicit .raw cleanup."""
    tracked = native.setdefault('_alb_retained_dirs', [])

    class RetainedDirectory:
        def __init__(self, suffix=None, prefix=None, dir=None, **kwargs):
            parent = Path(output) / 'native-work'
            parent.mkdir(parents=True, exist_ok=True)
            self.name = tempfile.mkdtemp(suffix=suffix or '', prefix=prefix or 'bench-', dir=parent)
            self.cleaned_files = []
            tracked.append(self)

        def __enter__(self):
            return self.name

        def __exit__(self, *args):
            return False

        def cleanup(self, *, remove_dir=False):
            cleaned, _ = _cleanup_raw_files(self.name)
            self.cleaned_files.extend(cleaned)
            if remove_dir and Path(self.name).exists():
                shutil.rmtree(self.name, ignore_errors=True)
            return list(cleaned)

    if 'tempfile' in native:
        native['tempfile'] = SimpleNamespace(**{**vars(tempfile), 'TemporaryDirectory': RetainedDirectory})


def main(native, driver_file):
    folder = Path(driver_file).resolve().parent
    plan = json.loads((folder / 'alb_native_plan.json').read_text())
    parser = argparse.ArgumentParser()
    parser.add_argument('--design', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    check_free_disk_space(args.output)
    for name, value in (('DESIGN', args.design), ('OUTPUT', args.output), ('MODEL', args.model)):
        if value is not None:
            native[name] = value.resolve() if name == 'OUTPUT' or isinstance(native.get(name), Path) else str(value.resolve())
    retain_native_work(native, args.output)
    from alb_recipe import run
    raw, currents = run(native, plan['selected_corners'], plan)
    _atomic_write_json(args.output / 'alb_native_raw.json', raw)
    metrics, components = export_metrics(plan, raw)
    for filename, value in (('alb_unrounded_metrics.json', metrics),
                            ('alb_metric_components.json', components),
                            ('alb_native_currents.json', currents)):
        _atomic_write_json(args.output / filename, value)
    cleanup_retained_raws(args.output)
