"""Opt-in fixed stress acquisition settings; no scoring or physics kernels."""
from __future__ import annotations

import json
import math
from pathlib import Path

MEMBERS = {
    'Spatial gradient': ('spatial_mismatch', 'spatial_gradient_1st'),
    'WPE': ('spatial_mismatch', 'wpe'),
    'Substrate DC': ('substrate_3d', 'substrate_dc'),
}
OVERRIDE_KEYS = frozenset(k for pair in MEMBERS.values() for k in pair)


def positive_float(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError('Amplitude must be a positive finite float')
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError('Amplitude must be a positive finite float') from exc
    if not math.isfinite(number) or number <= 0:
        raise ValueError('Amplitude must be a positive finite float')
    return number


def amplitude_grid(value=None):
    """Preserve user order; reject duplicates (including equivalent spellings)."""
    values = [1.0] if value is None else (value.split(',') if isinstance(value, str) else value)
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError('Amplitude grid must be nonempty')
    grid = [positive_float(v) for v in values]
    if len(grid) != len(set(grid)):
        raise ValueError('Amplitude grid contains duplicate levels')
    return grid


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate amplitude override key: ' + key)
        result[key] = value
    return result


def amplitude_overrides(value=None):
    if value is None:
        return {}
    if isinstance(value, (str, Path)):
        value = json.loads(Path(value).read_text(), object_pairs_hook=_unique_object)
    if not isinstance(value, dict):
        raise ValueError('Amplitude overrides must map task IDs to family/member amplitudes')
    result = {}
    for task, members in value.items():
        if not isinstance(task, str) or not task or not isinstance(members, dict) or not members:
            raise ValueError('Invalid task amplitude overrides')
        if set(members) - OVERRIDE_KEYS:
            raise ValueError('Unknown amplitude override family/member: ' + repr(set(members) - OVERRIDE_KEYS))
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) for v in members.values()):
            raise ValueError('Override amplitudes must be JSON numbers')
        result[task] = {k: positive_float(v) for k, v in members.items()}
    return result


def settings(stress_mode='bisect', grid=None, overrides=None):
    if stress_mode not in ('bisect', 'fixed'):
        raise ValueError('Unknown stress mode: ' + str(stress_mode))
    if stress_mode != 'fixed' and (grid is not None or overrides):
        raise ValueError('Amplitude grid/overrides require stress_mode=fixed')
    return dict(stress_mode=stress_mode, amplitude_grid=amplitude_grid(grid),
                amplitude_overrides=amplitude_overrides(overrides))


def requested_override(options, task, label):
    task_id = Path(task).name
    slug = next((p for p in task_id.split('-') if p.startswith('adb')), task_id)
    overrides = options.get('amplitude_overrides', {})
    short, full = overrides.get(slug, {}), overrides.get(task_id, {})
    if any(k in full and full[k] != v for k, v in short.items()):
        raise ValueError('Conflicting task ID and slug amplitude overrides')
    merged = {**short, **full}
    family, member = MEMBERS[label]
    # A member explicitly refines its family default.
    return merged.get(member, merged.get(family))


def amplitude_metadata(requested, actual):
    return dict(requested_amplitude=requested, actual_amplitude=actual,
                clamped=actual != requested)


def annotate_response(response, metadata):
    """Attach acquisition provenance without changing response calculations."""
    response.update(
        requested_amplitude={k: v['requested_amplitude'] for k, v in metadata.items()},
        actual_amplitude={k: v['actual_amplitude'] for k, v in metadata.items()},
        clamped=any(v['clamped'] for v in metadata.values()),
    )
    for key, row in response.get('per_scenario', {}).items():
        row.update(metadata[key])
    for metric in response.get('per_metric', {}).values():
        for key, row in metric.get('per_scenario', {}).items():
            row.update(metadata[key])
    return response


def family_metadata(rows):
    return {
        'requested_amplitude': {k: v.get('requested_amplitude') for k, v in rows.items()},
        'actual_amplitude': {k: v.get('actual_amplitude') for k, v in rows.items()},
        'clamped': any(level.get('clamped', False) for v in rows.values()
                       for level in v.get('amplitude_levels', [v])),
    }
