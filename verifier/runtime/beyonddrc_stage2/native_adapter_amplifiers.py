"""Reviewed amplifier observables and explicit native measurement settings.

Copied beside private drivers; this module has no CAD imports. All calculations
consume native numerical returns before their human-readable check formatting.
"""

import fcntl
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import uuid

RECIPES = ('adb13', 'adb16', 'adb21', 'adb25', 'adb39')


def bindings(slug, spec):
    metric = spec.metric
    if slug == 'adb39':
        return line_driver_bindings(spec)
    if slug == 'adb13':
        if metric in ('gain_spread_ratio', 'dc_linearity_err_pct'):
            return {'bindings': [['derived', metric]]}
        aliases = {'bandwidth_mhz': ('bandwidth_hz', 1e-6), 'load_drop_mv': ('load_drop_v', 1e3),
                   'output_imbalance_mv': ('output_imbalance_v', 1e3), 'input_noise_uvrms': ('input_noise_vrms', 1e6),
                   'power_uw': ('power_w', 1e6), 'startup_zero_imbalance_mv': ('startup_zero_imbalance_v', 1e3),
                   'startup_zero_load_drop_mv': ('startup_zero_load_drop_v', 1e3),
                   'startup_step_load_drop_mv': ('startup_step_load_drop_v', 1e3)}
        direct = ('gain_1mhz_vv', 'cmrr_1mhz_db', 'cmrr_30mhz_db', 'cmrr_rsig_1mhz_db',
                  'cmrr_rsig_30mhz_db', 'psrr_1mhz_db', 'psrr_30mhz_db', 'obe_1mhz_db', 'obe_30mhz_db',
                  'startup_step_gain_vv')
        if metric in aliases or metric in direct:
            field, scale = aliases.get(metric, (metric, 1))
            return {'bindings': [['startup' if field.startswith('startup_') else 'pvt', field]], 'scale': scale}
    settings = {'adb16': {'range_tracking_error': .02, 'range_tracking_error_v': .02,
                          'settling_measurement_band': .002},
                'adb25': {'icmr_tracking_error_v': .02}}
    if metric in settings.get(slug, {}):
        return {'bindings': [], 'measurement_setting': {
            'value_si': settings[slug][metric],
            'reason': 'Native acceptance band defining a sweep/settling observable; not an independent response'}}
    if slug == 'adb21':
        fields = {'extended_temperature_drift_ppm_per_c': 'ext_drift_ppm',
                  'pvt_extended_temperature_drift': 'ext_drift_ppm',
                  'temperature_drift_ppm_per_c': 'drift_ppm', 'pvt_temperature_drift': 'drift_ppm',
                  'nominal_supply_gain_0p01hz_db': 'supply_gain_0p01hz_db',
                  'supply_gain_0p01hz_db': 'supply_gain_0p01hz_db', 'pvt_low_frequency_supply_gain': 'supply_gain_0p01hz_db',
                  'supply_gain_1khz_db': 'psrr_1khz_db', 'supply_gain_100khz_db': 'psrr_100khz_db',
                  'supply_gain_1mhz_db': 'supply_gain_1mhz_db', 'pvt_one_megahertz_supply_gain': 'supply_gain_1mhz_db',
                  'startup_error_ratio': 'startup_error', 'pvt_startup_accuracy': 'startup_error',
                  'startup_window_pp_mv': 'startup_window_pp_mv', 'pvt_startup_window_pp': 'startup_window_pp_mv',
                  'vbg_dc_v': 'vbg_dc', 'pvt_reference_voltage': 'vbg_dc'}
        if metric in fields:
            return {'bindings': [['derived', fields[metric]]],
                    'nominal_only': metric == 'nominal_supply_gain_0p01hz_db'}
        if metric == 'pvt_midband_supply_gain':
            return {'bindings': [['derived', field] for field in ('psrr_1khz_db', 'psrr_100khz_db')]}
    if slug == 'adb16':
        scale = {'MHz': 1e-6, 'mV': 1e3, 'mW': 1e3, 'uVrms': 1e6, 'ns': 1e9, '%': 100}.get(spec.unit, 1)
        if metric in ('ugb_recross', 'ugb_recross_count'):
            return {'bindings': [['derived', 'ugb_recross_count']]}
        if metric == 'slew_rate_v_per_us':
            return {'bindings': [['slew', 'slew_rise_v_per_us'], ['slew', 'slew_fall_v_per_us']]}
        groups = {'op_ac': ('dc_gain_db', 'ugb_hz', 'phase_margin_deg', 'output_common_mode_error_v', 'power_w'),
                  'noise': ('input_noise_vrms',), 'swing': ('closed_loop_range_vpp',),
                  'cmrr': ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1mhz_db'),
                  'psrr': ('psrr_1khz_db', 'psrr_1mhz_db'),
                  'settling': ('settling_time_s', 'settling_error_fraction', 'settling_static_error_v'),
                  'slew': ('slew_rise_v_per_us', 'slew_fall_v_per_us')}
        for group, fields in groups.items():
            if metric in fields:
                return {'bindings': [[group, metric]], 'scale': scale}
    if slug == 'adb25':
        if metric in ('gain_10hz_core_db', 'gain_10hz_near_rail_db', 'phase_margin_core_deg',
                      'phase_margin_near_rail_deg', 'phase_margin_deg', 'ugbw_hz'):
            indices = (0, 1, 2) if metric == 'ugbw_hz' else (0, 2) if 'near_rail' in metric or 'near_rail' in spec.scope else (1,)
            field = 'gain_10hz_db' if metric.startswith('gain') else 'ugbw_hz' if metric == 'ugbw_hz' else 'phase_margin_deg'
            return {'bindings': [['ac', i, field] for i in indices]}
        if metric in ('ugbw_max_min_ratio', 'ugbw_min_ratio_max'):
            return {'bindings': [['derived', 'ugbw_max_min_ratio']], 'nominal_only': True}
        if metric in ('static_power_w', 'input_common_mode_high_headroom_v', 'input_common_mode_span_v'):
            return {'bindings': [['derived', metric]]}
        groups = {'track': ('input_common_mode_low_v', 'track_error_core_v', 'track_error_band_v'),
                  'step': ('slew_up_v_per_us', 'slew_down_v_per_us', 'slew_asym_ratio', 'settling_error_v'),
                  'noise': ('input_noise_vrms',),
                  'cmrr': ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1mhz_db'),
                  'psrr': ('psrr_10hz_db', 'psrr_1mhz_db'),
                  'thd': ('fourier_thd_percent', 'thd_residual_fraction')}
        field = 'fourier_thd_percent' if metric == 'fourier_thd_pct' else metric
        for group, fields in groups.items():
            if field in fields:
                rule = {'bindings': [[group, field]]}
                if group in ('step', 'noise', 'cmrr', 'psrr', 'thd'):
                    rule['nominal_only'] = True
                return rule
    raise ValueError('Unreviewed amplifier binding: ' + slug + ':' + spec.key)


def run(native, corners, plan):
    slug = plan['task_id'].split('-')[1]
    if slug == 'adb13':
        result = differential_amplifier(native, corners)
    elif slug == 'adb39':
        result = line_driver(native, corners)
    elif slug == 'adb25':
        result = folded_cascode(native, corners, plan=plan)
    elif slug == 'adb21':
        result = {}
        for corner in corners:
            point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
            rows = native['run_points']([point])
            if len(rows) != 1 or rows[0]['point'] != point or not native['finite'](rows[0]):
                raise ValueError('Incomplete native bandgap observations')
            row = rows[0]
            row['drift_ppm'] = (row['vbg_temp_max'] - row['vbg_temp_min']) / row['vbg_temp_avg'] / 125 * 1e6
            row['ext_drift_ppm'] = (row['vbg_ext_max'] - row['vbg_ext_min']) / (row['vbg_dc'] * 165) * 1e6
            row['startup_error'] = abs(row['vbg_tran_final'] - row['vbg_dc']) / abs(row['vbg_dc'])
            row['startup_window_pp_mv'] = (row['vbg_window_max'] - row['vbg_window_min']) * 1e3
            result[corner['name']] = {'derived': row}
    else:
        result = {}
        for corner in corners:
            point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
            if point not in native['REPRESENTATIVE_POINTS']:
                raise ValueError('Selected amplifier anchor is not a native representative point')
            row = {group: native['run_bench']((group, point))
                   for group in ('op_ac', 'noise', 'cmrr', 'psrr', 'swing', 'settling', 'slew')}
            # Native primary_checks uses existence of this optional crossing;
            # required AC quantities are separately validated by metric export.
            row['derived'] = {'ugb_recross_count': int('ugb_recross_hz' in row['op_ac'])}
            result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def differential_amplifier(native, corners):
    # Native gain spread is an all-PVT observation. Its dependency is explicitly
    # separate from the <=3 anchors used for independently scoped CSV metrics.
    observed = {}
    for point in itertools.product(native['CORNERS'], native['SUPPLIES'], native['TEMPERATURES']):
        with native['tempfile'].TemporaryDirectory(prefix='alb-gain-spread-') as work:
            row = native['run_pvt'](work, *point)
        if not row or not math.isfinite(row['gain_1mhz_vv']):
            raise ValueError('Incomplete native joint gain-spread observation')
        observed[point] = row
    gains = [row['gain_1mhz_vv'] for row in observed.values()]
    spread = max(gains) / max(min(gains), 1e-12)
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        with native['tempfile'].TemporaryDirectory(prefix='alb-startup-') as work:
            startup = native['run_startup'](work, *point)
        with native['tempfile'].TemporaryDirectory(prefix='alb-linearity-') as work:
            linearity = native['run_linearity'](work, *point)
        if not startup or linearity is None or not math.isfinite(linearity):
            raise ValueError('Incomplete native startup/linearity observations')
        result[corner['name']] = {'pvt': observed[point], 'startup': startup,
            'derived': {'gain_spread_ratio': spread, 'dc_linearity_err_pct': linearity * 100},
            'joint_gain_spread_observations': [{'point': p, 'values': row} for p, row in observed.items()]}
    return result


_ADB25_INCLUDE_RE = re.compile(
    r'(?im)^[ \t]*\.(?:include|inc)\b[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';*]+))(?:[ \t]*(?:[*;$].*)?)?$'
)
_ADB25_LIB_RE = re.compile(
    r'(?im)^[ \t]*\.lib\b[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';*]+))[ \t]+(?![*;$])\S+'
)
_ADB25_CORNER_LIB_RE = re.compile(
    r'(?m)^[ \t]*\*[ \t]*alb_corner_lib[ \t]+"([^"\n]+)"[ \t]*$'
)
_ADB25_FILE_HASH_MEMO = {}
_ADB25_FILE_HASH_LOCK = threading.Lock()

try:
    from .sim_runtime import (
        _extract_spice_dependency_refs as _SHARED_SPICE_DEP_EXTRACTOR,
        run_bounded_subtasks as _RUN_BOUNDED_SUBTASKS,
    )
except ImportError:
    try:
        from alb_sim_runtime import (
            _extract_spice_dependency_refs as _SHARED_SPICE_DEP_EXTRACTOR,
            run_bounded_subtasks as _RUN_BOUNDED_SUBTASKS,
        )
    except ImportError:
        _SHARED_SPICE_DEP_EXTRACTOR = None
        _RUN_BOUNDED_SUBTASKS = None


def _hash_path_identity(path):
    p = Path(path)
    if not p.is_file():
        return {'path': str(p), 'missing': True}
    try:
        st = p.stat()
        if st.st_size <= 4_000_000:
            return {'path': str(p.resolve()), 'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
        return {'path': str(p.resolve()), 'size': st.st_size, 'mtime_ns': st.st_mtime_ns}
    except OSError:
        return {'path': str(p), 'error': True}


def _adb25_pinned_solver_identity(env):
    pin_raw = (env.get('ALB_PINNED_SOLVER_MAP') or '').strip()
    pin_digest = None
    if pin_raw:
        if pin_raw.startswith('{'):
            try:
                parsed = json.loads(pin_raw)
                pin_digest = hashlib.sha256(json.dumps(parsed, sort_keys=True).encode('utf-8')).hexdigest()
            except ValueError:
                pin_digest = hashlib.sha256(pin_raw.encode('utf-8')).hexdigest()
        else:
            p = Path(pin_raw)
            if p.is_file():
                try:
                    raw_bytes = p.read_bytes()
                    try:
                        parsed = json.loads(raw_bytes.decode('utf-8'))
                        pin_digest = hashlib.sha256(json.dumps(parsed, sort_keys=True).encode('utf-8')).hexdigest()
                    except ValueError:
                        pin_digest = hashlib.sha256(raw_bytes).hexdigest()
                except OSError:
                    pin_digest = hashlib.sha256(pin_raw.encode('utf-8')).hexdigest()
            else:
                pin_digest = hashlib.sha256(pin_raw.encode('utf-8')).hexdigest()
    return {
        'pinned_solver_map_sha256': pin_digest,
        'disable_solver_hedge': env.get('ALB_DISABLE_SOLVER_HEDGE', ''),
        'hedge_delay_sec': env.get('ALB_HEDGE_DELAY_SEC', ''),
        'single_solver_only': env.get('ALB_SINGLE_SOLVER_ONLY', ''),
        'disable_pdk_pruning': env.get('ALB_DISABLE_PDK_PRUNING', ''),
        'max_sparse_threads': env.get('ALB_MAX_SPARSE_THREADS', ''),
        'force_sparse_threads': env.get('ALB_FORCE_SPARSE_THREADS', ''),
    }


_ADB25_NG_SCRIPT_HEADER_RE = re.compile(r'^[ \t]*\*ng_script', re.IGNORECASE)
_ADB25_CONTROL_DIR_CHANGE_RE = re.compile(
    r'(?i)^(?:(?:cd|chdir)\b|set(?:cs)?\b.*\b(?:sourcepath|inputdir|outputdir|ngspice_input_dir)\b)'
)
_ADB25_IMPLICIT_CONTROL_RE = re.compile(r'^[ \t]*\*#[ \t]*(.*)$')


def _adb25_extract_dependency_refs(text):
    if _SHARED_SPICE_DEP_EXTRACTOR is not None:
        return _SHARED_SPICE_DEP_EXTRACTOR(text)
    lines = (text or '').splitlines()
    for raw_line in lines:
        stripped_bom = raw_line.lstrip('\ufeff')
        if not stripped_bom.strip():
            continue
        if _ADB25_NG_SCRIPT_HEADER_RE.match(stripped_bom):
            return (('unresolved', '$ng_script_mode'),)
        break
    refs = []
    in_control = False
    for raw_line in lines:
        m_imp = _ADB25_IMPLICIT_CONTROL_RE.match(raw_line)
        if m_imp is not None:
            imp_st = m_imp.group(1).strip()
            for cmd in imp_st.split(';'):
                c = cmd.strip()
                if not c or c.startswith(('*', '$')):
                    continue
                if re.match(r'(?i)^pre_', c):
                    refs.append(('pre_cmd_unsupported', '$pre_cmd'))
                elif _ADB25_CONTROL_DIR_CHANGE_RE.match(c):
                    refs.append(('dir_change', '$dir_change'))
                elif re.match(r'(?i)^source\b', c):
                    refs.append(('source_unsupported', '$source_directive'))
            continue
        st = raw_line.strip()
        if not st:
            continue
        low = st.lower()
        if re.match(r'^\.control', low):
            in_control = True
            continue
        if re.match(r'^\.endc', low):
            in_control = False
            continue
        if re.match(r'^\.(?:include|inc)\b', low):
            m = _ADB25_INCLUDE_RE.match(raw_line)
            if m:
                ref = m.group(1) or m.group(2) or m.group(3)
                if ref:
                    refs.append(('include', ref))
                else:
                    refs.append(('include', f'$unparseable_include:{st}'))
            else:
                refs.append(('include', f'$unparseable_include:{st}'))
            continue
        if re.match(r'^\.lib\b', low):
            m = _ADB25_LIB_RE.match(raw_line)
            if m:
                ref = m.group(1) or m.group(2) or m.group(3)
                if ref:
                    refs.append(('lib', ref))
                else:
                    refs.append(('lib', f'$unparseable_lib:{st}'))
            else:
                rest = st[4:].strip()
                if rest and rest[0] in ('"', "'"):
                    refs.append(('lib', f'$unparseable_lib:{st}'))
            continue
        if in_control and not st.startswith(('*', '$')):
            for cmd in st.split(';'):
                c = cmd.strip()
                if not c or c.startswith(('*', '$')):
                    continue
                if re.match(r'(?i)^pre_', c):
                    refs.append(('pre_cmd_unsupported', '$pre_cmd'))
                elif _ADB25_CONTROL_DIR_CHANGE_RE.match(c):
                    refs.append(('dir_change', '$dir_change'))
                elif re.match(r'(?i)^source\b', c):
                    refs.append(('source_unsupported', '$source_directive'))
    for corner_lib in _ADB25_CORNER_LIB_RE.findall(text or ''):
        if corner_lib:
            refs.append(('include', corner_lib))
    return tuple(refs)


def _adb25_hash_file_and_refs(path):
    """Return `(sha256_hex, child_refs)` for `path`, or None if missing/unreadable."""
    p = Path(path)
    try:
        if not p.is_file():
            return None
        st = p.stat()
    except OSError:
        return None
    can_memo = abs(time.time_ns() - st.st_mtime_ns) >= 2_000_000_000
    memo_key = (str(p), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    if can_memo:
        with _ADB25_FILE_HASH_LOCK:
            cached = _ADB25_FILE_HASH_MEMO.get(memo_key)
        if cached is not None:
            return cached
    try:
        data = p.read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(data).hexdigest()
    refs = _adb25_extract_dependency_refs(data.decode('utf-8', errors='replace'))
    result = (digest, refs)
    if can_memo:
        with _ADB25_FILE_HASH_LOCK:
            _ADB25_FILE_HASH_MEMO[memo_key] = result
    return result


def _adb25_model_closure_sha256(design_path, native, *, cwd=None):
    """Recursively hash the FULL dependency closure starting from BOTH `DESIGN` and `MODEL` roots.

    Returns `None` (refusing caching) if `DESIGN`, `MODEL` (when specified), or ANY recursively
    referenced `.include`, `.inc`, `.lib`, or `* alb_corner_lib` file cannot be resolved on disk,
    OR if ANY `source` command, `*ng_script` mode script, or `cd`/`chdir`/`sourcepath`/`inputdir`/
    `outputdir`/`ngspice_input_dir` directive appears anywhere in the closure.
    """
    design_root = Path(design_path)
    if not design_root.is_file():
        return None
    design_resolved = design_root.resolve()
    explicit_cwd = cwd
    if explicit_cwd is None and isinstance(native, dict):
        explicit_cwd = native.get('CWD') or native.get('WORK_DIR')
    runtime_cwd = Path(str(explicit_cwd)).resolve() if explicit_cwd is not None else None
    roots = {'DESIGN': str(design_resolved), 'MODEL': None}
    queue = [design_resolved]

    model_raw = native.get('MODEL') if isinstance(native, dict) else None
    if model_raw:
        mp = Path(str(model_raw))
        if not mp.is_absolute():
            driver_file = native.get('__file__') if isinstance(native, dict) else None
            base_dir = Path(driver_file).resolve().parent if driver_file else design_resolved.parent
            mp = base_dir / mp
        if not mp.is_file():
            return None
        model_resolved = mp.resolve()
        roots['MODEL'] = str(model_resolved)
        queue.append(model_resolved)

    entries = {}
    visited = set()
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        hashed = _adb25_hash_file_and_refs(cur)
        if hashed is None:
            return None
        digest, refs = hashed
        entries[str(cur)] = digest
        for kind, ref in refs:
            if kind in ('unresolved', 'source', 'source_unsupported', 'dir_change', 'pre_cmd_unsupported'):
                return None
            if '$' in ref or '`' in ref:
                return None
            rp = Path(ref)
            if rp.is_absolute():
                nxt = rp.resolve()
            else:
                cand = (cur.parent / rp).resolve()
                if cand.is_file():
                    nxt = cand
                elif runtime_cwd is not None and (runtime_cwd / rp).resolve().is_file():
                    nxt = (runtime_cwd / rp).resolve()
                else:
                    return None
            if not nxt.is_file():
                return None
            if nxt not in visited:
                queue.append(nxt)

    payload = json.dumps({'roots': roots, 'files': entries}, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _adb25_read_receipt_records(receipt_path):
    p = Path(receipt_path)
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
        recs = data.get('records')
        return list(recs) if isinstance(recs, list) else []
    except (OSError, ValueError):
        return []


def _adb25_replay_receipt_records(
    receipt_path, records, *, model_closure_sha256=None, cache_key=None, from_cache=True,
    override_corner=None,
):
    """Atomically append verified solver receipt records into active ALB_SOLVER_RECEIPT_PATH."""
    if not records:
        return
    norm_override = str(override_corner).strip().upper() if override_corner else ''
    rp = Path(receipt_path)
    rp.parent.mkdir(parents=True, exist_ok=True)
    lock_path = rp.with_name(rp.name + '.lock')
    with lock_path.open('a+', encoding='utf-8') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if rp.is_file():
            try:
                data = json.loads(rp.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                data = {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
        else:
            data = {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
        data.setdefault('schema', 'alb-solver-receipt-v1')
        out_records = data.setdefault('records', [])
        by_key = data.setdefault('by_key', {})
        for rec in records:
            if not isinstance(rec, dict):
                continue
            replayed = dict(rec)
            if norm_override:
                replayed['corner'] = norm_override
            if from_cache:
                replayed['replayed_from_adb25_cache'] = True
            if model_closure_sha256 is not None:
                replayed['model_closure_sha256'] = model_closure_sha256
            if cache_key is not None:
                replayed['adb25_cache_key'] = cache_key
            out_records.append(replayed)
            corner = norm_override or str(rec.get('corner') or '').strip().upper()
            stem = str(rec.get('deck_stem') or '').strip()
            if not stem and rec.get('deck'):
                stem = Path(str(rec['deck'])).stem
            if not stem:
                continue
            map_key = f'{corner}:{stem}' if corner else stem
            sol = str(rec.get('solver') or rec.get('winning_solver') or 'klu').strip().lower()
            sol = 'sparse' if sol == 'sparse' else 'klu'
            deg = bool(rec['degraded_gmin']) if 'degraded_gmin' in rec else bool(rec.get('dynamic_gmin_used'))
            gmin = bool(rec.get('dynamic_gmin_used') or deg)
            clean_gmin = bool(rec.get('clean_dynamic_gmin_completed') and gmin and not deg)
            fb = bool(rec.get('fallback_occurred'))
            prev = by_key.get(map_key) if isinstance(by_key.get(map_key), dict) else None
            obs = set()
            if prev:
                for s in (prev.get('observed_solvers') or ()):
                    if s in ('klu', 'sparse'):
                        obs.add(s)
                pws = str(prev.get('solver') or prev.get('winning_solver') or '').strip().lower()
                if pws in ('klu', 'sparse'):
                    obs.add(pws)
            obs.add(sol)
            merged_sol = 'sparse' if 'sparse' in obs else sol
            prev_deg = bool(prev['degraded_gmin']) if (prev and 'degraded_gmin' in prev) else bool(prev and prev.get('dynamic_gmin_used'))
            merged_deg = deg or prev_deg
            merged_gmin = gmin or merged_deg or bool(prev and prev.get('dynamic_gmin_used'))
            merged_clean = bool(merged_gmin and not merged_deg and (clean_gmin or bool(prev and prev.get('clean_dynamic_gmin_completed'))))
            merged_fb = fb or bool(prev and prev.get('fallback_occurred'))
            entry_by_key = {
                'winning_solver': merged_sol,
                'solver': merged_sol,
                'observed_solvers': sorted(obs),
                'dynamic_gmin_used': merged_gmin,
                'degraded_gmin': merged_deg,
                'clean_dynamic_gmin_completed': merged_clean,
                'fallback_occurred': merged_fb,
                'returncode': int(rec.get('returncode', 0)),
                'valid_output': bool(rec.get('valid_output', int(rec.get('returncode', 0)) == 0)),
                'hedged': bool(rec.get('hedged')) or bool(prev and prev.get('hedged')),
                'record_count': (int(prev.get('record_count', 1)) + 1) if prev else 1,
            }
            if model_closure_sha256 is not None:
                entry_by_key['model_closure_sha256'] = model_closure_sha256
            by_key[map_key] = entry_by_key
        tmp = rp.with_name(f'.{rp.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.replace(tmp, rp)


def _adb25_cached_corner_session(native, point, *, plan=None, cwd=None):
    """Run adb25 corner session with full cache identity and capture/receipt safety.

    Cache key binds:
      `(design_sha256, point, pinned_solver_map_or_mode, solver_epoch_env,
        model_closure_sha256, driver_or_perturbation_id, requires_capture_or_receipt)`.
    `model_closure_sha256` recursively hashes the complete `.include`/`.lib` closure starting
    from BOTH `DESIGN` and `MODEL` roots; any unresolved dependency refuses caching and runs
    fresh. Capture calls ALWAYS bypass the cache; receipt calls NEVER reuse metrics-only entries
    and only hit entries that store and replay verified solver receipt records with matching
    `model_closure_sha256` provenance.
    """
    env = os.environ
    # Capture mode ALWAYS bypasses cache so executed decks/waveforms are never skipped.
    if env.get('ALB_NATIVE_CAPTURE_DIRECTORY') or env.get('ALB_CAPTURE_DUT_INTERFACE'):
        return native['run_corner_session'](point)
    cache_root = env.get('ALB_ADB25_SESSION_CACHE_DIR')
    design_raw = native.get('DESIGN') if isinstance(native, dict) else None
    if not cache_root or not design_raw:
        return native['run_corner_session'](point)
    design_path = Path(str(design_raw))
    if not design_path.is_file():
        return native['run_corner_session'](point)
    try:
        design_sha = hashlib.sha256(design_path.read_bytes()).hexdigest()
    except OSError:
        return native['run_corner_session'](point)

    closure_sha = _adb25_model_closure_sha256(design_path, native, cwd=cwd)
    if closure_sha is None:
        # Unresolved DESIGN/MODEL dependency: fail closed by bypassing cache completely.
        return native['run_corner_session'](point)

    receipt_raw = (env.get('ALB_SOLVER_RECEIPT_PATH') or '').strip()
    requires_receipt = bool(receipt_raw)
    driver_file = native.get('__file__') if isinstance(native, dict) else None
    driver_id = {
        'driver_file': _hash_path_identity(driver_file) if driver_file else None,
        'plan_driver_sha256': plan.get('driver_sha256') if isinstance(plan, dict) else None,
        'task_id': plan.get('task_id') if isinstance(plan, dict) else env.get('ALB_NATIVE_TASK_ID', ''),
        'alter_index': env.get('ALB_ALTER_INDEX', ''),
        'alter_config': env.get('ALB_ALTER_CONFIG', ''),
        'perturbation_id': env.get('ALB_PERTURBATION_ID', ''),
    }
    solver_epoch = {
        'solver_epoch': env.get('ALB_SOLVER_EPOCH', ''),
        'cache_epoch': env.get('ALB_CACHE_EPOCH', ''),
        'adb25_cache_epoch': env.get('ALB_ADB25_CACHE_EPOCH', ''),
    }
    key_payload = json.dumps({
        'schema': 'adb25-session-cache-key-v3',
        'design_sha256': design_sha,
        'point': list(point),
        'pinned_solver_map_or_mode': _adb25_pinned_solver_identity(env),
        'solver_epoch_env': solver_epoch,
        'model_closure_sha256': closure_sha,
        'driver_or_perturbation_id': driver_id,
        'requires_capture_or_receipt': 'receipt' if requires_receipt else 'none',
    }, sort_keys=True)
    cache_key = hashlib.sha256(key_payload.encode('utf-8')).hexdigest()[:32]
    cache_dir = Path(cache_root)
    cache_file = cache_dir / f'adb25_session_{point[0]}_{cache_key}.json'
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding='utf-8'))
            if (isinstance(cached, dict)
                    and cached.get('schema') == 'adb25-session-cache-v3'
                    and cached.get('model_closure_sha256') == closure_sha):
                cached_batch = cached.get('batch')
                if isinstance(cached_batch, dict) and isinstance(cached_batch.get('ac'), list):
                    if requires_receipt:
                        recs = cached.get('receipt_records')
                        if isinstance(recs, list) and recs:
                            _adb25_replay_receipt_records(
                                receipt_raw, recs,
                                model_closure_sha256=closure_sha,
                                cache_key=cache_key,
                                override_corner=(os.environ.get('ALB_CURRENT_CORNER') or point[0]).strip().upper(),
                            )
                            return cached_batch
                    else:
                        return cached_batch
        except (OSError, ValueError):
            pass

    before_count = len(_adb25_read_receipt_records(receipt_raw)) if requires_receipt else 0
    batch = native['run_corner_session'](point)
    delta_records = None
    if requires_receipt:
        after_recs = _adb25_read_receipt_records(receipt_raw)
        delta_records = after_recs[before_count:] if len(after_recs) > before_count else []
    try:
        # Under receipt mode, ONLY cache when verified solver receipt records were actually produced.
        if not requires_receipt or delta_records:
            cache_dir.mkdir(parents=True, exist_ok=True)
            entry = {
                'schema': 'adb25-session-cache-v3',
                'cache_key': cache_key,
                'model_closure_sha256': closure_sha,
                'batch': batch,
                'receipt_records': delta_records if requires_receipt else None,
            }
            tmp = cache_dir / f'.{cache_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp'
            tmp.write_text(json.dumps(entry, allow_nan=False), encoding='utf-8')
            os.replace(tmp, cache_file)
    except (OSError, TypeError, ValueError):
        pass
    return batch


_ADB25_SPLIT_REQUIRED_NATIVE_KEYS = (
    'HERE',
    '_run_ngspice',
    'substitutions',
    'common_modes',
    'parse_measures',
    'analyze_track',
    'finite_fields',
    'AC_FIELDS',
    'TRACK_FIELDS',
    'point_name',
    'tempfile',
    'DESIGN',
    'MODEL',
)
_ADB25_SUBDECK_INIT = (
    'set ngbehavior=hsa\n'
    'set skywaterpdk\n'
    'set ng_nomodcheck\n'
    'set num_threads=1\n'
    'option noinit\n'
)
_ADB25_RAW_TRACK_FIELDS = (
    'quiescent_current_a',
    'static_power_w',
    'output_low_v',
    'output_high_v',
    'icmr_error_at_zero_v',
    'icmr_error_at_supply_v',
    'icmr_max_error_v',
)


def _adb25_benches_dir(native):
    here = Path(native['HERE'])
    return here / 'benches' if (here / 'benches').is_dir() else here


def _adb25_can_split_session(native):
    """Return True iff `native` is a real adb25 driver namespace eligible for lossless sub-deck splitting."""
    if str(os.environ.get('ALB_DISABLE_ADB25_SPLIT', '')).strip() == '1':
        return False
    if not isinstance(native, dict):
        return False
    if not all(k in native and native[k] is not None for k in _ADB25_SPLIT_REQUIRED_NATIVE_KEYS):
        return False
    try:
        benches = _adb25_benches_dir(native)
        return (benches / 'tb_ac.spi').is_file() and (benches / 'tb_track.spi').is_file()
    except (OSError, TypeError, ValueError):
        return False


# LFB shorts vout to vfb at DC. VSHIFT fixes vinn-vfb to VCM-VDD/2.
_ADB25_AC_VNTOL = 1e-6
_ADB25_VINN_NODESET = '.nodeset v(vinn)={input_common_mode}\n'
# At t=0 in tb_track.spi (`VIN vinp vss PWL(0 0 {supply} {supply})`), the unity-gain
# follower physical operating point starts at 0 V; guiding NR avoids ground-rail lock.
_ADB25_TRACK_NODESET = '.nodeset v(vinn)=0 v(vout)=0\n'


def _adb25_dc_feedback(log, supply, common_mode):
    if (not re.search(r'(?m)^ngspice-\d+ done\s*$', log)
            or not re.search(r'(?m)^No\. of Data Rows\s*:\s*181\s*$', log)):
        return None
    nodes = {}
    for node in ('vout', 'vinn'):
        values = re.findall(
            rf'(?im)^(?:op1\.)?op1\.v\({node}\)\s*=\s*([^\s]+)[ \t]*$', log,
        )
        if len(values) != 1:
            return None
        try:
            nodes[node] = float(values[0])
        except ValueError:
            return None
    residual = nodes['vout'] - nodes['vinn'] - (supply / 2 - common_mode)
    if not math.isfinite(residual):
        return None
    return {**nodes, 'residual_v': residual}


def _adb25_feedback_solver(log):
    solvers = set(re.findall(r'(?im)^Using (SPARSE|KLU)\b[^\n]*Direct Linear Solver', log))
    return next(iter(solvers)).lower() if len(solvers) == 1 else None


def _adb25_feedback_log_eligible(log):
    # The only permitted native errors are the missing unity crossing and its
    # derived phase measure. Never turn a timeout, simulator fault or corrupt
    # observation into an alternative initialization.
    for line in log.splitlines():
        line = line.strip()
        if re.search(r'(?i)^fatal\b|timestep too small|simulation(?:\(s\))? (?:aborted|interrupted)|doAnalyses:.*(?:failed|no convergence)', line):
            return False
        if line.lower().startswith('error'):
            if re.fullmatch(r'Error: measure\s+(?:ugbw_hz|phase_at_ugbw_deg)\b.*out of interval', line, re.I):
                continue
            if line != 'Error: RHS "phase_at_ugbw_deg+180" invalid':
                return False
    return True


def _adb25_build_ac_subdeck(native, point, cm_index):
    benches = _adb25_benches_dir(native)
    cm_v = native['common_modes'](point)[cm_index]
    text = (benches / 'tb_ac.spi').read_text(encoding='utf-8')
    for old, new in native['substitutions'](point, input_common_mode=cm_v).items():
        text = text.replace(old, str(new))
    prefix, ac_ctrl = text.split('.control', 1)
    prefix = prefix.replace('.options sparse ', '.options sparse rshunt=1e12 itl1=500 noopiter method=gear maxord=2 ')
    prefix += '.options keepopinfo\n.nodeset v(vout)={supply/2}\n'
    ac_ctrl = ac_ctrl.replace(
        'op\nlet static_power_w = -v(vdd)*vdd#branch\nprint static_power_w\nac dec 20 1 1G',
        'ac dec 20 1 1G\nlet static_power_w = -op1.v(vdd)*op1.vdd#branch\nprint static_power_w\nprint op1.v(vout) op1.v(vinn)',
    )
    body = ac_ctrl.split('set noaskquit', 1)[1].split('\nquit', 1)[0].strip()
    control = [
        'set noaskquit',
        'set numdgt=17',
        'save v(vinp) v(vout) v(vinn) v(vdd) i(vdd)',
        body,
        'quit',
    ]
    source = prefix + '.control\n' + '\n'.join(control) + '\n.endc\n.end\n'
    return f'tb_ac_{point[0].lower()}_cm{cm_index}', source


def _adb25_build_power_subdeck(native, point, cm_index):
    benches = _adb25_benches_dir(native)
    cm_v = native['common_modes'](point)[cm_index]
    text = (benches / 'tb_track.spi').read_text(encoding='utf-8')
    for old, new in native['substitutions'](point).items():
        text = text.replace(old, str(new))
    prefix, _ = text.split('.control', 1)
    prefix = prefix.replace(
        '.options sparse method=gear maxord=2 rshunt=1e12 ',
        '.options klu method=gear maxord=2 ',
    )
    prefix = re.sub(
        r'(?m)^VIN\s+vinp\s+vss\s+.*$',
        f'VIN vinp vss DC {cm_v:.12g}',
        prefix,
        count=1,
    )
    control = [
        'set noaskquit',
        'set numdgt=17',
        'save v(vinp) v(vout) v(vinn) v(vdd) i(vdd)',
        'op',
        'let power_w = -v(vdd)*vdd#branch',
        'let input_v = v(vinp)',
        'print power_w input_v',
        'quit',
    ]
    source = prefix + '.control\n' + '\n'.join(control) + '\n.endc\n.end\n'
    return f'tb_power_{point[0].lower()}_cm{cm_index}', source


def _adb25_build_track_subdeck(native, point):
    benches = _adb25_benches_dir(native)
    text = (benches / 'tb_track.spi').read_text(encoding='utf-8')
    for old, new in native['substitutions'](point).items():
        text = text.replace(old, str(new))
    prefix, track_ctrl = text.split('.control', 1)
    if not re.search(r'(?im)^\s*\.nodeset\b', prefix):
        prefix = prefix.rstrip('\n') + '\n' + _ADB25_TRACK_NODESET
    body = track_ctrl.split('set noaskquit', 1)[1].split('\nquit', 1)[0].strip()
    control = [
        'set noaskquit',
        'set numdgt=17',
        'save v(vinp) v(vout) v(vinn) v(vdd) i(vdd)',
        body,
        'let ramp_start = v(vinp)[0]',
        'let ramp_end = v(vinp)[length(time)-1]',
        'let ramp_stop = time[length(time)-1]',
        'print ramp_start ramp_end ramp_stop',
        'quit',
    ]
    source = prefix + '.control\n' + '\n'.join(control) + '\n.endc\n.end\n'
    return f'tb_track_{point[0].lower()}_session', source


def _adb25_run_ff_track(native, point):
    """Run adb25 FF track bench with in-memory t=0 `.nodeset v(vinn)=0 v(vout)=0`.

    Never mutates `tb_track.spi` on disk because `_adb25_build_power_subdeck`
    reads the same file and replaces `VIN` with `DC {cm_v}` (`0.1/0.9/1.7 V`).
    Falls back to `native['run_bench']('track', point)` for synthetic test mocks
    that do not expose file-backed `run_spice` / `substitutions` / `HERE`.
    """
    required = ('HERE', 'run_spice', 'substitutions', 'analyze_track', 'point_name', 'tempfile')
    if any(k not in native for k in required):
        return native['run_bench']('track', point)
    try:
        deck_path = _adb25_benches_dir(native) / 'tb_track.spi'
    except (OSError, TypeError, ValueError):
        return native['run_bench']('track', point)
    if not deck_path.is_file():
        return native['run_bench']('track', point)
    replacements = dict(native['substitutions'](point, None))
    if not re.search(r'(?im)^\s*\.nodeset\b', deck_path.read_text(encoding='utf-8')):
        replacements['.control\n'] = _ADB25_TRACK_NODESET + '.control\n'
    with native['tempfile'].TemporaryDirectory(prefix='r2r-track-') as work:
        values = native['run_spice'](deck_path, work, replacements)
    row = {
        'bench': 'track',
        'point': point,
        'name': native['point_name'](point),
        **values,
    }
    return native['analyze_track'](row)


def _adb25_build_nominal_klu_subdeck(native, bench_name, point, cm_index=None):
    """Build an independent KLU-ready nominal sub-deck for cmrr, psrr, step, or thd."""
    benches = _adb25_benches_dir(native)
    icm = native['common_modes'](point)[cm_index] if cm_index is not None else None
    source = (benches / f'tb_{bench_name}.spi').read_text(encoding='utf-8')
    for old, new in native['substitutions'](point, input_common_mode=icm).items():
        source = source.replace(old, str(new))
    source = re.sub(r'(?im)^(\s*\.options?\s+[^\n]*?)\bsparse\b', r'\1klu', source)
    if 'set numdgt=' not in source.lower():
        source = source.replace('set noaskquit\n', 'set noaskquit\nset numdgt=17\n', 1)
    if bench_name in ('step', 'thd'):
        source = source.replace(
            '\nquit\n',
            '\nlet completed_time_s = time[length(time)-1]\nprint completed_time_s\nquit\n',
            1,
        )
    return f'tb_{bench_name}_session', source


def _adb25_can_split_nominal_benches(native):
    benches = _adb25_benches_dir(native)
    return all((benches / f'tb_{n}.spi').is_file() for n in ('cmrr', 'psrr', 'step', 'thd'))


def _adb25_run_subdeck(native, *, kind, point, cm_index=None, plan=None, cwd=None):
    """Execute one clean independent adb25 sub-deck with per-subdeck caching & isolated receipt capture.

    - `ac` and `power` start on `preferred_solver='klu'` (exact match <= 5e-8 vs Sparse, 2x-4.7x faster)
      with automatic fail-closed retry on `sparse` whenever KLU fails or returns incomplete finite fields.
    - `track` runs strictly on `preferred_solver='sparse'` (KLU stalls on `tran 0.005 1.8`).
    - Under `ALB_SOLVER_RECEIPT_PATH`, each sub-deck records into its own isolated per-subdeck receipt
      file before atomically merging into the active receipt path, preventing concurrent thread races.
    """
    env = os.environ
    supply = point[1]
    header = {'point': point, 'name': native['point_name'](point)}
    parse_measures = native['parse_measures']
    finite_fields = native['finite_fields']
    ac_fields = native['AC_FIELDS']
    track_fields = native['TRACK_FIELDS']
    analyze_track = native['analyze_track']

    if kind == 'ac':
        cm_v = native['common_modes'](point)[cm_index]
        deck_stem, source = _adb25_build_ac_subdeck(native, point, cm_index)
        preferred_solver = 'klu'

        def _complete(log):
            vals = parse_measures(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and bool(re.search(r'(?m)^No\. of Data Rows\s*:\s*181\s*$', log))
                and all(math.isfinite(vals.get(k, math.nan)) for k in ac_fields)
            )

        def _extract(log):
            vals = parse_measures(log)
            return dict(header, bench='ac', cm_index=cm_index, cm_v=cm_v, **vals)

    elif kind == 'power':
        cm_v = native['common_modes'](point)[cm_index]
        deck_stem, source = _adb25_build_power_subdeck(native, point, cm_index)
        preferred_solver = 'klu'

        def _complete(log):
            vals = parse_measures(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and finite_fields(vals, ('power_w', 'input_v'))
                and float(vals['power_w']) >= 0.0
                and abs(float(vals['input_v']) - cm_v) < 1e-7
            )

        def _extract(log):
            return parse_measures(log)

    elif kind == 'track':
        deck_stem, source = _adb25_build_track_subdeck(native, point)
        preferred_solver = 'sparse'

        def _complete(log):
            vals = parse_measures(log)
            tr = analyze_track(dict(header, bench='track', **vals))
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and finite_fields(tr, track_fields + _ADB25_RAW_TRACK_FIELDS)
                and abs(tr.get('ramp_start', math.inf)) <= 1e-8
                and all(
                    math.isclose(tr.get(k, math.nan), supply, rel_tol=1e-8)
                    for k in ('ramp_end', 'ramp_stop')
                )
            )

        def _extract(log):
            return analyze_track(dict(header, bench='track', **parse_measures(log)))

    elif kind == 'cmrr':
        cm_v = native['common_modes'](point)[cm_index]
        deck_stem, source = _adb25_build_nominal_klu_subdeck(native, 'cmrr', point, cm_index)
        preferred_solver = 'klu'
        req = ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1mhz_db')

        def _complete(log):
            vals = parse_measures(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and len(re.findall(r'(?m)^No\. of Data Rows\s*:\s*4\s*$', log)) == 4
                and all(
                    math.isclose(vals.get(f'{label}_{idx}', math.nan), freq, rel_tol=1e-8)
                    for idx in range(1, 5) for label, freq in (('first_hz', 1e3), ('last_hz', 1e6))
                )
                and finite_fields(vals, req)
            )

        def _extract(log):
            vals = parse_measures(log)
            return dict(header, bench='cmrr', cm_index=cm_index, cm_v=cm_v, **{k: vals[k] for k in req})

    elif kind == 'psrr':
        cm_v = native['common_modes'](point)[cm_index]
        deck_stem, source = _adb25_build_nominal_klu_subdeck(native, 'psrr', point, cm_index)
        preferred_solver = 'klu'
        req = ('psrr_10hz_db', 'psrr_1mhz_db')

        def _complete(log):
            vals = parse_measures(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and re.findall(r'(?m)^No\. of Data Rows\s*:\s*(\d+)\s*$', log) == ['6', '6']
                and finite_fields(vals, req)
            )

        def _extract(log):
            vals = parse_measures(log)
            return dict(header, bench='psrr', cm_index=cm_index, cm_v=cm_v, **{k: vals[k] for k in req})

    elif kind == 'step':
        deck_stem, source = _adb25_build_nominal_klu_subdeck(native, 'step', point)
        preferred_solver = 'klu'
        step_fields = native.get(
            'STEP_FIELDS',
            ('slew_up_v_per_us', 'slew_down_v_per_us', 'slew_asym_ratio', 'settling_error_v'),
        )
        m_stop = re.search(r'(?m)^tran \S+ (\S+)', source)
        stop_time = native['_parse_spice_num'](m_stop.group(1)) if (m_stop and '_parse_spice_num' in native) else 5e-6

        def _complete(log):
            vals = parse_measures(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and math.isclose(vals.get('completed_time_s', math.nan), stop_time, rel_tol=1e-8)
                and finite_fields(vals, step_fields)
            )

        def _extract(log):
            return dict(header, bench='step', **parse_measures(log))

    elif kind == 'thd':
        cm_v = native['common_modes'](point)[cm_index]
        deck_stem, source = _adb25_build_nominal_klu_subdeck(native, 'thd', point, cm_index)
        preferred_solver = 'klu'
        fourier_re = native.get(
            'FOURIER_THD',
            re.compile(r'\bTHD:\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?)\s*%', re.I),
        )
        m_stop = re.search(r'(?m)^tran \S+ (\S+)', source)
        stop_time = native['_parse_spice_num'](m_stop.group(1)) if (m_stop and '_parse_spice_num' in native) else 5e-3

        def _complete(log):
            vals = parse_measures(log)
            fm = fourier_re.search(log)
            return (
                bool(re.search(r'(?m)^ngspice-\d+ done\s*$', log))
                and math.isclose(vals.get('completed_time_s', math.nan), stop_time, rel_tol=1e-8)
                and fm is not None
                and math.isfinite(float(fm.group(1)))
                and finite_fields(vals, ('thd_residual_v', 'thd_command_v'))
                and float(vals['thd_command_v']) > 0.0
            )

        def _extract(log):
            vals = parse_measures(log)
            for ln in log.splitlines():
                fm = fourier_re.search(ln)
                if fm:
                    fv = float(fm.group(1))
                    if math.isfinite(fv):
                        vals['fourier_thd_percent'] = fv
            row = dict(header, bench='thd', cm_index=cm_index, cm_v=cm_v, **vals)
            row['thd_residual_fraction'] = float(row['thd_residual_v']) / float(row['thd_command_v'])
            return row

    else:
        raise ValueError(f'Unknown adb25 subdeck kind: {kind!r}')

    active_corner = (env.get('ALB_CURRENT_CORNER') or point[0]).strip().upper()
    capture_active = bool(env.get('ALB_NATIVE_CAPTURE_DIRECTORY') or env.get('ALB_CAPTURE_DUT_INTERFACE'))
    receipt_raw = (env.get('ALB_SOLVER_RECEIPT_PATH') or '').strip()
    requires_receipt = bool(receipt_raw)
    cache_root = None if capture_active else env.get('ALB_ADB25_SESSION_CACHE_DIR')
    design_raw = native.get('DESIGN')
    closure_sha = None
    cache_file = None
    cache_key = None

    if cache_root and design_raw:
        design_path = Path(str(design_raw))
        if design_path.is_file():
            try:
                design_sha = hashlib.sha256(design_path.read_bytes()).hexdigest()
                closure_sha = _adb25_model_closure_sha256(design_path, native, cwd=cwd)
            except OSError:
                design_sha = None
                closure_sha = None
            if design_sha is not None and closure_sha is not None:
                driver_file = native.get('__file__')
                driver_ident = _hash_path_identity(driver_file) if driver_file else None
                # Key by driver content hash (not ephemeral private-tests workdir path) so
                # TT-warmed SS/FF AC sub-decks are reused across per-corner run_native() calls.
                if isinstance(driver_ident, dict) and 'sha256' in driver_ident:
                    driver_ident = {'sha256': driver_ident['sha256']}
                driver_id = {
                    'driver_file': driver_ident,
                    'plan_driver_sha256': plan.get('driver_sha256') if isinstance(plan, dict) else None,
                    'task_id': plan.get('task_id') if isinstance(plan, dict) else env.get('ALB_NATIVE_TASK_ID', ''),
                    'alter_index': env.get('ALB_ALTER_INDEX', ''),
                    'alter_config': env.get('ALB_ALTER_CONFIG', ''),
                    'perturbation_id': env.get('ALB_PERTURBATION_ID', ''),
                }
                solver_epoch = {
                    'solver_epoch': env.get('ALB_SOLVER_EPOCH', ''),
                    'cache_epoch': env.get('ALB_CACHE_EPOCH', ''),
                    'adb25_cache_epoch': env.get('ALB_ADB25_CACHE_EPOCH', ''),
                }
                key_payload = json.dumps({
                    'schema': ('adb25-ac-feedback-cache-key-v2' if kind == 'ac'
                               else 'adb25-subdeck-cache-key-v1'),
                    'kind': kind,
                    'cm_index': cm_index,
                    'deck_stem': deck_stem,
                    'deck_sha256': hashlib.sha256(source.encode('utf-8')).hexdigest(),
                    'design_sha256': design_sha,
                    'point': list(point),
                    'pinned_solver_map_or_mode': _adb25_pinned_solver_identity(env),
                    'solver_epoch_env': solver_epoch,
                    'model_closure_sha256': closure_sha,
                    'driver_or_perturbation_id': driver_id,
                    'requires_capture_or_receipt': 'receipt' if requires_receipt else 'none',
                }, sort_keys=True)
                cache_key = hashlib.sha256(key_payload.encode('utf-8')).hexdigest()[:32]
                cache_dir = Path(cache_root)
                cache_file = cache_dir / f'adb25_sub_{point[0]}_{deck_stem}_{cache_key}.json'
                if cache_file.is_file():
                    try:
                        cached = json.loads(cache_file.read_text(encoding='utf-8'))
                        if (isinstance(cached, dict)
                                and cached.get('schema') == 'adb25-subdeck-cache-v1'
                                and cached.get('model_closure_sha256') == closure_sha
                                and isinstance(cached.get('payload'), dict)):
                            if requires_receipt:
                                recs = cached.get('receipt_records')
                                if (isinstance(recs, list) and recs and not any(
                                        'adb25_dc_recovery' in row for row in recs if isinstance(row, dict))):
                                    _adb25_replay_receipt_records(
                                        receipt_raw, recs,
                                        model_closure_sha256=closure_sha,
                                        cache_key=cache_key,
                                        from_cache=True,
                                        override_corner=active_corner,
                                    )
                                    return dict(cached['payload'])
                            else:
                                return dict(cached['payload'])
                    except (OSError, ValueError):
                        pass

    dc_recovery_attempted = False
    feedback_run_id = uuid.uuid4().hex if kind == 'ac' else None
    contexts = {}

    def _exec_attempt(solver_pref, tag_suffix, *, add_rshunt=False, attempt_source=source):
        if add_rshunt and 'rshunt=' not in attempt_source.lower():
            attempt_source = re.sub(
                r'(?im)^(\s*\.options?\s+[^\n]*?)\b(?:klu|sparse)\b',
                r'\1sparse rshunt=1e12',
                attempt_source,
            )
        with native['tempfile'].TemporaryDirectory(prefix=f'r2r-{deck_stem}-{point[0]}-{tag_suffix}-') as work:
            work_path = Path(work)
            (work_path / '.spiceinit').write_text(_ADB25_SUBDECK_INIT, encoding='utf-8')
            deck_path = work_path / f'{deck_stem}.spi'
            deck_path.write_text(attempt_source, encoding='utf-8')
            call_kwargs = {
                'cwd': work,
                'preferred_solver': solver_pref,
                'complete_iteration': _complete,
                'timeout': 1200,
            }
            call_env = dict(os.environ)
            call_env['ALB_CURRENT_CORNER'] = active_corner
            sub_receipt = None
            if requires_receipt or kind == 'ac':
                sub_receipt = work_path / 'subdeck-receipt.json'
                call_env['ALB_SOLVER_RECEIPT_PATH'] = str(sub_receipt)
            call_kwargs['env'] = call_env
            if kind == 'ac':
                contexts[work_path] = {
                    'subdeck_run_id': feedback_run_id, 'task_id': call_env.get('ALB_NATIVE_TASK_ID'),
                    'aggregate_corner': active_corner, 'point': list(point), 'cm_index': cm_index,
                    'epoch': call_env.get('ALB_SOLVER_EPOCH'),
                    'pins': _adb25_pinned_solver_identity(call_env),
                }
            res = native['_run_ngspice'](['ngspice', '-b', str(deck_path)], **call_kwargs)
            sub_recs = _adb25_read_receipt_records(sub_receipt) if sub_receipt is not None else []
            return res, sub_recs, work_path

    def _attempt(solver_pref, tag_suffix, *, add_rshunt=False):
        nonlocal dc_recovery_attempted
        result, records, first_work = _exec_attempt(solver_pref, tag_suffix, add_rshunt=add_rshunt)
        if kind != 'ac':
            return result, records
        log = result.stdout or ''
        dc = _adb25_dc_feedback(log, supply, cm_v)
        if dc is None:
            if re.search(r'(?m)^No\. of Data Rows\s*:\s*181\s*$', log) and re.search(r'(?m)^ngspice-\d+ done\s*$', log):
                raise ValueError(f'Missing native DC servo observation for {deck_stem}')
            return result, records
        if abs(dc['residual_v']) <= _ADB25_AC_VNTOL:
            return result, records
        solver = _adb25_feedback_solver(log)
        if (solver is None or result.returncode not in (0, 1) or not _adb25_feedback_log_eligible(log)
                or (requires_receipt and (not records or any(r.get('winning_solver') != solver for r in records)))):
            raise ValueError(f'Unverified native DC servo failure for {deck_stem}')
        # A zero-return current capture may have published the inconsistent OP.
        # Such a capture requires independent validation before consumption.
        if capture_active and result.returncode == 0:
            raise ValueError(f'Invalid DC servo point in native current capture for {deck_stem}')
        marker = '.nodeset v(vout)={supply/2}\n'
        if source.count(marker) != 1 or _ADB25_VINN_NODESET in source:
            raise ValueError(f'Unexpected native AC initialization for {deck_stem}')
        dc_recovery_attempted = True
        retry_source = source.replace(marker, marker + _ADB25_VINN_NODESET)
        retry, retry_records, retry_work = _exec_attempt(
            solver, tag_suffix + '-dc', attempt_source=retry_source,
        )
        retry_log = retry.stdout or ''
        verified = _adb25_dc_feedback(retry_log, supply, cm_v)
        if (retry.returncode != 0 or verified is None or abs(verified['residual_v']) > _ADB25_AC_VNTOL
                or not _complete(retry_log) or not _adb25_feedback_log_eligible(retry_log)
                or _adb25_feedback_solver(retry_log) != solver
                or (requires_receipt and (not retry_records or any(
                    r.get('winning_solver') != solver for r in retry_records)))):
            raise ValueError(f'Native DC servo recovery failed for {deck_stem}')
        if contexts[first_work] != contexts[retry_work]:
            raise ValueError(f'Native DC servo context changed for {deck_stem}')
        def evidence(text, record, work, observation):
            return {
                'work': work.name, 'deck_sha256': hashlib.sha256(text.encode()).hexdigest(),
                'observation': observation, 'records': record, 'context': contexts[work],
            }
        proof = {
            'supply_v': supply, 'common_mode_v': cm_v, 'solver': solver,
            'primary': evidence(source, records, first_work, dc),
            'retry': evidence(retry_source, list(retry_records), retry_work, verified),
        }
        for work, actual_source in ((first_work, source), (retry_work, retry_source)):
            if work.is_dir():
                (work / 'adb25-dc-input.spi').write_text(actual_source)
                (work / 'adb25-dc-context.json').write_text(json.dumps(contexts[work], allow_nan=False))
        if retry_work.is_dir():
            (retry_work / 'adb25-dc-recovery.json').write_text(json.dumps(proof, allow_nan=False))
        return retry, [dict(r, adb25_dc_recovery=proof) for r in retry_records]

    res, sub_records = _attempt(preferred_solver, 'p1')
    ok = (res.returncode == 0) and _complete(res.stdout or '')
    if not ok and preferred_solver != 'sparse':
        res, sp_records = _attempt('sparse', 'sp', add_rshunt=(kind in ('step', 'thd')))
        ok = (res.returncode == 0) and _complete(res.stdout or '')
        if sp_records:
            tagged = []
            for r in sp_records:
                if isinstance(r, dict):
                    rc = dict(r)
                    rc['preferred_solver'] = preferred_solver
                    rc['fallback_occurred'] = True
                    tagged.append(rc)
            sub_records = tagged
    if requires_receipt and sub_records:
        _adb25_replay_receipt_records(
            receipt_raw, sub_records,
            model_closure_sha256=closure_sha,
            cache_key=cache_key,
            from_cache=False,
            override_corner=active_corner,
        )
    if not ok:
        raise ValueError(f'incomplete adb25 split subdeck {deck_stem}: {native["point_name"](point)}')

    payload = _extract(res.stdout or '')
    # DC recovery needs both original native ledgers at acceptance time.
    if cache_file is not None and not dc_recovery_attempted and (not requires_receipt or sub_records):
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                'schema': 'adb25-subdeck-cache-v1',
                'cache_key': cache_key,
                'model_closure_sha256': closure_sha,
                'payload': payload,
                'receipt_records': sub_records if requires_receipt else None,
            }
            tmp = cache_file.with_name(f'.{cache_file.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
            tmp.write_text(json.dumps(entry, allow_nan=False), encoding='utf-8')
            os.replace(tmp, cache_file)
        except (OSError, TypeError, ValueError):
            pass
    return payload


def _adb25_folded_cascode_split(native, corners, requested_points, points_to_run, run_all_pvt, *, plan=None):
    """Run adb25 via independent parallel sub-decks bounded by SimSlotPool.

    Non-requested PVT corners (e.g. SS/FF when evaluating TT's 9-point `ugbw_max_min_ratio`)
    execute ONLY their 3 AC sub-decks (`ac0..2`), skipping unused `power0..2` and `track`
    analyses completely while caching `ac0..2` for reuse by subsequent SS/FF corner calls.
    """
    requested_set = set(requested_points)
    nominal_point = native['NOMINAL']
    ac_cm_index = native['AC_CM_INDEX']
    corner_rank = {'ff': 0, 'ss': 1, 'tt': 2}

    # Build LPT-prioritized list of independent subtasks: (priority, key, fn)
    scheduled = []
    for point in points_to_run:
        cr = corner_rank.get(point[0], 3)
        for cm_idx in range(3):
            scheduled.append((
                (3, cr, cm_idx, point[0]),
                ('ac', point, cm_idx),
                lambda p=point, i=cm_idx: _adb25_run_subdeck(native, kind='ac', point=p, cm_index=i, plan=plan),
            ))
        if point in requested_set:
            for cm_idx in range(3):
                scheduled.append((
                    (4, cr, cm_idx, point[0]),
                    ('power', point, cm_idx),
                    lambda p=point, i=cm_idx: _adb25_run_subdeck(native, kind='power', point=p, cm_index=i, plan=plan),
                ))
            if point[0] == 'ff':
                scheduled.append((
                    (0, cr, 0, point[0]),
                    ('track', point, None),
                    lambda p=point: _adb25_run_ff_track(native, p),
                ))
            else:
                scheduled.append((
                    (0, cr, 0, point[0]),
                    ('track', point, None),
                    lambda p=point: _adb25_run_subdeck(native, kind='track', point=p, plan=plan),
                ))

    if nominal_point in requested_set:
        scheduled.append((
            (1, 0, 0, 'noise'),
            ('noise', nominal_point, None),
            lambda: native['run_bench']('noise', nominal_point, ac_cm_index),
        ))
        if _adb25_can_split_nominal_benches(native):
            scheduled.append((
                (2, 0, 0, 'thd'),
                ('thd', nominal_point, None),
                lambda: _adb25_run_subdeck(native, kind='thd', point=nominal_point, cm_index=ac_cm_index, plan=plan),
            ))
            scheduled.append((
                (2, 1, 0, 'step'),
                ('step', nominal_point, None),
                lambda: _adb25_run_subdeck(native, kind='step', point=nominal_point, plan=plan),
            ))
            scheduled.append((
                (2, 2, 0, 'cmrr'),
                ('cmrr', nominal_point, None),
                lambda: _adb25_run_subdeck(native, kind='cmrr', point=nominal_point, cm_index=ac_cm_index, plan=plan),
            ))
            scheduled.append((
                (2, 3, 0, 'psrr'),
                ('psrr', nominal_point, None),
                lambda: _adb25_run_subdeck(native, kind='psrr', point=nominal_point, cm_index=ac_cm_index, plan=plan),
            ))
        else:
            scheduled.append((
                (2, 0, 0, 'step'),
                ('step', nominal_point, None),
                lambda: native['run_bench']('step', nominal_point),
            ))
            scheduled.append((
                (2, 1, 0, 'thd'),
                ('thd', nominal_point, None),
                lambda: native['run_bench']('thd', nominal_point, ac_cm_index),
            ))
            scheduled.append((
                (2, 2, 0, 'rejection'),
                ('rejection', nominal_point, None),
                lambda: native['run_rejection_session'](),
            ))

    scheduled.sort(key=lambda item: item[0])
    fns = [fn for _, _, fn in scheduled]
    if _RUN_BOUNDED_SUBTASKS is not None and len(fns) > 1:
        outputs = _RUN_BOUNDED_SUBTASKS(fns)
    else:
        outputs = [fn() for fn in fns]
    by_key = {key: val for (_, key, _), val in zip(scheduled, outputs)}

    bandwidths = [
        by_key[('ac', point, cm_idx)]['ugbw_hz']
        for point in points_to_run
        for cm_idx in range(3)
    ]
    if run_all_pvt:
        if len(bandwidths) != 9 or not all(math.isfinite(v) and v > 0 for v in bandwidths):
            raise ValueError('Incomplete or invalid native nine-point bandwidth observation')
    else:
        expected_count = 3 * len(points_to_run)
        if len(bandwidths) != expected_count or not all(math.isfinite(v) and v > 0 for v in bandwidths):
            raise ValueError('Incomplete or invalid native bandwidth observation')
    ratio = max(bandwidths) / min(bandwidths)

    output_dir = Path(native.get('OUTPUT', '/logs/verifier'))
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        output_dir = None

    result = {}
    for corner, point in zip(corners, requested_points):
        ac_rows = [by_key[('ac', point, i)] for i in range(3)]
        power_rows = [by_key[('power', point, i)] for i in range(3)]
        track = by_key[('track', point, None)]
        if output_dir is not None:
            try:
                session_dump = {'ac': ac_rows, 'power': power_rows, 'returncode': 0}
                if point[0] != 'ff':
                    session_dump['track'] = track
                (output_dir / f'corner-{point[0]}.json').write_text(
                    json.dumps(session_dump, indent=2) + '\n', encoding='utf-8',
                )
            except (OSError, TypeError, ValueError):
                pass
        row = {
            'ac': ac_rows,
            'track': track,
            'discrete_power': power_rows,
            'derived': {
                'ugbw_max_min_ratio': ratio,
                'input_common_mode_high_headroom_v': point[1] - track['input_common_mode_high_v'],
                'input_common_mode_span_v': track['input_common_mode_high_v'] - track['input_common_mode_low_v'],
                'static_power_w': max(
                    track['tracking_power_w'],
                    *(p['power_w'] for p in power_rows),
                    *(p['static_power_w'] for p in ac_rows),
                ),
            },
        }
        if point == nominal_point:
            row['step'] = by_key[('step', nominal_point, None)]
            row['noise'] = by_key[('noise', nominal_point, None)]
            row['thd'] = by_key[('thd', nominal_point, None)]
            if ('cmrr', nominal_point, None) in by_key and ('psrr', nominal_point, None) in by_key:
                row['cmrr'] = by_key[('cmrr', nominal_point, None)]
                row['psrr'] = by_key[('psrr', nominal_point, None)]
            else:
                row.update({observed['bench']: observed for observed in by_key[('rejection', nominal_point, None)]})
        result[corner['name']] = row
    return result


def folded_cascode(native, corners, plan=None, *, single_corner_only=None):
    """Evaluate adb25 corner sessions without 3x redundant PVT execution on single-corner calls.

    When invoked with a source-bound `plan`, joint 9-point `ugbw_max_min_ratio` is bound
    exclusively to the TT anchor (`nominal_only=True`), so SS and FF single-corner calls
    execute ONLY their requested corner instead of re-running all 3 PVT corners. Passing
    `single_corner_only=True` restricts execution strictly to `corners`; passing `plan=None`
    and `single_corner_only=None` preserves legacy joint 9-point evaluation for direct callers.
    When running against a real adb25 native driver namespace, splits each corner session into
    independent parallel sub-decks bounded by `SimSlotPool` (running ONLY `ac0..2` for
    non-requested PVT corners needed solely for `ugbw_max_min_ratio`).
    """
    requested_points = [
        (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        for corner in corners
    ]
    if single_corner_only is not None:
        run_all_pvt = not bool(single_corner_only)
    elif plan is not None:
        corner_names = {corner['name'] for corner in corners}
        rules = plan.get('metric_rules') or {}
        if rules:
            run_all_pvt = any(
                rule.get('metric') in ('ugbw_max_min_ratio', 'ugbw_min_ratio_max')
                and bool(corner_names.intersection(rule.get('corners', ())))
                for rule in rules.values()
            )
        else:
            run_all_pvt = len(requested_points) > 1
    else:
        run_all_pvt = True

    points_to_run = list(native['PVT']) if run_all_pvt else requested_points
    if _adb25_can_split_session(native):
        return _adb25_folded_cascode_split(
            native, corners, requested_points, points_to_run, run_all_pvt, plan=plan,
        )
    sessions = {point: _adb25_cached_corner_session(native, point, plan=plan) for point in points_to_run}
    bandwidths = [row['ugbw_hz'] for batch in sessions.values() for row in batch['ac']]
    if run_all_pvt:
        if len(bandwidths) != 9 or not all(math.isfinite(v) and v > 0 for v in bandwidths):
            raise ValueError('Incomplete or invalid native nine-point bandwidth observation')
    else:
        expected_count = 3 * len(points_to_run)
        if len(bandwidths) != expected_count or not all(math.isfinite(v) and v > 0 for v in bandwidths):
            raise ValueError('Incomplete or invalid native bandwidth observation')
    ratio = max(bandwidths) / min(bandwidths)
    result = {}
    for corner, point in zip(corners, requested_points):
        batch = sessions[point]
        track = _adb25_run_ff_track(native, point) if point[0] == 'ff' else batch['track']
        row = {'ac': batch['ac'], 'track': track, 'discrete_power': batch['power'],
               'derived': {'ugbw_max_min_ratio': ratio,
                           'input_common_mode_high_headroom_v': point[1] - track['input_common_mode_high_v'],
                           'input_common_mode_span_v': track['input_common_mode_high_v'] - track['input_common_mode_low_v'],
                           'static_power_w': max(track['tracking_power_w'],
                               *(p['power_w'] for p in batch['power']),
                               *(p['static_power_w'] for p in batch['ac']))}}
        if point == native['NOMINAL']:
            row['step'] = native['run_bench']('step', point)
            row['noise'] = native['run_bench']('noise', point, native['AC_CM_INDEX'])
            row['thd'] = native['run_bench']('thd', point, native['AC_CM_INDEX'])
            row.update({observed['bench']: observed for observed in native['run_rejection_session']()})
        result[corner['name']] = row
    return result


def line_driver_bindings(spec):
    metric = spec.metric
    if metric in ('tracking_error_v', 'tracking_error_mv'):
        return {'bindings': [], 'measurement_setting': {'value_si': .02,
            'reason': 'Native tracking band defining the contiguous closed-loop range'}}
    fields = {'loop_gain_db': ('loop', 'loop_gain_10hz_db', 1), 'loop_gain_10hz_db': ('loop', 'loop_gain_10hz_db', 1),
              'ugb_hz': ('loop', 'ugb_hz', 1), 'ugb_mhz': ('loop', 'ugb_hz', 1e-6),
              'phase_margin_deg': ('loop', 'phase_margin_deg', 1), 'output_offset_v': ('loop', 'output_offset_v', 1),
              'quiescent_output_error_mv': ('loop', 'output_offset_v', 1e3),
              'quiescent_power_w': ('loop', 'power_w', 1), 'quiescent_power_uw': ('loop', 'power_w', 1e6),
              'fundamental_v': ('thd', 'fundamental_v', 1), 'thd_pct': ('thd', 'thd_pct', 1),
              'peak_supply_current_a': ('thd', 'peak_supply_current_a', 1),
              'peak_vdd_current_ma': ('thd', 'peak_supply_current_a', 1e3),
              'drive_ratio': ('derived', 'drive_ratio', 1), 'class_ab_boost_ratio': ('derived', 'drive_ratio', 1),
              'closed_loop_output_range_vpp': ('swing', 'closed_loop_range_vpp', 1),
              'closed_loop_range_vpp': ('swing', 'closed_loop_range_vpp', 1)}
    if metric in fields:
        group, field, scale = fields[metric]
        return {'bindings': [[group, field]], 'scale': scale}
    field = 'input_noise_vrms' if metric == 'input_noise_uvrms' else metric
    if field in ('input_noise_vrms', 'cmrr_1khz_db', 'cmrr_100khz_db', 'psrr_1khz_db', 'psrr_100khz_db'):
        return {'bindings': [['cpn', field]], 'scale': 1e6 if metric == 'input_noise_uvrms' else 1, 'nominal_only': True}
    raise ValueError('Unreviewed line-driver metric: '+spec.key)


def line_driver(native, corners):
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        loop = native['run_loopgain'](point)
        thd = native['run_thd'](point)
        row = {'loop': loop, 'thd': thd, 'swing': native['run_swing'](point),
               'derived': {'drive_ratio': thd['peak_supply_current_a'] / max(loop['power_w']/point[1], 1e-15)}}
        if point == native['NOMINAL']:
            row['cpn'] = native['run_cmrr_psrr_noise'](point)
        result[corner['name']] = row
    return result
