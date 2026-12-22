"""Direct physical-amplitude post-layout stress primitives for BeyondDRC Stage-2.

Provides UNBCSM shared nominal baseline management, multi-corner EM current-envelope
evaluation, and direct-amplitude electrical stress runners (Sub3D, Grad3, WPE)
across each task's native PVT corners.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from decimal import Decimal
import ast
import gc
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import threading
import time
import traceback
import uuid

from beyonddrc_stage2 import electrical_response as protocol
from beyonddrc_stage2.sim_runtime import (
    CombinedCancelEvent, StaleEpochPreempted, check_epoch_cancelled, epoch_cancel_scope,
    start_context_thread, subprocess_poll_scope,
)

DIRECT_SPATIAL_AMPLITUDE = float(protocol.G_REF['spatial_gradient_linear']['value'])  # 3e-6 V/um (MOS/BJT)
DIRECT_WPE_AMPLITUDES = (
    ('1x', float(protocol.G_REF['wpe']['value'])),
)  # V*um^2 (1x = 10 mV*um^2)
DIRECT_SUBSTRATE_DC_RHO = 10.0  # Nominal 10x deep-substrate resistivity ratio
DIRECT_SUBSTRATE_DC_AMPLITUDE_A = float(protocol.G_REF['substrate_dc']['value'])  # 1e-4 A (100 uA, clamped <= 0.25 V)
MAX_SAFE_BODY_VOLTAGE_V = 0.25
OP_AC_DC_ELIGIBLE_NON_AC_SLUGS = frozenset({'adb47'})
# Frozen tasks whose upstream native contract defines only TT (verified across all 30 tasks).
NATIVE_TT_ONLY_TASKS = frozenset({'adb06'})


def select_tt_corner(corners):
    """Select the unique nominal TT corner from a task's native corner envelope."""
    tt = [c for c in corners if c.name.upper() == 'TT']
    if not tt:
        raise ValueError('Nominal TT corner is required for direct_electrical evaluation')
    return tt[0]


def _corner_scope_phrase(corners):
    """Exact human-readable corner scope label (never mislabels adb06 TT-only as TT/SS/FF)."""
    label = '/'.join(c.name for c in corners)
    return f'multi-corner ({label})' if len(corners) > 1 else f'native-{label}-only'


def validate_direct_corner_envelope(task, corners):
    """Enforce complete {TT, SS, FF} corner coverage, allowing only explicit native-TT-only tasks."""
    task_name = Path(task).name
    slug = task_name.split('-')[1] if '-' in task_name else task_name
    names = {c.name.upper() for c in corners}
    if slug in NATIVE_TT_ONLY_TASKS:
        if names != {'TT'}:
            raise ValueError(f'Expected native TT-only corner envelope for {task_name}, got {sorted(names)}')
        return 'native_contract_tt_only_exception'
    required = {'TT', 'SS', 'FF'}
    if not required.issubset(names):
        missing = sorted(required - names)
        raise ValueError(f'direct_electrical requires complete {{TT, SS, FF}} envelope for {task_name}; missing {missing}')
    return 'full_3corner_tt_ss_ff'


DIRECT_ZERO_IDENTITY_MNA_RTOL = 1e-3  # 0.1% guard for reltol=2e-4 MNA pivoting on zero-V branches (e.g. adb37 ugb_hz 0.054%)
DIRECT_ZERO_IDENTITY_DIFF_REG_RTOL = 5e-3  # 0.5% guard for differential DC line/load_regulation under reltol=5e-4 (e.g. adb07 TT 14 uV = 0.388% of 0.01 V/V)
DIRECT_ZERO_IDENTITY_TEMP_DRIFT_MAX_RTOL = 2e-2  # 2% first-order reltol=1e-3 error-propagation ceiling for multi-point diff temp drift (adb21)
DIRECT_ZERO_IDENTITY_TEMP_DRIFT_MAX_PPM_PER_C = 2.0  # hard 2 ppm/C ceiling for ppm/C temperature drift zero-identity
DIRECT_ZERO_IDENTITY_LEAKAGE_RTOL = 1e-2  # 1% of spec leakage limit L_limit for CMRR/PSRR zero-V MNA branches (e.g. adb41 SS PSRR 0.24%)
DIRECT_ZERO_IDENTITY_TRAN_RTOL = 1.5e-2  # 1.5% guard for .tran adaptive-step / quantized-ramp jitter (e.g. adb37 1.21%, adb42 0.16%)
DIRECT_ZERO_IDENTITY_TRAN_FFT_IP3_MAX_DB = 0.5  # strict 0.5 dB ceiling for .tran-only FFT IP3 discretization jitter (NEVER .ac)

_TRAN_JITTER_METRIC_RE = re.compile(
    r'(?:closed_loop_.*range|closed_loop_range_vpp|energy|slew|settl|tpd|delay|kickback|thd|jitter|'
    r'rise_time|fall_time|startup_(?:error_ratio|window_pp|accuracy)|'
    r'ripple|droop|overshoot|undershoot|recovery|pedestal|charge_injection|precharge|'
    r'overlap_charge|pulse_charge_mismatch|(?:charge|narrow)_.*error_fraction|'
    r'swing|amp_imbalance|phase_skew|freq|period|comp_vos|'
    r'drive_ratio|class_ab_boost_ratio|acquisition|glitch|major_carry_excursion|'
    r'peak_supply_current|peak_vdd_current|im3_slope|output_dc_offset)',
    re.I,
)
_DIFF_REGULATION_RE = re.compile(
    r'(?:^|[_.:])(?:(?:line|load)_regulation|(?:pvt_)?(?:extended_)?temperature_drift|(?:pvt_)?channel_bandwidth_spread|offset_dc)(?:_|$)',
    re.I,
)
_TEMP_DRIFT_RE = re.compile(
    r'(?:^|[_.:])(?:pvt_)?(?:extended_)?temperature_drift(?:_|$)',
    re.I,
)


def _temp_drift_zero_identity_bound(spec, ref_scale):
    """First-order reltol error-propagation ceiling for multi-point differential temp drift,
    strictly capped at <= 2% (and <= 2 ppm/C for ppm/C metrics)."""
    bound = DIRECT_ZERO_IDENTITY_TEMP_DRIFT_MAX_RTOL * float(ref_scale)
    unit_l = (getattr(spec, 'unit', '') or '').strip().lower()
    if 'ppm' in unit_l or spec.key.lower().endswith('_ppm_per_c') or spec.metric.lower().endswith('_ppm_per_c'):
        bound = min(bound, DIRECT_ZERO_IDENTITY_TEMP_DRIFT_MAX_PPM_PER_C)
    return bound
_TRAN_DISTORTION_DB_RE = re.compile(r'(?:^|[_.:])(?:sdr|sfdr|sndr|thd)_(?:\d+)?db$', re.I)
_TRAN_COMPRESSION_DB_RE = re.compile(r'(?:^|[_.:])(?:compression_db|large_signal_linearity)$', re.I)
_TRAN_RF_GAIN_DB_RE = re.compile(
    r'(?:^|[_.:])(?:conversion_gain|if_(?:amp|branch)_imbalance|compression|large_signal_linearity|two_tone_gain_diff(?:erence)?)(?:_db|$)',
    re.I,
)
_SUPPLY_GAIN_DB_RE = re.compile(r'(?:^|[_.:])(?:supply_gain|obe)(?:_|$)', re.I)
_TRAN_LEAKAGE_MAX_DB_RE = re.compile(
    r'(?:^|[_.:])(?:(?:lo_if|lo_rf)_isolation|(?:rf_if|clock|hold)_feedthrough|spur|if_spectral_purity)(?:_db|_dbc|$)',
    re.I,
)
_TRAN_INTERCEPT_DBM_RE = re.compile(
    r'(?:^|[_.:])(?:two_tone_)?(?:iip3|oip3|ip3|iip2|oip2)(?:_dbm|$)',
    re.I,
)
_TRAN_POWER_METRIC_RE = re.compile(r'(?:^|[_.:])power(?:_|$)', re.I)
_STATIC_OP_POWER_RE = re.compile(r'(?:quiescent|static|dc|standby)_power', re.I)


def _is_db_spec(spec):
    unit = (spec.unit or '').strip().lower()
    if unit == 'db/db':
        return False
    return (unit in ('db', 'dbc', 'dbm', 'dbv', 'dbmv', 'dbuv')
            or spec.key.lower().endswith(('_db', '_dbc', '_dbm'))
            or spec.metric.lower().endswith(('_db', '_dbc', '_dbm')))


def _is_tran_jitter_spec(spec, *, tran_power_allowed=False):
    if _TRAN_JITTER_METRIC_RE.search(spec.key) or _TRAN_JITTER_METRIC_RE.search(spec.metric):
        return True
    if not tran_power_allowed:
        return False
    if _STATIC_OP_POWER_RE.search(spec.key) or _STATIC_OP_POWER_RE.search(spec.metric):
        return False
    return bool(_TRAN_POWER_METRIC_RE.search(spec.key) or _TRAN_POWER_METRIC_RE.search(spec.metric))


def _task_bench_analyses(task):
    """Map bench filename -> frozenset of SPICE analyses declared in task/tests/benches/*.spi."""
    from beyonddrc_stage2.native_adapter_cases import analysis_commands
    benches = Path(task) / 'tests' / 'benches'
    if not benches.is_dir():
        return {}
    out = {}
    for path in sorted(benches.glob('*.spi')):
        try:
            cmds = frozenset(analysis_commands(path.read_text(errors='ignore')))
            if not cmds:
                # Fallback regex for terse/fixture decks
                txt = path.read_text(errors='ignore')
                found = set()
                for kind in ('op', 'dc', 'ac', 'tran', 'noise', 'sp'):
                    if re.search(r'(?im)(?:^|;)\s*\.?' + kind + r'\b', txt):
                        found.add(kind)
                cmds = frozenset(found)
            out[path.name] = cmds
        except OSError:
            continue
    return out


def _task_has_tran_benches(task):
    analyses_by_bench = _task_bench_analyses(task)
    return any('tran' in cmds for cmds in analyses_by_bench.values())


def _task_is_tran_only(task):
    """Return True iff every SPICE bench in the task executes strictly `.tran` (no .op/.ac/.dc/.noise/.sp)."""
    analyses_by_bench = _task_bench_analyses(task)
    non_empty = [cmds for cmds in analyses_by_bench.values() if cmds]
    return bool(non_empty) and all(cmds == frozenset({'tran'}) for cmds in non_empty)


def _spec_analysis_is_tran(spec, *, native_plan=None, task=None):
    """Determine from plan metadata or bench files whether `spec` comes from a `.tran`-only analysis."""
    if task is not None and _task_is_tran_only(task):
        return True
    if isinstance(native_plan, dict):
        rule = (native_plan.get('metric_rules') or {}).get(spec.key)
        if isinstance(rule, dict):
            explicit = rule.get('analysis_types') or rule.get('analyses')
            if explicit:
                aset = {str(a).strip().lower() for a in explicit if a}
                if aset and aset == {'tran'}:
                    return True
            group = str(rule.get('native_group') or '').strip().lower()
            if group in ('settling', 'slew', 'cm_recovery', 'swing', 'range', 'startup', 'tran', 'transient'):
                return True
            bench_name = rule.get('bench')
            if bench_name and task is not None:
                bmap = _task_bench_analyses(task)
                if bmap.get(Path(str(bench_name)).name) == frozenset({'tran'}):
                    return True
            if task is not None:
                raw_bindings = list(rule.get('bindings') or ())
                for c_binds in (rule.get('bindings_by_corner') or {}).values():
                    if isinstance(c_binds, (list, tuple)):
                        raw_bindings.extend(c_binds)
                job_names = sorted({
                    str(b[0]).strip().lower()
                    for b in raw_bindings
                    if isinstance(b, (list, tuple)) and len(b) >= 1 and isinstance(b[0], str) and b[0].strip()
                })
                if job_names:
                    bmap = _task_bench_analyses(task)
                    resolved_cmds = []
                    for jname in job_names:
                        cmds = (
                            bmap.get(f'{jname}.spi')
                            or bmap.get(f'tb_{jname}.spi')
                        )
                        if not cmds:
                            resolved_cmds = []
                            break
                        resolved_cmds.append(cmds)
                    if resolved_cmds and all(c == frozenset({'tran'}) for c in resolved_cmds):
                        return True
    return False


def _verify_zero_identity(
    bundle, nominal, observed, *, label, rtol=1e-4, mna_rtol=None, diff_reg_rtol=None, leakage_rtol=None,
    tran_rtol=None, tran_power_allowed=False, tran_only_task=False, native_plan=None, task=None,
):
    """Verify zero-perturbation/cloned baseline matches raw nominal baseline in physical units.

    Tolerances are strictly tiered by physics & analysis type:
      - Gate specs: 1e-7 (sign_gate preserves sign and linear tolerance).
      - Rejection-ratio specs (CMRR/PSRR) & negative-dB `supply_gain` max specs:
        `max(rtol, leakage_rtol) * max(L_limit, |L_a|)` in linear leakage space (`10^(dB/20)`).
      - Transient FFT distortion-ratio dB specs (`sdr_db`/`sfdr_db`/`sndr_db`/`thd_db` with finite `min` threshold):
        checked in linear distortion-ratio space (`10^(-dB/20)`) at `tran_rtol` only when `tran_rtol` is passed.
      - Other logarithmic (dB) specs (e.g. `dc_gain_db`): strict `rtol` in dB AND linear-amplitude guard (never relaxed).
      - Symmetric 50%-centered duty-cycle bands: exact canonical phase folding at strict `rtol`.
      - Linear OP/AC/DC specs (including OP/quiescent power on mixed OP/TRAN tasks): `mna_rtol` if provided, else `rtol`.
      - Differential DC regulation specs (`line_regulation` / `load_regulation`): `diff_reg_rtol` if explicitly provided.
      - Transient-sensitive non-dB linear specs (by analysis type — `.tran`-only tasks like `adb06`, plan bench
        analysis type, or transient metric patterns): `tran_rtol` when explicitly passed for tasks with `.tran` benches.
    """
    if nominal is None:
        return
    base_linear_rtol = rtol if mna_rtol is None else max(rtol, mna_rtol)
    eff_leakage_rtol = rtol if leakage_rtol is None else max(rtol, leakage_rtol)
    is_tran_only = bool(tran_only_task) or (task is not None and _task_is_tran_only(task))
    for spec in bundle.get('specs', []):
        a, b = nominal.get(spec.key), observed.get(spec.key)
        if not (protocol.finite(a) and protocol.finite(b)):
            raise ValueError(f'{label} zero-model identity failed (missing/nonfinite): {spec.key}')
        if spec.kind in protocol._GATE_KINDS:
            if spec.kind == 'sign_gate':
                if (a > 0) != (b > 0) or (a < 0) != (b < 0):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                sign_rtol = base_linear_rtol
                if tran_rtol is not None and (
                    is_tran_only
                    or _is_tran_jitter_spec(spec, tran_power_allowed=tran_power_allowed)
                    or _spec_analysis_is_tran(spec, native_plan=native_plan, task=task)
                ):
                    sign_rtol = max(sign_rtol, tran_rtol)
                if abs(a - b) > max(1e-7, sign_rtol * max(abs(a), 1e-30)):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
            elif abs(a - b) > 1e-7:
                raise ValueError(f'{label} zero-model identity failed: {spec.key}')
            continue
        if protocol.uses_linear_leakage(spec):
            la, lb = protocol.linear_leakage_ratio(a), protocol.linear_leakage_ratio(b)
            leakage_scale = (
                protocol.linear_leakage_ratio(spec.lower)
                if protocol.finite(spec.lower) else max(abs(la), 1e-12)
            )
            spec_lrtol = eff_leakage_rtol
            if tran_rtol is not None and (
                is_tran_only
                or _is_tran_jitter_spec(spec, tran_power_allowed=tran_power_allowed)
                or _spec_analysis_is_tran(spec, native_plan=native_plan, task=task)
            ):
                spec_lrtol = max(spec_lrtol, tran_rtol)
            if abs(la - lb) > spec_lrtol * max(leakage_scale, abs(la), 1e-30):
                raise ValueError(f'{label} zero-model identity failed: {spec.key}')
            continue
        sc = protocol.scale(spec)
        dim = (1.0 / sc['factor']) if 'factor' in sc else sc['D_m']
        if _is_db_spec(spec):
            if (spec.direction == 'max' and protocol.finite(spec.upper) and spec.upper < 0
                    and (_SUPPLY_GAIN_DB_RE.search(spec.key) or _SUPPLY_GAIN_DB_RE.search(spec.metric))):
                if not (abs(a) < 400.0 and abs(b) < 400.0 and abs(spec.upper) < 400.0):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                la, lb = 10.0 ** (a / 20.0), 10.0 ** (b / 20.0)
                l_scale = 10.0 ** (spec.upper / 20.0)
                sg_rtol = max(eff_leakage_rtol, tran_rtol) if tran_rtol is not None else eff_leakage_rtol
                if abs(la - lb) > sg_rtol * max(l_scale, la, 1e-30):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                continue
            if (tran_rtol is not None and spec.direction == 'min' and protocol.finite(spec.lower) and spec.lower > 0
                    and (_TRAN_DISTORTION_DB_RE.search(spec.key) or _TRAN_DISTORTION_DB_RE.search(spec.metric))):
                da, db_val = protocol.linear_leakage_ratio(a), protocol.linear_leakage_ratio(b)
                d_scale = protocol.linear_leakage_ratio(spec.lower)
                if abs(da - db_val) > max(rtol, tran_rtol) * max(d_scale, abs(da), 1e-30):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                continue
            if (tran_rtol is not None and spec.direction == 'max' and protocol.finite(spec.upper) and spec.upper < 0
                    and (_TRAN_LEAKAGE_MAX_DB_RE.search(spec.key) or _TRAN_LEAKAGE_MAX_DB_RE.search(spec.metric)
                         or _TRAN_DISTORTION_DB_RE.search(spec.key) or _TRAN_DISTORTION_DB_RE.search(spec.metric))):
                if not (abs(a) < 400.0 and abs(b) < 400.0 and abs(spec.upper) < 400.0):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                la, lb = 10.0 ** (a / 20.0), 10.0 ** (b / 20.0)
                l_scale = 10.0 ** (spec.upper / 20.0)
                if abs(la - lb) > max(rtol, tran_rtol) * max(l_scale, la, 1e-30):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                continue
            if (tran_rtol is not None and spec.direction == 'min' and protocol.finite(spec.lower)
                    and (_TRAN_INTERCEPT_DBM_RE.search(spec.key) or _TRAN_INTERCEPT_DBM_RE.search(spec.metric))):
                if is_tran_only or _spec_analysis_is_tran(spec, native_plan=native_plan, task=task):
                    if abs(b - a) > DIRECT_ZERO_IDENTITY_TRAN_FFT_IP3_MAX_DB:
                        raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                    continue
                pow_ratio_err = abs(10.0 ** ((b - a) / 10.0) - 1.0) if abs(b - a) < 100.0 else float('inf')
                if pow_ratio_err > max(10.0 * rtol, tran_rtol):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                continue
            amp_ratio_err = abs(10.0 ** ((b - a) / 20.0) - 1.0) if abs(b - a) < 200.0 else float('inf')
            if (tran_rtol is not None
                    and ((spec.direction == 'max' and protocol.finite(spec.upper) and spec.upper > 0)
                         or (spec.direction == 'min' and protocol.finite(spec.lower) and spec.lower > 0))
                    and (_TRAN_RF_GAIN_DB_RE.search(spec.key) or _TRAN_RF_GAIN_DB_RE.search(spec.metric))):
                rf_rtol = max(rtol, tran_rtol)
                if (dim is not None and abs(a - b) > rf_rtol * max(dim, abs(a), 1e-30)) or amp_ratio_err > max(10.0 * rtol, tran_rtol):
                    raise ValueError(f'{label} zero-model identity failed: {spec.key}')
                continue
            # Logarithmic metrics are never relaxed by mna_rtol/tran_rtol and must also
            # satisfy a tight linear-amplitude ratio guard (~0.1% linear gain at rtol=1e-4).
            if (dim is not None and abs(a - b) > rtol * max(dim, abs(a), 1e-30)) or amp_ratio_err > 10.0 * rtol:
                raise ValueError(f'{label} zero-model identity failed: {spec.key}')
            continue
        if protocol.is_symmetric_duty_cycle(spec):
            a_eff = protocol.canonicalize_symmetric_duty_cycle(spec, a)
            b_eff = protocol.canonicalize_symmetric_duty_cycle(spec, b)
            if dim is not None and abs(a_eff - b_eff) > rtol * max(dim, abs(a_eff), 1e-30):
                raise ValueError(f'{label} zero-model identity failed: {spec.key}')
            continue
        eff_rtol = base_linear_rtol
        if diff_reg_rtol is not None and (_DIFF_REGULATION_RE.search(spec.key) or _DIFF_REGULATION_RE.search(spec.metric)):
            eff_rtol = max(eff_rtol, diff_reg_rtol)
        if tran_rtol is not None and (
            is_tran_only
            or _is_tran_jitter_spec(spec, tran_power_allowed=tran_power_allowed)
            or _spec_analysis_is_tran(spec, native_plan=native_plan, task=task)
        ):
            eff_rtol = max(eff_rtol, tran_rtol)
        if dim is not None:
            ref_scale = max(dim, abs(a), 1e-30)
            allowed_abs = eff_rtol * ref_scale
            if diff_reg_rtol is not None and (
                _TEMP_DRIFT_RE.search(spec.key) or _TEMP_DRIFT_RE.search(spec.metric)
            ):
                allowed_abs = max(allowed_abs, _temp_drift_zero_identity_bound(spec, ref_scale))
            if abs(a - b) > allowed_abs:
                raise ValueError(f'{label} zero-model identity failed: {spec.key}')


def _cached_baseline_if_identical(variants, raw_text, nominal):
    """Only reuse raw nominal baseline when variants['baseline'] is byte-identical to raw_text."""
    return nominal if variants.get('baseline') == raw_text else None


_MODEL_REWRITE_FIELDS = frozenset({'fractional_r', 'fractional_c', 'delta_l_um', 'delta_w_um', 'delta_w_res_um'})
_SERIES_VSRC_FIELDS = frozenset({'vth_v', 'body_v', 'vbe_v'})
_SERIES_VSRC_LINE_RE = re.compile(
    r'^(V(alb_native_(vth_v|body_v|vbe_v)_([^\s]+)))\s+(\S+)\s+(\S+)\s+DC\s+([^\s]+)$',
    re.I,
)


def verify_series_vsrc_topology_invariant(
    raw_text,
    perturbed_text,
    expected_offsets,
    *,
    pin_index,
    allow_rc_clones=False,
):
    """Statically verify pure series-Vsrc perturbation preserves circuit topology with zero stray edits.

    Guarantees:
      1. Every inserted `Valb_native_*` Vsrc connects strictly between a fresh unique node
         (absent from `raw_text`) and the original target pin (`pin_index == 2` for MOS gate
         `vth_v` / BJT base `vbe_v`; `pin_index == 4` for MOS bulk `body_v`) with exact
         polarity (`(old, fresh)` for `pin_index == 2`, `(fresh, old)` for `pin_index == 4`)
         and exact signed `DC <offset>` value (`!= 0.0`).
      2. Zero `DC 0` Vsrcs are emitted, and the set of Vsrc-instrumented devices matches
         EXACTLY the non-zero entries of `expected_offsets` for `pin_index`.
      3. Zero other devices, terminals, parameters, or connections were altered (restoring
         each target pin and deleting verified Vsrcs reproduces `raw_text` line-for-line when
         `allow_rc_clones=False`).
    """
    from beyonddrc_stage2.external_probe_common import logical_lines, spice_number
    from beyonddrc_stage2.native_perturbation_adapter import device_cards

    if pin_index not in (2, 4):
        raise ValueError(f'Unsupported series Vsrc pin_index: {pin_index} (expected 2 or 4)')
    allowed_fields = frozenset({'body_v'}) if pin_index == 4 else frozenset({'vth_v', 'vbe_v'})

    raw_cards = device_cards(raw_text)
    raw_lines = logical_lines(raw_text)
    pert_lines = logical_lines(perturbed_text)

    # Normalize expected_offsets -> {dev_lower: expected_float} for non-zero offsets on pin_index.
    expected_nonzero = {}
    zero_omitted = 0
    for dev, raw_val in (expected_offsets or {}).items():
        dkey = str(dev).casefold()
        if dkey not in raw_cards:
            raise ValueError(f'Unknown target device in expected_offsets: {dev}')
        if isinstance(raw_val, dict):
            matched = [v for k, v in raw_val.items() if k in allowed_fields]
            if not matched:
                continue
            if len(matched) != 1:
                raise ValueError(f'Ambiguous series-Vsrc fields for {dev}: {raw_val}')
            val = float(matched[0])
        else:
            val = float(raw_val)
        if not protocol.finite(val):
            raise ValueError(f'Nonfinite expected series-Vsrc offset for {dev}')
        if val == 0.0:
            zero_omitted += 1
            continue
        expected_nonzero[dkey] = val

    # Collect existing tokens/nodes in raw_text so fresh nodes are guaranteed disjoint.
    raw_tokens_folded = {tok.casefold() for line in raw_lines for tok in line.split()}

    # Partition pert_lines: separate top-level content from appended __physical_gradient subckts if allowed.
    body_lines = []
    in_grad_subckt = False
    for line in pert_lines:
        toks = line.split()
        head = toks[0].lower() if toks else ''
        if allow_rc_clones and head == '.subckt' and len(toks) >= 2 and toks[1].lower().endswith('__physical_gradient'):
            in_grad_subckt = True
            continue
        if in_grad_subckt:
            if head == '.ends':
                in_grad_subckt = False
            continue
        body_lines.append(line)

    # Extract all Valb_native_* Vsrcs matching this pin_index (and check for stray Vsrcs).
    vsrcs_by_dev = {}
    fresh_nodes_seen = set()
    kept_non_vsrc_lines = []
    other_pin_vsrcs = {}
    for line in body_lines:
        toks = line.split()
        if toks and toks[0].lower().startswith('valb_native_'):
            m = _SERIES_VSRC_LINE_RE.match(line.strip())
            if m is None:
                raise ValueError(f'Malformed series Vsrc line: {line}')
            _vname, fresh_node, field_name, dev_name, n1, n2, val_str = m.groups()
            field_l = field_name.lower()
            dev_l = dev_name.casefold()
            if field_l not in allowed_fields:
                if allow_rc_clones or field_l in _SERIES_VSRC_FIELDS:
                    # Different pin_index Vsrc on a combined netlist; validate strictly if not allowed.
                    if not allow_rc_clones:
                        raise ValueError(
                            f'Unexpected series Vsrc for field {field_l} on pin_index={pin_index} check: {line}'
                        )
                    other_pin_vsrcs[dev_l] = (fresh_node, n1, n2, field_l)
                    continue
                raise ValueError(f'Unexpected Vsrc field: {line}')
            parsed_val = float(spice_number(val_str))
            if not protocol.finite(parsed_val):
                raise ValueError(f'Nonfinite series Vsrc value: {line}')
            if parsed_val == 0.0:
                raise ValueError(f'Zero-volt Valb_native_* Vsrc must be omitted (DC 0 retired): {line}')
            if dev_l in vsrcs_by_dev:
                raise ValueError(f'Duplicate series Vsrc for device {dev_name}')
            fresh_l = fresh_node.casefold()
            if fresh_l in raw_tokens_folded or fresh_l in fresh_nodes_seen:
                raise ValueError(f'Series Vsrc node {fresh_node} is not a fresh unique node')
            fresh_nodes_seen.add(fresh_l)
            vsrcs_by_dev[dev_l] = {
                'fresh_node': fresh_node,
                'n1': n1,
                'n2': n2,
                'value': parsed_val,
                'field': field_l,
                'line': line,
            }
            continue
        kept_non_vsrc_lines.append(line)

    if set(vsrcs_by_dev) != set(expected_nonzero):
        missing = sorted(set(expected_nonzero) - set(vsrcs_by_dev))
        extra = sorted(set(vsrcs_by_dev) - set(expected_nonzero))
        raise ValueError(
            f'Series Vsrc target set mismatch (pin_index={pin_index}): missing={missing}, unexpected={extra}'
        )

    if len(kept_non_vsrc_lines) != len(raw_lines):
        raise ValueError(
            f'Topology line count mismatch after removing verified Vsrcs: '
            f'expected {len(raw_lines)}, got {len(kept_non_vsrc_lines)}'
        )

    # Verify every line against raw_lines: ONLY target device pin_index changes to fresh_node!
    for line_idx, (raw_line, pert_line) in enumerate(zip(raw_lines, kept_non_vsrc_lines)):
        if raw_line == pert_line:
            raw_toks = raw_line.split()
            if raw_toks and raw_toks[0].casefold() in vsrcs_by_dev:
                raise ValueError(f'Target device {raw_toks[0]} pin_index={pin_index} was not rewired to Vsrc')
            continue
        raw_toks = raw_line.split()
        pert_toks = pert_line.split()
        if not raw_toks or not pert_toks:
            raise ValueError(f'Stray blank/empty line edit at logical line {line_idx}')
        dev_l = raw_toks[0].casefold()
        if dev_l != pert_toks[0].casefold():
            raise ValueError(f'Device/card identity altered at logical line {line_idx}: {raw_toks[0]} -> {pert_toks[0]}')

        if dev_l in vsrcs_by_dev:
            vinfo = vsrcs_by_dev[dev_l]
            if len(raw_toks) != len(pert_toks):
                raise ValueError(f'Target device {raw_toks[0]} token count altered: {raw_line} -> {pert_line}')
            if pin_index >= len(raw_toks):
                raise ValueError(f'Target device {raw_toks[0]} lacks pin_index={pin_index}')
            old_pin = raw_toks[pin_index]
            fresh_node = vinfo['fresh_node']
            if pert_toks[pin_index] != fresh_node:
                raise ValueError(
                    f'Target device {raw_toks[0]} pin_index={pin_index} expected {fresh_node}, '
                    f'got {pert_toks[pin_index]}'
                )
            # Check exact Vsrc polarity and endpoint nodes
            exp_n1, exp_n2 = (fresh_node, old_pin) if pin_index == 4 else (old_pin, fresh_node)
            if vinfo['n1'] != exp_n1 or vinfo['n2'] != exp_n2:
                raise ValueError(
                    f'Series Vsrc polarity/endpoint mismatch on {raw_toks[0]} (pin_index={pin_index}): '
                    f'expected ({exp_n1}, {exp_n2}), got ({vinfo["n1"]}, {vinfo["n2"]})'
                )
            # Check exact signed DC value
            exp_val = expected_nonzero[dev_l]
            if abs(vinfo['value'] - exp_val) > max(1e-15, 1e-12 * abs(exp_val)):
                raise ValueError(
                    f'Series Vsrc offset mismatch on {raw_toks[0]}: expected {exp_val:.17g}, '
                    f'got {vinfo["value"]:.17g}'
                )
            # Every other token on the device card MUST be 100% identical!
            restored_toks = list(pert_toks)
            restored_toks[pin_index] = old_pin
            if restored_toks != raw_toks:
                raise ValueError(
                    f'Stray edit on target device {raw_toks[0]} outside pin_index={pin_index}: '
                    f'{raw_line} -> {pert_line}'
                )
            continue

        if allow_rc_clones and dev_l in raw_cards and raw_cards[dev_l]['kind'] in ('res', 'cap'):
            mi = raw_cards[dev_l]['model_index']
            if (len(pert_toks) == len(raw_toks) + 1
                    and pert_toks[:mi] == raw_toks[:mi]
                    and pert_toks[mi] == raw_toks[mi] + '__physical_gradient'
                    and pert_toks[mi + 1:-1] == raw_toks[mi + 1:]
                    and pert_toks[-1].lower().startswith('physical_grad_scale=')):
                continue
        raise ValueError(f'Stray circuit modification on non-target line {line_idx}: {raw_line} -> {pert_line}')

    return {
        'verified_vsrcs': len(vsrcs_by_dev),
        'zero_omitted_count': zero_omitted,
        'pin_index': pin_index,
    }


def _baseline_passes_all_specs(bundle, baseline_obs):
    """Return True iff every contract spec in `bundle` is finite and passes on `baseline_obs`."""
    if not isinstance(bundle, dict) or not isinstance(baseline_obs, dict):
        return False
    specs = bundle.get('specs') or []
    if not specs:
        return False
    for spec in specs:
        y0 = baseline_obs.get(spec.key)
        if not protocol.finite(y0):
            return False
        m0 = protocol.contract_margin(spec, y0)
        if m0 is None:
            return False
        if spec.kind == 'sign_gate':
            if not (m0 > 0):
                return False
        else:
            if not (m0 >= 0):
                return False
    return True


class ElectricalMeasurementFailure(ValueError):
    """Explicit structured electrical measurement failure (eligible for 4-guard stress collapse)."""


class SolverReceiptError(ValueError):
    """Fail-closed error when solver provenance receipt is missing, empty, or corrupted."""


class SolverParityError(ValueError):
    """Fail-closed error when SB and variant solver parity cannot be established."""


class _SolverParityRetryNeeded(Exception):
    """Internal control-flow signal to restart a corner batch under a new atomic solver epoch."""


_COLLAPSE_NGSPICE_FATAL_RE = re.compile(
    r'(?im)(?:^\s*fatal\b'
    r'|singular\s+matrix'
    r'|timestep\s+too\s+small'
    r'|doAnalyses:.*(?:failed|no\s+convergence)'
    r'|operating\s+point\s+failed'
    r'|DC\s+solution\s+failed'
    r'|Transient\s+op\s+failed'
    r'|simulation(?:\(s\))?\s+(?:interrupted|aborted)'
    r'|Solver\s+timeout'
    r'|out\s+of\s+memory'
    r'|segmentation\s+fault)'
)
_COLLAPSE_FORBIDDEN_EXC_TYPES = (
    'ImportError', 'ModuleNotFoundError', 'FileNotFoundError', 'KeyError',
    'SyntaxError', 'IndentationError', 'NameError', 'TypeError', 'AttributeError',
    'PermissionError', 'MemoryError', 'ZeroDivisionError', 'IndexError', 'OSError',
    'IsADirectoryError', 'NotADirectoryError', 'BrokenPipeError', 'TimeoutError',
    'TimeoutExpired', 'CalledProcessError', 'JSONDecodeError', 'UnicodeDecodeError',
    'RecursionError', 'SystemError',
)
_COLLAPSE_FORBIDDEN_EXC_RE = re.compile(
    r'(?m)(?:^|\b)(?:' + '|'.join(_COLLAPSE_FORBIDDEN_EXC_TYPES) + r')(?:\s*:|\s*$)'
)
_COLLAPSE_FINAL_EXC_RE = re.compile(
    r'(?m)^(ElectricalMeasurementFailure|ValueError|AssertionError)(?::\s*(.*))?$'
)
_COLLAPSE_STRUCTURED_MARKER_RE = re.compile(r'ALB_ELECTRICAL_MEASUREMENT_FAILURE\s*:', re.I)
_COLLAPSE_HARNESS_REJECT_RE = re.compile(
    r'(?i)(?:hash\s+mismatch|not\s+been\s+verified|escapes\s+native\s+output|'
    r'arity\s+mismatch|Unknown\s+native\s+recipe|Unreviewed|'
    r'schedule\s+changed|identity\s+mismatch|canonical\s+model\s+path|'
    r'Missing\s+conditions|Non-native\s+corner|Native\s+simulator\s+analysis\s+failed|'
    r'Native\s+solver\s+attempts\s+exhausted|zero-model\s+identity\s+failed|'
    r'timed\s+out|timeout|syntax\s+error|config\s*\[|port(?:s)?\s+count|len\s*\(|'
    r'schema\s+mismatch|bug\s+in\s+harness|not\s+implemented|missing\s+config)'
)
_COLLAPSE_VALUE_ERROR_ALLOW_RE = re.compile(
    r'(?i)(?:Incomplete\s+native\s+(?:CMFB|bandgap|joint\s+gain-spread|startup/linearity|oscillator|'
    r'nine-point\s+bandwidth|bandwidth|rejection|measurement)\s+observation'
    r'|Incomplete\s+or\s+invalid\s+native\s+(?:nine-point\s+)?bandwidth\s+observation'
    r'|Unresolved\s+(?:rejection|gain|phase|bandwidth|crossing|range|slew|settling|cmfb|swing|linearity|measurement)\s+response'
    r'|Native\s+(?:case|nested-Miller|LDO|CMFB|rejection)\s+(?:observation\s+|simulation\s+)?failed:'
    r'|Missing\s+perturbed\s+measurement:'
    r'|Missing/non-numerical\s+native\s+metric:'
    r'|(?:no|missing|unresolved|failed\s+to\s+find|cannot\s+find)\s+(?:ugb|unity[- ]gain(?:\s+crossover)?|'
    r'0\s*db\s+crossing|crossing|zero[- ]crossing|'
    r'gain|phase(?:\s+margin)?|range|swing|transition|(?:switching\s+)?edge|oscillation|startup|settling|cmfb|rejection|lock)'
    r'|did\s+not\s+(?:cross|settle|oscillate|start|recover|lock|switch)'
    r'|(?:rise|fall)\s+outside\s+[^\n]*static\s+tracking\s+band\s+at\s+endpoints'
    r'|empty\s+(?:tracking|output|closed[- ]loop|range|curve|window)'
    r'|(?:zero|negative|non-?positive)\s+(?:dc\s+)?gain'
    r'|output\s+rail\s+collapse'
    r'|(?:gain|phase|ugb|bandwidth|cmrr|psrr|cmfb|range|swing|slew|settling|offset|rejection|curve|response|rail|oscillation|lock|edge).*'
    r'(?:collapse|missing|non-?finite|invalid|unmeasured|unresolved|out\s+of\s+range|lost))'
)
_COLLAPSE_ELECTRICAL_ALLOW_RE = _COLLAPSE_VALUE_ERROR_ALLOW_RE
_COLLAPSE_PERTURBED_NGSPICE_EXIT1_RE = re.compile(
    r'(?i)^Native\s+case\s+failed:\s+\S+.*:\s+ngspice\s+exit\s+1\s*$'
)
_COLLAPSE_NGSPICE_EXEC_MARKER_RE = re.compile(
    r'(?im)(?:^\s*Circuit:|Doing\s+analysis\s+at\s+TEMP|doAnalyses:|operating\s+point\s+failed|'
    r'no\s+convergence|timestep\s+too\s+small|singular\s+matrix|DC\s+solution\s+failed|'
    r'Transient\s+op\s+failed|Using\s+(?:KLU|SPARSE))'
)
_COLLAPSE_INFRA_FATAL_RE = re.compile(
    r'(?im)(?:Solver\s+timeout|out\s+of\s+memory|segmentation\s+fault|cannot\s+allocate\s+memory|sigsegv|sigabrt|sigkill)'
)
_COLLAPSE_NON_KEYERROR_FORBIDDEN_RE = re.compile(
    r'(?m)(?:^|\b)(?:' + '|'.join(t for t in _COLLAPSE_FORBIDDEN_EXC_TYPES if t != 'KeyError') + r')(?:\s*:|\s*$)'
)


def _match_export_metrics_missing_key(driver_log: str) -> str | None:
    """Return missing measurement key ONLY if traceback ends with KeyError inside alb_native_runtime.export_metrics."""
    if not driver_log or _COLLAPSE_NON_KEYERROR_FORBIDDEN_RE.search(driver_log):
        return None
    lines = [ln.rstrip() for ln in driver_log.splitlines() if ln.strip()]
    if len(lines) < 3:
        return None
    m_tail = re.match(r"^KeyError:\s*['\"]([^'\"]+)['\"]\s*$", lines[-1].strip())
    if not m_tail:
        return None
    # Verify no earlier KeyError outside the final line
    if any(re.search(r'(?:^|\b)KeyError(?:\s*:|\s*$)', ln) for ln in lines[:-1]):
        return None
    # Verify the immediately preceding traceback frame is strictly alb_native_runtime.py in export_metrics on data[part]
    code_idx = len(lines) - 2
    while code_idx >= 0 and set(lines[code_idx].strip()) <= {'^', '~', ' '}:
        code_idx -= 1
    if code_idx < 1:
        return None
    code_line = lines[code_idx].strip()
    frame_line = lines[code_idx - 1].strip()
    if 'data[part]' not in code_line:
        return None
    if not re.search(r'File\s+"[^"]*alb_native_runtime\.py",\s+line\s+\d+,\s+in\s+export_metrics\b', frame_line):
        return None
    return m_tail.group(1)

def _parse_raw_ascii_value(tok: str, *, is_complex: bool) -> bool:
    """Return True iff `tok` is a valid finite ASCII ngspice raw value (`float` or `real,imag`)."""
    if not tok:
        return False
    if is_complex:
        parts = tok.split(',')
        if len(parts) != 2:
            return False
        try:
            re_v = float(parts[0])
            im_v = float(parts[1])
        except ValueError:
            return False
        return math.isfinite(re_v) and math.isfinite(im_v)
    if ',' in tok:
        return False
    try:
        val = float(tok)
    except ValueError:
        return False
    return math.isfinite(val)


_VALID_RAW_PLOT_KINDS = frozenset({'op', 'dc', 'ac', 'tran', 'noise_spectrum', 'noise_integrated', 'sp'})


def _classify_raw_plotname(plotname: str) -> str | None:
    low = (plotname or '').strip().lower()
    if not low:
        return None
    if 'operating point' in low or low == 'op':
        return 'op'
    if 'transient' in low or low == 'tran':
        return 'tran'
    if 'ac analysis' in low or low == 'ac':
        return 'ac'
    if 'dc transfer' in low or low == 'dc':
        return 'dc'
    if 'noise spectral' in low or 'spectral density' in low:
        return 'noise_spectrum'
    if 'integrated noise' in low:
        return 'noise_integrated'
    if 's-parameter' in low or 'sp analysis' in low:
        return 'sp'
    if 'transfer function' in low:
        return 'tf'
    if 'pole-zero' in low or 'pole zero' in low:
        return 'pz'
    if 'distortion' in low:
        return 'disto'
    if 'sensitivity' in low:
        return 'sens'
    return None


def _parse_valid_raw_plots(path: Path) -> list[tuple[str | None, int]] | None:
    """Validate an ngspice `.raw` file (ASCII `Values:` or `Binary:`) and return `[(plot_kind, num_points), ...]`, or None."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if not data.strip():
        return None

    total_len = len(data)
    offset = 0
    plots: list[tuple[str | None, int]] = []
    _chunk_doubles = 65536

    while offset < total_len:
        # Skip blank newlines between plots
        while offset < total_len and data[offset:offset + 1] in (b'\r', b'\n', b' ', b'\t'):
            offset += 1
        if offset >= total_len:
            break

        has_title = False
        has_plotname = False
        has_variables = False
        in_variables = False
        var_lines_seen = 0
        num_vars = None
        num_points = None
        plot_kind: str | None = None
        is_complex = False
        data_mode = None  # 'binary' | 'values'

        # Parse header lines up to Binary: or Values:
        while offset < total_len:
            nl = data.find(b'\n', offset)
            if nl == -1:
                raw_line = data[offset:]
                offset = total_len
            else:
                raw_line = data[offset:nl]
                offset = nl + 1
            line = raw_line.decode('ascii', errors='replace').strip()
            if not line:
                continue
            low = line.lower()
            if low == 'binary:':
                data_mode = 'binary'
                break
            if low == 'values:':
                data_mode = 'values'
                break
            if low.startswith('title:'):
                has_title = True
                in_variables = False
            elif low.startswith('plotname:'):
                raw_plotname = line.split(':', 1)[1].strip()
                if raw_plotname:
                    has_plotname = True
                    plot_kind = _classify_raw_plotname(raw_plotname)
                in_variables = False
            elif low.startswith('flags:'):
                flags_toks = low.split(':', 1)[1].split()
                is_complex = 'complex' in flags_toks
                in_variables = False
            elif low.startswith('no. variables:'):
                try:
                    num_vars = int(line.split(':', 1)[1].strip())
                except ValueError:
                    return None
                in_variables = False
            elif low.startswith('no. points:'):
                try:
                    num_points = int(line.split(':', 1)[1].strip())
                except ValueError:
                    return None
                in_variables = False
            elif low == 'variables:':
                has_variables = True
                in_variables = True
            elif in_variables:
                # Variable declaration line: `<idx> <name> <type> ...`
                toks = line.split()
                if len(toks) < 2:
                    return None
                try:
                    int(toks[0])
                except ValueError:
                    return None
                var_lines_seen += 1
            elif ':' in line:
                # Standard optional header lines (Date:, Command:, Option:, etc.)
                in_variables = False
            else:
                return None

        if (
            not has_title
            or not has_plotname
            or plot_kind not in _VALID_RAW_PLOT_KINDS
            or not has_variables
            or data_mode is None
            or num_vars is None
            or num_vars < 1
            or num_points is None
            or num_points < 1
            or var_lines_seen < num_vars
        ):
            return None

        if data_mode == 'binary':
            doubles_per_val = 2 if is_complex else 1
            total_doubles = num_points * num_vars * doubles_per_val
            payload_bytes = total_doubles * 8
            if offset + payload_bytes > total_len:
                return None
            mv = memoryview(data)[offset:offset + payload_bytes]
            pos = 0
            while pos < total_doubles:
                cnt = min(_chunk_doubles, total_doubles - pos)
                vals = struct.unpack_from(f'={cnt}d', mv, pos * 8)
                if not all(math.isfinite(v) for v in vals):
                    return None
                pos += cnt
            offset += payload_bytes
            plots.append((plot_kind, num_points))
        else:
            # ASCII Values: parse >= num_points complete indexed points with all finite values
            points_parsed = 0
            while offset < total_len:
                # Peek next non-empty line
                peek_start = offset
                while peek_start < total_len:
                    nl = data.find(b'\n', peek_start)
                    if nl == -1:
                        cand_raw = data[peek_start:]
                        next_pos = total_len
                    else:
                        cand_raw = data[peek_start:nl]
                        next_pos = nl + 1
                    cand = cand_raw.decode('ascii', errors='replace').strip()
                    if cand:
                        break
                    peek_start = next_pos
                else:
                    offset = total_len
                    break

                # Start of next plot in multi-plot ASCII raw file
                if cand.lower().startswith('title:'):
                    offset = peek_start
                    break

                offset = next_pos
                toks = cand.split()
                try:
                    p_idx = int(toks[0])
                except ValueError:
                    return None
                if p_idx != points_parsed:
                    return None
                val_toks = list(toks[1:])
                if len(val_toks) > num_vars:
                    return None
                while len(val_toks) < num_vars:
                    if offset >= total_len:
                        return None
                    nl = data.find(b'\n', offset)
                    if nl == -1:
                        more_raw = data[offset:]
                        offset = total_len
                    else:
                        more_raw = data[offset:nl]
                        offset = nl + 1
                    more = more_raw.decode('ascii', errors='replace').strip()
                    if not more:
                        continue
                    if more.lower().startswith('title:'):
                        return None
                    more_toks = more.split()
                    val_toks.extend(more_toks)
                    if len(val_toks) > num_vars:
                        return None
                if len(val_toks) != num_vars:
                    return None
                for vtok in val_toks:
                    if not _parse_raw_ascii_value(vtok, is_complex=is_complex):
                        return None
                points_parsed += 1

            if points_parsed < num_points:
                return None
            plots.append((plot_kind, num_points))

    return plots if plots else None


def _is_valid_raw_file(path: Path) -> bool:
    """Return True iff `path` is a complete, finite ngspice `.raw` file (ASCII `Values:` or `Binary:`)."""
    return _parse_valid_raw_plots(path) is not None


_NGSPICE_BATCH_ANALYSIS_ORDER = {
    'ac': 0, 'dc': 1, 'op': 2, 'tran': 3, 'tf': 4, 'pz': 5, 'disto': 6, 'noise': 7, 'sens': 8, 'sp': 9,
}


def _expand_analysis_plots(verb: str) -> tuple[tuple[str, str], ...]:
    """Return `(effective_kind, ngspice_plot_prefix)` pairs emitted by a single ngspice analysis verb."""
    if verb == 'noise':
        return (('noise_spectrum', 'noise'), ('noise_integrated', 'noise'))
    return ((verb, verb),)


def _analysis_kinds_compatible(deck_kind: str | None, log_kind: str | None) -> bool:
    if deck_kind is None:
        return False
    if log_kind is None or log_kind == deck_kind:
        return True
    if log_kind == 'noise' and deck_kind in ('noise_spectrum', 'noise_integrated'):
        return True
    return False


def _effective_run_analyses(
    deck_analyses: list[str],
    log_analyses: list[tuple[str | None, int]],
    *,
    stream_ambiguous: bool = False,
) -> list[tuple[str, int]] | None:
    """Resolve verified `(eff_kind, row_count)` sequence by binding `deck_analyses` 1-to-1 with `log_analyses`."""
    if stream_ambiguous:
        return None
    if not deck_analyses or not log_analyses or len(deck_analyses) != len(log_analyses):
        return None
    effective: list[tuple[str, int]] = []
    for deck_kind, (log_kind, row_count) in zip(deck_analyses, log_analyses):
        if isinstance(row_count, bool) or not isinstance(row_count, int) or row_count <= 0:
            return None
        if not _analysis_kinds_compatible(deck_kind, log_kind):
            return None
        if deck_kind == 'noise_integrated' and row_count != 1:
            return None
        eff_kind = deck_kind if (log_kind is None or log_kind == 'noise') else log_kind
        if eff_kind is None:
            return None
        effective.append((eff_kind, row_count))
    return effective


def _raw_plots_cover_analyses(
    raw_plots: list[tuple[str | None, int]],
    log_analyses: list[tuple[str | None, int]],
) -> bool:
    """Return True iff `raw_plots` is non-empty, has only recognized kinds, and covers every `(kind, rows)` in `log_analyses`."""
    if not raw_plots or not log_analyses:
        return False
    if any(raw_kind not in _VALID_RAW_PLOT_KINDS for raw_kind, _ in raw_plots):
        return False
    used: set[int] = set()
    for log_kind, log_rows in log_analyses:
        if isinstance(log_rows, bool) or not isinstance(log_rows, int) or log_rows <= 0:
            return False
        if log_kind not in _VALID_RAW_PLOT_KINDS:
            return False
        matched_idx = None
        for idx, (raw_kind, raw_pts) in enumerate(raw_plots):
            if idx in used:
                continue
            if raw_kind not in _VALID_RAW_PLOT_KINDS:
                continue
            if raw_pts < log_rows:
                continue
            if raw_kind != log_kind:
                continue
            matched_idx = idx
            break
        if matched_idx is None:
            return False
        used.add(matched_idx)
    return True


_WRDATA_HEADER_REJECT_RE = re.compile(r'(?i)\b(?:nan|inf|infinity|error|fatal|aborted|failed)\b')
_NGSPICE_DATA_ROWS_RE = re.compile(r'(?im)^\s*No\.\s+of\s+Data\s+Rows\s*:\s*(\d+)\s*$')
_NGSPICE_ANALYSIS_VERBS = frozenset({'op', 'dc', 'ac', 'tran', 'noise', 'sp', 'tf', 'pz', 'disto', 'sens'})
_NGSPICE_DYN_FLOW_VERBS = frozenset({'foreach', 'while', 'dowhile', 'repeat', 'goto', 'source', 'eval', 'alias'})


def _parse_ngspice_log_analyses(log_text: str) -> list[tuple[str | None, int]]:
    """Extract ordered `(analysis_kind_or_None, row_count)` entries from an ngspice log."""
    entries: list[tuple[str | None, int]] = []
    cur_kind: str | None = None
    for raw_ln in (log_text or '').splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if re.match(r'(?i)^Circuit\s*:', ln):
            continue
        if re.match(r'(?i)^Doing\s+analysis\s+at\s+TEMP\b', ln):
            cur_kind = None
            continue
        if re.search(r'(?i)\b(?:dc\s+operating\s+point|operating\s+point)\b', ln):
            cur_kind = 'op'
        elif re.search(r'(?i)\b(?:initial\s+transient\s+solution|transient\s+analysis)\b', ln):
            cur_kind = 'tran'
        elif re.search(r'(?i)\bac\s+analysis\b', ln):
            cur_kind = 'ac'
        elif re.search(r'(?i)\bdc\s+transfer\b', ln):
            cur_kind = 'dc'
        elif re.search(r'(?i)\b(?:noise\s+spectral\s+density|spectral\s+density)\b', ln):
            cur_kind = 'noise_spectrum'
        elif re.search(r'(?i)\bintegrated\s+noise\b', ln):
            cur_kind = 'noise_integrated'
        elif re.search(r'(?i)\bnoise\s+analysis\b', ln):
            cur_kind = 'noise'
        elif re.search(r'(?i)\bsp\s+analysis\b', ln):
            cur_kind = 'sp'
        elif re.search(r'(?i)\b(?:tf|transfer\s+function)\s+analysis\b', ln):
            cur_kind = 'tf'
        elif re.search(r'(?i)\b(?:pz|pole-?zero)\s+analysis\b', ln):
            cur_kind = 'pz'
        elif re.search(r'(?i)\bdistortion\s+analysis\b', ln):
            cur_kind = 'disto'
        elif re.search(r'(?i)\bsensitivity\s+analysis\b', ln):
            cur_kind = 'sens'
        rm = re.match(r'(?i)^No\.\s+of\s+Data\s+Rows\s*:\s*(\d+)\b', ln)
        if rm:
            entries.append((cur_kind, int(rm.group(1))))
            cur_kind = None
    return entries


def _split_ctrl_semicolons(line: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    for ch in line:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            buf.append(ch)
        elif ch == ';':
            seg = ''.join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = ''.join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _expand_static_foreach(source: str) -> tuple[str, bool]:
    """Expand bounded literal control loops, never evaluate ngspice expressions.

    Supports literal `set <list> = ( item ... )` consumed by `foreach <var> $<list>`
    and literal `set <var> = <literal>` (including loop-bound scalars like `set prefix = m$run`
    expanded via `{$prefix}` / `$prefix`). Numeric comparisons of loop literals may select an
    if/else arm. Unknown flow, variable mutation, unsafe values and excessive expansion fail
    closed. Leave loop-free control blocks unchanged for the existing conservative parser.
    """
    unsafe = False
    emitted = 0
    expansions = 0
    _lit_re = re.compile(r'[A-Za-z0-9_+\-][A-Za-z0-9_.+\-]*')
    _reserved_set_vars = frozenset({
        'curplot', 'appendwrite', 'filetype', 'temp', 'noaskquit',
        'numdgt', 'wr_singlescale', 'wr_vecnames',
    })

    def substitute(command, bindings, scalars):
        merged = {**scalars, **bindings}
        for name, value in merged.items():
            command = command.replace('{$' + name + '}', value)
            command = re.sub(r'\$' + re.escape(name) + r'(?![A-Za-z0-9_])', lambda _: value, command)
        return command

    def block_end(commands, start):
        depth, alternate = 1, None
        for idx in range(start + 1, len(commands)):
            tokens = commands[idx].split()
            head = tokens[0].lower()
            if head in ('end', 'else') and len(tokens) != 1:
                raise ValueError('Invalid block terminator')
            if head in ('foreach', 'if', 'while', 'dowhile', 'repeat'):
                depth += 1
            elif head == 'end':
                depth -= 1
                if depth == 0:
                    return idx, alternate
            elif head == 'else' and depth == 1:
                if alternate is not None:
                    raise ValueError('Multiple else arms')
                alternate = idx
        raise ValueError('Unterminated static control block')

    def expand(commands, bindings, static_lists, static_scalars, depth=0):
        nonlocal emitted, expansions
        expansions += 1
        if expansions > 10000:
            raise ValueError('Excessive static expansion')
        if depth > 16:
            raise ValueError('Excessive static nesting')
        local_lists = dict(static_lists)
        local_scalars = dict(static_scalars)
        result, idx = [], 0
        while idx < len(commands):
            original = commands[idx]
            command = substitute(original, bindings, local_scalars)
            toks = command.split()
            head = toks[0].lower()
            if head == 'foreach':
                end, alternate = block_end(commands, idx)
                # Items must be literal in the source or bound from a prior static literal `set var = ( ... )`.
                raw = original.split()
                if (len(raw) < 3 or alternate is not None
                        or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', raw[1])
                        or raw[1] in bindings):
                    raise ValueError('Invalid static foreach')
                if len(raw) == 3:
                    ref_m = re.fullmatch(r'(?:\{\$([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*))', raw[2])
                    if ref_m:
                        list_name = ref_m.group(1) or ref_m.group(2)
                        if list_name not in local_lists:
                            raise ValueError('Nonliteral or unsafe foreach item')
                        items = list(local_lists[list_name])
                    else:
                        items = raw[2:]
                else:
                    items = raw[2:]
                if not items or len(items) > 256:
                    raise ValueError('Invalid static foreach')
                for value in items:
                    if not _lit_re.fullmatch(value) or '..' in value:
                        raise ValueError('Nonliteral or unsafe foreach item')
                    result.extend(expand(
                        commands[idx + 1:end],
                        {**bindings, raw[1]: value},
                        local_lists,
                        local_scalars,
                        depth + 1,
                    ))
                idx = end + 1
                continue
            if head == 'if':
                end, alternate = block_end(commands, idx)
                # Specialize only comparisons actually depending on a bound loop
                # variable. This does not widen the old handling of arbitrary ifs.
                if original == command:
                    raise ValueError('Unresolved conditional')
                number = r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
                match = re.fullmatch(rf'if\s+({number})\s*(<=|>=|<>|!=|=|<|>)\s*({number})', command, re.I)
                if not match:
                    raise ValueError('Computed conditional')
                left, op, right = match.groups()
                a, b = Decimal(left), Decimal(right)
                truth = {'<': a < b, '>': a > b, '<=': a <= b, '>=': a >= b,
                         '=': a == b, '<>': a != b, '!=': a != b}[op]
                chosen = commands[idx + 1:alternate if alternate is not None else end] if truth else (
                    commands[alternate + 1:end] if alternate is not None else [])
                result.extend(expand(chosen, bindings, local_lists, local_scalars, depth + 1))
                idx = end + 1
                continue
            if (head in _NGSPICE_DYN_FLOW_VERBS or head in ('end', 'else', 'break', 'continue', 'label')
                    or head.startswith('pre_') or (bindings and head in ('quit', 'exit', 'shell'))):
                raise ValueError('Unresolved control flow')
            if bindings and head in ('set', 'setcs', 'unset', 'let'):
                if any(re.search(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])',
                                 ' '.join(toks[1:])) for name in bindings):
                    raise ValueError('Loop variable mutation')
            if head in ('set', 'setcs'):
                m_list = re.fullmatch(r'(?i)set(?:cs)?\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\(([^()]*)\)', command)
                m_scalar = re.fullmatch(r'(?i)set(?:cs)?\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z0-9_+\-][A-Za-z0-9_.+\-]*)', command)
                if m_list:
                    lhs = m_list.group(1)
                    l_items = m_list.group(2).split()
                    local_scalars.pop(lhs, None)
                    if (lhs.lower() not in _reserved_set_vars and 1 <= len(l_items) <= 256
                            and all(_lit_re.fullmatch(it) and '..' not in it for it in l_items)):
                        local_lists[lhs] = tuple(l_items)
                    else:
                        local_lists.pop(lhs, None)
                elif m_scalar:
                    lhs, rhs_val = m_scalar.group(1), m_scalar.group(2)
                    local_lists.pop(lhs, None)
                    if lhs.lower() not in _reserved_set_vars and '..' not in rhs_val:
                        local_scalars[lhs] = rhs_val
                    else:
                        local_scalars.pop(lhs, None)
                else:
                    # Non-static assignment invalidates any prior static binding for modified target(s).
                    for lhs_m in re.findall(r'(?<![A-Za-z0-9_$])([A-Za-z_][A-Za-z0-9_]*)\s*=', ' '.join(toks[1:])):
                        local_lists.pop(lhs_m, None)
                        local_scalars.pop(lhs_m, None)
            elif head == 'unset':
                for tok_u in toks[1:]:
                    local_lists.pop(tok_u, None)
                    local_scalars.pop(tok_u, None)
            emitted += 1
            if emitted > 10000:
                raise ValueError('Excessive static expansion')
            result.append(command)
            idx += 1
        return result

    def expand_body(body):
        nonlocal unsafe
        commands = [cmd for line in body.splitlines()
                    if line.strip() and not line.lstrip().startswith(('*', '$', ';'))
                    for cmd in _split_ctrl_semicolons(line.strip()) if cmd and not cmd.startswith(('*', '$'))]
        if not any(re.match(r'(?i)^foreach\b', cmd) for cmd in commands):
            return body
        try:
            return '\n'.join(expand(commands, {}, {}, {})) + '\n'
        except (ValueError, ArithmeticError):
            unsafe = True
            return body

    source = re.sub(
        r'(?ims)(^[ \t]*\.control[ \t]*\n)(.*?)(^[ \t]*\.endc\b)',
        lambda m: m[1] + expand_body(m[2]) + m[3], source,
    )
    # Consecutive implicit control cards follow the same static rules.
    def implicit(match):
        body = re.sub(r'(?m)^[ \t]*\*#[ \t]*', '', match[0])
        expanded = expand_body(body)
        return ''.join('*# ' + line + '\n' for line in expanded.splitlines())
    source = re.sub(r'(?m)(?:^[ \t]*\*#[^\n]*(?:\n|$))+', implicit, source)
    return source, unsafe


def _parse_deck_output_bindings(source: str, work_dir: Path):
    """Parse `.control` & normalized `*#` control lines to bind `write` (.raw) and `wrdata` targets to analyses."""
    source, unsafe_expansion = _expand_static_foreach(source)
    dot_analyses: list[str] = []
    has_keepopinfo = False
    in_ctrl = False
    for raw_line in (source or '').splitlines():
        if re.match(r'^[ \t]*\*#', raw_line):
            continue
        st = raw_line.strip()
        if not st or st.startswith(('*', ';', '$')):
            continue
        low = st.lower()
        if re.match(r'^\.control', low):
            in_ctrl = True
            continue
        if re.match(r'^\.endc', low):
            in_ctrl = False
            continue
        if not in_ctrl and low.startswith('.'):
            if re.match(r'^\.options?\b', low) and re.search(r'\bkeepopinfo\b', low):
                has_keepopinfo = True
            dm = re.match(r'^\.([a-z]+)\b', low)
            if dm and dm.group(1) in _NGSPICE_ANALYSIS_VERBS:
                dot_analyses.append(dm.group(1))

    write_targets: list[Path] = []
    write_bindings: dict[Path, list[int] | None] = {}
    wrdata_by_path: dict[Path, int | None] = {}
    deck_analyses: list[str] = []
    plot_num = 1
    plot_name_to_idx: dict[str, int] = {}
    destroyed_any = False
    cur_idx: int | None = None
    cur_prev_idx: int | None = None
    cur_ambiguous = False
    stream_ambiguous = unsafe_expansion
    appendwrite = False
    has_dynamic_target = unsafe_expansion
    if_depth = 0
    in_ctrl = False

    def _record_analysis(verb: str) -> None:
        nonlocal plot_num, cur_idx, cur_prev_idx, cur_ambiguous
        expanded = list(_expand_analysis_plots(verb))
        if has_keepopinfo and verb in ('ac', 'noise', 'pz', 'sp', 'disto'):
            expanded = [('op', 'op'), *expanded]
        for step_i, (eff_kind, pfx) in enumerate(expanded):
            aidx = len(deck_analyses)
            deck_analyses.append(eff_kind)
            while f'{pfx}{plot_num}' in plot_name_to_idx:
                plot_num += 1
            plot_name_to_idx[f'{pfx}{plot_num}'] = aidx
            if step_i == 0 and (destroyed_any or cur_ambiguous):
                cur_prev_idx = None
            else:
                cur_prev_idx = cur_idx
            cur_idx = aidx
            cur_ambiguous = False

    for raw_line in (source or '').splitlines():
        imp = re.match(r'^[ \t]*\*#[ \t]*(.*)$', raw_line)
        if imp is not None:
            ctrl_body = imp.group(1).strip()
            is_ctrl_line = True
        else:
            st = raw_line.strip()
            if not st or st.startswith(('*', ';', '$')):
                continue
            low = st.lower()
            if re.match(r'^\.control', low):
                in_ctrl = True
                continue
            if re.match(r'^\.endc', low):
                in_ctrl = False
                continue
            ctrl_body = st
            is_ctrl_line = in_ctrl
        if not ctrl_body:
            continue
        for cmd in _split_ctrl_semicolons(ctrl_body):
            if not cmd or cmd.startswith(('*', '$')):
                continue
            toks = cmd.split()
            if not toks:
                continue
            head = toks[0].lower()
            if is_ctrl_line:
                if head.startswith('pre_') or re.match(r'(?i)^pre_', cmd):
                    stream_ambiguous = True
                    has_dynamic_target = True
                    continue
                if head == 'if':
                    if_depth += 1
                    continue
                if head == 'end' and if_depth > 0:
                    if_depth -= 1
                    continue
                if head in _NGSPICE_DYN_FLOW_VERBS:
                    stream_ambiguous = True
                    continue
                if head in ('set', 'setcs'):
                    set_rest = cmd[len(toks[0]):].strip()
                    if re.search(r'(?i)\bappendwrite\b', set_rest):
                        appendwrite = True
                    if set_rest and (
                        not re.fullmatch(r'[A-Za-z0-9_.\-+/:=\s]*', set_rest)
                        or 'curplot' in set_rest.lower()
                    ):
                        destroyed_any = True
                        cur_idx = None
                        cur_prev_idx = None
                        cur_ambiguous = True
                    continue
                if head == 'unset':
                    unset_rest = cmd[len(toks[0]):].strip()
                    if unset_rest and (
                        not re.fullmatch(r'[A-Za-z0-9_.\-+\s]*', unset_rest)
                        or 'curplot' in unset_rest.lower()
                    ):
                        destroyed_any = True
                        cur_idx = None
                        cur_prev_idx = None
                        cur_ambiguous = True
                    continue
                if head == 'load':
                    destroyed_any = True
                    cur_idx = None
                    cur_prev_idx = None
                    cur_ambiguous = True
                    continue
                if head == 'destroy':
                    cur_idx = None
                    cur_prev_idx = None
                    cur_ambiguous = True
                    destroyed_any = True
                    continue
                if head in _NGSPICE_ANALYSIS_VERBS:
                    if if_depth > 0:
                        stream_ambiguous = True
                    _record_analysis(head)
                    continue
                if head == 'run':
                    if if_depth > 0 or not dot_analyses:
                        stream_ambiguous = True
                    for dk in sorted(dot_analyses, key=lambda k: _NGSPICE_BATCH_ANALYSIS_ORDER.get(k, 99)):
                        _record_analysis(dk)
                    continue
                if head == 'setplot':
                    raw_pk = toks[1] if len(toks) >= 2 else ''
                    if len(toks) > 2 or (
                        raw_pk
                        and (not re.fullmatch(r'[A-Za-z0-9_]+', raw_pk) or raw_pk.lower() == 'new')
                    ):
                        destroyed_any = True
                        cur_idx = None
                        cur_prev_idx = None
                        cur_ambiguous = True
                    elif raw_pk.lower() == 'previous' and if_depth == 0:
                        if cur_prev_idx is not None and not cur_ambiguous:
                            cur_idx = cur_prev_idx
                            cur_prev_idx = None
                            cur_ambiguous = False
                        else:
                            cur_idx = None
                            cur_prev_idx = None
                            cur_ambiguous = True
                    elif destroyed_any or if_depth > 0 or len(toks) < 2:
                        cur_idx = None
                        cur_prev_idx = None
                        cur_ambiguous = True
                    elif raw_pk.lower() in plot_name_to_idx:
                        cur_prev_idx = cur_idx
                        cur_idx = plot_name_to_idx[raw_pk.lower()]
                        cur_ambiguous = False
                    else:
                        cur_idx = None
                        cur_prev_idx = None
                        cur_ambiguous = True
                    continue
            if head == 'write':
                m = re.match(r'(?i)^write[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';]+))(.*)$', cmd)
                if not m:
                    has_dynamic_target = True
                    continue
                wt = m.group(1) or m.group(2) or m.group(3) or ''
                rest = m.group(4) or ''
                if not wt or re.search(r'[$`{}\[\]]', wt):
                    has_dynamic_target = True
                    continue
                wp = Path(wt)
                wp_abs = (wp if wp.is_absolute() else (work_dir / wp)).resolve()
                if wp_abs not in write_targets:
                    write_targets.append(wp_abs)
                if not is_ctrl_line or stream_ambiguous:
                    w_bound: int | None = None
                else:
                    w_ref_plots = {
                        p.lower()
                        for p in re.findall(r'(?i)(?<![A-Za-z0-9_.])((?:op|dc|ac|tran|noise|sp|tf|pz|disto|sens)\d+)\.', rest)
                    }
                    if w_ref_plots:
                        if destroyed_any:
                            w_bound = None
                        elif len(w_ref_plots) == 1:
                            rp_name = next(iter(w_ref_plots))
                            r_idx = plot_name_to_idx.get(rp_name)
                            if r_idx is None:
                                w_bound = None
                            elif cur_idx is not None and not cur_ambiguous and r_idx == cur_idx:
                                w_bound = r_idx
                            else:
                                rtoks = [t for t in rest.split() if t]
                                w_bound = r_idx if (rtoks and all((rp_name + '.') in t.lower() for t in rtoks)) else None
                        else:
                            w_bound = None
                    elif cur_ambiguous or cur_idx is None:
                        w_bound = None
                    else:
                        w_bound = cur_idx
                if w_bound is None:
                    write_bindings[wp_abs] = None
                elif wp_abs not in write_bindings:
                    write_bindings[wp_abs] = [w_bound]
                elif write_bindings[wp_abs] is None:
                    pass
                elif appendwrite:
                    write_bindings[wp_abs].append(w_bound)
                elif write_bindings[wp_abs] != [w_bound]:
                    write_bindings[wp_abs] = None
                continue
            if head == 'wrdata':
                m = re.match(r'(?i)^wrdata[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';]+))(.*)$', cmd)
                if not m:
                    has_dynamic_target = True
                    continue
                wt = m.group(1) or m.group(2) or m.group(3) or ''
                rest = m.group(4) or ''
                if not wt or re.search(r'[$`{}\[\]]', wt):
                    has_dynamic_target = True
                    continue
                wp = Path(wt)
                wp_abs = (wp if wp.is_absolute() else (work_dir / wp)).resolve()
                if not is_ctrl_line or stream_ambiguous or appendwrite:
                    bound: int | None = None
                else:
                    ref_plots = {
                        p.lower()
                        for p in re.findall(r'(?i)(?<![A-Za-z0-9_.])((?:op|dc|ac|tran|noise|sp|tf|pz|disto|sens)\d+)\.', rest)
                    }
                    if ref_plots:
                        if destroyed_any:
                            bound = None
                        elif len(ref_plots) == 1:
                            rp_name = next(iter(ref_plots))
                            r_idx = plot_name_to_idx.get(rp_name)
                            if r_idx is None:
                                bound = None
                            elif cur_idx is not None and not cur_ambiguous and r_idx == cur_idx:
                                bound = r_idx
                            else:
                                rtoks = [t for t in rest.split() if t]
                                bound = r_idx if (rtoks and all((rp_name + '.') in t.lower() for t in rtoks)) else None
                        else:
                            bound = None
                    elif cur_ambiguous or cur_idx is None:
                        bound = None
                    else:
                        bound = cur_idx
                if wp_abs in wrdata_by_path and wrdata_by_path[wp_abs] != bound:
                    wrdata_by_path[wp_abs] = None
                else:
                    wrdata_by_path[wp_abs] = bound

    if not deck_analyses and dot_analyses:
        for dk in sorted(dot_analyses, key=lambda k: _NGSPICE_BATCH_ANALYSIS_ORDER.get(k, 99)):
            expanded = list(_expand_analysis_plots(dk))
            if has_keepopinfo and dk in ('ac', 'noise', 'pz', 'sp', 'disto'):
                expanded = [('op', 'op'), *expanded]
            for eff_kind, _pfx in expanded:
                deck_analyses.append(eff_kind)
    return write_targets, write_bindings, wrdata_by_path, deck_analyses, stream_ambiguous, has_dynamic_target


def _parse_deck_wrdata_bindings(source: str, work_dir: Path):
    """Parse `.control` & normalized `*#` control lines to bind each `wrdata` file to its analysis index."""
    _write_targets, _write_bindings, wrdata_by_path, deck_analyses, stream_ambiguous, has_dynamic_target = _parse_deck_output_bindings(
        source, work_dir,
    )
    return wrdata_by_path, deck_analyses, stream_ambiguous, has_dynamic_target


def _resolve_wrdata_expected_rows(
    log_analyses: list[tuple[str | None, int]],
    deck_analyses: list[str],
    stream_ambiguous: bool,
    bound_idx: int | None,
) -> tuple[bool, int | None]:
    effective = _effective_run_analyses(
        deck_analyses, log_analyses, stream_ambiguous=stream_ambiguous,
    )
    if effective is None or bound_idx is None:
        return False, None
    if bound_idx < 0 or bound_idx >= len(effective):
        return False, None
    return True, effective[bound_idx][1]


def _is_valid_wrdata_file(path: Path, *, expected_rows: int | None = None) -> bool:
    """Return True iff `path` is a non-empty wrdata file with uniform >=2-col finite numeric rows."""
    try:
        if not path.is_file() or path.stat().st_size <= 0:
            return False
        if expected_rows is not None:
            if isinstance(expected_rows, bool) or not isinstance(expected_rows, int) or expected_rows < 1:
                return False
        numeric_rows = 0
        first_row_cols = None
        header_seen = False
        with path.open('r', encoding='utf-8', errors='replace') as stream:
            for line in stream:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped[0] in ('*', '#', ';'):
                    continue
                toks = stripped.split()
                if not toks:
                    continue
                try:
                    vals = [float(t) for t in toks]
                except ValueError:
                    # Allow at most one optional leading non-numeric column header before data starts
                    if numeric_rows == 0 and not header_seen and not _WRDATA_HEADER_REJECT_RE.search(stripped):
                        header_seen = True
                        continue
                    return False
                if not vals or not all(math.isfinite(v) for v in vals):
                    return False
                ncols = len(vals)
                if ncols < 2:
                    return False
                if first_row_cols is None:
                    first_row_cols = ncols
                elif ncols != first_row_cols:
                    return False
                numeric_rows += 1
        if numeric_rows < 1:
            return False
        if expected_rows is not None and numeric_rows < expected_rows:
            return False
        return True
    except OSError:
        return False


_WRDATA_ARTIFACT_SUFFIXES = frozenset({'.dat', '.csv', '.txt'})


def _verified_native_input_files(out: Path) -> set[Path]:
    """Identify unchanged copied CSV/text inputs using the native plan's hashes.

    No directory/prefix exemption: unlisted files and all raw/dat files remain
    simulation artifacts. A deck-bound output always takes precedence below.
    """
    root = out / 'private-tests'
    plan_path = root / 'benches/alb_native_plan.json'
    try:
        if (root.is_symlink() or plan_path.is_symlink()
                or not plan_path.resolve().is_relative_to(root.resolve())):
            return set()
        plan = json.loads(plan_path.read_text(encoding='utf-8'))
        if not isinstance(plan, dict) or plan.get('schema') != 'native-executable-plan-v1':
            return set()
        hashes = plan.get('bench_sha256')
        if not isinstance(hashes, dict):
            return set()
        verified = set()
        for relative, checksum in hashes.items():
            if not isinstance(relative, str) or not isinstance(checksum, str):
                return set()
            rel = Path(relative)
            if rel.is_absolute() or '..' in rel.parts:
                return set()
            if rel.suffix.lower() not in ('.csv', '.txt'):
                continue
            path = root / rel
            if (any(p.is_symlink() for p in (path, *path.parents) if p == root or root in p.parents)
                    or not path.resolve().is_relative_to(root.resolve())):
                return set()
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == checksum:
                verified.add(path.resolve())
        return verified
    except (OSError, ValueError):
        return set()


def _verify_simulation_output_artifacts(
    out: Path,
    *,
    per_file_expected: dict[Path, int] | None = None,
    invalid_result: int = 0,
) -> int:
    """Count valid outputs; invalid_result distinguishes corruption from no files."""
    verified = 0
    source_inputs = _verified_native_input_files(out)
    checked_wrdata: set[Path] = set()
    raw_files = sorted(p for p in out.rglob('*') if p.is_file() and p.suffix.lower() == '.raw')
    for raw_file in raw_files:
        if not _is_valid_raw_file(raw_file):
            return invalid_result
        verified += 1
    if per_file_expected:
        for bound_path, bound_exp in sorted(per_file_expected.items()):
            checked_wrdata.add(bound_path.resolve())
            if isinstance(bound_exp, bool) or not isinstance(bound_exp, int) or bound_exp < 1:
                return invalid_result
            if not _is_valid_wrdata_file(bound_path, expected_rows=bound_exp):
                return invalid_result
            verified += 1
    for cand_file in sorted(out.rglob('*')):
        if not cand_file.is_file():
            continue
        if cand_file.suffix.lower() not in _WRDATA_ARTIFACT_SUFFIXES:
            continue
        if cand_file.resolve() in checked_wrdata:
            continue
        if cand_file.resolve() in source_inputs:
            continue
        # ANY unbound wrdata-capable .dat/.csv/.txt file MUST fail closed immediately.
        return invalid_result
    return verified


_COLLAPSE_INPUT_ERROR_RE = re.compile(
    r'(?i)(?:unknown\s+(?:subckt|subcircuit|model|device|parameter|command)'
    r'|could\s+not\s+find|cannot\s+(?:find|open)|can.t\s+open|no\s+such\s+file'
    r'|syntax\s+error|error\s+(?:on|in)\s+line|fatal\s+error|missing\s+model'
    r'|model\s+.*not\s+found|unrecognized\s+(?:parameter|command)|invalid\s+(?:device|model))'
)
_COLLAPSE_MEAS_FAILED_RE = re.compile(
    r'(?im)^\s*(?:meas(?:ure)?\s+(?:dc|ac|tran|sp)\s+(\w+)\b[^\n]*\bfailed!'
    r'|Error:\s*measure(?:ment)?\s+(\w+)\b[^\n]*(?:failed|out\s+of\s+interval'
    r'|no\s+such\s+vector|cannot\s+evaluate))'
)
_COLLAPSE_POSTPROCESS_ERROR_RE = re.compile(
    r'''(?i)\s*Error:\s*(?:argument\s+out\s+of\s+range\s+for\s+(?:[a-z][a-z0-9_]*|[*/^+\-])'''
    r'''|can't\s+evaluate\s+"[^"\r\n]+"'''
    r'''|RHS\s+"[^"\r\n]*"\s+invalid'''
    r'''|&?[a-z_][a-z0-9_.]*:\s*no\s+such\s+(?:vector|variable)\.?'''
    r'''|no\s+such\s+vector(?:\s+as)?\s+(?:'[^'\r\n]+'|"[^"\r\n]+"|[a-z_][a-z0-9_.():@#\[\]\-]*))\s*'''
)


def _clean_control_measurement_exit(row, log_text, *, deck_text):
    """Recognize only rc=1 post-processing failures after positive simulation rows.

    Missing-vector/variable errors alone are never evidence of electrical collapse:
    require a deck-bound failed measurement and explicit ngspice completion before
    allowing its math/expression error cascade. Reject unrelated Error diagnostics;
    exact analysis coverage and output ownership remain checked by the caller.
    """
    rc = row.get('returncode')
    if isinstance(rc, bool) or rc != 1 or row.get('is_timeout'):
        return False
    reason = row.get('failure_reason')
    if reason is not None:
        reason_s = str(reason)
        if not (
            re.fullmatch(
                r'(?:exit_1|nonzero_exit(?:_1)?|nonzero_returncode(?:_1)?|non-zero exit(?: status)?(?:[: ]+1)?)',
                reason_s, re.I,
            )
            or _COLLAPSE_MEAS_FAILED_RE.match(reason_s)
            or _COLLAPSE_POSTPROCESS_ERROR_RE.fullmatch(reason_s)
        ):
            return False
    if _COLLAPSE_NGSPICE_FATAL_RE.search(log_text) or _COLLAPSE_INPUT_ERROR_RE.search(log_text):
        return False
    analyses = _parse_ngspice_log_analyses(log_text)
    if not analyses or any(n <= 0 for _, n in analyses):
        return False
    if not re.search(r'(?im)^\s*ngspice-\S+\s+done\s*$', log_text):
        return False
    if not _deck_has_failed_control_measurement(deck_text, log_text):
        return False
    for line in log_text.splitlines():
        if re.match(r'(?i)^\s*Error\b', line) and not (
            _COLLAPSE_MEAS_FAILED_RE.match(line)
            or _COLLAPSE_POSTPROCESS_ERROR_RE.fullmatch(line)
        ):
            return False
    return True


def _deck_has_failed_control_measurement(deck_text, log_text):
    """Bind every logged failed measurement to a literal (or statically expanded) .control meas command."""
    source, unsafe = _expand_static_foreach(deck_text)
    if unsafe:
        return False
    names = set()
    in_control = False
    for line in source.splitlines()[1:]:
        st = line.strip()
        if st.lower() == '.control':
            in_control = True
            continue
        if st.lower() == '.endc':
            in_control = False
            continue
        if st.startswith('*#'):
            st = st[2:].strip()
        elif not in_control or st.startswith(('*', '$', ';')):
            continue
        for command in _split_ctrl_semicolons(st):
            tokens = command.strip().lower().split()
            if len(tokens) >= 4 and tokens[0] in ('meas', 'measure'):
                names.add(tokens[2])
    failed = {next(g for g in m.groups() if g).lower() for m in _COLLAPSE_MEAS_FAILED_RE.finditer(log_text)}
    return bool(failed) and failed <= names


def _post_measurement_wrdata_targets(deck_text, log_text, work_dir):
    """Targets written only after all logged failed meas commands in static flow.

    This grants absence only, never permission to accept an empty/corrupt file.
    Repeated writes before the failure, unknown branches and dynamic targets are
    deliberately ineligible. Analysis completion is independently verified.
    """
    source, unsafe = _expand_static_foreach(deck_text)
    if unsafe:
        return set()
    failed = {next(g for g in m.groups() if g).lower() for m in _COLLAPSE_MEAS_FAILED_RE.finditer(log_text)}
    seen_failed = set()
    failed_positions = []
    writes = {}
    in_control = False
    position = 0
    for line in source.splitlines()[1:]:
        st = line.strip()
        if st.lower() == '.control':
            in_control = True
            continue
        if st.lower() == '.endc':
            in_control = False
            continue
        if st.startswith('*#'):
            st = st[2:].strip()
        elif not in_control or st.startswith(('*', '$', ';')):
            continue
        for command in _split_ctrl_semicolons(st):
            tokens = command.split()
            if not tokens or tokens[0].startswith(('*', '$')):
                continue
            head = tokens[0].lower()
            if (head in _NGSPICE_DYN_FLOW_VERBS or head in ('if', 'else', 'end', 'break', 'continue')
                    or head.startswith('pre_')):
                return set()
            position += 1
            if head in ('meas', 'measure') and len(tokens) >= 4 and tokens[2].lower() in failed:
                failed_positions.append(position)
                seen_failed.add(tokens[2].lower())
            if head == 'wrdata':
                match = re.match(r'''(?i)^wrdata\s+(?:"([^"\n]+)"|'([^'\n]+)'|([^\s"';]+))''', command)
                if not match:
                    return set()
                target = next(g for g in match.groups() if g)
                if re.search(r'[$`{}\[\]]', target):
                    return set()
                path = Path(target)
                path = path if path.is_absolute() else work_dir / path
                if (not path.resolve().is_relative_to(work_dir.resolve())
                        or any(p.is_symlink() for p in (path, *path.parents)
                               if p == work_dir or work_dir in p.parents)):
                    return set()
                writes.setdefault(path.resolve(), []).append(position)
    if not failed_positions or seen_failed != failed:
        return set()
    return {path for path, positions in writes.items() if min(positions) > max(failed_positions)}


def classify_stress_collapse(exc, output_dir, *, sb_passed_all_specs: bool, stress_scale: float):
    """Apply Architecture PM's strict 4-Guard (Guards 1–3; Guard 4 is monotonic bisection) classifier.

    Returns collapse provenance metadata dict ONLY when EVERY condition passes:
      - Pre-guard: `stress_scale > 0` (NEVER triggers on SB or zero-model baseline) and `exc` is not
        a forbidden infrastructure/programming exception.
      - Guard 1: `sb_passed_all_specs is True`.
      - Guard 2: Every ngspice attempt group in `output_dir`'s `attempts.jsonl` converged cleanly with
        rc=0 (or a proven rc=1 .control measurement-only exit), non-empty accepted log, ZERO fatal convergence
        errors (`singular matrix`, `timestep too small`, `doAnalyses: ... failed`, `operating point failed`,
        timeout), ZERO 0-byte/corrupt `.raw`/`.dat` files, AND at least ONE verified non-empty valid
        simulation output artifact on disk (`.raw`, `.dat`, or numeric wrdata `.txt`),
        or completed numeric stdout measurements when no run requests artifacts.
        Failed groups require an identical, chronologically later successful sibling retry.
      - Guard 3: `native-driver.log` shows `characterize.py` exited non-zero ONLY due to an explicitly
        allowlisted electrical-measurement failure (`ElectricalMeasurementFailure`, or `ValueError`/
        `AssertionError` whose message explicitly matches the strict electrical-measurement allowlist
        and originates inside `characterize.py` / `/benches/`), strictly rejecting generic programming
        or config assertions (`assert len(config["ports"]) == 4`), `ImportError`, `ModuleNotFoundError`,
        `FileNotFoundError`, `KeyError`, `SyntaxError`, `NameError`, `TypeError`, `AttributeError`,
        `IndexError`, `OSError`, `PermissionError`, `MemoryError`, or unrecognized exceptions.

    Returns `None` on ANY guard failure so the caller reverts to `fail_closed` / re-raises.
    """
    from beyonddrc_stage2.native_perturbation_adapter import (
        _strip_recovered_gmin_math_warnings, _native_attempt_groups,
        _native_group_succeeded, _superseded_native_group,
    )

    # Pre-guard: never trigger on SB (stress_scale == 0) or invalid scale
    if (stress_scale is None or isinstance(stress_scale, bool)
            or not isinstance(stress_scale, (int, float))
            or not math.isfinite(stress_scale) or stress_scale <= 0.0):
        return None
    if isinstance(exc, (
        subprocess.TimeoutExpired, TimeoutError, ImportError, ModuleNotFoundError,
        FileNotFoundError, KeyError, SyntaxError, NameError, TypeError, AttributeError,
        PermissionError, MemoryError, ZeroDivisionError, IndexError, OSError,
        SolverReceiptError, SolverParityError,
    )) or _is_timeout_exception(exc):
        return None

    # Guard 1: same-solver SB cleanly passed every contract spec
    if sb_passed_all_specs is not True:
        return None

    # Guard 2: clean analysis completion, with only proven post-measurement rc=1 allowed.
    out = Path(output_dir) if output_dir is not None else None
    if out is None or not out.is_dir():
        return None
    try:
        entries, inventoried_logs = _native_attempt_groups(out)
    except (OSError, ValueError):
        return None
    verified_groups = 0
    accepted_entries = []  # (log_path, work_dir, deck_raw, argv_raw, raw_path_raw, row, ledger_res, entry_idx, group_started)
    ledger_work_dirs = set()
    latest_rc0_by_ledger_deck: dict[tuple[Path, str], tuple[int, dict, object]] = {}
    for ledger, group in entries:
        last = group[-1]
        if not _native_group_succeeded(group) and _superseded_native_group(ledger, group, entries):
            continue
        rc = last.get('returncode')
        if (isinstance(rc, bool) or not isinstance(rc, int) or rc not in (0, 1)
                or last.get('is_timeout')
                or (rc == 0 and last.get('failure_reason') is not None)):
            return None
        ledger_res = ledger.resolve()
        work_dir = ledger.parent.parent.resolve()
        log_path = (ledger.parent / f"{last['attempt_id']}.log").resolve()
        entry_idx = len(accepted_entries)
        group_started = group[0].get('started_unix')
        accepted_entries.append((
            log_path, work_dir, last.get('deck'), last.get('argv'), last.get('raw_path'),
            last, ledger_res, entry_idx, group_started,
        ))
        if rc == 0 and last.get('failure_reason') is None and not last.get('is_timeout') and last.get('deck'):
            latest_rc0_by_ledger_deck[(ledger_res, Path(str(last.get('deck'))).name)] = (
                entry_idx, last, group_started,
            )
        ledger_work_dirs.add(work_dir)
        verified_groups += 1
    if verified_groups == 0:
        return None

    driver_log_path = (out / 'native-driver.log').resolve()
    if not driver_log_path.is_file():
        return None
    try:
        driver_log = driver_log_path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    if not driver_log.strip():
        return None
    non_empty_lines = [ln.strip() for ln in driver_log.splitlines() if ln.strip()]
    if not non_empty_lines:
        return None
    tail_line = non_empty_lines[-1]
    export_missing_key = _match_export_metrics_missing_key(driver_log)
    if export_missing_key is not None:
        if _COLLAPSE_NON_KEYERROR_FORBIDDEN_RE.search(str(exc)):
            return None
        exc_type = 'KeyError'
        exc_msg = f"Missing perturbed measurement in export_metrics: {export_missing_key}"
    else:
        if _COLLAPSE_FORBIDDEN_EXC_RE.search(driver_log) or _COLLAPSE_FORBIDDEN_EXC_RE.search(str(exc)):
            return None
        exc_match = _COLLAPSE_FINAL_EXC_RE.match(tail_line)
        if exc_match is None:
            return None
        exc_type, exc_msg = exc_match.group(1), (exc_match.group(2) or '').strip()
    is_perturbed_ngspice_exit1 = bool(
        exc_type == 'ValueError' and _COLLAPSE_PERTURBED_NGSPICE_EXIT1_RE.match(exc_msg)
    )
    if not is_perturbed_ngspice_exit1 and _COLLAPSE_NGSPICE_FATAL_RE.search(driver_log):
        return None
    if _COLLAPSE_INFRA_FATAL_RE.search(driver_log) or _COLLAPSE_INPUT_ERROR_RE.search(driver_log):
        return None

    from beyonddrc_stage2.native_current_capture import is_listing_only_deck
    # Inspect all accepted solver logs + any standalone ngspice logs (excluding native-driver.log and rejected attempts).
    # Exact byte-for-byte duplicate log copies (e.g. adb36 native-logs/000_pvt.log or dc-operating-points/*.log
    # copied verbatim from verified solver_logs/<attempt_id>.log) are skipped without bypassing any distinct log.
    accepted_log_hashes: set[str] = set()
    for _lp, *_ in accepted_entries:
        try:
            accepted_log_hashes.add(hashlib.sha256(_lp.read_bytes()).hexdigest())
        except OSError:
            return None
    extra_logs = []
    for p in out.rglob('*'):
        if not (p.is_file() and p.suffix.lower() == '.log'):
            continue
        p_res = p.resolve()
        if p_res == driver_log_path or p_res in inventoried_logs:
            continue
        try:
            if hashlib.sha256(p_res.read_bytes()).hexdigest() in accepted_log_hashes:
                continue
        except OSError:
            return None
        extra_logs.append((p_res, p_res.parent, None, None, None, None, None, None, None))
    # Lazy basename -> list[(path, sha256)] index for cryptographic source_sha256 deck resolution
    # when a driver executes ngspice from a separate cwd (e.g. adb36 dc-operating-points/*.spi).
    spi_by_name_cache: dict[str, list[tuple[Path, str]]] | None = None
    # Pre-validate all .raw files (case-insensitive) under output_dir so every run can independently prove its output artifacts.
    # For a verified perturbed `ngspice exit 1` collapse, defer empty/partial raw rejection ONLY for the failing rc=1 deck's target.
    failing_exit1_raw_targets: set[Path] = set()
    if is_perturbed_ngspice_exit1:
        for _lp, _wd, _dr, _ar, _rpr, _r, *_ in accepted_entries:
            if _r is not None and _r.get('returncode') == 1:
                if _rpr:
                    _rp = Path(str(_rpr))
                    failing_exit1_raw_targets.add((_rp if _rp.is_absolute() else (_wd / _rp)).resolve())
                if isinstance(_ar, (list, tuple)):
                    for _ia, _ta in enumerate(_ar[:-1]):
                        if str(_ta) == '-r' and _ia + 1 < len(_ar):
                            _rp = Path(str(_ar[_ia + 1]))
                            failing_exit1_raw_targets.add((_rp if _rp.is_absolute() else (_wd / _rp)).resolve())
    raw_plots_by_file: dict[Path, list[tuple[str | None, int]]] = {}
    ignored_exit1_raw_files: set[Path] = set()
    for raw_file in sorted(p for p in out.rglob('*') if p.is_file() and p.suffix.lower() == '.raw'):
        raw_res = raw_file.resolve()
        plots = _parse_valid_raw_plots(raw_file)
        if plots is None:
            if raw_res in failing_exit1_raw_targets:
                ignored_exit1_raw_files.add(raw_res)
                continue
            return None
        raw_plots_by_file[raw_res] = plots

    def _in_place_superseded_by_later_rc0(ledger_res, deck_raw, row, entry_idx):
        """Return (ledger_res, deck_basename) iff an earlier rc=0 group was overwritten in-place
        by a chronologically later rc=0 group in the exact same ledger and exact same deck."""
        if (ledger_res is None or row is None or not deck_raw
                or row.get('returncode') != 0
                or row.get('failure_reason') is not None
                or row.get('is_timeout')):
            return None
        deck_basename = Path(str(deck_raw)).name
        if not deck_basename:
            return None
        key = (ledger_res, deck_basename)
        latest = latest_rc0_by_ledger_deck.get(key)
        if latest is None:
            return None
        latest_idx, latest_row, latest_started = latest
        if latest_idx <= entry_idx:
            return None
        earlier_sha = str(row.get('source_sha256') or '').strip().lower()
        latest_sha = str(latest_row.get('source_sha256') or '').strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', earlier_sha):
            return None
        if latest_sha == earlier_sha:
            return None
        earlier_nsha = row.get('netlist_sha256')
        latest_nsha = latest_row.get('netlist_sha256')
        if earlier_nsha and latest_nsha and earlier_nsha != latest_nsha:
            return None
        earlier_fin = row.get('finished_unix')
        if (isinstance(earlier_fin, (int, float)) and not isinstance(earlier_fin, bool) and math.isfinite(earlier_fin)
                and isinstance(latest_started, (int, float)) and not isinstance(latest_started, bool) and math.isfinite(latest_started)
                and latest_started < earlier_fin):
            return None
        return key

    consumed_raw_paths: dict[Path, tuple[Path, Path]] = {}
    consumed_wrdata_paths: dict[Path, tuple[Path, Path]] = {}
    per_file_expected: dict[Path, int] = {}
    stdout_verified_runs = 0
    perturbed_exit1_verified = 0
    requested_artifacts = False
    measurement_exit_stems = set()
    verified_range_missing = None
    pending_superseded_in_place: set[tuple[Path, str]] = set()
    resolved_latest_rc0_keys: set[tuple[Path, str]] = set()
    for log_path, work_dir, deck_raw, argv_raw, raw_path_raw, row, ledger_res, entry_idx, _group_started in (*accepted_entries, *extra_logs):
        try:
            raw_log = log_path.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return None
        if not raw_log.strip():
            return None
        cleaned = _strip_recovered_gmin_math_warnings(raw_log, returncode=row.get('returncode', 0) if row else 0)
        measurement_exit = row is not None and row.get('returncode') == 1
        if _COLLAPSE_INPUT_ERROR_RE.search(cleaned) or _COLLAPSE_INFRA_FATAL_RE.search(cleaned):
            return None
        if not (measurement_exit and is_perturbed_ngspice_exit1):
            if _COLLAPSE_NGSPICE_FATAL_RE.search(cleaned):
                return None
            log_analyses = _parse_ngspice_log_analyses(cleaned)
            if any(rc <= 0 for _, rc in log_analyses):
                return None
        else:
            log_analyses = _parse_ngspice_log_analyses(cleaned)
        # Sibling copies add diagnostic evidence, not another unbound run.
        # Only exact work directories whose ledger runs passed below qualify.
        if row is None and work_dir in ledger_work_dirs:
            continue

        deck_cand: Path | None = None
        if deck_raw:
            cand = Path(str(deck_raw))
            if not cand.is_absolute():
                cand = work_dir / cand
            if not cand.is_file():
                alt = work_dir / Path(str(deck_raw)).name
                cand = alt if alt.is_file() else cand
            if cand.is_file():
                deck_cand = cand
            elif row is not None:
                expected_sha = str(row.get('source_sha256') or '').strip().lower()
                deck_basename = Path(str(deck_raw)).name
                if re.fullmatch(r'[0-9a-f]{64}', expected_sha) and deck_basename:
                    if spi_by_name_cache is None:
                        spi_by_name_cache = {}
                        for sp in sorted(out.rglob('*')):
                            if sp.is_file() and sp.suffix.lower() in ('.spi', '.sp', '.cir'):
                                try:
                                    sp_sha = hashlib.sha256(sp.read_bytes()).hexdigest()
                                except OSError:
                                    continue
                                spi_by_name_cache.setdefault(sp.name, []).append((sp.resolve(), sp_sha))
                    sha_hits = [
                        sp for sp, sp_sha in spi_by_name_cache.get(deck_basename, ())
                        if sp_sha == expected_sha
                    ]
                    if len(sha_hits) == 1:
                        deck_cand = sha_hits[0]
        elif row is None:
            # Standalone/replayed work_dir (e.g. skip_tran_benches cache replay): bind only to a unique deck in work_dir.
            stem_spi = work_dir / f'{log_path.stem}.spi'
            if stem_spi.is_file():
                deck_cand = stem_spi
            else:
                spi_cands = sorted(
                    p for p in work_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in ('.spi', '.sp', '.cir')
                )
                if len(spi_cands) == 1:
                    deck_cand = spi_cands[0]

        # Strict per-run ownership: a run with NO deck on disk CANNOT claim directory-level .raw or unbound wrdata!
        # An earlier clean rc=0 attempt whose deck was overwritten in-place by a chronologically later clean rc=0
        # attempt in the exact same (ledger, deck) may be treated as superseded ONLY IF its own log passed full
        # fatal/row-count auditing above AND the latest rc=0 attempt for that same (ledger, deck) resolves and
        # verifies a unique deck on disk.
        if deck_cand is None:
            superseded_key = _in_place_superseded_by_later_rc0(ledger_res, deck_raw, row, entry_idx)
            if superseded_key is not None and log_analyses and all(rc_n > 0 for _, rc_n in log_analyses):
                pending_superseded_in_place.add(superseded_key)
                continue
            return None

        try:
            deck_text = deck_cand.read_text(encoding='utf-8', errors='replace')
        except OSError:
            return None
        # Clean rc=0 listing-only preprocessing helper decks (e.g. adb36 expanded-dut/expand.spi)
        # execute no SPICE analyses and must not falsely invalidate genuine electrical collapses.
        if not measurement_exit and is_listing_only_deck(deck_text):
            continue
        owner = (work_dir, deck_cand.resolve())
        if measurement_exit:
            if is_perturbed_ngspice_exit1:
                if row.get('is_timeout') or str(row.get('failure_reason') or '').strip().lower() == 'timeout':
                    return None
                if not _COLLAPSE_NGSPICE_EXEC_MARKER_RE.search(cleaned):
                    return None
                # Perturbed ngspice exit 1 after clean baseline (g=0): bind any written raw target and count as verified collapse.
                perturbed_exit1_verified += 1
                if raw_path_raw:
                    rp = Path(str(raw_path_raw))
                    rp_abs = (rp if rp.is_absolute() else (work_dir / rp)).resolve()
                    if rp_abs in raw_plots_by_file:
                        consumed_raw_paths[rp_abs] = owner
                if isinstance(argv_raw, (list, tuple)):
                    for idx_a, tok_a in enumerate(argv_raw[:-1]):
                        if str(tok_a) == '-r' and idx_a + 1 < len(argv_raw):
                            rp = Path(str(argv_raw[idx_a + 1]))
                            rp_abs = (rp if rp.is_absolute() else (work_dir / rp)).resolve()
                            if rp_abs in raw_plots_by_file:
                                consumed_raw_paths[rp_abs] = owner
                continue
            if not _clean_control_measurement_exit(row, cleaned, deck_text=deck_text):
                return None
        write_targets, write_bindings, wrdata_by_path, deck_analyses, stream_ambiguous, has_dyn = _parse_deck_output_bindings(
            deck_text, work_dir,
        )
        if has_dyn:
            return None
        stitched_rows = None
        if stream_ambiguous and not write_targets and not measurement_exit:
            from beyonddrc_stage2.native_range_evidence import recorded_sweep_outputs
            stitched = recorded_sweep_outputs(
                deck_text, out, work_dir, row, deck_analyses, cleaned, wrdata_by_path, log_analyses,
            )
            if stitched is not None:
                # Only the audited range program may declare optional neighbour DCs.
                stitched_rows, deck_analyses = stitched
                wrdata_by_path = {p: wrdata_by_path[p] for p in stitched_rows}
        if stitched_rows is not None:
            verified_range_missing = set(re.findall(
                r'(?m)^Error: measure (output_range_(?:min|max)_v) find\(AT\) : out of interval\s*$', cleaned,
            ))
        effective_analyses = _effective_run_analyses(
            deck_analyses, log_analyses, stream_ambiguous=stream_ambiguous and stitched_rows is None,
        )
        if effective_analyses is None:
            return None
        deferred_wrdata = (_post_measurement_wrdata_targets(deck_text, cleaned, work_dir)
                           if measurement_exit else set())

        run_wrdata_bound = 0
        wrdata_covered_indices: set[int] = set()
        for target_path, bound_idx in wrdata_by_path.items():
            if stitched_rows is not None:
                exp_rows = stitched_rows[target_path]
            else:
                bind_ok, exp_rows = _resolve_wrdata_expected_rows(
                    log_analyses, deck_analyses, stream_ambiguous, bound_idx,
                )
                if not bind_ok or exp_rows is None:
                    return None
            target_res = target_path.resolve()
            if target_res in consumed_wrdata_paths and consumed_wrdata_paths[target_res] != owner:
                return None
            consumed_wrdata_paths[target_res] = owner
            run_wrdata_bound += 1
            if (target_res in deferred_wrdata and not target_path.exists()
                    and not target_path.is_symlink()):
                # A proven failed meas may terminate before this later wrdata.
                # No artifact or raw-coverage credit is awarded for its absence.
                continue
            per_file_expected[target_res] = max(exp_rows, per_file_expected.get(target_res, 0))
            if bound_idx is not None:
                wrdata_covered_indices.add(bound_idx)

        # Collect explicit per-run .raw targets from CLI (`raw_path` / `-r <target>`) and deck `write <target>`
        cli_raw_targets: list[Path] = []
        if raw_path_raw:
            rp = Path(str(raw_path_raw))
            rp_abs = (rp if rp.is_absolute() else (work_dir / rp)).resolve()
            cli_raw_targets.append(rp_abs)
        if isinstance(argv_raw, (list, tuple)):
            for idx_a, tok_a in enumerate(argv_raw[:-1]):
                if str(tok_a) == '-r' and idx_a + 1 < len(argv_raw):
                    rp = Path(str(argv_raw[idx_a + 1]))
                    rp_abs = (rp if rp.is_absolute() else (work_dir / rp)).resolve()
                    if rp_abs not in cli_raw_targets:
                        cli_raw_targets.append(rp_abs)
        explicit_raw_targets: list[Path] = list(cli_raw_targets)
        for wt in write_targets:
            if wt not in explicit_raw_targets:
                explicit_raw_targets.append(wt)

        requested_artifacts |= bool(explicit_raw_targets or run_wrdata_bound)
        if measurement_exit:
            measurement_exit_stems.add(deck_cand.stem)
        # Every invocation must prove coverage; only the same resolved deck in
        # the same work_dir may reuse its overwritten output. Other decks cannot.
        if explicit_raw_targets:
            for rp_abs in explicit_raw_targets:
                if (rp_abs not in raw_plots_by_file
                        or (rp_abs in consumed_raw_paths and consumed_raw_paths[rp_abs] != owner)):
                    return None
            # Validate EVERY deck `write <target>` against its bound verified `(eff_kind, row_count)` INDEPENDENTLY
            # (NEVER skip .raw coverage validation just because this run ALSO has bound wrdata!).
            write_covered_indices: set[int] = set()
            for wt in write_targets:
                wt_indices = write_bindings.get(wt)
                if not wt_indices:
                    return None
                expected_for_wt: list[tuple[str, int]] = []
                for w_idx in wt_indices:
                    if w_idx < 0 or w_idx >= len(effective_analyses):
                        return None
                    expected_for_wt.append(effective_analyses[w_idx])
                    write_covered_indices.add(w_idx)
                if not _raw_plots_cover_analyses(raw_plots_by_file[wt], expected_for_wt):
                    return None
            if cli_raw_targets:
                cli_raw_plots: list[tuple[str | None, int]] = []
                for rp_abs in cli_raw_targets:
                    cli_raw_plots.extend(raw_plots_by_file[rp_abs])
                uncovered = [
                    entry for idx_ea, entry in enumerate(effective_analyses)
                    if idx_ea not in wrdata_covered_indices and idx_ea not in write_covered_indices
                ]
                target_analyses = uncovered if uncovered else effective_analyses
                if not _raw_plots_cover_analyses(cli_raw_plots, target_analyses):
                    return None
            consumed_raw_paths.update({rp: owner for rp in explicit_raw_targets})
        elif run_wrdata_bound == 0:
            # No output was requested: the accepted log + exact deck/analysis
            # binding proves this run. If a stem raw exists, validate it too.
            # Stdout-only native decks must show completed analysis and a finite
            # numeric measurement, not just an exit status or row-count banner.
            measurements = re.findall(
                r'(?im)^[ \t]*[a-z_][a-z0-9_]*[ \t]*=[ \t]*'
                r'([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?)(?=[ \t\r\n]|$)',
                cleaned,
            )
            if (effective_analyses and all(rows > 0 for _, rows in effective_analyses)
                    and re.search(r'(?im)^[ \t]*ngspice-\d+ done[ \t]*$', cleaned)
                    and any(math.isfinite(float(value)) for value in measurements)):
                stdout_verified_runs += 1
            stem_cands = [
                (work_dir / f'{deck_cand.stem}.raw').resolve(),
                (deck_cand.parent / f'{deck_cand.stem}.raw').resolve(),
            ]
            matched_stem_raw: Path | None = None
            for sc in stem_cands:
                if sc in raw_plots_by_file and (sc not in consumed_raw_paths or consumed_raw_paths[sc] == owner):
                    matched_stem_raw = sc
                    break
            if matched_stem_raw is not None:
                if not _raw_plots_cover_analyses(raw_plots_by_file[matched_stem_raw], effective_analyses):
                    return None
                consumed_raw_paths[matched_stem_raw] = owner
        if ledger_res is not None and row is not None and deck_raw and not measurement_exit:
            rc0_key = (ledger_res, Path(str(deck_raw)).name)
            latest_info = latest_rc0_by_ledger_deck.get(rc0_key)
            if latest_info is not None and latest_info[0] == entry_idx:
                resolved_latest_rc0_keys.add(rc0_key)

    if not pending_superseded_in_place <= resolved_latest_rc0_keys:
        return None

    # Reject any unbound/unconsumed .raw files under output_dir so no stray .raw slips through unchecked.
    if set(raw_plots_by_file) - set(consumed_raw_paths):
        return None

    # Zero files is allowed only for verified stdout-only schedules or verified perturbed exit-1 collapses.
    # Invalid or unbound files still fail, even when a stdout run otherwise qualifies.
    if is_perturbed_ngspice_exit1 and perturbed_exit1_verified == 0:
        return None
    if ignored_exit1_raw_files:
        # Validate all non-ignored raw/wrdata artifacts while ignoring only the failed exit-1 deck's partial raw.
        verified_artifacts = 0
        source_inputs = _verified_native_input_files(out)
        checked_wrdata: set[Path] = set()
        for raw_file in sorted(p for p in out.rglob('*') if p.is_file() and p.suffix.lower() == '.raw'):
            if raw_file.resolve() in ignored_exit1_raw_files:
                continue
            if not _is_valid_raw_file(raw_file):
                return None
            verified_artifacts += 1
        for bound_path, bound_exp in sorted(per_file_expected.items()):
            checked_wrdata.add(bound_path.resolve())
            if isinstance(bound_exp, bool) or not isinstance(bound_exp, int) or bound_exp < 1:
                return None
            if not _is_valid_wrdata_file(bound_path, expected_rows=bound_exp):
                return None
            verified_artifacts += 1
        for cand_file in sorted(out.rglob('*')):
            if not cand_file.is_file() or cand_file.suffix.lower() not in _WRDATA_ARTIFACT_SUFFIXES:
                continue
            if cand_file.resolve() in checked_wrdata or cand_file.resolve() in source_inputs:
                continue
            return None
    else:
        verified_artifacts = _verify_simulation_output_artifacts(
            out,
            per_file_expected=per_file_expected,
            invalid_result=-1,
        )
    if (verified_artifacts < 0
            or (verified_artifacts == 0 and perturbed_exit1_verified == 0
                and (requested_artifacts or stdout_verified_runs == 0))):
        return None

    # Guard 3: native-driver.log exited non-zero ONLY due to allowlisted electrical measurement failure
    if _COLLAPSE_HARNESS_REJECT_RE.search(exc_msg) or _COLLAPSE_HARNESS_REJECT_RE.search(str(exc)):
        return None

    cmfb_prefix = 'Incomplete native CMFB observation: '
    if verified_range_missing and (exc_type != 'ValueError' or not exc_msg.startswith(cmfb_prefix)):
        return None
    if verified_range_missing is not None and exc_msg.startswith(cmfb_prefix):
        try:
            missing = ast.literal_eval(exc_msg[len(cmfb_prefix):])
        except (SyntaxError, ValueError):
            return None
        if not isinstance(missing, dict) or set(missing) != {'tt'} or not isinstance(missing['tt'], list):
            return None
        if not all(isinstance(name, str) for name in missing['tt']):
            return None
        if verified_range_missing and sorted(missing['tt']) != sorted(verified_range_missing):
            return None
        if not verified_range_missing and any(n in ('output_range_min_v', 'output_range_max_v') for n in missing['tt']):
            return None

    if exc_type == 'KeyError' and export_missing_key is not None:
        pass
    elif exc_type == 'ElectricalMeasurementFailure':
        if not exc_msg:
            return None
    elif exc_type == 'ValueError':
        split_subdeck = re.fullmatch(r'incomplete adb25 split subdeck ([A-Za-z0-9_-]+): .+', exc_msg)
        if re.match(r'incomplete\s+adb25\s+split\s+subdeck\b', exc_msg, re.I):
            if split_subdeck is None or split_subdeck.group(1) not in measurement_exit_stems:
                return None
        elif not (_COLLAPSE_ELECTRICAL_ALLOW_RE.search(exc_msg) or _COLLAPSE_STRUCTURED_MARKER_RE.search(exc_msg)):
            return None
    elif exc_type == 'AssertionError':
        # Must originate inside characterize.py (or bench measurement script), never inside evaluator harness code,
        # AND MUST either carry an explicit allowlisted electrical-measurement failure message OR match a
        # strictly allowlisted physical transfer-curve / crossing-shape assertion in characterize.py (NEVER generic/config asserts!).
        tb_files = re.findall(r'File\s+"([^"]+)"', driver_log)
        if not tb_files:
            return None
        last_file = Path(tb_files[-1]).name.lower()
        if not (last_file == 'characterize.py' or '/benches/' in tb_files[-1].replace('\\', '/').lower()):
            return None
        if any('beyonddrc_stage2/' in f.replace('\\', '/').lower() for f in tb_files[-1:]):
            return None
        if exc_msg:
            if not (_COLLAPSE_ELECTRICAL_ALLOW_RE.search(exc_msg) or _COLLAPSE_STRUCTURED_MARKER_RE.search(exc_msg)):
                return None
        else:
            # Bare AssertionError: extract the failing assert statement immediately preceding the exception
            # (skipping caret highlight lines) and allow ONLY explicit physical transfer-curve / crossing checks.
            src_line = ''
            for cand_ln in reversed(non_empty_lines[:-1]):
                if set(cand_ln) <= {'^', '~', ' '}:
                    continue
                src_line = cand_ln
                break
            curve_m = re.match(
                r'^assert\s+len\(curve\)\s*==\s*(\d+)\s+and\s+0\s*<\s*peak\s*<\s*len\(curve\)\s*-\s*1\s+'
                r'and\s+\(curve\[0\]\[2\]\s*<\s*threshold\)\s+and\s+\(curve\[-1\]\[2\]\s*<\s*threshold\)',
                src_line,
            )
            cross_m = re.match(
                r'^assert\s+len\(crossings\)\s*==\s*2\s+and\s+all\(\(abs\(crossings\[idx\]\s*-\s*values\[key\]\)',
                src_line,
            )
            if curve_m is not None:
                expected_n = int(curve_m.group(1))
                # Verify transfer.txt actually contains all expected_n finite rows (not a truncated/corrupt file).
                transfers = sorted(p for p in out.rglob('transfer.txt') if p.is_file())
                if not transfers or not all(_is_valid_wrdata_file(tp, expected_rows=expected_n) for tp in transfers):
                    return None
                exc_msg = src_line
            elif cross_m is not None:
                exc_msg = src_line
            else:
                return None
    else:
        return None

    return {
        'collapse_classified_as_fails_spec': True,
        'collapse_exception_type': exc_type,
        'collapse_exception_message': exc_msg[:500],
        'collapse_ngspice_groups_verified': verified_groups,
        'collapse_sim_artifacts_verified': verified_artifacts,
        'collapse_stdout_runs_verified': stdout_verified_runs,
        'stress_scale': float(stress_scale),
    }


def _find_monotonicity_inversion(evaluated_points):
    """Return `(g_lo_fail, g_hi_pass)` if any `g_lo < g_hi` has `passed(g_lo) == False` and `passed(g_hi) == True`."""
    ordered = sorted(evaluated_points, key=lambda pair: float(pair[0]))
    first_fail = None
    for g_val, passed in ordered:
        if not passed:
            if first_fail is None:
                first_fail = float(g_val)
        elif first_fail is not None and float(g_val) > first_fail:
            return (first_fail, float(g_val))
    return None


def _verify_linear_regime_continuity(c_bundle, baseline_obs, passing_obs_by_scale, g_low_pass, g_collapse_f):
    """Verify quantitative linear-regime convergence toward SB baseline near g -> 0+.

    Rejects step discontinuities and non-shrinking plateau offsets at g -> 0+ (even small offsets
    below 5% margin loss) by requiring every continuous metric at `g_tiny` to EITHER converge
    within a tight numerical floor `eps_num` OR exhibit strict multi-scale contraction toward 0
    across decreasing probed scales (`g_hi -> g_lo`).
    Returns `(ok: bool, info: dict)`.
    """
    if not passing_obs_by_scale:
        return False, {'reason': 'no_passing_observations'}
    sorted_scales = sorted(
        (g for g in passing_obs_by_scale if float(g) <= float(g_low_pass) * (1.0 + 1e-12)),
        key=float,
    )
    if not sorted_scales:
        return False, {'reason': 'no_passing_observations'}
    min_g = sorted_scales[0]
    max_allowed_min_g = min(g_low_pass, 1e-4 * g_collapse_f)
    if float(min_g) > max_allowed_min_g * (1.0 + 1e-9):
        return False, {
            'reason': 'linear_regime_not_probed',
            'min_probed_scale': float(min_g),
            'required_max_scale': float(max_allowed_min_g),
        }
    obs_tiny = passing_obs_by_scale[min_g]
    obs_pass = passing_obs_by_scale.get(g_low_pass)
    if not isinstance(obs_tiny, dict) or not isinstance(obs_pass, dict) or not isinstance(baseline_obs, dict):
        return False, {'reason': 'missing_numeric_observations_for_continuity'}
    for g_s in sorted_scales:
        if not isinstance(passing_obs_by_scale.get(g_s), dict):
            return False, {'reason': 'missing_numeric_observations_for_continuity', 'scale': float(g_s)}

    specs = (c_bundle or {}).get('specs') or []
    min_retention = 1.0
    worst_norm_tiny = math.inf
    worst_norm_pass = math.inf
    continuous_checked = 0

    for spec in specs:
        y0 = baseline_obs.get(spec.key)
        yt = obs_tiny.get(spec.key)
        yp = obs_pass.get(spec.key)
        if not (protocol.finite(y0) and protocol.finite(yt) and protocol.finite(yp)):
            return False, {'reason': 'nonfinite_continuity_metric', 'metric': spec.key}
        m0 = protocol.contract_margin(spec, y0)
        mt = protocol.contract_margin(spec, yt)
        mp = protocol.contract_margin(spec, yp)
        if m0 is None or mt is None or mp is None:
            return False, {'reason': 'missing_continuity_margin', 'metric': spec.key}
        if spec.kind in protocol._GATE_KINDS:
            ok_t = (mt > 0) if spec.kind == 'sign_gate' else (mt >= 0)
            if not ok_t:
                return False, {'reason': 'gate_failed_in_linear_regime', 'metric': spec.key}
            continue
        continuous_checked += 1
        if m0 <= 0.0 and mt < 0.0:
            return False, {'reason': 'negative_margin_in_linear_regime', 'metric': spec.key}

        deltas = {}
        for g_s in sorted_scales:
            y_s = passing_obs_by_scale[g_s].get(spec.key)
            if not protocol.finite(y_s):
                return False, {'reason': 'nonfinite_continuity_metric', 'metric': spec.key, 'scale': float(g_s)}
            deltas[g_s] = abs(float(y_s) - float(y0))

        # Strictly unit-invariant numerical floor (zero hardcoded absolute floor like 1e-9!)
        limit_vals = [
            abs(float(b))
            for b in (getattr(spec, 'lower', None), getattr(spec, 'upper', None))
            if protocol.finite(b)
        ]
        scale_ref = max(abs(float(y0)), abs(float(m0)), *limit_vals)
        eps_num = (1e-3 * scale_ref) if scale_ref > 0.0 else 0.0
        d_tiny = deltas[min_g]
        d_pass = deltas[g_low_pass]

        if d_tiny > eps_num:
            # 1. Require genuine contraction at g_tiny relative to g_low_pass
            if float(g_low_pass) <= 0.0 or float(min_g) > 0.1 * float(g_low_pass) * (1.0 + 1e-9):
                return False, {
                    'reason': 'linear_regime_discontinuity',
                    'metric': spec.key,
                    'g_tiny': float(min_g),
                    'g_pass': float(g_low_pass),
                    'delta_tiny': float(d_tiny),
                    'delta_pass': float(d_pass),
                    'eps_num': float(eps_num),
                }
            if float(min_g) <= 0.01 * float(g_low_pass) * (1.0 + 1e-9):
                allowed_tiny = max(0.05 * d_pass, eps_num)
            else:
                allowed_tiny = max(0.5 * d_pass, eps_num)
            if d_tiny > allowed_tiny:
                return False, {
                    'reason': 'linear_regime_discontinuity',
                    'metric': spec.key,
                    'g_tiny': float(min_g),
                    'g_pass': float(g_low_pass),
                    'delta_tiny': float(d_tiny),
                    'delta_pass': float(d_pass),
                    'allowed_delta_tiny': float(allowed_tiny),
                    'eps_num': float(eps_num),
                }
            # 2. Require strict multi-scale contraction across decreasing decade pairs (g_lo <= 0.1 * g_hi)
            decade_pair_checked = False
            for i_lo, g_lo in enumerate(sorted_scales):
                d_lo = deltas[g_lo]
                if d_lo <= eps_num:
                    continue
                for g_hi in sorted_scales[i_lo + 1:]:
                    if float(g_lo) <= 0.1 * float(g_hi) * (1.0 + 1e-9):
                        decade_pair_checked = True
                        d_hi = deltas[g_hi]
                        if d_lo > 0.5 * d_hi + eps_num:
                            return False, {
                                'reason': 'linear_regime_discontinuity',
                                'metric': spec.key,
                                'g_lo': float(g_lo),
                                'g_hi': float(g_hi),
                                'delta_lo': float(d_lo),
                                'delta_hi': float(d_hi),
                                'eps_num': float(eps_num),
                            }
            if not decade_pair_checked:
                return False, {
                    'reason': 'linear_regime_discontinuity',
                    'metric': spec.key,
                    'g_tiny': float(min_g),
                    'g_pass': float(g_low_pass),
                    'delta_tiny': float(d_tiny),
                    'delta_pass': float(d_pass),
                    'eps_num': float(eps_num),
                }

        if m0 > 0.0:
            ret_t = mt / m0
            ret_p = mp / m0
            min_retention = min(min_retention, ret_t)
            worst_norm_tiny = min(worst_norm_tiny, ret_t)
            worst_norm_pass = min(worst_norm_pass, ret_p)
            # Margin at g_tiny must not dip below baseline (1.0) or degrading margin at g_pass.
            # Metrics with positive first-order sensitivity (ret_p > 1.0) converge to ret_t -> 1.0.
            if ret_t + 1e-3 < min(1.0, ret_p):
                return False, {
                    'reason': 'linear_regime_margin_inversion',
                    'metric': spec.key,
                    'g_tiny': float(min_g),
                    'g_pass': float(g_low_pass),
                    'margin_retention_at_g_tiny': float(ret_t),
                    'margin_retention_at_g_pass': float(ret_p),
                }

    if continuous_checked > 0 and worst_norm_tiny != math.inf and worst_norm_tiny + 1e-3 < min(1.0, worst_norm_pass):
        return False, {
            'reason': 'worst_margin_inversion_near_baseline',
            'g_tiny': float(min_g),
            'g_pass': float(g_low_pass),
            'worst_norm_margin_tiny': float(worst_norm_tiny),
            'worst_norm_margin_pass': float(worst_norm_pass),
        }

    return True, {
        'min_probed_scale': float(min_g),
        'linear_regime_margin_retention': float(min_retention),
        'continuous_metrics_checked': continuous_checked,
    }


def _collect_collapse_futures(futures):
    """Drain every probe before propagating control flow in deterministic priority order."""
    results = []
    errors = []
    for future in futures:
        try:
            results.append(future.result())
        except Exception as exc:
            results.append(None)
            errors.append(exc)
    for exc_type in (StaleEpochPreempted, _SolverParityRetryNeeded, SolverReceiptError, SolverParityError):
        for exc in errors:
            if isinstance(exc, exc_type):
                raise exc
    if errors:
        raise errors[0]
    return results


def _bisect_collapsed_scenario(
    *,
    scenario_label,
    g_collapse,
    collapse_meta,
    eval_at_scale,
    c_bundle,
    baseline_obs,
    max_iters=7,
    cascade_workers=1,
):
    """Guard 4: bounded downward bisection with deep geometric linear-regime & continuity verification.

    Starts with bracket `(0.0, g_collapse)` and bisects up to `max_iters` times,
    or searches the equivalent dyadic grid in two parallel waves.
    MUST discover at least one `g_low_pass > 0` where ALL specs cleanly pass, verify a
    deterministic deep geometric cascade into the asymptotic linear regime (`<= 1e-6 * g_collapse`)
    with ZERO monotonicity inversions (`g_lo < g_hi` with `passed(g_lo) == False` and
    `passed(g_hi) == True`), AND verify smooth quantitative margin convergence toward the SB
    baseline near `g -> 0+` (no step discontinuity at `g -> 0+`).
    - On any monotonicity inversion or linear-regime continuity violation: IMMEDIATELY aborts and
      returns a structured fail-closed dict with `status == 'fail_closed'` and
      `reason == 'non_monotonic_stress_collapse'`.
    - If bisection reaches `g -> 0+` without a passing point, or encounters any non-collapse
      simulator failure at an intermediate scale, IMMEDIATELY returns `None` (revert to `fail_closed`).
    """
    g_collapse_f = float(g_collapse)
    g_low = 0.0
    g_high = g_collapse_f
    g_low_pass = None
    g_low_resp = None
    g_high_fail = g_collapse_f
    iters_run = 0
    call_counter = 0
    evaluated = [(g_collapse_f, False)]
    evaluated_scales = {g_collapse_f}
    passing_obs_by_scale = {}
    step_resp_by_scale = {}
    cascade_verified_up_to = 0.0

    def _non_monotonic_result(inv=None, *, continuity_violation=None):
        res = {
            'status': 'fail_closed',
            'reason': 'non_monotonic_stress_collapse',
            'g_fail': None,
            'g_fail_infinite': False,
            'normalized_pure_slope': None,
            'passes_all_injected_corners': False,
            'evaluated_points': [(float(g), bool(p)) for g, p in sorted(evaluated)],
        }
        if inv is not None:
            res['monotonicity_inversion'] = {
                'g_low_fail': float(inv[0]),
                'g_high_pass': float(inv[1]),
            }
        if continuity_violation is not None:
            res['continuity_violation'] = dict(continuity_violation)
        return res

    def _probe_single(g_val, idx=None):
        nonlocal call_counter
        # Parallel callers allocate indices on the owning thread before submission.
        if idx is None:
            idx = call_counter
            call_counter += 1
        try:
            obs_mid, mid_dir = eval_at_scale(g_val, idx)
        except (StaleEpochPreempted, _SolverParityRetryNeeded, SolverParityError, SolverReceiptError):
            raise
        except Exception as mid_exc:
            mid_dir = getattr(mid_exc, 'alb_output_dir', None)
            sub_meta = classify_stress_collapse(
                mid_exc, mid_dir, sb_passed_all_specs=True, stress_scale=g_val,
            )
            if sub_meta is None:
                return 'hard_fail', None, None
            return 'fail', None, None
        if not isinstance(obs_mid, dict):
            return 'hard_fail', None, None
        step_resp = protocol.direct_response_metrics(
            c_bundle, baseline_obs, {scenario_label: obs_mid}, {scenario_label: g_val},
        )
        if step_resp.get('status') != 'measured':
            return 'hard_fail', None, None
        passed = step_resp.get('passes_all_injected_corners') is True
        return ('pass' if passed else 'fail'), step_resp, obs_mid

    def _apply_probe(g_val, result):
        outcome, step_resp, obs_mid = result
        if outcome == 'hard_fail':
            return outcome, step_resp
        passed = outcome == 'pass'
        evaluated.append((float(g_val), passed))
        evaluated_scales.add(float(g_val))
        if passed:
            passing_obs_by_scale[float(g_val)] = dict(obs_mid)
        return outcome, step_resp

    def _probe_wave(targets, *, grid_scales=()):
        nonlocal call_counter
        targets = sorted(targets)
        indices = range(call_counter, call_counter + len(targets))
        call_counter += len(targets)
        if not targets:
            return None
        with ThreadPoolExecutor(max_workers=min(len(targets), int(cascade_workers))) as pool:
            results = _collect_collapse_futures([
                pool.submit(_probe_single, g_t, idx) for g_t, idx in zip(targets, indices)
            ])
        # Control exceptions have already been prioritized and every worker joined.
        # A hard failure anywhere in the wave takes precedence over all observations.
        if any(result[0] == 'hard_fail' for result in results):
            return 'hard_fail'
        for g_t, result in zip(targets, results):
            outcome, step_resp = _apply_probe(g_t, result)
            if outcome == 'pass' and g_t in grid_scales:
                step_resp_by_scale[float(g_t)] = step_resp
        inv = _find_monotonicity_inversion(evaluated)
        return None if inv is None else _non_monotonic_result(inv)

    def _dyadic_grid(low, high, bits):
        # Mathematically low + j * (high - low) / 2**bits. Generate through
        # the serial midpoint operations to preserve their exact float rounding
        # even when g_collapse is not exactly representable in binary.
        if bits == 0:
            return []
        mid = 0.5 * (low + high)
        return (_dyadic_grid(low, mid, bits - 1) + [mid]
                + _dyadic_grid(mid, high, bits - 1))

    def _verify_deep_linear_cascade(g_pass):
        nonlocal cascade_verified_up_to
        if g_pass <= cascade_verified_up_to:
            inv = _find_monotonicity_inversion(evaluated)
            return None if inv is None else _non_monotonic_result(inv)
        # Build deterministic downward geometric cascade deep into the asymptotic linear regime (down to 1e-6 * g_collapse)
        raw_targets = [
            g_pass * 0.5,
            g_pass * 0.25,
            min(g_pass * 0.1, 1e-1 * g_collapse_f),
            min(g_pass * 0.02, 1e-2 * g_collapse_f),
            min(g_pass * 0.005, 1e-3 * g_collapse_f),
            min(g_pass * 0.001, 1e-4 * g_collapse_f),
            min(g_pass * 1e-4, 1e-6 * g_collapse_f),
        ]
        # Also bridge midpoint if cascade_verified_up_to > 0 and g_pass grew
        if cascade_verified_up_to > 0.0 and g_pass > cascade_verified_up_to:
            raw_targets.insert(0, 0.5 * (cascade_verified_up_to + g_pass))
        dedup_tol = max(1e-18, 1e-12 * g_collapse_f)
        targets = []
        for g_t in raw_targets:
            if not math.isfinite(g_t) or g_t <= 0.0 or g_t >= g_pass:
                continue
            if any(abs(g_t - seen) <= dedup_tol for seen in evaluated_scales):
                continue
            if any(abs(g_t - prev) <= dedup_tol for prev in targets):
                continue
            targets.append(float(g_t))
        n_workers = max(1, int(cascade_workers))
        if n_workers > 1 and len(targets) > 1:
            wave_err = _probe_wave(targets)
            if wave_err is not None:
                return wave_err
            cascade_verified_up_to = max(cascade_verified_up_to, g_pass)
            return None
        else:
            # Keep serial callers lazy, including non-thread-safe mocks and early exits.
            results = (_probe_single(g_t) for g_t in targets)
        for g_t, result in zip(targets, results):
            outcome, _ = _apply_probe(g_t, result)
            if outcome == 'hard_fail':
                return 'hard_fail'
            inv = _find_monotonicity_inversion(evaluated)
            if inv is not None:
                return _non_monotonic_result(inv)
            if outcome != 'pass':
                return _non_monotonic_result((g_t, g_pass))
        inv = _find_monotonicity_inversion(evaluated)
        if inv is not None:
            return _non_monotonic_result(inv)
        cascade_verified_up_to = max(cascade_verified_up_to, g_pass)
        return None

    if cascade_workers > 1 and max_iters >= 2:
        k1_bits = max_iters // 2
        k2_bits = max_iters - k1_bits
        wave1_grid = _dyadic_grid(0.0, g_collapse_f, k1_bits)
        wave_err = _probe_wave(wave1_grid, grid_scales=set(wave1_grid))
        if wave_err == 'hard_fail':
            return None
        if isinstance(wave_err, dict):
            return wave_err
        if step_resp_by_scale:
            g_low = g_low_pass = max(step_resp_by_scale)
            g_low_resp = step_resp_by_scale[g_low_pass]
        g_high = g_high_fail = min(g for g, passed in evaluated if not passed and g > g_low)

        wave2_grid = _dyadic_grid(g_low, g_high, k2_bits)
        targets = list(wave2_grid)
        # Prefetch only below an established grid pass. Tail probes must never
        # establish recoverability below the unchanged 2**(-max_iters) floor.
        if g_low_pass is not None:
            prefetch_cascade_scales = [
                1e-2 * g_collapse_f, 1e-3 * g_collapse_f,
                1e-4 * g_collapse_f, 1e-6 * g_collapse_f,
                0.5 * g_low_pass, 0.25 * g_low_pass,
                min(0.1 * g_low_pass, 1e-1 * g_collapse_f),
            ]
            dedup_tol = max(1e-18, 1e-12 * g_collapse_f)
            for g_t in prefetch_cascade_scales:
                if not math.isfinite(g_t) or not 0.0 < g_t < g_low_pass:
                    continue
                if any(abs(g_t - seen) <= dedup_tol for seen in evaluated_scales):
                    continue
                if any(abs(g_t - seen) <= dedup_tol for seen in targets):
                    continue
                targets.append(g_t)
        wave_err = _probe_wave(targets, grid_scales=set(wave2_grid))
        if wave_err == 'hard_fail':
            return None
        if isinstance(wave_err, dict):
            return wave_err
        if step_resp_by_scale:
            g_low = g_low_pass = max(step_resp_by_scale)
            g_low_resp = step_resp_by_scale[g_low_pass]
            g_high = g_high_fail = min(g for g, passed in evaluated if not passed and g > g_low)
        iters_run = max_iters
    else:
        for _it in range(max_iters):
            g_mid = 0.5 * (g_low + g_high)
            if not math.isfinite(g_mid) or g_mid <= 0.0:
                break
            iters_run += 1
            outcome, step_resp = _apply_probe(g_mid, _probe_single(g_mid))
            if outcome == 'hard_fail':
                return None
            inv = _find_monotonicity_inversion(evaluated)
            if inv is not None:
                return _non_monotonic_result(inv)
            if outcome == 'pass':
                # Before accepting ANY passing point g_pass > 0, verify deep linear-regime cascade!
                cascade_err = _verify_deep_linear_cascade(g_mid)
                if cascade_err == 'hard_fail':
                    return None
                if isinstance(cascade_err, dict):
                    return cascade_err
                g_low = g_mid
                g_low_pass = g_mid
                g_low_resp = step_resp
            else:
                g_high = g_mid
                g_high_fail = g_mid

    # Guard 4 mandatory recoverability check: MUST have a verified passing point g_low_pass > 0!
    if g_low_pass is None or g_low_pass <= 0.0:
        return None

    # Final full monotonicity, deep cascade, and quantitative linear-regime continuity verification
    cascade_err = _verify_deep_linear_cascade(g_low_pass)
    if cascade_err == 'hard_fail':
        return None
    if isinstance(cascade_err, dict):
        return cascade_err
    inv = _find_monotonicity_inversion(evaluated)
    if inv is not None:
        return _non_monotonic_result(inv)
    if any((not p) and g < g_low_pass for g, p in evaluated):
        bad_g = min(g for g, p in evaluated if (not p) and g < g_low_pass)
        return _non_monotonic_result((bad_g, g_low_pass))

    cont_ok, cont_info = _verify_linear_regime_continuity(
        c_bundle, baseline_obs, passing_obs_by_scale, g_low_pass, g_collapse_f,
    )
    if not cont_ok:
        return _non_monotonic_result(continuity_violation=cont_info)

    # Compute finite g_fail strictly inside [g_low_pass, g_high_fail]
    low_g_fail = None
    low_slope = 0.0
    if isinstance(g_low_resp, dict):
        if not g_low_resp.get('g_fail_infinite') and protocol.finite(g_low_resp.get('g_fail')):
            low_g_fail = float(g_low_resp['g_fail'])
        if protocol.finite(g_low_resp.get('normalized_pure_slope')):
            low_slope = float(g_low_resp['normalized_pure_slope'])
    if low_g_fail is not None and g_low_pass <= low_g_fail <= g_high_fail:
        g_fail_est = low_g_fail
    else:
        g_fail_est = 0.5 * (g_low_pass + g_high_fail)
    norm_slope = max(low_slope, 1.0 / g_fail_est)

    return {
        'status': 'measured',
        'passes_contract': False,
        'passes_all_injected_corners': False,
        **protocol.radius_json(g_fail_est),
        'normalized_pure_slope': float(norm_slope),
        'amplitude': g_collapse_f,
        'collapse_classified_as_fails_spec': True,
        'collapse_exception_type': collapse_meta['collapse_exception_type'],
        'collapse_exception_message': collapse_meta['collapse_exception_message'],
        'collapse_bracket': {
            'g_low_pass': float(g_low_pass),
            'g_high_collapse': float(g_high_fail),
        },
        'collapse_bisection_iters': iters_run,
        'monotonicity_basis': 'finite_geometric_cascade_and_linear_regime_continuity',
        'linear_regime_checked': True,
        'min_probed_scale': float(cont_info['min_probed_scale']),
        'inversions_detected': 0,
        'linear_regime_margin_retention': float(cont_info['linear_regime_margin_retention']),
        'evaluated_points': [(float(g), bool(p)) for g, p in sorted(evaluated)],
        'reason': (
            f'4-guard verified electrical collapse at g={g_collapse_f:.6g} '
            f'recovered in [{g_low_pass:.6g}, {g_high_fail:.6g}]'
        ),
    }


def _merge_direct_response_with_collapses(
    c_bundle, baseline_obs, surviving_samples, surviving_amps, collapsed_results,
):
    """Merge surviving direct_response_metrics with 4-guard bisected collapse scenarios."""
    if not collapsed_results:
        return protocol.direct_response_metrics(c_bundle, baseline_obs, surviving_samples, surviving_amps)

    radii = []
    slopes = []
    per_scenario = {}
    if surviving_samples:
        base_resp = protocol.direct_response_metrics(c_bundle, baseline_obs, surviving_samples, surviving_amps)
        if base_resp.get('status') != 'measured':
            return base_resp
        radii.append(math.inf if base_resp.get('g_fail_infinite') else float(base_resp['g_fail']))
        slopes.append(float(base_resp['normalized_pure_slope']))
        per_scenario.update(base_resp.get('per_scenario', {}))
    else:
        base_resp = {'per_metric': {}, 'issues': c_bundle.get('issues', [])}

    first_meta = None
    collapse_brackets = {}
    for label, cres in collapsed_results.items():
        if cres.get('status') != 'measured' or not protocol.finite(cres.get('g_fail')):
            return {
                'status': 'fail_closed',
                'reason': cres.get('reason', 'Collapse bisection failed'),
                'g_fail': None,
                'g_fail_infinite': False,
                'normalized_pure_slope': None,
                'passes_all_injected_corners': False,
            }
        radii.append(float(cres['g_fail']))
        slopes.append(float(cres['normalized_pure_slope']))
        per_scenario[label] = {
            'status': 'measured',
            'passes_contract': False,
            'amplitude': cres['amplitude'],
            **protocol.radius_json(float(cres['g_fail'])),
            'normalized_pure_slope': float(cres['normalized_pure_slope']),
            'collapse_classified_as_fails_spec': True,
            'collapse_exception_type': cres['collapse_exception_type'],
            'collapse_bracket': dict(cres['collapse_bracket']),
        }
        collapse_brackets[label] = dict(cres['collapse_bracket'])
        if first_meta is None:
            first_meta = cres

    return {
        **base_resp,
        'status': 'measured',
        'reason': 'Direct response with 4-guard verified collapse bisection',
        'evaluation_mode': 'direct_physical_amplitude',
        **protocol.radius_json(min(radii)),
        'normalized_pure_slope': float(max(slopes)),
        'passes_all_injected_corners': False,
        'per_scenario': per_scenario,
        'collapse_classified_as_fails_spec': True,
        'collapse_exception_type': first_meta['collapse_exception_type'],
        'collapse_bracket': (
            dict(first_meta['collapse_bracket'])
            if len(collapse_brackets) == 1 else collapse_brackets
        ),
    }


def _dir_has_ngspice_evidence(output_dir) -> bool:
    """Return True iff `output_dir` contains evidence that ngspice / native driver actually executed."""
    if output_dir is None:
        return False
    out = Path(output_dir)
    if not out.is_dir():
        return False
    if (out / 'protocol_metrics.json').is_file() or (out / 'native-driver.log').is_file():
        return True
    if (out / 'solver-attempts.json').is_file():
        return True
    for pat in ('attempts.jsonl', '*.raw', '*.dat'):
        if next(out.rglob(pat), None) is not None:
            return True
    return False


def _normalize_solver_receipt_data(data, *, source_path=None):
    """Parse complete immutable provenance `records` from a solver receipt dict (NEVER falls back to `by_key`)."""
    if not isinstance(data, dict):
        raise SolverReceiptError(f'Corrupted solver receipt (expected JSON object): {source_path}')
    raw_records = data.get('records')
    raw_by_key = data.get('by_key')
    if raw_records is not None and not isinstance(raw_records, list):
        raise SolverReceiptError(f'Corrupted solver receipt (`records` must be a list): {source_path}')
    if raw_by_key is not None and not isinstance(raw_by_key, dict):
        raise SolverReceiptError(f'Corrupted solver receipt (`by_key` must be a dict): {source_path}')
    if not raw_records:
        raise SolverReceiptError(f'Empty solver receipt (empty_receipt_records): {source_path}')

    normalized = []

    def _add_entry(
        corner_val, deck_stem_val, solver_val, fallback_val, degraded_gmin_val,
        returncode_val, loser_solver=None, valid_output_val=None,
        dynamic_gmin_val=None, clean_dynamic_gmin_val=None, is_timeout=False,
        hedged_val=None, elapsed_sec_val=None, pure_tran_homotopy_ok=False,
    ):
        solver_s = str(solver_val or '').strip().lower()
        if solver_s not in ('klu', 'sparse'):
            raise SolverReceiptError(f'Invalid solver {solver_val!r} in solver receipt: {source_path}')
        corner_u = str(corner_val or '').strip().upper()
        stem_s = str(deck_stem_val or '').strip()
        if not stem_s:
            raise SolverReceiptError(f'Missing deck_stem in solver receipt: {source_path}')
        key = f'{corner_u}:{stem_s}' if corner_u else stem_s
        loser_s = str(loser_solver or '').strip().lower() or None
        fallback_b = bool(fallback_val) or (loser_s == 'klu' and solver_s == 'sparse')
        degraded_b = bool(degraded_gmin_val)
        dyn_gmin_b = bool(dynamic_gmin_val) if dynamic_gmin_val is not None else degraded_b
        dyn_gmin_b = bool(dyn_gmin_b or degraded_b)
        clean_gmin_b = bool(
            clean_dynamic_gmin_val if clean_dynamic_gmin_val is not None else (dyn_gmin_b and not degraded_b)
        ) and dyn_gmin_b and not degraded_b
        rc_i = returncode_val if returncode_val is not None else 0
        valid_b = (rc_i == 0) if valid_output_val is None else bool(valid_output_val)
        elapsed_f = float(elapsed_sec_val) if protocol.finite(elapsed_sec_val) else None
        normalized.append({
            'key': key,
            'corner': corner_u,
            'deck_stem': stem_s,
            'solver': solver_s,
            'winning_solver': solver_s,
            'loser_solver': loser_s,
            'hedged': bool(hedged_val) if hedged_val is not None else False,
            'elapsed_sec': elapsed_f,
            'fallback_occurred': fallback_b,
            'degraded_gmin': degraded_b,
            'dynamic_gmin_used': dyn_gmin_b,
            'clean_dynamic_gmin_completed': clean_gmin_b,
            'pure_tran_homotopy_ok': bool(pure_tran_homotopy_ok),
            'returncode': rc_i,
            'valid_output': valid_b,
            'is_timeout': bool(is_timeout),
            'source': str(source_path or ''),
        })

    for rec in raw_records:
        if not isinstance(rec, dict):
            raise SolverReceiptError(f'Corrupted record entry in solver receipt: {source_path}')
        corner_val = rec.get('corner')
        deck_stem = rec.get('deck_stem')
        if not deck_stem and rec.get('deck'):
            deck_stem = Path(str(rec['deck'])).stem
        if not deck_stem and rec.get('key'):
            k_str = str(rec['key'])
            if ':' in k_str:
                c_part, deck_stem = k_str.split(':', 1)
                corner_val = corner_val or c_part
            else:
                deck_stem = k_str
        solver_val = rec.get('winning_solver') if rec.get('winning_solver') is not None else rec.get('solver')
        fallback_val = rec.get('fallback_occurred', rec.get('is_fallback', False))
        # Fail-closed default for legacy receipts omitting `degraded_gmin`: treat `dynamic_gmin_used` as degraded.
        # Option A receipts explicitly record `degraded_gmin=False` + `clean_dynamic_gmin_completed=True` for
        # clean converged `Note: Dynamic gmin stepping completed` with zero failure/fallback.
        if 'degraded_gmin' in rec:
            degraded_val = bool(rec['degraded_gmin'])
            dyn_gmin_val = bool(rec.get('dynamic_gmin_used', degraded_val)) or degraded_val
        else:
            dyn_gmin_val = bool(rec.get('dynamic_gmin_used', False))
            degraded_val = dyn_gmin_val
        clean_gmin_val = rec.get('clean_dynamic_gmin_completed')
        _add_entry(
            corner_val, deck_stem, solver_val, fallback_val, degraded_val,
            rec.get('returncode', 0), loser_solver=rec.get('loser_solver'),
            valid_output_val=rec.get('valid_output'),
            dynamic_gmin_val=dyn_gmin_val,
            clean_dynamic_gmin_val=clean_gmin_val,
            is_timeout=rec.get('is_timeout', False),
            hedged_val=rec.get('hedged'),
            elapsed_sec_val=rec.get('elapsed_sec'),
            pure_tran_homotopy_ok=bool(rec.get('pure_tran_homotopy_ok', False)),
        )

    if not normalized:
        raise SolverReceiptError(f'Empty solver receipt (empty_receipt_records): {source_path}')

    return {
        'schema': data.get('schema', 'alb-solver-receipt-v1'),
        'path': str(source_path) if source_path is not None else '',
        'records': normalized,
        'by_key': dict(raw_by_key) if isinstance(raw_by_key, dict) else {},
    }


def _parse_solver_receipt_strict(receipt_path, *, require_present=True, output_dir=None):
    """Strictly read and validate a solver receipt file; fail closed on missing/empty/corrupted."""
    if isinstance(receipt_path, dict):
        return _normalize_solver_receipt_data(receipt_path, source_path=receipt_path.get('path'))
    if receipt_path is None:
        if require_present or _dir_has_ngspice_evidence(output_dir):
            raise SolverReceiptError('Missing solver receipt path when receipt tracking is active')
        return None
    p = Path(receipt_path)
    if not p.is_file():
        if require_present or _dir_has_ngspice_evidence(output_dir):
            raise SolverReceiptError(f'Missing solver receipt (fail-closed): {p}')
        return None
    try:
        raw_text = p.read_text(encoding='utf-8')
    except OSError as exc:
        raise SolverReceiptError(f'Unreadable solver receipt {p}: {exc}') from exc
    if not raw_text.strip():
        raise SolverReceiptError(f'Empty solver receipt (fail-closed): {p}')
    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise SolverReceiptError(f'Corrupted JSON in solver receipt {p}: {exc}') from exc
    return _normalize_solver_receipt_data(data, source_path=p)


def _summarize_provenance_records(records):
    """Aggregate normalized provenance records conservatively ('sparse' ALWAYS dominates 'klu')."""
    summary = {}
    solvers_by_key = {}
    fallback_keys = set()
    degraded_gmin_keys = set()
    for rec in records:
        key = rec['key']
        solver = rec['solver']
        solvers_by_key.setdefault(key, set()).add(solver)
        if rec.get('fallback_occurred'):
            fallback_keys.add(key)
        if solver == 'klu' and rec.get('degraded_gmin') and not (
            rec.get('pure_tran_homotopy_ok')
            and rec.get('returncode', 0) == 0
            and rec.get('valid_output') is not False
        ):
            degraded_gmin_keys.add(key)
        # Sparse or fallback dominates KLU (NEVER last-writer-wins)
        if summary.get(key) == 'sparse' or solver == 'sparse' or rec.get('fallback_occurred'):
            summary[key] = 'sparse'
        else:
            summary[key] = solver
    return summary, solvers_by_key, fallback_keys, degraded_gmin_keys


class _CornerSolverEpoch:
    """Atomic per-corner solver-pin + SB baseline epoch state machine."""

    def __init__(self, corner_name: str):
        self.corner_name = str(corner_name)
        self.epoch: int = 0
        self.recomputing: bool = False
        self.pinned_solvers: dict[str, str] = {}
        self.pin_map_path: Path | None = None
        self.nominal_baseline: dict | None = None
        self.sb_receipt: dict | None = None
        self.sb_solver_summary: dict[str, str] = {}
        self.has_active_provenance: bool = False
        self.re_eval_count: int = 0
        self.last_error: str | None = None


_PARITY_IDENTITY_FAIL_REASONS = frozenset({
    'mismatched_corner_or_deck',
    'variant_corner_mismatch',
    'sb_corner_mismatch',
    'missing_expected_execution_key',
})


def _raise_fail_closed_parity(corner_name, parity):
    reason = parity.get('reason') or 'solver_provenance_failed'
    if reason in _PARITY_IDENTITY_FAIL_REASONS:
        raise SolverParityError(f'Solver identity mismatch on {corner_name}: {reason}')
    raise SolverReceiptError(f'Solver provenance check failed on {corner_name}: {reason}')


def verify_solver_parity(
    sb_provenance,
    variant_provenance,
    corner_epoch,
    *,
    start_epoch=None,
    corner_name=None,
    require_provenance=False,
    zero_identity_failed=False,
    allow_variant_subset=False,
    expected_keys=None,
    partial_failure=False,
):
    """Mandatory pre-response solver parity gate executed BEFORE any observation enters scoring/bisection.

    Determines executed solvers STRICTLY from actual executed `records` in BOTH `sb_provenance` and
    `variant_provenance` — NEVER substitutes `pinned_solvers` config for SB execution evidence.
    Rejects (`ok=False` + explicit `reason`):
      - stale `start_epoch != current_epoch`,
      - missing or empty SB `records` or variant `records`,
      - ANY invalid SB/passing-variant record; partial_failure permits only non-timeout
        rc=1 variant records to prove solver parity before independent collapse classification,
      - ANY expected `(corner, deck_stem)` missing from records OR mismatched corner/deck identity
        between variant and SB,
      - ANY solver mismatch between actual SB executed solver and actual variant executed solver
        (even if `pinned_solvers` claims Sparse while SB actually executed KLU),
      - ANY mixed solvers within variant or within SB, or KLU degraded dynamic-gmin.
    """
    if isinstance(corner_epoch, _CornerSolverEpoch):
        current_epoch = int(corner_epoch.epoch)
        if sb_provenance is None:
            sb_provenance = corner_epoch.sb_receipt
    elif isinstance(corner_epoch, dict):
        current_epoch = int(corner_epoch.get('epoch', 0))
    else:
        current_epoch = int(corner_epoch)

    if start_epoch is not None and int(start_epoch) != current_epoch:
        return {
            'ok': False,
            'reason': 'stale_epoch',
            'stale_epoch': True,
            'needs_reeval': False,
            'needs_retry': True,
            'keys_to_sparse': [],
            'mismatched_keys': [],
            'fail_closed': False,
            'current_epoch': current_epoch,
            'start_epoch': int(start_epoch),
        }

    def _fail_closed(reason_str, **extra):
        return {
            'ok': False,
            'reason': reason_str,
            'stale_epoch': False,
            'needs_reeval': False,
            'needs_retry': False,
            'keys_to_sparse': [],
            'mismatched_keys': [],
            'fail_closed': True,
            'current_epoch': current_epoch,
            'start_epoch': start_epoch,
            **extra,
        }

    # Preserve per-invocation receipt boundaries: NEVER merge records across distinct variant
    # invocations before checking key coverage & solver parity against SB!
    if isinstance(variant_provenance, (list, tuple)):
        if not variant_provenance:
            return _fail_closed('empty_variant_provenance')
        all_keys_to_sparse = set()
        all_mismatched = set()
        first_reason = None
        any_needs_reeval = False
        any_needs_retry = False
        combined_var_summary = {}
        solvers_across_invocations = {}
        last_sb_summary = {}
        for inv_item in variant_provenance:
            inv_p = verify_solver_parity(
                sb_provenance,
                inv_item,
                corner_epoch,
                start_epoch=start_epoch,
                corner_name=corner_name,
                require_provenance=require_provenance,
                zero_identity_failed=zero_identity_failed,
                allow_variant_subset=allow_variant_subset,
                expected_keys=expected_keys,
                partial_failure=partial_failure,
            )
            if inv_p.get('fail_closed'):
                return inv_p
            if inv_p.get('stale_epoch'):
                return inv_p
            if inv_p.get('needs_reeval'):
                any_needs_reeval = True
                all_keys_to_sparse.update(inv_p.get('keys_to_sparse') or ())
                first_reason = first_reason or inv_p.get('reason')
            if inv_p.get('needs_retry'):
                any_needs_retry = True
                all_mismatched.update(inv_p.get('mismatched_keys') or ())
                first_reason = first_reason or inv_p.get('reason')
            if isinstance(inv_p.get('sb_solver_summary'), dict):
                last_sb_summary = inv_p['sb_solver_summary']
            for k_v, s_v in (inv_p.get('variant_solver_summary') or {}).items():
                solvers_across_invocations.setdefault(k_v, set()).add(s_v)
                if combined_var_summary.get(k_v) == 'sparse' or s_v == 'sparse':
                    combined_var_summary[k_v] = 'sparse'
                else:
                    combined_var_summary[k_v] = s_v
        for k_v, sset in solvers_across_invocations.items():
            if len(sset) > 1:
                any_needs_reeval = True
                all_keys_to_sparse.add(k_v)
                first_reason = first_reason or 'mixed_solver_within_variant'
        if all_keys_to_sparse:
            return {
                'ok': False,
                'reason': first_reason or 'klu_to_sparse_fallback',
                'stale_epoch': False,
                'needs_reeval': True,
                'needs_retry': True,
                'keys_to_sparse': sorted(all_keys_to_sparse),
                'mismatched_keys': sorted(all_mismatched),
                'fail_closed': False,
                'current_epoch': current_epoch,
                'start_epoch': start_epoch,
            }
        if any_needs_retry or all_mismatched:
            return {
                'ok': False,
                'reason': first_reason or 'variant_klu_vs_sb_sparse',
                'stale_epoch': False,
                'needs_reeval': any_needs_reeval,
                'needs_retry': True,
                'keys_to_sparse': [],
                'mismatched_keys': sorted(all_mismatched),
                'fail_closed': False,
                'current_epoch': current_epoch,
                'start_epoch': start_epoch,
            }
        return {
            'ok': True,
            'reason': 'solver_parity_verified',
            'stale_epoch': False,
            'needs_reeval': False,
            'needs_retry': False,
            'keys_to_sparse': [],
            'mismatched_keys': [],
            'fail_closed': False,
            'current_epoch': current_epoch,
            'start_epoch': start_epoch,
            'variant_solver_summary': combined_var_summary,
            'sb_solver_summary': last_sb_summary,
        }

    def _collect_records(prov):
        if prov is None:
            return [], False, None
        if isinstance(prov, (str, os.PathLike)):
            p = Path(prov)
            if p.is_file():
                try:
                    raw_text = p.read_text(encoding='utf-8')
                    if raw_text.strip():
                        raw_obj = json.loads(raw_text)
                        if isinstance(raw_obj, dict):
                            raw_recs = raw_obj.get('records')
                            raw_by_key = raw_obj.get('by_key')
                            if (raw_recs is None or (isinstance(raw_recs, list) and len(raw_recs) == 0)) and isinstance(raw_by_key, dict) and raw_by_key:
                                return [], True, 'empty_receipt_records'
                except (OSError, ValueError):
                    pass
            parsed = _parse_solver_receipt_strict(prov, require_present=True)
            return list(parsed['records']), True, None
        if isinstance(prov, dict):
            raw_recs = prov.get('records')
            raw_by_key = prov.get('by_key')
            if raw_recs is not None and not isinstance(raw_recs, list):
                raise SolverReceiptError('Corrupted solver receipt (`records` must be a list)')
            if raw_by_key is not None and not isinstance(raw_by_key, dict):
                raise SolverReceiptError('Corrupted solver receipt (`by_key` must be a dict)')
            if not raw_recs:
                if raw_by_key:
                    return [], True, 'empty_receipt_records'
                return [], True, None
            if (
                raw_recs
                and all(
                    isinstance(r, dict)
                    and 'solver' in r
                    and 'key' in r
                    and 'returncode' in r
                    and 'valid_output' in r
                    for r in raw_recs
                )
            ):
                return list(raw_recs), True, None
            parsed = _normalize_solver_receipt_data(prov)
            return list(parsed['records']), True, None
        if isinstance(prov, (list, tuple)):
            if not prov:
                return [], True, None
            out_recs = []
            for item in prov:
                recs, _, empty_reason = _collect_records(item)
                if empty_reason is not None:
                    return [], True, empty_reason
                out_recs.extend(recs)
            return out_recs, True, None
        raise SolverReceiptError(f'Unsupported provenance object type: {type(prov).__name__}')

    sb_records, sb_provided, sb_empty_reason = _collect_records(sb_provenance)
    var_records, var_provided, var_empty_reason = _collect_records(variant_provenance)

    if sb_empty_reason is not None:
        return _fail_closed(sb_empty_reason)
    if var_empty_reason is not None:
        return _fail_closed(var_empty_reason)
    if sb_provided and not sb_records:
        return _fail_closed('empty_sb_provenance')
    if var_provided and not var_records:
        return _fail_closed('empty_variant_provenance')
    if not sb_records and not var_records:
        if require_provenance:
            return _fail_closed('missing_variant_provenance')
        return {
            'ok': True,
            'reason': 'solver_parity_verified',
            'stale_epoch': False,
            'needs_reeval': False,
            'needs_retry': False,
            'keys_to_sparse': [],
            'mismatched_keys': [],
            'fail_closed': False,
            'current_epoch': current_epoch,
            'start_epoch': start_epoch,
            'variant_solver_summary': {},
            'sb_solver_summary': {},
        }
    if not sb_records:
        return _fail_closed('missing_sb_provenance')
    if not var_records:
        return _fail_closed('missing_variant_provenance')

    # SB and passing variants remain strict. Exception-only rc=1 records may
    # establish solver identity, but MUST still pass the independent collapse guards.
    for rec in sb_records:
        rc = rec.get('returncode', 0)
        if rec.get('is_timeout') or isinstance(rc, bool) or not isinstance(rc, int) or rc != 0:
            return _fail_closed('sb_record_nonzero_returncode', failed_key=rec.get('key'), returncode=rc)
        if rec.get('valid_output') is False:
            return _fail_closed('sb_record_invalid_output', failed_key=rec.get('key'))
    for rec in var_records:
        rc = rec.get('returncode', 0)
        measurement_candidate = partial_failure is True and rc == 1 and not rec.get('is_timeout')
        if (rec.get('is_timeout') or isinstance(rc, bool) or not isinstance(rc, int)
                or (rc != 0 and not measurement_candidate)):
            return _fail_closed('variant_record_nonzero_returncode', failed_key=rec.get('key'), returncode=rc)
        if rec.get('valid_output') is False and not measurement_candidate:
            return _fail_closed('variant_record_invalid_output', failed_key=rec.get('key'))

    corner_u = str(corner_name or '').strip().upper()
    if corner_u:
        for rec in var_records:
            rc_corner = str(rec.get('corner') or '').strip().upper()
            if rc_corner and rc_corner != corner_u:
                return _fail_closed('variant_corner_mismatch', expected_corner=corner_u, actual_corner=rc_corner)
        for rec in sb_records:
            rc_corner = str(rec.get('corner') or '').strip().upper()
            if rc_corner and rc_corner != corner_u:
                return _fail_closed('sb_corner_mismatch', expected_corner=corner_u, actual_corner=rc_corner)

    # Executed solvers STRICTLY from actual records — NEVER substitute pinned_solvers config!
    actual_sb_solvers, sb_solvers_by_key, _sb_fb_keys, sb_degraded_keys = _summarize_provenance_records(sb_records)
    var_summary, var_solvers_by_key, var_fallback_keys, var_degraded_keys = _summarize_provenance_records(var_records)

    if expected_keys is not None:
        exp_set = {str(k) for k in expected_keys}
        missing_sb = sorted(exp_set - set(actual_sb_solvers))
        missing_var = sorted(exp_set - set(var_summary))
        if missing_sb or missing_var:
            return _fail_closed(
                'missing_expected_execution_key',
                missing_from_sb=missing_sb,
                missing_from_variant=missing_var,
            )

    sb_keys = set(actual_sb_solvers)
    var_keys = set(var_summary)
    extra_in_var = sorted(var_keys - sb_keys)
    missing_from_var = [] if allow_variant_subset else sorted(sb_keys - var_keys)
    if extra_in_var or missing_from_var:
        return _fail_closed(
            'mismatched_corner_or_deck',
            missing_from_sb=extra_in_var,
            missing_from_variant=missing_from_var,
        )

    keys_to_sparse = set()
    mismatched_keys = set()
    reason = None

    # 0. Mixed solvers for the same key within SB itself -> require clean pure-Sparse SB re-eval
    for key, sset in sb_solvers_by_key.items():
        if len(sset) > 1:
            keys_to_sparse.add(key)
            reason = reason or 'mixed_solver_within_sb'

    # 1. Inspect EVERY variant record strictly against actual SB executed solver
    for rec in var_records:
        key = rec['key']
        v_solver = rec['solver']
        sb_solver = actual_sb_solvers.get(key)
        if rec.get('fallback_occurred') and sb_solver != 'sparse':
            keys_to_sparse.add(key)
            reason = reason or 'klu_to_sparse_fallback'
        elif v_solver == 'sparse' and sb_solver == 'klu':
            keys_to_sparse.add(key)
            reason = reason or 'klu_to_sparse_fallback'
        elif v_solver == 'klu' and sb_solver == 'sparse':
            mismatched_keys.add(key)
            reason = reason or 'variant_klu_vs_sb_sparse'

    # 2. Mixed solvers for the same key across variant records (e.g. +X Sparse, -X KLU)
    for key, sset in var_solvers_by_key.items():
        if len(sset) > 1:
            keys_to_sparse.add(key)
            reason = reason or 'mixed_solver_within_variant'

    # 3. Degraded OP homotopy (`Dynamic gmin stepping failed`, `True gmin`, `Source stepping`,
    #    `Pseudo-transient`, or incomplete dynamic gmin) on KLU in EITHER variant OR SB ALWAYS
    #    escalates to Sparse + SB re-eval. Clean converged `Note: Dynamic gmin stepping completed`
    #    (degraded_gmin=False) stays on KLU when sb == variant == klu AND zero_identity_failed=False;
    #    if zero_identity_failed=True, ANY dynamic_gmin_used on KLU immediately escalates to Sparse!
    for key in sorted(var_degraded_keys):
        if actual_sb_solvers.get(key) != 'sparse':
            keys_to_sparse.add(key)
            reason = reason or ('klu_dynamic_gmin_zero_identity' if zero_identity_failed else 'klu_dynamic_gmin_degraded')
    for key in sorted(sb_degraded_keys):
        if corner_u and ':' in key and key.split(':', 1)[0].upper() != corner_u:
            continue
        if actual_sb_solvers.get(key) != 'sparse':
            keys_to_sparse.add(key)
            reason = reason or ('klu_dynamic_gmin_zero_identity' if zero_identity_failed else 'klu_dynamic_gmin_degraded')
    if zero_identity_failed:
        for rec in list(var_records) + list(sb_records):
            key = rec['key']
            if corner_u and ':' in key and key.split(':', 1)[0].upper() != corner_u:
                continue
            if rec['solver'] == 'klu' and rec.get('dynamic_gmin_used') and actual_sb_solvers.get(key) != 'sparse':
                keys_to_sparse.add(key)
                reason = reason or 'klu_dynamic_gmin_zero_identity'

    # 4. Any fallback recorded on variant for a key whose actual SB execution is not Sparse
    for key in sorted(var_fallback_keys):
        if actual_sb_solvers.get(key) != 'sparse':
            keys_to_sparse.add(key)
            reason = reason or 'klu_to_sparse_fallback'

    if keys_to_sparse:
        return {
            'ok': False,
            'reason': reason or 'klu_to_sparse_fallback',
            'stale_epoch': False,
            'needs_reeval': True,
            'needs_retry': True,
            'keys_to_sparse': sorted(keys_to_sparse),
            'mismatched_keys': sorted(mismatched_keys),
            'fail_closed': False,
            'current_epoch': current_epoch,
            'start_epoch': start_epoch,
        }
    if mismatched_keys:
        return {
            'ok': False,
            'reason': reason or 'variant_klu_vs_sb_sparse',
            'stale_epoch': False,
            'needs_reeval': False,
            'needs_retry': True,
            'keys_to_sparse': [],
            'mismatched_keys': sorted(mismatched_keys),
            'fail_closed': False,
            'current_epoch': current_epoch,
            'start_epoch': start_epoch,
        }
    return {
        'ok': True,
        'reason': 'solver_parity_verified',
        'stale_epoch': False,
        'needs_reeval': False,
        'needs_retry': False,
        'keys_to_sparse': [],
        'mismatched_keys': [],
        'fail_closed': False,
        'current_epoch': current_epoch,
        'start_epoch': start_epoch,
        'variant_solver_summary': var_summary,
        'sb_solver_summary': actual_sb_solvers,
    }


MAX_SOLVER_PARITY_RETRIES = 4


class UNBCSMState:
    """Unified Nominal Baseline Capture State Machine (UNBCSM).

    Coordinates:
      - Shared nominal baselines + per-(corner, deck) solver receipt & pin map + adb25 session cache.
      - Prospective per-corner solver epochs with receipt-verified nominal barriers,
        unique immutable per-invocation solver receipts, complete `records` inspection, and
        mandatory `verify_solver_parity` pre-response gating across all Stage-2 stress channels
        (fail-closed on exhausted retries or missing/corrupted receipts).
    """

    def __init__(self, out, corners, *, shared_runner=None, sim_timeout_sec=None, max_sb_re_evals=4):
        self.out = Path(out)
        self.corners = tuple(corners)
        self.shared_runner = shared_runner
        self.sim_timeout_sec = sim_timeout_sec
        self.max_sb_re_evals = max(1, int(max_sb_re_evals))
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._corner_epochs = {c.name: _CornerSolverEpoch(c.name) for c in self.corners}
        self._epoch_cancels = {}
        self._epoch_triggers = {}
        self._epoch_jobs = {}
        self._reeval_local = threading.local()
        self.nominal_baselines = {}
        self.solver_pin_map = {}
        self.sb_receipts = {}
        self.sb_re_eval_count = {}
        self.peer_solver_re_evals = []
        self.pin_map_path = self.out / 'shared-baselines' / 'pinned-solver-map.json'
        self.adb25_cache_dir = self.out / 'adb25-session-cache'

    def _get_corner_state_locked(self, corner_name: str) -> _CornerSolverEpoch:
        cname = str(corner_name)
        st = self._corner_epochs.get(cname)
        if st is None:
            st = _CornerSolverEpoch(cname)
            st.pinned_solvers = dict(self.solver_pin_map)
            self._corner_epochs[cname] = st
        return st

    def _write_pin_map_atomic(self, path: Path, pin_map: dict[str, str]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
        tmp.write_text(json.dumps(pin_map, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.replace(tmp, path)
        return path

    def _persist_pin_map_locked(self):
        self._write_pin_map_atomic(self.pin_map_path, self.solver_pin_map)

    def _persist_corner_epoch_pin_map_locked(self, state: _CornerSolverEpoch) -> Path | None:
        if not state.pinned_solvers:
            return None
        ep_path = self.out / 'shared-baselines' / f'pinned-solver-map-{state.corner_name}-epoch-{state.epoch}.json'
        self._write_pin_map_atomic(ep_path, state.pinned_solvers)
        state.pin_map_path = ep_path
        return ep_path

    def allocate_receipt_path(self, base_dir, *, tag='run') -> Path:
        """Allocate a UNIQUE immutable solver receipt path for a single baseline/variant invocation."""
        safe_tag = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(tag or 'run')).strip('_') or 'run'
        return Path(base_dir) / f'alb-solver-receipt-{safe_tag}-{uuid.uuid4().hex[:12]}.json'

    def corner_epoch(self, corner_name: str) -> int:
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            return st.epoch

    def epoch_cancel_event(self, corner_name, epoch):
        with self._cond:
            event = self._epoch_cancels.setdefault((corner_name, epoch), threading.Event())
            st = self._get_corner_state_locked(corner_name)
            if st.epoch != epoch or st.last_error:
                event.set()
            return event

    def check_receipt_parity(self, corner_name, receipt_paths, *, start_epoch=None,
                             output_dirs=None, allow_variant_subset=False):
        """Nonblocking worker check: never wait for SB while holding a simulation slot."""
        receipts = self._parse_variant_receipt_groups(corner_name, receipt_paths, output_dirs=output_dirs)
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            if st.last_error:
                raise SolverParityError(f'SB re-evaluation failed on {corner_name}: {st.last_error}')
            parity = verify_solver_parity(
                st.sb_receipt, receipts or None, st, start_epoch=st.epoch,
                corner_name=corner_name, require_provenance=st.has_active_provenance,
                allow_variant_subset=allow_variant_subset,
            )
            if parity['fail_closed']:
                _raise_fail_closed_parity(corner_name, parity)
            if start_epoch is not None and start_epoch != st.epoch:
                return verify_solver_parity(
                    st.sb_receipt, receipts or None, st, start_epoch=start_epoch,
                    corner_name=corner_name, allow_variant_subset=allow_variant_subset,
                )
            return parity

    def request_epoch_preemption(self, corner_name, epoch, *, trigger_receipt):
        """Save verified evidence before cancelling all variant families on this epoch."""
        with self._cond:
            parity = self.check_receipt_parity(
                corner_name, [trigger_receipt], start_epoch=epoch, allow_variant_subset=True,
            )
            pending = {key for (name, _), job in self._epoch_jobs.items()
                       if name == corner_name and not job['done'] for key in job['sparse_keys']}
            if parity['needs_reeval'] and set(parity['keys_to_sparse']) - pending:
                evidence = _parse_solver_receipt_strict(trigger_receipt, require_present=True)
                self._epoch_triggers.setdefault((corner_name, epoch), []).append(evidence)
                self.epoch_cancel_event(corner_name, epoch).set()
                self._cond.notify_all()

    def reconcile_preempted_epoch(self, corner, epoch, *, re_eval_sb_fn):
        """Publish a retry epoch without waiting; SB runs outside the caller's slot."""
        with self._cond:
            st = self._get_corner_state_locked(corner.name)
            if st.last_error:
                raise SolverParityError(f'SB re-evaluation failed on {corner.name}: {st.last_error}')
            if st.epoch != epoch:
                return
            triggers = list(self._epoch_triggers.get((corner.name, epoch), ()))
        if not triggers or re_eval_sb_fn is None:
            raise SolverParityError(f'Preempted epoch {corner.name}:{epoch} has no SB reconciliation evidence/callback')
        self.reconcile_variant_receipt(
            corner, triggers, start_epoch=epoch, re_eval_sb_fn=re_eval_sb_fn,
            allow_variant_subset=True, background=True,
        )

    def snapshot_corner(self, corner_name: str) -> dict:
        """Atomically capture `(epoch, nominal, pinned_solvers, sb_receipt, pin_map_path)` for `corner_name`."""
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            if st.last_error:
                raise SolverParityError(f'SB re-evaluation failed on {corner_name}: {st.last_error}')
            pin_path = st.pin_map_path
            if pin_path is None and st.pinned_solvers:
                pin_path = self._persist_corner_epoch_pin_map_locked(st)
            elif pin_path is None and self.solver_pin_map:
                if not self.pin_map_path.is_file():
                    self._persist_pin_map_locked()
                pin_path = self.pin_map_path
            pending = any(not job['done'] for (name, _), job in self._epoch_jobs.items()
                          if name == corner_name)
            nom = None if pending else st.nominal_baseline
            return {
                'corner': st.corner_name,
                'epoch': st.epoch,
                'nominal': dict(nom) if isinstance(nom, dict) else nom,
                'pinned_solvers': dict(st.pinned_solvers),
                'sb_solver_summary': dict(st.sb_solver_summary),
                'sb_receipt': st.sb_receipt,
                'pin_map_path': pin_path,
                'has_active_provenance': st.has_active_provenance,
            }

    def shared_tran_cache_path(self, corner_name, epoch):
        return self.out / 'shared-baselines' / f'{corner_name}-epoch-{epoch}-tran-cache'

    def env_for_run(self, *, receipt_path=None, corner_name=None, pin_map_path=None, seed_tran_cache=False):
        env = {'ALB_ADB25_SESSION_CACHE_DIR': str(self.adb25_cache_dir.resolve())}
        if self.sim_timeout_sec is not None:
            env['ALB_SIM_TIMEOUT_SEC'] = str(int(math.ceil(float(self.sim_timeout_sec))))
        with self._cond:
            job_context = getattr(self._reeval_local, 'context', None)
            if job_context is not None and (corner_name is None or corner_name == job_context[0]):
                cname, epoch, job_pins = job_context
                env['ALB_SOLVER_EPOCH'] = f'{cname}:reeval-{epoch}'
                pin_map_path = pin_map_path or job_pins
                env['ALB_SHARED_TRAN_CACHE'] = str(self.shared_tran_cache_path(cname, epoch).resolve())
            elif corner_name is not None:
                st = self._get_corner_state_locked(corner_name)
                env['ALB_SOLVER_EPOCH'] = f'{corner_name}:{st.epoch}'
                pin_map_path = pin_map_path or st.pin_map_path
                env['ALB_SHARED_TRAN_CACHE'] = str(self.shared_tran_cache_path(corner_name, st.epoch).resolve())
            if pin_map_path is None and self.solver_pin_map:
                if not self.pin_map_path.is_file():
                    self._persist_pin_map_locked()
                pin_map_path = self.pin_map_path
            if pin_map_path is not None:
                env['ALB_PINNED_SOLVER_MAP'] = str(Path(pin_map_path).resolve())
        if seed_tran_cache:
            env['ALB_SEED_SHARED_TRAN_CACHE'] = '1'
        if receipt_path is not None:
            env['ALB_SOLVER_RECEIPT_PATH'] = str(Path(receipt_path).resolve())
        return env

    def pin_keys_sparse(self, corner_name, keys):
        """Pin specific `(corner, bench)` execution keys to Sparse and persist the pin map."""
        key_list = sorted({str(k) for k in keys if k})
        if not key_list:
            return []
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            for k in key_list:
                self.solver_pin_map[k] = 'sparse'
            self._persist_pin_map_locked()
            st.pinned_solvers = dict(self.solver_pin_map)
            self._persist_corner_epoch_pin_map_locked(st)
            return key_list

    def record_sb_receipt(self, corner_name, receipt_path, *, output_dir=None, require_present=False):
        """Strictly parse SB receipt (full `records` + `by_key`), fail-closed on empty/corrupted/missing."""
        parsed = _parse_solver_receipt_strict(
            receipt_path, require_present=require_present, output_dir=output_dir,
        )
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            if parsed is None:
                self.sb_receipts[corner_name] = {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
                st.sb_receipt = None
                st.sb_solver_summary = {}
                return self.sb_receipts[corner_name]
            summary, _, _, _ = _summarize_provenance_records(parsed['records'])
            self.sb_receipts[corner_name] = parsed
            st.sb_receipt = parsed
            st.sb_solver_summary = dict(summary)
            st.has_active_provenance = True
            for k, v in summary.items():
                if self.solver_pin_map.get(k) == 'sparse':
                    continue
                self.solver_pin_map[k] = v
            if self.solver_pin_map:
                self._persist_pin_map_locked()
            st.pinned_solvers = dict(self.solver_pin_map)
            self._persist_corner_epoch_pin_map_locked(st)
            return parsed

    def wait_for_epoch_nominal(self, corner_name, target_epoch):
        """Return only a receipt-verified nominal for exactly the requested epoch.

        Prospective pins permit simulation, never consumption of observations.
        An error in ANY in-flight SB poisons the corner, including later epochs.
        """
        with self._cond:
            while True:
                st = self._get_corner_state_locked(corner_name)
                if st.last_error:
                    raise SolverParityError(f'SB re-evaluation failed on {corner_name}: {st.last_error}')
                cancelled = self._epoch_cancels.get((corner_name, target_epoch))
                if st.epoch != target_epoch or (cancelled is not None and cancelled.is_set()):
                    raise StaleEpochPreempted(f'Stale nominal epoch {corner_name}:{target_epoch}')
                jobs = [job for (name, epoch), job in self._epoch_jobs.items()
                        if name == corner_name and epoch <= target_epoch]
                if all(job['done'] for job in jobs):
                    val = st.nominal_baseline
                    return dict(val) if isinstance(val, dict) else val
                self._cond.wait()

    def get_nominal(self, corner_name):
        while True:
            target_epoch = self.corner_epoch(corner_name)
            try:
                return self.wait_for_epoch_nominal(corner_name, target_epoch)
            except StaleEpochPreempted:
                with self._cond:
                    st = self._get_corner_state_locked(corner_name)
                    if st.epoch == target_epoch and not st.last_error:
                        self._cond.wait()

    def set_nominal(self, corner_name, metrics):
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            copy = dict(metrics) if isinstance(metrics, dict) else metrics
            st.nominal_baseline = copy
            self.nominal_baselines[corner_name] = copy

    def _parse_variant_receipt_groups(self, corner_name, receipt_paths, *, output_dirs=None, require_present=None):
        """Parse per-invocation immutable variant receipts WITHOUT merging across invocations."""
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            active_prov = st.has_active_provenance
        if isinstance(receipt_paths, (str, os.PathLike, dict)):
            paths = [receipt_paths]
        elif receipt_paths is None:
            paths = []
        else:
            paths = list(receipt_paths)
        dirs = list(output_dirs) if output_dirs is not None else [None] * len(paths)
        if len(dirs) < len(paths):
            dirs.extend([None] * (len(paths) - len(dirs)))

        invocation_receipts = []
        for rpath, odir in zip(paths, dirs):
            must_exist = bool(require_present) if require_present is not None else (active_prov or _dir_has_ngspice_evidence(odir))
            parsed = _parse_solver_receipt_strict(rpath, require_present=must_exist, output_dir=odir)
            if parsed is not None:
                invocation_receipts.append(parsed)
        if not paths and (bool(require_present) or active_prov):
            # If caller explicitly provided output_dirs that ran ngspice without any receipt paths, fail closed.
            if any(_dir_has_ngspice_evidence(d) for d in dirs):
                raise SolverReceiptError(f'Missing solver receipt for executed corner {corner_name}')
        return invocation_receipts

    def _parse_variant_receipts(self, corner_name, receipt_paths, *, output_dirs=None, require_present=None):
        """Parse one or more immutable per-invocation variant receipts; fail-closed if missing/corrupt."""
        groups = self._parse_variant_receipt_groups(
            corner_name, receipt_paths, output_dirs=output_dirs, require_present=require_present,
        )
        all_records = []
        for parsed in groups:
            all_records.extend(parsed['records'])
        return all_records

    def reconcile_variant_receipt(
        self,
        corner,
        receipt_path,
        *,
        re_eval_sb_fn,
        zero_identity_failed=False,
        start_epoch=None,
        output_dirs=None,
        require_present=None,
        allow_variant_subset=False,
        expected_keys=None,
        background=False,
        partial_failure=False,
    ):
        """Publish immutable prospective pins, then verify SB behind an epoch barrier.

        Background mode lets the triggering family retry immediately. Only real
        verified SB receipts release nominal consumers; pins are not evidence.
        """
        corner_name = corner.name
        inv_receipts = self._parse_variant_receipt_groups(
            corner_name, receipt_path, output_dirs=output_dirs, require_present=require_present,
        )
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            if st.last_error:
                raise SolverParityError(f'SB re-evaluation failed on {corner_name}: {st.last_error}')

            # Check parity INDIVIDUALLY per invocation against the CURRENT published atomic epoch state!
            parity = verify_solver_parity(
                st.sb_receipt,
                inv_receipts if inv_receipts else None,
                st,
                start_epoch=start_epoch,
                corner_name=corner_name,
                require_provenance=st.has_active_provenance and bool(
                    receipt_path is not None or any(_dir_has_ngspice_evidence(d) for d in (output_dirs or ()))
                ),
                zero_identity_failed=zero_identity_failed,
                allow_variant_subset=allow_variant_subset,
                expected_keys=expected_keys,
                partial_failure=partial_failure,
            )
            if parity['fail_closed']:
                _raise_fail_closed_parity(corner_name, parity)
            if parity['ok']:
                return False
            if parity['stale_epoch']:
                # Another thread already published a newer epoch (e.g. Sparse SB)!
                # Check if our variant records STILL require upgrading any additional keys to Sparse;
                # if not, simply tell caller to discard stale-epoch results and retry under current epoch.
                cur_parity = verify_solver_parity(
                    st.sb_receipt,
                    inv_receipts if inv_receipts else None,
                    st,
                    start_epoch=st.epoch,
                    corner_name=corner_name,
                    require_provenance=False,
                    zero_identity_failed=zero_identity_failed,
                    allow_variant_subset=allow_variant_subset,
                    expected_keys=expected_keys,
                    partial_failure=partial_failure,
                )
                if cur_parity['fail_closed']:
                    _raise_fail_closed_parity(corner_name, cur_parity)
                if not cur_parity['needs_reeval']:
                    return True
                parity = cur_parity
            if not parity['needs_reeval']:
                # Variant ran KLU while SB is already Sparse -> caller must re-run under current Sparse pins!
                return True

            keys_to_sparse = list(parity['keys_to_sparse'])
            # Earlier pending SB jobs already cover these promotions. Their old
            # receipts remain evidence for key identity, not prospective parity.
            pending_keys = {key for (name, _), job in self._epoch_jobs.items()
                            if name == corner_name and not job['done'] for key in job['sparse_keys']}
            keys_to_sparse = [key for key in keys_to_sparse if key not in pending_keys]
            if not keys_to_sparse:
                return True
            reason = parity['reason']
            # First escalation promotes lightweight KLU siblings that used dynamic gmin in
            # SB; subsequent escalations coalesce remaining lightweight KLU keys. Heavy KLU
            # winners that already beat Sparse in the SB hedge (`hedged=True and
            # loser_solver=='sparse'`) or ran >= 120s on KLU are NEVER speculatively
            # promoted by unrelated sibling fallbacks (they still promote immediately if
            # that key itself falls back).
            heavy_klu_winners = {
                rec['key'] for rec in (st.sb_receipt or {}).get('records', ())
                if rec.get('solver') == 'klu' and (
                    (rec.get('hedged') is True and rec.get('loser_solver') == 'sparse')
                    or (rec.get('elapsed_sec') is not None and float(rec['elapsed_sec']) >= 120.0)
                )
            }
            dynamic_keys = {
                rec['key'] for rec in (st.sb_receipt or {}).get('records', ())
                if rec.get('solver') == 'klu' and rec.get('dynamic_gmin_used') is True
                and rec['key'] not in heavy_klu_winners
            }
            corner_prefix = f'{corner_name}:'
            existing_set = set(keys_to_sparse)
            for k_pin, v_pin in sorted(st.pinned_solvers.items()):
                if (k_pin.startswith(corner_prefix) and v_pin == 'klu' and k_pin not in existing_set
                        and k_pin not in heavy_klu_winners
                        and (st.re_eval_count >= 1 or k_pin in dynamic_keys)):
                    keys_to_sparse.append(k_pin)
                    existing_set.add(k_pin)
            if st.re_eval_count >= self.max_sb_re_evals:
                exc = SolverParityError(
                    f'Solver parity exhausted after {st.re_eval_count} SB re-evaluations on {corner_name} '
                    f'(unresolved keys={keys_to_sparse}, reason={reason})'
                )
                self._fail_epoch_reeval(corner_name, {}, exc)
                raise exc

            # Reserve and publish the epoch under the lock; never pre-create the output directory.
            reeval_idx = st.re_eval_count + 1
            new_sb_dir = self.out / 'shared-baselines' / f'{corner_name}-sparse-reeval-{reeval_idx}'
            if new_sb_dir.exists():
                new_sb_dir = self.out / 'shared-baselines' / f'{corner_name}-sparse-reeval-{reeval_idx}-{uuid.uuid4().hex[:6]}'
            control_dir = new_sb_dir.parent / f'{new_sb_dir.name}-control'
            new_sb_receipt = self.allocate_receipt_path(control_dir, tag=f'sb-reeval-{reeval_idx}')
            candidate_pins = dict(self.solver_pin_map)
            for k in keys_to_sparse:
                candidate_pins[k] = 'sparse'
            # Finish all fallible file writes before exposing the prospective
            # state. A write error must never leave new pins paired with old nominal.
            try:
                private_pin_path = self._write_pin_map_atomic(
                    control_dir / 'reeval-pinned-solver-map.json', candidate_pins,
                )
                self._write_pin_map_atomic(self.pin_map_path, candidate_pins)
            except BaseException as exc:
                self._fail_epoch_reeval(corner_name, {}, exc)
                raise
            self.epoch_cancel_event(corner_name, st.epoch).set()
            st.epoch += 1
            target_epoch = st.epoch
            st.re_eval_count = reeval_idx
            st.pinned_solvers = candidate_pins
            st.pin_map_path = private_pin_path
            self.solver_pin_map.update(candidate_pins)
            st.recomputing = True
            job = {'done': False, 'sparse_keys': {k for k, v in candidate_pins.items()
                                               if k.startswith(corner_name + ':') and v == 'sparse'}}
            self._epoch_jobs[(corner_name, target_epoch)] = job
            self._cond.notify_all()

        def execute():
            previous = getattr(self._reeval_local, 'context', None)
            self._reeval_local.context = (corner_name, target_epoch, private_pin_path)
            try:
                self._execute_epoch_reeval(
                    corner, target_epoch, job, re_eval_sb_fn, new_sb_dir, new_sb_receipt,
                    candidate_pins, keys_to_sparse, reason, reeval_idx,
                )
            finally:
                self._reeval_local.context = previous

        if background:
            def execute_background():
                try:
                    execute()
                except BaseException:
                    # _execute_epoch_reeval latches the error and wakes every waiter.
                    pass
            try:
                job['thread'] = start_context_thread(
                    execute_background, name=f'sb-{corner_name}-{target_epoch}',
                    on_error=lambda exc: self._fail_epoch_reeval(corner_name, job, exc),
                )
            except BaseException as exc:
                self._fail_epoch_reeval(corner_name, job, exc)
                raise
        else:
            execute()
        return True

    def _fail_epoch_reeval(self, corner_name, job, exc):
        with self._cond:
            try:
                st = self._get_corner_state_locked(corner_name)
                st.last_error = str(exc) or type(exc).__name__
                job['done'] = True
                st.recomputing = any(not j['done'] for (name, _), j in self._epoch_jobs.items()
                                     if name == corner_name)
                for (name, _), event in self._epoch_cancels.items():
                    if name == corner_name:
                        event.set()
            finally:
                self._cond.notify_all()

    def _execute_epoch_reeval(self, corner, target_epoch, job, re_eval_sb_fn,
                             new_sb_dir, new_sb_receipt, candidate_pins,
                             keys_to_sparse, reason, reeval_idx):
        corner_name = corner.name
        # No variant cancellation or live-receipt observer can kill the shared baseline.
        try:
            if self.shared_runner is not None and hasattr(self.shared_runner, 'invalidate'):
                self.shared_runner.invalidate(corner_name)
            with epoch_cancel_scope(None), subprocess_poll_scope(None):
                new_sb = re_eval_sb_fn(corner, new_sb_dir, new_sb_receipt)
            # MANDATORY real execution receipt from SB re-eval — NEVER fabricate synthetic Sparse records!
            parsed_new_sb = _parse_solver_receipt_strict(
                new_sb_receipt, require_present=True, output_dir=new_sb_dir,
            )
            for rec in parsed_new_sb['records']:
                rc = rec.get('returncode', 0)
                if isinstance(rc, bool) or not isinstance(rc, int) or rc != 0:
                    raise SolverReceiptError(
                        f'SB re-evaluation receipt on {corner_name} recorded non-zero returncode={rc} for {rec.get("key")}'
                    )
                if rec.get('valid_output') is False:
                    raise SolverReceiptError(
                        f'SB re-evaluation receipt on {corner_name} recorded valid_output=False for {rec.get("key")}'
                    )
            sb_sum, sb_solvers_by_key, _, _ = _summarize_provenance_records(parsed_new_sb['records'])
            for k in job['sparse_keys']:
                obs_solvers = sb_solvers_by_key.get(k, set())
                if sb_sum.get(k) != 'sparse' or 'klu' in obs_solvers:
                    raise SolverParityError(
                        f'SB re-evaluation on {corner_name} failed to prove pure Sparse execution for {k}: '
                        f'observed={sorted(obs_solvers)}'
                    )
            # A Sparse SB must also retain the complete deck/corner identity.
            expected = {k for k in candidate_pins if k.startswith(corner_name + ':')}
            if set(sb_sum) != expected:
                raise SolverParityError(f'SB re-evaluation identity mismatch on {corner_name}')
            if any(sb_sum[key] == 'sparse' and candidate_pins[key] == 'klu' for key in expected):
                # The SB itself can discover another fallback. Preserve its real
                # evidence and publish a further epoch instead of silently
                # changing pins beneath already-running variants.
                self.reconcile_variant_receipt(
                    corner, parsed_new_sb, start_epoch=target_epoch,
                    re_eval_sb_fn=re_eval_sb_fn, background=True,
                )
            with self._cond:
                st = self._get_corner_state_locked(corner_name)
                job['done'] = True
                if st.epoch == target_epoch and not st.last_error:
                    st.sb_receipt = parsed_new_sb
                    self.sb_receipts[corner_name] = parsed_new_sb
                    st.sb_solver_summary = dict(sb_sum)
                    st.has_active_provenance = True
                    new_nom = dict(new_sb) if isinstance(new_sb, dict) else new_sb
                    st.nominal_baseline = new_nom
                    self.nominal_baselines[corner_name] = new_nom
                self.sb_re_eval_count[corner_name] = st.re_eval_count
                self.peer_solver_re_evals.append({
                    'corner': corner_name, 'reason': reason,
                    'pinned_sparse_keys': sorted(keys_to_sparse),
                    'reeval_index': reeval_idx, 'epoch': target_epoch,
                })
                st.recomputing = any(not j['done'] for (name, _), j in self._epoch_jobs.items()
                                     if name == corner_name)
                self._cond.notify_all()
        except BaseException as exc:
            self._fail_epoch_reeval(corner_name, job, exc)
            raise

    def enforce_solver_parity(
        self,
        corner,
        receipt_paths,
        *,
        start_epoch,
        re_eval_sb_fn,
        output_dirs=None,
        zero_identity_failed=False,
        require_present=None,
        allow_variant_subset=False,
        expected_keys=None,
        partial_failure=False,
    ):
        """Mandatory pre-response gate: returns `'ok'` iff exact epoch & solver parity hold, else `'retry'`.

        Triggers atomic SB re-evaluation if needed, and FAILS CLOSED (`SolverReceiptError` /
        `SolverParityError`) on missing/corrupt provenance or when parity cannot be restored!
        """
        corner_name = corner.name
        inv_receipts = self._parse_variant_receipt_groups(
            corner_name, receipt_paths, output_dirs=output_dirs, require_present=require_present,
        )
        try:
            self.wait_for_epoch_nominal(corner_name, start_epoch)
        except StaleEpochPreempted:
            # Completed malformed receipts must not be hidden by epoch drift.
            self.check_receipt_parity(corner_name, receipt_paths, start_epoch=start_epoch,
                                      output_dirs=output_dirs, allow_variant_subset=allow_variant_subset)
            return 'retry'
        with self._cond:
            st = self._get_corner_state_locked(corner_name)
            req_prov = bool(require_present) if require_present is not None else (
                st.has_active_provenance and (bool(receipt_paths) or any(_dir_has_ngspice_evidence(d) for d in (output_dirs or ())))
            )
            parity = verify_solver_parity(
                st.sb_receipt,
                inv_receipts if inv_receipts else None,
                st,
                start_epoch=start_epoch,
                corner_name=corner_name,
                require_provenance=req_prov,
                zero_identity_failed=zero_identity_failed,
                allow_variant_subset=allow_variant_subset,
                expected_keys=expected_keys,
                partial_failure=partial_failure,
            )
        if parity['fail_closed']:
            _raise_fail_closed_parity(corner_name, parity)
        if parity['ok']:
            return 'ok'
        if parity['needs_reeval']:
            if re_eval_sb_fn is None:
                raise SolverParityError(
                    f"Solver parity mismatch on {corner_name} ({parity['reason']}, keys={parity['keys_to_sparse']}) "
                    f'without re_eval_sb_fn'
                )
            self.reconcile_variant_receipt(
                corner,
                receipt_paths,
                re_eval_sb_fn=re_eval_sb_fn,
                zero_identity_failed=zero_identity_failed,
                start_epoch=start_epoch,
                output_dirs=output_dirs,
                require_present=require_present,
                allow_variant_subset=allow_variant_subset,
                expected_keys=expected_keys,
                partial_failure=partial_failure,
            )
            return 'retry'
        # Stale epoch or variant_klu_vs_sb_sparse -> discard and retry under current epoch!
        return 'retry'



def _degraded_klu_keys_from_receipt(receipt_path, *, output_dir=None) -> list[str]:
    """Return sorted execution keys in `receipt_path` where KLU ran with `degraded_gmin=True`."""
    try:
        parsed = _parse_solver_receipt_strict(
            receipt_path, require_present=False, output_dir=output_dir,
        )
    except Exception:
        return []
    if not isinstance(parsed, dict):
        return []
    return sorted({
        str(rec['key'])
        for rec in (parsed.get('records') or ())
        if isinstance(rec, dict)
        and rec.get('key')
        and rec.get('solver') == 'klu'
        and rec.get('degraded_gmin') is True
    })


def _warm_shared_baseline_with_degraded_klu_fallback(
    corner,
    *,
    out,
    unbcsm,
    shared_runner,
    run_probe_fn,
    seed_tran_cache=False,
    corner_bundle=None,
):
    """Run initial shared-baseline probe; if it fails with degraded-gmin KLU, retry once on Sparse.

    Clean passing KLU baselines (including pure-.tran homotopy wins that pass contract, e.g.
    adb33 reference layouts) stay completely untouched on KLU. If KLU hit `degraded_gmin=True` (e.g.
    `pure_tran_homotopy_ok=True` landing on a dead flatline) AND the shared-baseline either
    raised an exception (`rc != 0`, missing metric `KeyError`) OR violated the corner contract,
    pin those exact degraded `(corner, bench)` keys to Sparse, invalidate the baseline cache,
    and retry ONCE on Sparse. If Sparse also fails, re-raise (`fail_closed`).
    """
    from beyonddrc_stage2 import native_perturbation_adapter as adapter

    sb_dir = Path(out) / 'shared-baselines' / corner.name
    sb_receipt = unbcsm.allocate_receipt_path(sb_dir, tag=f'sb-{corner.name}')
    obs = None
    initial_exc = None
    try:
        with adapter.native_extra_env_scope(unbcsm.env_for_run(
            receipt_path=sb_receipt, corner_name=corner.name, seed_tran_cache=seed_tran_cache,
        )):
            obs = run_probe_fn(sb_dir, corner)
    except Exception as exc:
        initial_exc = exc

    contract_failed = (
        initial_exc is None
        and corner_bundle is not None
        and not _baseline_passes_all_specs(corner_bundle, obs)
    )
    if initial_exc is not None or contract_failed:
        degraded_keys = _degraded_klu_keys_from_receipt(sb_receipt, output_dir=sb_dir)
        if degraded_keys:
            unbcsm.pin_keys_sparse(corner.name, degraded_keys)
            if shared_runner is not None and hasattr(shared_runner, 'invalidate'):
                shared_runner.invalidate(corner.name)
            retry_dir = Path(out) / 'shared-baselines' / f'{corner.name}-sparse-fallback'
            retry_receipt = unbcsm.allocate_receipt_path(retry_dir, tag=f'sb-{corner.name}-sparse-fallback')
            with adapter.native_extra_env_scope(unbcsm.env_for_run(
                receipt_path=retry_receipt, corner_name=corner.name, seed_tran_cache=seed_tran_cache,
            )):
                obs = run_probe_fn(retry_dir, corner)
            unbcsm.set_nominal(corner.name, obs)
            unbcsm.record_sb_receipt(corner.name, retry_receipt, output_dir=retry_dir)
            return corner.name, obs
        if initial_exc is not None:
            raise initial_exc

    unbcsm.set_nominal(corner.name, obs)
    unbcsm.record_sb_receipt(corner.name, sb_receipt, output_dir=sb_dir)
    return corner.name, obs


_TIMEOUT_MSG_RE = re.compile(
    r'(?i)(?:subprocess\.TimeoutExpired|TimeoutExpired\b|TimeoutError\b|'
    r'Solver\s+timeout|duplicate_sparse_timeout_fast_fail|timed\s+out\s*\(|'
    r'terminated\s+by\s+SIGKILL\s*\(rc=-9\))'
)
_OOM_MSG_RE = re.compile(
    r'(?i)(?:out\s+of\s+memory|MemoryError\b|oom[-_ ]?kill|cannot\s+allocate\s+memory)'
)
_SIGKILL_RC_MSG_RE = re.compile(
    r'(?i)(?:Native\s+(?:executable\s+adapter|driver)\s+failed:\s*-9\b|'
    r'\b(?:returncode|rc)\s*=\s*-9\b|\bexit_-9\b)'
)


def _is_timeout_exception(exc) -> bool:
    """True iff `exc` (or its wrapped cause/context/message) represents a subprocess timeout / timeout SIGKILL."""
    if exc is None or isinstance(exc, (SolverReceiptError, SolverParityError)):
        return False
    cur = exc
    seen = set()
    for _ in range(8):
        if cur is None or id(cur) in seen:
            break
        seen.add(id(cur))
        if isinstance(cur, (subprocess.TimeoutExpired, TimeoutError)):
            return True
        if isinstance(cur, subprocess.CalledProcessError) and getattr(cur, 'returncode', None) == -9:
            msg = f'{cur} {getattr(cur, "output", "") or ""} {getattr(cur, "stderr", "") or ""}'
            if not _OOM_MSG_RE.search(msg):
                return True
        if isinstance(cur, (RuntimeError, ValueError, OSError, subprocess.CalledProcessError)):
            msg = str(cur)
            if not _OOM_MSG_RE.search(msg):
                if _TIMEOUT_MSG_RE.search(msg) or _SIGKILL_RC_MSG_RE.search(msg):
                    return True
        cur = getattr(cur, '__cause__', None) or getattr(cur, '__context__', None)
    return False


def _filter_timeout_receipt_records(receipt_path):
    """For a timed-out partial run, return a sanitized receipt dict omitting only timed-out rc=-9 rows."""
    if not isinstance(receipt_path, (str, os.PathLike)):
        return receipt_path
    p = Path(receipt_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return receipt_path
    if not isinstance(data, dict) or not isinstance(data.get('records'), list):
        return receipt_path
    kept = []
    removed_sigkill = False
    for rec in data['records']:
        if isinstance(rec, dict) and rec.get('returncode') == -9 and rec.get('valid_output') is False:
            removed_sigkill = True
            continue
        kept.append(rec)
    if not removed_sigkill:
        return receipt_path
    if not kept:
        return None
    return {**data, 'records': kept}


def _run_variants_with_guards(
    task, raw_text, variants, out_dir, corner, native_plan, c_bundle, *,
    stress_mode='bisect', stress_options=None, nominal_amplitudes=None,
    safe_amplitude=None, **kwargs,
):
    """Expand fixed levels once, then use the existing parity/slot guarded wave."""
    from beyonddrc_stage2.stress_grid import (
        amplitude_metadata, annotate_response, positive_float, requested_override, settings,
    )
    options = stress_options or settings(stress_mode)
    mode = options['stress_mode']
    if mode == 'bisect':
        samples, response = _run_variants_with_guards_impl(
            task, raw_text, variants, out_dir, corner, native_plan, c_bundle, **kwargs,
        )
        if response is not None and kwargs.get('scenario_amps'):
            annotate_response(response, {
                k: amplitude_metadata((nominal_amplitudes or kwargs['scenario_amps'])[k], v)
                for k, v in kwargs['scenario_amps'].items()
            })
        return samples, response
    amps = kwargs.get('scenario_amps')
    make = kwargs.get('make_variant_at_scale')
    if not amps or make is None:
        raise ValueError('Fixed stress requires explicit scenario amplitudes and a variant generator')
    override = requested_override(options, task, kwargs['label'])
    grid = options['amplitude_grid']
    expanded = {'baseline': variants['baseline']}
    expanded_amps, levels, original_names = {}, [], {}
    for index, multiplier in enumerate(grid):
        metadata, names = {}, {}
        for name, old_amp in amps.items():
            nominal = (nominal_amplitudes or amps)[name]
            requested = positive_float((override if override is not None else nominal) * multiplier)
            actual = positive_float(safe_amplitude(requested) if safe_amplitude else requested)
            if actual > requested:
                raise ValueError('Safe amplitude cannot exceed requested amplitude')
            # Overrides are a shared absolute setting, never a layout-local clamp.
            if override is not None and actual != requested:
                raise ValueError('Common amplitude override exceeds layout safety limit; choose a shared lower amplitude')
            key = name if len(grid) == 1 else f'level-{index}:{name}'
            names[name] = key
            original_names[key] = name
            metadata[name] = amplitude_metadata(requested, actual)
            expanded_amps[key] = actual
            expanded[key] = variants[name] if actual == old_amp else make(name, actual)
        levels.append((multiplier, names, metadata))
    call_kwargs = {**kwargs, 'scenario_amps': expanded_amps,
                   'make_variant_at_scale': lambda key, amp: make(original_names[key], amp)}
    samples, response = _run_variants_with_guards_impl(
        task, raw_text, expanded, out_dir, corner, native_plan, c_bundle,
        stress_mode='fixed', **call_kwargs,
    )
    per_level = []
    for multiplier, names, metadata in levels:
        surviving = {name: samples[key] for name, key in names.items() if key in samples}
        actuals = {name: metadata[name]['actual_amplitude'] for name in surviving}
        collapsed = {name: response['per_scenario'][key] for name, key in names.items()
                     if response.get('per_scenario', {}).get(key, {}).get('collapsed')}
        row = _fixed_response(c_bundle, samples['baseline'], surviving, actuals, collapsed)
        annotate_response(row, metadata)
        per_level.append({'multiplier': multiplier, **row})
    result = {k: v for k, v in per_level[0].items() if k != 'multiplier'}
    if len(grid) > 1:
        result['amplitude_levels'] = per_level
    # The single-level samples retain their original names for existing callers.
    return samples, result


def _fixed_response(bundle, baseline, surviving, amplitudes, collapsed):
    response = (protocol.direct_response_metrics(bundle, baseline, surviving, amplitudes)
                if surviving else {'per_scenario': {}, 'per_metric': {
                    spec.key: {'status': 'collapsed_no_bisect', 'per_scenario': {}}
                    for spec in bundle.get('specs', [])}})
    if collapsed:
        response.update(status='collapsed_no_bisect', collapsed=True,
                        reason='Stress collapsed at fixed amplitude; bisection disabled',
                        passes_contract=False, passes_all_injected_corners=False,
                        g_fail=None, g_fail_infinite=False, normalized_pure_slope=None,
                        collapse_meta={k: v['collapse_meta'] for k, v in collapsed.items()})
        response.setdefault('per_scenario', {}).update(collapsed)
        for metric in response.get('per_metric', {}).values():
            metric.setdefault('per_scenario', {}).update({k: dict(v) for k, v in collapsed.items()})
    return response


def _run_variants_with_guards_impl(
    task,
    raw_text,
    variants,
    out_dir,
    corner,
    native_plan,
    c_bundle,
    *,
    label,
    runner,
    alter_batch,
    workers,
    skip_tran=False,
    ac_only_skip_non_ac=False,
    nominal_baselines=None,
    unbcsm=None,
    re_eval_sb_fn=None,
    scenario_amps=None,
    make_variant_at_scale=None,
    run_variants_fn=None,
    skip_zero_identity_when_identical=True,
    max_parity_attempts=MAX_SOLVER_PARITY_RETRIES,
    stress_mode="bisect",
):
    """Execute native variants with atomic UNBCSM epoch parity gate (ALL attempts/isolation/bisection) + 4-guard collapse."""
    from beyonddrc_stage2 import native_perturbation_adapter as adapter

    if run_variants_fn is None:
        run_variants_fn = adapter.run_native_variants
    out_dir = Path(out_dir)
    tran_has = _task_has_tran_benches(task)
    tran_only = _task_is_tran_only(task)
    tran_power_ok = not task_supports_op_ac_dc(task)
    max_attempts = max(1, int(max_parity_attempts))

    def _verify_zi(raw_nom, base_obs):
        _verify_zero_identity(
            c_bundle, raw_nom, base_obs, label=label,
            mna_rtol=DIRECT_ZERO_IDENTITY_MNA_RTOL,
            diff_reg_rtol=DIRECT_ZERO_IDENTITY_DIFF_REG_RTOL,
            leakage_rtol=DIRECT_ZERO_IDENTITY_LEAKAGE_RTOL,
            tran_rtol=DIRECT_ZERO_IDENTITY_TRAN_RTOL if tran_has else None,
            tran_power_allowed=tran_power_ok,
            tran_only_task=tran_only,
            native_plan=native_plan,
            task=task,
        )

    bias_env = {}
    if Path(task).name.startswith('sky130-adb33-'):
        from beyonddrc_stage2.native_adb33_bias import bind_zero
        bias_env = bind_zero(out_dir.parent / 'adb33-zero-references', variants['baseline'])
    attempt = 0
    transient_retry = False
    transient_deferred_epochs = set()
    while True:
        attempt += 1
        if attempt > max_attempts:
            raise SolverParityError(
                f'{label} on corner {corner.name}: solver parity failed after {max_attempts} attempts (fail-closed)'
            )
        run_dir = out_dir if attempt == 1 else out_dir.with_name(f'{out_dir.name}-peer-retry-{attempt}')
        if transient_retry:
            run_dir = run_dir.with_name(run_dir.name + '-sb-ready')
            transient_retry = False

        if unbcsm is not None:
            snap = unbcsm.snapshot_corner(corner.name)
            start_epoch = snap['epoch']
            raw_nominal = snap['nominal']
            epoch_pin_path = snap['pin_map_path']
            fallback_batch_receipt = unbcsm.allocate_receipt_path(run_dir, tag=f'batch-a{attempt}')
            base_env = unbcsm.env_for_run(
                receipt_path=fallback_batch_receipt,
                corner_name=corner.name,
                pin_map_path=epoch_pin_path,
            )
        else:
            start_epoch = None
            raw_nominal = (nominal_baselines or {}).get(corner.name)
            epoch_pin_path = None
            fallback_batch_receipt = None
            base_env = None
        if bias_env:
            base_env = {**(base_env or {}), **bias_env}

        if base_env is not None and unbcsm is not None:
            base_env['ALB_SOLVER_EPOCH'] = f'{corner.name}:{start_epoch}'
            base_env['ALB_SHARED_TRAN_CACHE'] = str(unbcsm.shared_tran_cache_path(corner.name, start_epoch).resolve())

        # Assign a UNIQUE immutable ALB_SOLVER_RECEIPT_PATH per individual runner invocation!
        rec_lock = threading.Lock()
        batch_receipts = []
        batch_dirs = []
        aborted_receipts = set()
        completed_receipts = set()
        worker_errors = []
        epoch_event = unbcsm.epoch_cancel_event(corner.name, start_epoch) if unbcsm is not None else None
        dependency_cancel = threading.Event()
        cancel_event = CombinedCancelEvent(epoch_event, dependency_cancel) if unbcsm is not None else None

        def live_receipt_observer(inv_receipt, r_corner):
            last_receipt_stat = None

            def observe_live_receipt():
                nonlocal last_receipt_stat
                if cancel_event.is_set():
                    return
                if inv_receipt.is_file():
                    stat = inv_receipt.stat()
                    signature = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
                    if signature != last_receipt_stat:
                        last_receipt_stat = signature
                        evidence = _parse_solver_receipt_strict(inv_receipt, require_present=True)
                        # Real Sparse evidence takes precedence over a later
                        # transient dependency miss from the same driver.
                        # Only preempt live on clean rc=0 Sparse fallbacks; non-zero rc=1
                        # fallbacks (e.g. perturbed .control meas failures where both KLU
                        # and Sparse exit 1) must let the driver finish so the post-run
                        # parity & collapse-classifier gate reconciles with partial_failure=True.
                        if any(
                            rec.get('returncode', 0) == 0
                            and rec['solver'] == 'sparse'
                            and snap['pinned_solvers'].get(rec['key']) == 'klu'
                            for rec in evidence['records']
                        ):
                            unbcsm.request_epoch_preemption(r_corner.name, start_epoch, trigger_receipt=evidence)
                            unbcsm.reconcile_preempted_epoch(r_corner, start_epoch, re_eval_sb_fn=re_eval_sb_fn)
                            check_epoch_cancelled()
                if inv_receipt.with_suffix('.tran-pending').is_file():
                    if inv_receipt.is_file():
                        unbcsm.check_receipt_parity(
                            r_corner.name, [inv_receipt], start_epoch=start_epoch, allow_variant_subset=True,
                        )
                    dependency_cancel.set()
                    check_epoch_cancelled()

            return observe_live_receipt

        if unbcsm is not None and runner is not None:
            def _tracked_runner(r_task, r_net, r_out, r_corner, r_plan, **r_kw):
                check_epoch_cancelled()
                with unbcsm._cond:
                    if unbcsm._get_corner_state_locked(r_corner.name).epoch != start_epoch:
                        raise _SolverParityRetryNeeded()
                inv_receipt = unbcsm.allocate_receipt_path(r_out, tag=f'{Path(r_out).name}-a{attempt}')
                # Use the captured epoch environment; never wait for SB inside a worker slot.
                inv_env = {**base_env, 'ALB_SOLVER_RECEIPT_PATH': str(inv_receipt.resolve()),
                           'ALB_SHARED_TRAN_PENDING_PATH': str(inv_receipt.with_suffix('.tran-pending').resolve())}
                with rec_lock:
                    batch_receipts.append(inv_receipt)
                    batch_dirs.append(Path(r_out))
                observe_live_receipt = live_receipt_observer(inv_receipt, r_corner)
                try:
                    with adapter.native_extra_env_scope(inv_env), subprocess_poll_scope(observe_live_receipt):
                        result = runner(r_task, r_net, r_out, r_corner, r_plan, **r_kw)
                except StaleEpochPreempted:
                    # A killed invocation has no completed result/receipt to validate.
                    with rec_lock:
                        aborted_receipts.add(inv_receipt)
                    raise
                except Exception as exc:
                    with rec_lock:
                        worker_errors.append(exc)
                    raise
                with rec_lock:
                    completed_receipts.add(inv_receipt)
                try:
                    parity = unbcsm.check_receipt_parity(
                        r_corner.name, [inv_receipt], start_epoch=start_epoch,
                        output_dirs=[r_out], allow_variant_subset=True,
                    )
                    if parity['needs_reeval']:
                        unbcsm.request_epoch_preemption(
                            r_corner.name, start_epoch, trigger_receipt=inv_receipt,
                        )
                except (SolverReceiptError, SolverParityError) as exc:
                    with rec_lock:
                        worker_errors.append(exc)
                    raise
                check_epoch_cancelled()
                return result
            effective_runner = _tracked_runner
        else:
            effective_runner = runner

        def _collect_batch_receipts():
            with rec_lock:
                pairs = [(rp, od) for rp, od in zip(batch_receipts, batch_dirs) if rp not in aborted_receipts]
                rpaths = [rp for rp, _ in pairs]
                odirs = [od for _, od in pairs]
            if not rpaths and not batch_receipts and fallback_batch_receipt is not None:
                if fallback_batch_receipt.is_file() or _dir_has_ngspice_evidence(run_dir):
                    rpaths = [fallback_batch_receipt]
                    odirs = [run_dir]
            return rpaths, odirs

        allow_subset_benches = bool(skip_tran or ac_only_skip_non_ac)

        def _check_parity_or_retry(
            rpaths,
            odirs,
            *,
            zero_identity_failed=False,
            partial_failure=False,
            is_timeout=False,
        ):
            if unbcsm is None:
                return 'ok'
            eff_rpaths = list(rpaths)
            eff_odirs = list(odirs)
            if partial_failure:
                filtered_rp = []
                filtered_od = []
                for rp, od in zip(eff_rpaths, eff_odirs):
                    rp_exists = Path(rp).is_file() if isinstance(rp, (str, os.PathLike)) else (rp is not None)
                    if is_timeout:
                        # A deck killed mid-flight by TimeoutExpired / SIGKILL (-9) either has no
                        # receipt yet or recorded a terminal rc=-9 invalid_output row; never mask
                        # a canonical timeout with Missing/nonzero solver receipt, while still
                        # enforcing strict parity on every completed (rc=0) partial receipt row.
                        if rp_exists:
                            sanitized = _filter_timeout_receipt_records(rp)
                            if sanitized is not None:
                                filtered_rp.append(sanitized)
                                filtered_od.append(od)
                    else:
                        # In parallel batch fan-out, sibling invocations that never executed ngspice
                        # before another variant raised have neither a receipt nor ngspice evidence.
                        if rp_exists or _dir_has_ngspice_evidence(od):
                            filtered_rp.append(rp)
                            filtered_od.append(od)
                if not filtered_rp:
                    return 'ok'
                eff_rpaths, eff_odirs = filtered_rp, filtered_od
            status = unbcsm.enforce_solver_parity(
                corner,
                eff_rpaths,
                start_epoch=start_epoch,
                re_eval_sb_fn=re_eval_sb_fn,
                output_dirs=eff_odirs,
                zero_identity_failed=zero_identity_failed,
                allow_variant_subset=bool(allow_subset_benches or partial_failure),
                # rc=1 can only be deferred to the collapse classifier when
                # this invocation actually has a collapse/bisection path.
                partial_failure=bool(partial_failure and not is_timeout and scenario_amps
                                     and make_variant_at_scale and runner is not None),
            )
            if status != 'ok':
                if attempt >= max_attempts:
                    raise SolverParityError(
                        f'{label} on corner {corner.name}: solver parity unresolved after {attempt} attempts (fail-closed)'
                    )
                return 'retry'
            return 'ok'

        env_ctx = adapter.native_extra_env_scope(base_env) if base_env is not None else nullcontext()
        reuse_epoch_baseline = unbcsm is not None and variants.get('baseline') == raw_text
        # This scheduling token is never an observation. Replace it with the
        # verified same-epoch nominal after variants finish, outside all slots.
        base_cached = {} if reuse_epoch_baseline else _cached_baseline_if_identical(variants, raw_text, raw_nominal)
        run_kw = dict(
            runner=effective_runner,
            alter_batch=alter_batch,
            workers=workers,
            baseline_result=base_cached,
            skip_tran_benches=skip_tran,
        )
        if ac_only_skip_non_ac:
            run_kw['ac_only_skip_non_ac'] = True

        try:
            with env_ctx, epoch_cancel_scope(cancel_event):
                check_epoch_cancelled()
                samples = run_variants_fn(
                    task, variants, run_dir, corner, native_plan, **run_kw,
                )
                if unbcsm is not None:
                    raw_nominal = unbcsm.wait_for_epoch_nominal(corner.name, start_epoch)
                    if reuse_epoch_baseline:
                        if raw_nominal is None:
                            raise SolverParityError(f'Missing nominal baseline on {corner.name}:{start_epoch}')
                        base_cached = raw_nominal
                        samples['baseline'] = raw_nominal
        except (SolverReceiptError, SolverParityError):
            raise
        except StaleEpochPreempted:
            # ordered_map has joined all workers; no worker slot is held here.
            # Do not let cancellation hide malformed/completed failed invocations,
            # while never failing closed on a non-completed sibling whose receipt
            # was never written before preemption (e.g. failed pre-ngspice OP prep
            # or interrupted before first ngspice call) in this discarded epoch.
            for exc in worker_errors:
                if isinstance(exc, (SolverReceiptError, SolverParityError)):
                    raise exc
            rpaths, odirs = _collect_batch_receipts()
            check_pairs = [
                (rp, od) for rp, od in zip(rpaths, odirs)
                if rp in completed_receipts or (isinstance(rp, (str, os.PathLike)) and Path(rp).is_file())
            ]
            if check_pairs:
                unbcsm.check_receipt_parity(
                    corner.name, [rp for rp, _ in check_pairs], start_epoch=start_epoch,
                    output_dirs=[od for _, od in check_pairs], allow_variant_subset=True,
                )
                for rp, od in check_pairs:
                    if rp in completed_receipts:
                        unbcsm.check_receipt_parity(
                            corner.name, [rp], start_epoch=start_epoch,
                            output_dirs=[od], allow_variant_subset=allow_subset_benches,
                        )
            if dependency_cancel.is_set() and not epoch_event.is_set():
                if start_epoch in transient_deferred_epochs:
                    raise SolverParityError(f'Missing verified shared transient artifacts on {corner.name}:{start_epoch}')
                try:
                    unbcsm.wait_for_epoch_nominal(corner.name, start_epoch)
                except StaleEpochPreempted:
                    continue
                transient_deferred_epochs.add(start_epoch)
                transient_retry = True
                attempt -= 1  # Dependency scheduling is not a solver-parity retry.
                continue
            unbcsm.reconcile_preempted_epoch(corner, start_epoch, re_eval_sb_fn=re_eval_sb_fn)
            continue
        except _SolverParityRetryNeeded:
            if unbcsm is not None:
                rpaths, odirs = _collect_batch_receipts()
                if rpaths or odirs:
                    _check_parity_or_retry(rpaths, odirs, partial_failure=True)
            if attempt >= max_attempts:
                raise SolverParityError(
                    f'{label} on corner {corner.name}: solver parity unresolved after {attempt} attempts (fail-closed)'
                )
            continue
        except Exception as batch_exc:
            # MANDATORY provenance & solver parity gate across ALL attempts — NEVER swallow SolverReceiptError/SolverParityError!
            # A mid-schedule failure/timeout on a multi-bench circuit legitimately executes only a prefix/subset
            # of SB decks; allow subset coverage here while still enforcing exact corner/deck identity and
            # triggering Sparse SB re-eval on any executed deck that fell back from KLU to Sparse.
            if unbcsm is not None:
                rpaths, odirs = _collect_batch_receipts()
                if rpaths or odirs:
                    if _check_parity_or_retry(
                        rpaths,
                        odirs,
                        partial_failure=True,
                        is_timeout=_is_timeout_exception(batch_exc),
                    ) == 'retry':
                        continue
            if unbcsm is not None:
                try:
                    raw_nominal = unbcsm.wait_for_epoch_nominal(corner.name, start_epoch)
                except StaleEpochPreempted:
                    continue
                if reuse_epoch_baseline:
                    if raw_nominal is None:
                        raise SolverParityError(f'Missing nominal baseline on {corner.name}:{start_epoch}')
                    base_cached = raw_nominal
            # If collapse bisection is not enabled or runner is unavailable, re-raise immediately
            if not (scenario_amps and make_variant_at_scale and runner is not None):
                raise

            # Isolate baseline + each perturbed scenario individually with mandatory per-invocation receipts + parity gate!
            iso_dir = run_dir / 'collapse-isolation'

            def _run_isolated_probe(probe_net, probe_out, *, probe_tag):
                if unbcsm is None:
                    with adapter.native_extra_env_scope(bias_env):
                        return runner(task, probe_net, probe_out, corner, native_plan)
                probe_receipt = unbcsm.allocate_receipt_path(probe_out, tag=probe_tag)
                probe_env = unbcsm.env_for_run(
                    receipt_path=probe_receipt,
                    corner_name=corner.name,
                    pin_map_path=epoch_pin_path,
                )
                if bias_env:
                    probe_env = {**probe_env, **bias_env}
                try:
                    with adapter.native_extra_env_scope(probe_env), epoch_cancel_scope(cancel_event), \
                            subprocess_poll_scope(live_receipt_observer(probe_receipt, corner)):
                        check_epoch_cancelled()
                        obs_p = runner(task, probe_net, probe_out, corner, native_plan)
                except (StaleEpochPreempted, _SolverParityRetryNeeded, SolverReceiptError, SolverParityError):
                    raise
                except Exception as p_exc:
                    # MANDATORY receipt & parity verification BEFORE ANY exception can enter collapse classification!
                    # NEVER skip when probe_receipt is missing on non-timeout failures: missing/corrupt receipt
                    # raises SolverReceiptError; Sparse fallback triggers atomic Sparse SB re-eval and retries!
                    if _check_parity_or_retry(
                        [probe_receipt],
                        [probe_out],
                        partial_failure=probe_tag != 'iso-base',
                        is_timeout=_is_timeout_exception(p_exc),
                    ) == 'retry':
                        raise _SolverParityRetryNeeded()
                    raise p_exc
                # Mandatory pre-response solver parity gate on EVERY isolated/bisection probe!
                if _check_parity_or_retry([probe_receipt], [probe_out]) == 'retry':
                    raise _SolverParityRetryNeeded()
                return obs_p

            try:
                if base_cached is not None:
                    base_obs = base_cached
                else:
                    # Baseline failure ALWAYS fails closed (never classified as stress collapse!)
                    base_obs = _run_isolated_probe(variants['baseline'], iso_dir / 'baseline', probe_tag='iso-base')
                    _verify_zi(raw_nominal, base_obs)
                sb_passed = _baseline_passes_all_specs(c_bundle, base_obs)
                surviving_samples = {}
                surviving_amps = {}
                collapsed_results = {}
                to_isolate = []
                to_bisect = {}
                isolation_workers = max(1, int(workers or 1))
                variant_lock = threading.Lock()
                # Pass 1: reuse completed evidence and classify logged collapses sequentially.
                for s_label, amp in scenario_amps.items():
                    s_dir = run_dir / s_label
                    if s_dir.is_dir() and (s_dir / 'protocol_metrics.json').is_file():
                        # MANDATORY receipt & parity verification on s_dir before reusing its result!
                        if unbcsm is not None:
                            s_recs = [p for p, d in zip(*_collect_batch_receipts()) if d.resolve() == s_dir.resolve()]
                            if not s_recs:
                                if snap['has_active_provenance'] or _dir_has_ngspice_evidence(s_dir):
                                    raise SolverReceiptError(
                                        f'Missing batch solver receipt for surviving scenario {s_label} in {s_dir}'
                                    )
                            elif _check_parity_or_retry(s_recs, [s_dir]) == 'retry':
                                raise _SolverParityRetryNeeded()
                        from beyonddrc_stage2.native_perturbation_adapter import parse_response
                        surviving_samples[s_label] = parse_response(
                            c_bundle, json.loads((s_dir / 'protocol_metrics.json').read_text()),
                        )
                        surviving_amps[s_label] = amp
                        continue
                    if s_dir.is_dir() and (s_dir / 'native-driver.log').is_file():
                        # MANDATORY receipt & parity verification BEFORE classify_stress_collapse on batch failure!
                        if unbcsm is not None:
                            s_recs = [p for p, d in zip(*_collect_batch_receipts()) if d.resolve() == s_dir.resolve()]
                            if not s_recs:
                                if snap['has_active_provenance'] or _dir_has_ngspice_evidence(s_dir):
                                    raise SolverReceiptError(
                                        f'Missing batch solver receipt for collapsed scenario {s_label} in {s_dir}'
                                    )
                            elif _check_parity_or_retry(
                                s_recs,
                                [s_dir],
                                partial_failure=True,
                                is_timeout=_is_timeout_exception(batch_exc),
                            ) == 'retry':
                                raise _SolverParityRetryNeeded()
                        c_meta = classify_stress_collapse(
                            batch_exc, s_dir, sb_passed_all_specs=sb_passed, stress_scale=amp,
                        )
                        if c_meta is None:
                            raise batch_exc
                        to_bisect[s_label] = c_meta
                    else:
                        to_isolate.append(s_label)

                def _isolate_scenario(s_label):
                    try:
                        return _run_isolated_probe(
                            variants[s_label], iso_dir / s_label, probe_tag=f'iso-{s_label}',
                        ), None
                    except (StaleEpochPreempted, _SolverParityRetryNeeded, SolverReceiptError, SolverParityError):
                        raise
                    except Exception as s_exc:
                        return None, s_exc

                # Pass 2: isolate missing scenarios, then classify in original scenario order.
                if isolation_workers > 1 and len(to_isolate) > 1:
                    with ThreadPoolExecutor(max_workers=min(len(to_isolate), isolation_workers)) as pool:
                        isolated = _collect_collapse_futures([
                            pool.submit(_isolate_scenario, s_label) for s_label in to_isolate
                        ])
                else:
                    isolated = (_isolate_scenario(s_label) for s_label in to_isolate)
                for s_label, (s_obs, s_exc) in zip(to_isolate, isolated):
                    amp = scenario_amps[s_label]
                    if s_exc is None:
                        surviving_samples[s_label] = s_obs
                        surviving_amps[s_label] = amp
                    else:
                        c_meta = classify_stress_collapse(
                            s_exc, iso_dir / s_label, sb_passed_all_specs=sb_passed, stress_scale=amp,
                        )
                        if c_meta is None:
                            raise s_exc
                        to_bisect[s_label] = c_meta
                surviving_samples = {s: surviving_samples[s] for s in scenario_amps if s in surviving_samples}
                surviving_amps = {s: surviving_amps[s] for s in scenario_amps if s in surviving_amps}

                def _bisect_scenario(s_label):
                    # Guards 1-3 passed for s_label! Execute Guard 4 downward bisection with parity gate on every point.
                    def _eval_at_scale(g_mid, it_idx):
                        # Generators may close over mutable netlist caches; serialize only text generation.
                        with variant_lock:
                            mid_net = make_variant_at_scale(s_label, g_mid)
                        mid_out = iso_dir / f'{s_label}-bisect-{it_idx}'
                        try:
                            obs_m = _run_isolated_probe(mid_net, mid_out, probe_tag=f'bisect-{s_label}-{it_idx}')
                        except (StaleEpochPreempted, _SolverParityRetryNeeded, SolverParityError, SolverReceiptError):
                            raise
                        except Exception as m_exc:
                            try:
                                m_exc.alb_output_dir = mid_out
                            except Exception:
                                pass
                            raise
                        return obs_m, mid_out

                    return _bisect_collapsed_scenario(
                        scenario_label=s_label,
                        g_collapse=scenario_amps[s_label],
                        collapse_meta=to_bisect[s_label],
                        eval_at_scale=_eval_at_scale,
                        c_bundle=c_bundle,
                        baseline_obs=base_obs,
                        cascade_workers=isolation_workers,
                    )

                # Pass 3: runner invocations still acquire the shared SimSlotPool CPU budget.
                bisect_labels = [s for s in scenario_amps if s in to_bisect]
                if stress_mode == 'fixed':
                    collapsed_results = {
                        s: {'status': 'collapsed_no_bisect', 'passes_contract': False,
                            'collapsed': True, 'g_fail': None, 'g_fail_infinite': False,
                            'normalized_pure_slope': None, 'amplitude': scenario_amps[s],
                            'actual_amplitude': scenario_amps[s], 'collapse_meta': to_bisect[s]}
                        for s in bisect_labels
                    }
                    bisect_labels = []
                if isolation_workers > 1 and len(bisect_labels) > 1:
                    with ThreadPoolExecutor(max_workers=min(len(bisect_labels), isolation_workers)) as pool:
                        bisections = _collect_collapse_futures([
                            pool.submit(_bisect_scenario, s_label) for s_label in bisect_labels
                        ])
                else:
                    bisections = (_bisect_scenario(s_label) for s_label in bisect_labels)
                for s_label, bisected in zip(bisect_labels, bisections):
                    if bisected is None:
                        raise batch_exc
                    if bisected.get('status') != 'measured':
                        return {'baseline': base_obs, **surviving_samples}, {
                            'status': 'fail_closed',
                            'reason': bisected.get('reason', 'non_monotonic_stress_collapse'),
                            'g_fail': None,
                            'g_fail_infinite': False,
                            'normalized_pure_slope': None,
                            'passes_all_injected_corners': False,
                            **({
                                k: bisected[k]
                                for k in ('monotonicity_inversion', 'continuity_violation', 'evaluated_points')
                                if k in bisected
                            }),
                        }
                    collapsed_results[s_label] = bisected
            except StaleEpochPreempted:
                unbcsm.reconcile_preempted_epoch(corner, start_epoch, re_eval_sb_fn=re_eval_sb_fn)
                continue
            except _SolverParityRetryNeeded:
                continue

            # Final epoch parity check before merging isolated/bisected results with SB!
            if unbcsm is not None and unbcsm.corner_epoch(corner.name) != start_epoch:
                if attempt >= max_attempts:
                    raise SolverParityError(
                        f'{label} on corner {corner.name}: epoch drifted during collapse isolation (fail-closed)'
                    )
                continue

            if stress_mode == 'fixed':
                return {'baseline': base_obs, **surviving_samples}, _fixed_response(
                    c_bundle, base_obs, surviving_samples, surviving_amps, collapsed_results,
                )
            if not collapsed_results:
                resp = protocol.direct_response_metrics(c_bundle, base_obs, surviving_samples, surviving_amps)
                return {'baseline': base_obs, **surviving_samples}, resp
            resp = _merge_direct_response_with_collapses(
                c_bundle, base_obs, surviving_samples, surviving_amps, collapsed_results,
            )
            return {'baseline': base_obs, **surviving_samples}, resp

        # MANDATORY pre-response solver parity gate on EVERY attempt (NEVER gated on attempt == 1)!
        rpaths, odirs = _collect_batch_receipts()
        if _check_parity_or_retry(rpaths, odirs) == 'retry':
            continue

        if (not skip_zero_identity_when_identical) or variants.get('baseline') != raw_text:
            try:
                _verify_zi(raw_nominal, samples['baseline'])
            except ValueError:
                if unbcsm is not None and re_eval_sb_fn is not None:
                    if _check_parity_or_retry(rpaths, odirs, zero_identity_failed=True) == 'retry':
                        continue
                raise

        # Final atomic epoch guard before pairing ANY variant observation with SB!
        if unbcsm is not None and unbcsm.corner_epoch(corner.name) != start_epoch:
            if attempt >= max_attempts:
                raise SolverParityError(
                    f'{label} on corner {corner.name}: epoch drifted before response computation (fail-closed)'
                )
            continue

        if scenario_amps:
            resp = protocol.direct_response_metrics(
                c_bundle, samples['baseline'],
                {k: samples[k] for k in scenario_amps},
                scenario_amps,
            )
            return samples, resp
        return samples, None


OP_AC_DC_ELIGIBLE_SLUGS = frozenset({'adb02', 'adb03', 'adb04', 'adb07', 'adb08', 'adb13', 'adb16', 'adb20', 'adb21', 'adb25', 'adb29', 'adb33', 'adb36', 'adb37', 'adb39', 'adb41', 'adb44', 'adb47', 'adb50'})


def task_supports_op_ac_dc(task):
    """Return True iff task has rich OP/AC/DC contract benches; else auto-fallback to full .tran."""
    task = Path(task)
    slug = task.name.split('-')[1] if '-' in task.name else task.name
    return slug in OP_AC_DC_ELIGIBLE_SLUGS


def _stress_family_metadata(rows):
    from beyonddrc_stage2.stress_grid import family_metadata
    return family_metadata(rows)


def _aggregate_direct_responses(responses, *, ok_reason, fail_reason):
    """Aggregate per-corner direct_response_metrics dicts into worst-corner envelope (fail-closed)."""
    responses = [level for row in responses for level in row.get('amplitude_levels', [row])]
    if not responses:
        return {
            'status': 'fail_closed',
            'reason': fail_reason,
            'g_fail': None,
            'g_fail_infinite': False,
            'normalized_pure_slope': None,
            'passes_all_injected_corners': False,
        }
    complete = all(r.get('status') == 'measured' for r in responses)
    if not complete:
        bad = [r.get('reason') for r in responses if r.get('status') != 'measured' and r.get('reason')]
        any_timeout = any(
            r.get('status') == 'timed_out' or r.get('timed_out') is True
            for r in responses
        )
        return {
            'status': ('timed_out' if any_timeout else
                       'collapsed_no_bisect' if any(r.get('collapsed') for r in responses) else 'fail_closed'),
            **({'collapsed': True, 'passes_contract': False} if any(r.get('collapsed') for r in responses) else {}),
            **({'timed_out': True} if any_timeout else {}),
            'reason': bad[0] if bad else fail_reason,
            'g_fail': None,
            'g_fail_infinite': False,
            'normalized_pure_slope': None,
            'passes_all_injected_corners': False,
        }
    radii = [math.inf if r.get('g_fail_infinite') else r.get('g_fail') for r in responses]
    slopes = [r.get('normalized_pure_slope') for r in responses]
    if any(r is None for r in radii) or any(not protocol.finite(s) for s in slopes):
        return {
            'status': 'fail_closed',
            'reason': fail_reason,
            'g_fail': None,
            'g_fail_infinite': False,
            'normalized_pure_slope': None,
            'passes_all_injected_corners': False,
        }
    out_agg = {
        'status': 'measured',
        'reason': ok_reason,
        'evaluation_mode': 'direct_physical_amplitude',
        **protocol.radius_json(min(radii)),
        'normalized_pure_slope': float(max(slopes)),
        'passes_all_injected_corners': all(bool(r.get('passes_all_injected_corners')) for r in responses),
    }
    collapsed_rows = [r for r in responses if r.get('collapse_classified_as_fails_spec')]
    if collapsed_rows:
        out_agg['collapse_classified_as_fails_spec'] = True
        out_agg['collapse_exception_type'] = collapsed_rows[0].get('collapse_exception_type')
        out_agg['collapse_bracket'] = (
            collapsed_rows[0].get('collapse_bracket')
            if len(collapsed_rows) == 1
            else {
                str(r.get('corner') or idx): r.get('collapse_bracket')
                for idx, r in enumerate(collapsed_rows)
            }
        )
    return out_agg


def coupled_spatial_gradient_members(bindings):
    """Chip-level all-device coupled 1st-order X/Y gradient coefficients around shared centroid."""
    eligible = {
        name: row for name, row in bindings.items()
        if row.get('kind') in ('mos', 'res', 'cap', 'bjt')
    }
    if not eligible:
        raise ValueError('No bound devices for coupled spatial gradient')
    centers = [row['center_um'] for row in eligible.values()]
    origin = [sum(c[i] for c in centers) / len(centers) for i in (0, 1)]
    field_by_kind = {'mos': 'vth_v', 'bjt': 'vbe_v', 'res': 'fractional_r', 'cap': 'fractional_c'}
    coeff_x, coeff_y = {}, {}
    max_rc_coord = 0.0
    for name, row in sorted(eligible.items()):
        kind = row['kind']
        field = field_by_kind[kind]
        dx = float(row['center_um'][0] - origin[0])
        dy = float(row['center_um'][1] - origin[1])
        coeff_x[name] = {field: dx}
        coeff_y[name] = {field: dy}
        if kind in ('res', 'cap'):
            max_rc_coord = max(max_rc_coord, abs(dx), abs(dy))
    amplitude = DIRECT_SPATIAL_AMPLITUDE
    if max_rc_coord > 0.0 and amplitude * max_rc_coord > 0.5:
        amplitude = 0.5 / max_rc_coord
    return {'x': coeff_x, 'y': coeff_y}, origin, amplitude


def wpe_unidirectional_coefficients(wpe_phi, bindings):
    """Signed gate-source offsets producing unidirectional |Vth| increase for NMOS and PMOS.

    `emit_perturbed_netlist` inserts `V old_gate new_gate DC val`, so V(new) = V(old) - val.
    Positive val lowers Vgs_eff (increases |Vth_n|); negative val raises Vg_eff and lowers
    Vsg_eff (increases |Vth_p|).
    """
    folded = {name.casefold(): row for name, row in bindings.items()}
    coeffs = {}
    for name, phi in sorted(wpe_phi.items()):
        if not protocol.finite(phi) or phi < 0:
            raise ValueError('Nonnegative finite WPE Phi required: ' + name)
        row = folded.get(name.casefold())
        if row is None:
            raise ValueError('Unbound WPE MOS instance: ' + name)
        model = str(row.get('model', '')).lower()
        if 'pfet' in model or 'pmos' in model:
            sign = -1.0
        elif 'nfet' in model or 'nmos' in model:
            sign = 1.0
        else:
            raise ValueError('Unknown MOS polarity for WPE: ' + model)
        coeffs[name] = {'vth_v': sign * float(phi)}
    return coeffs


def _safe_body_current(coeffs_by_side, requested_a):
    """Clamp injection current so max |V_body| <= MAX_SAFE_BODY_VOLTAGE_V (avoid bulk forward-bias)."""
    max_z = 0.0
    for dev_map in coeffs_by_side.values():
        for val in dev_map.values():
            if isinstance(val, dict):
                z = abs(float(val.get('body_v', 0.0)))
            else:
                z = math.hypot(float(val[0]), float(val[1]))
            if z > max_z:
                max_z = z
    amp = float(requested_a)
    if max_z > 0.0 and amp * max_z > MAX_SAFE_BODY_VOLTAGE_V:
        amp = MAX_SAFE_BODY_VOLTAGE_V / max_z
    if not math.isfinite(amp) or amp <= 0.0:
        raise ValueError('Cannot establish positive safe substrate injection amplitude')
    return amp


def _klu_dc_kcl_failed_decks(c_cur, corner_rows, *, receipt_path=None, corner_name=None):
    """Return `(klu_deck_keys, needs_generic_dc_only)` for captured EM decks that failed DC/OP KCL on KLU.

    Only decks whose proven executed solver is `klu` (never `sparse`) and that failed DC/OP
    boundary KCL (`boundary_kcl_failed` / `component_boundary_kcl_failed`, excluding signoff
    boundary crossings) are eligible for a single Sparse re-capture retry.
    """
    from beyonddrc_stage2.sim_runtime import _bench_key_for_deck

    gds_mesh_cases = (c_cur or {}).get('gds_mesh_cases') or {}
    receipts_map = (c_cur or {}).get('receipts') or {}
    failed_deck_indices = set()
    for case_key, m_res in gds_mesh_cases.items():
        if not isinstance(m_res, dict) or m_res.get('status') != 'blocked':
            continue
        if m_res.get('reason') not in ('boundary_kcl_failed', 'component_boundary_kcl_failed'):
            continue
        if (
            m_res.get('crosses_signoff_boundary')
            or 'crosses unity' in str(m_res.get('boundary_kcl_failure') or '').lower()
        ):
            continue
        if (receipts_map.get(case_key) or {}).get('method') != 'native_op':
            continue
        m_deck = re.match(r'^deck(\d+):', str(case_key))
        if m_deck:
            failed_deck_indices.add(int(m_deck.group(1)))
    if not failed_deck_indices:
        return [], False

    receipt_solvers = {}
    if receipt_path is not None:
        try:
            parsed_rec = _parse_solver_receipt_strict(receipt_path, require_present=False)
            if isinstance(parsed_rec, dict) and parsed_rec.get('records'):
                rec_sum, _, _, _ = _summarize_provenance_records(parsed_rec['records'])
                receipt_solvers = rec_sum
        except Exception:
            receipt_solvers = {}

    cu = str(corner_name or '').strip().upper()
    klu_keys = []
    needs_generic_dc_only = False
    for idx_d in sorted(failed_deck_indices):
        if idx_d < 0 or idx_d >= len(corner_rows):
            continue
        row = corner_rows[idx_d]
        deck_dir = Path(row['directory'])
        orig_path = deck_dir / 'original-deck.spi'
        orig_source = orig_path.read_text(encoding='utf-8', errors='replace') if orig_path.is_file() else None
        src_deck = row.get('source_deck') or ''
        src_work = row.get('source_work') or None
        bench_stem = _bench_key_for_deck(src_deck, work=src_work, source=orig_source) if src_deck else ''
        plain_stem = Path(src_deck).stem if src_deck else ''

        proven = set()
        row_solver = str(row.get('winning_solver') or '').strip().lower()
        if row_solver in ('klu', 'sparse'):
            proven.add(row_solver)
        for cand in (
            f'{cu}:{bench_stem}' if (cu and bench_stem) else '',
            f'{cu}:{plain_stem}' if (cu and plain_stem) else '',
            bench_stem,
            plain_stem,
        ):
            if cand and cand in receipt_solvers:
                proven.add(receipt_solvers[cand])
        if 'sparse' in proven or 'klu' not in proven:
            continue

        if bench_stem and bench_stem.lower() not in ('run_deck', 'deck'):
            klu_keys.append(f'{cu}:{bench_stem}' if cu else bench_stem)
        else:
            needs_generic_dc_only = True
            if bench_stem:
                klu_keys.append(f'{cu}:{bench_stem}' if cu else bench_stem)
    return sorted(set(klu_keys)), needs_generic_dc_only


def _run_yield_lifetime_corners(
    context, text, corners, native_plan, adapter_plan, source_path, runner, *, workers=1,
    unbcsm=None, re_eval_sb_fn=None,
):
    """Multi-corner (TT/SS/FF) EM current capture + GDS Kirchhoff mesh (90C + 125C derating) + N_SPOF."""
    from beyonddrc_stage2 import native_perturbation_adapter as adapter
    from beyonddrc_stage2.external_probe_common import logical_lines
    from beyonddrc_stage2.native_adapter_plans import guarded_source, PureAssignments
    from beyonddrc_stage2.native_adapter_runtime import _cleanup_raw_files
    from beyonddrc_stage2.sim_runtime import current_sim_slot_pool, ordered_map
    from beyonddrc_stage2.native_current_envelope import (
        collect, instrument_em_terminals,
    )
    from beyonddrc_stage2.native_operating_capture import checksum
    from beyonddrc_stage2.physical_stress_probes import analyze_single_via_fault_tolerance, local_max_metal_density
    from beyonddrc_stage2.postlayout_em_ir import (
        analyze_gds_em_with_real_currents, automatic_em_bindings, parse_pex_subckt,
        public_em_data, temperature_audit,
    )
    from beyonddrc_stage2.physical_acquisition import branch_geometry_context
    from beyonddrc_stage2.runtime_helpers import SWITCHING, timed_probe, write_json

    current_context = branch_geometry_context(context, adapter_plan, source_path)
    for _prov_key in ('terminal_binding_provenance', 'branch_geometry_provenance'):
        _prov = current_context.get(_prov_key) or {}
        _reason = str(_prov.get('reason') or '')
        _low = _reason.lower()
        if _prov.get('status') == 'fail_closed' and any(
            _tok in _low for _tok in (
                'sha256 mismatch', 'sha256 does not match', 'hash mismatch', 'checksum',
                'terminal identities differ', 'conflicting em extraction bundles',
            )
        ):
            raise RuntimeError(f'EM evidence integrity error: {_reason}')
    folder = context['out'] / 'native-current-envelope'
    folder.mkdir(parents=True, exist_ok=True)
    instrumented, terminal_sensors = instrument_em_terminals(text)
    if current_context.get('pex_branch_geometry'):
        instrumented += '* ALB_EM_CAPTURE_RESISTORS: explicit branch geometry requires resistor endpoint voltages\n'

    terminal_bindings = current_context.get('gds_terminal_bindings')
    if terminal_bindings:
        binding_provenance = current_context.get('terminal_binding_provenance', {})
        if (binding_provenance.get('status') != 'provided'
                or binding_provenance.get('rcx_sha256') != hashlib.sha256(text.encode()).hexdigest()
                or binding_provenance.get('gds_sha256') != hashlib.sha256(context['gds'].read_bytes()).hexdigest()):
            terminal_bindings = None
    from beyonddrc_stage2.uncertainty_common import contract_top_cell
    top_cell = context.get('top_cell') or adapter_plan.get('top_cell') or contract_top_cell(context.get('task'))
    mesh_context = {'gds': context['gds'], 'bindings': terminal_bindings, 'meshes': {}, 'top_cell': top_cell}
    extraction = current_context.get('em_extraction')
    if not terminal_bindings and extraction:
        if extraction['evaluated_rcx_sha256'] != hashlib.sha256(text.encode()).hexdigest():
            raise RuntimeError('Evaluated EM netlist hash mismatch')
        try:
            physical = automatic_em_bindings(
                **{k + '_path': v for k, v in extraction['paths'].items()},
                hashes=extraction['hashes'],
                top_cell=top_cell,
            )
            mesh_context.update(bindings=physical['bindings'], physical_binding=physical)
        except (ValueError, OSError) as exc:
            _low = str(exc).lower()
            if any(_tok in _low for _tok in ('sha256 mismatch', 'hash mismatch', 'checksum')):
                raise RuntimeError(f'EM evidence integrity error: {exc}') from exc
            mesh_context['binding_error'] = str(exc)
    network = mesh_context.get('physical_binding', {}).get('substrate', {})
    if network.get('rail_destinations'):
        instrumented += '* ALB_EM_SUBSTRATE_BOUNDARY_NODES: ' + ' '.join(sorted(network['rail_destinations'])) + '\n'

    header = next(line.split() for line in logical_lines(text) if line.lower().startswith('.subckt '))
    capture_settings = {'top': header[1], 'ports': header[2:]}
    (folder / 'source-dut.spice').write_text(text)
    sampler = None
    if context['task'].name.split('-')[1] == 'adb31':
        source, _ = guarded_source(context['task'])
        assignments = PureAssignments(source)
        sampler = (assignments.get('POWER_START_S'), assignments.get('POWER_STOP_S'))
    info = parse_pex_subckt(folder / 'source-dut.spice')

    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError('workers must be a positive integer')

    # Run per-corner EM ngspice captures in parallel across corners (bounded by
    # workers and the active sim_slot_scope), while strictly serializing collect()
    # + immediate .raw cleanup under collect_lock so heavy transient circuits
    # (e.g. adb22) never parse multiple corners of raw waveforms in RAM at once
    # and shared mesh_context caches remain thread-safe and deterministic.
    retain_raws = os.environ.get('ALB_RETAIN_NATIVE_RAWS', '').strip().lower() in ('1', 'true', 'yes')
    all_cleaned, total_freed = [], 0
    observed_ports = None
    all_covered = []
    max_abs = {}
    max_rms = {}
    all_receipts = {}
    all_rms_receipts = {}
    all_branch_cases = {}
    all_mesh_cases = {}
    all_ac_diag = {}
    all_phys_ac_diag = {}
    all_sp_diag = {}
    klu_dc_kcl_fallbacks = {}
    all_full_passed = True
    corner_phrase = _corner_scope_phrase(corners)
    collect_lock = threading.Lock()
    collect_aborted = threading.Event()
    instrumented_sha = hashlib.sha256(instrumented.encode()).hexdigest()

    def _collect_capture_dir(cap_dir, corner):
        corner_rows = []
        for cap_path in sorted((cap_dir / 'executed-decks').glob('*/capture.json')):
            row = json.loads(cap_path.read_text())
            if row.get('returncode') != 0:
                continue
            if checksum(cap_path.parent / 'original-deck.spi') != row['deck_sha256']:
                raise ValueError('Captured EM deck changed: ' + corner.name)
            corner_rows.append({'directory': str(cap_path.parent), 'corner': corner.name, **row})
        if not corner_rows:
            raise ValueError('EM capture produced no passing simulation calls for corner ' + corner.name)
        corner_capture = {
            'status': 'captured',
            'full_native_schedule_passed': True,
            'driver_sha256': native_plan['driver_sha256'],
            'netlist_sha256': instrumented_sha,
            'decks': corner_rows,
            'corners': [corner.name],
            'scope': f'Native benches captured for direct_electrical EM ({corner.name})',
        }
        c_cur = collect(
            corner_capture, sampler_window=sampler, pex_info=info,
            branch_geometry=current_context.get('pex_branch_geometry'),
            terminal_sensors=terminal_sensors, mesh_context=mesh_context,
            max_workers=workers, slot_pool=current_sim_slot_pool(),
        )
        return corner_rows, c_cur

    def _capture_and_collect(item):
        idx, corner = item
        if collect_aborted.is_set():
            return None
        capture_dir = folder / f'{idx}-{corner.name}-capture'
        em_receipt_path = (
            unbcsm.allocate_receipt_path(capture_dir, tag=f'em-{corner.name}')
            if unbcsm is not None else (capture_dir / 'alb-solver-receipt.json')
        )
        start_epoch = unbcsm.corner_epoch(corner.name) if unbcsm is not None else None
        env_ctx = (
            adapter.native_extra_env_scope(unbcsm.env_for_run(receipt_path=em_receipt_path, corner_name=corner.name))
            if unbcsm is not None else nullcontext()
        )
        try:
            with env_ctx:
                em_observed = runner(
                    context['task'], instrumented, capture_dir, corner, native_plan,
                    capture_settings=capture_settings,
                )
        except BaseException:
            collect_aborted.set()
            raise
        if unbcsm is not None:
            try:
                if re_eval_sb_fn is not None and em_receipt_path.is_file():
                    # Reconcile any solver escalation triggered during EM capture.
                    unbcsm.reconcile_variant_receipt(
                        corner, [em_receipt_path], re_eval_sb_fn=re_eval_sb_fn,
                        start_epoch=start_epoch, allow_variant_subset=True,
                    )
                unbcsm.get_nominal(corner.name)
            except SolverParityError:
                # EM is a standalone physical current measurement; peer SB errors do not poison EM.
                pass
            except BaseException:
                collect_aborted.set()
                raise
        klu_retry_decks = []
        klu_retry_dc_only = False
        cleaned, freed = [], 0
        with collect_lock:
            if collect_aborted.is_set():
                return None
            try:
                corner_rows, c_cur = _collect_capture_dir(capture_dir, corner)
                klu_retry_decks, klu_retry_dc_only = _klu_dc_kcl_failed_decks(
                    c_cur, corner_rows, receipt_path=em_receipt_path, corner_name=corner.name,
                )
                cleaned, freed = (
                    ([], 0) if retain_raws else _cleanup_raw_files(capture_dir / 'executed-decks')
                )
            except BaseException as exc:
                collect_aborted.set()
                # Clear traceback frame locals (e.g. large parsed waveform arrays in collect())
                # before releasing collect_lock so failed corners never retain waveform RAM.
                tb = exc.__traceback__
                if tb is not None:
                    traceback.clear_frames(tb)
                tb = None
                exc.__cause__ = None
                exc.__context__ = None
                exc = exc.with_traceback(None)
                gc.collect()
                raise exc from None
            finally:
                gc.collect()

        fallback_meta = None
        if klu_retry_decks or klu_retry_dc_only:
            # ngspice-47 KLU LU-factorization precision bug on large multi-node DC RC meshes
            # (e.g. high-impedance node: 2.9e-7 A KLU residual vs 3.9e-15 A Sparse residual). Retry
            # ONCE on Sparse outside collect_lock; genuine Sparse KCL failures remain fail_closed.
            retry_dir = folder / f'{idx}-{corner.name}-capture-sparse-kcl'
            retry_receipt = (
                unbcsm.allocate_receipt_path(retry_dir, tag=f'em-{corner.name}-sparse-kcl')
                if unbcsm is not None else (retry_dir / 'alb-solver-receipt-sparse-kcl.json')
            )
            retry_env = (
                unbcsm.env_for_run(receipt_path=retry_receipt, corner_name=corner.name)
                if unbcsm is not None else {'ALB_SOLVER_RECEIPT_PATH': str(retry_receipt.resolve())}
            )
            if klu_retry_dc_only:
                retry_env['ALB_CAPTURE_SPARSE_DC_ONLY'] = '1'
            elif klu_retry_decks:
                retry_env['ALB_CAPTURE_SPARSE_DECKS'] = ','.join(klu_retry_decks)
            try:
                with adapter.native_extra_env_scope(retry_env):
                    runner(
                        context['task'], instrumented, retry_dir, corner, native_plan,
                        capture_settings=capture_settings,
                    )
            except BaseException as exc:
                collect_aborted.set()
                raise
            with collect_lock:
                if collect_aborted.is_set():
                    return None
                try:
                    _retry_rows, c_cur = _collect_capture_dir(retry_dir, corner)
                    r_cleaned, r_freed = (
                        ([], 0) if retain_raws else _cleanup_raw_files(retry_dir / 'executed-decks')
                    )
                    cleaned.extend(r_cleaned)
                    freed += r_freed
                except BaseException as exc:
                    collect_aborted.set()
                    tb = exc.__traceback__
                    if tb is not None:
                        traceback.clear_frames(tb)
                    tb = None
                    exc.__cause__ = None
                    exc.__context__ = None
                    exc = exc.with_traceback(None)
                    gc.collect()
                    raise exc from None
                finally:
                    gc.collect()
            fallback_meta = {
                'trigger': 'klu_dc_boundary_kcl_failed',
                'decks': list(klu_retry_decks),
                'dc_only_fallback': bool(klu_retry_dc_only),
                'retry_solver': 'sparse',
            }
        return idx, corner.name, c_cur, cleaned, freed, fallback_meta

    em_workers = max(1, min(workers, len(corners))) if corners else 1
    corner_entries = ordered_map(_capture_and_collect, list(enumerate(corners)), em_workers)
    if any(entry is None for entry in corner_entries):
        raise RuntimeError('EM corner capture aborted after peer corner failure')

    for _idx, corner_name, c_cur, cleaned, freed, fallback_meta in corner_entries:
        if fallback_meta is not None:
            klu_dc_kcl_fallbacks[corner_name] = fallback_meta
        c_ports = set(c_cur.get('max_abs_current_a', {}))
        if observed_ports is None:
            observed_ports = c_ports
        elif c_ports != observed_ports:
            raise ValueError('Native DUT port coverage changes across EM corners')
        prefix = f'{corner_name}:'
        all_full_passed = all_full_passed and bool(c_cur.get('original_full_schedule_passed', True))
        all_covered.extend(prefix + k for k in c_cur.get('covered_cases', ()))
        for port, val in c_cur.get('max_abs_current_a', {}).items():
            max_abs[port] = max(max_abs.get(port, 0.0), float(val))
        for port, val in c_cur.get('max_rms_current_a', {}).items():
            max_rms[port] = max(max_rms.get(port, 0.0), float(val))
        for k, v in c_cur.get('receipts', {}).items():
            all_receipts[prefix + k] = v
        for k, v in c_cur.get('rms_receipts', {}).items():
            all_rms_receipts[prefix + k] = v
        for k, v in c_cur.get('kirchhoff_cases', {}).items():
            all_branch_cases[prefix + k] = v
        for k, v in c_cur.get('gds_mesh_cases', {}).items():
            all_mesh_cases[prefix + k] = v
        for k, v in c_cur.get('transfer_function_unit_ac_diagnostic', {}).items():
            all_ac_diag[prefix + k] = v
        for k, v in c_cur.get('physical_amplitude_ac_diagnostic', {}).items():
            all_phys_ac_diag[prefix + k] = v
        for k, v in c_cur.get('sp_multiport_diagnostic', {}).items():
            all_sp_diag[prefix + k] = v
        all_cleaned.extend(cleaned)
        total_freed += freed
    del corner_entries
    gc.collect()

    currents = {
        'status': 'measured',
        'covered_cases': all_covered,
        'max_abs_current_a': max_abs,
        'max_rms_current_a': max_rms,
        'receipts': all_receipts,
        'rms_receipts': all_rms_receipts,
        'kirchhoff_cases': all_branch_cases,
        'gds_mesh_cases': all_mesh_cases,
        'transfer_function_unit_ac_diagnostic': all_ac_diag,
        'physical_amplitude_ac_diagnostic': all_phys_ac_diag,
        'sp_multiport_diagnostic': all_sp_diag,
        'original_full_schedule_passed': all_full_passed,
        'scope': f'Standard PVT {corner_phrase} native benches captured per-corner for direct_electrical EM',
    }
    currents['terminal_sensor_definitions'] = terminal_sensors
    currents['terminal_binding_provenance'] = mesh_context.get('physical_binding', {}).get(
        'provenance', current_context.get('terminal_binding_provenance', {}),
    )
    currents['substrate_terminal_binding'] = public_em_data({
        key: network[key] for key in (
            'method', 'resistors', 'body_sensors', 'rail_destinations',
            'internal_nodes', 'extended_resistors', 'unbound',
        ) if key in network
    })
    currents['terminal_binding_unresolved'] = mesh_context.get('physical_binding', {}).get('unbound', {})
    if mesh_context.get('binding_error'):
        currents['terminal_binding_error'] = mesh_context['binding_error']
    write_json(folder / 'alb_native_currents.json', currents, overwrite=True)
    if all_cleaned:
        write_json(folder / 'alb_raw_cleanup_manifest.json', {
            'retained': False, 'cleaned_count': len(all_cleaned), 'freed_bytes': total_freed, 'files': all_cleaned,
        }, overwrite=True)
    gc.collect()

    measured = {port: value * 1000 for port, value in currents['max_abs_current_a'].items() if value > 0}
    capacities = analyze_gds_em_with_real_currents(context['gds'], measured, pex_info=info, top_cell=top_cell)
    rms_measured = {p: v * 1000 for p, v in currents.get('max_rms_current_a', {}).items() if v > 0}
    rms_capacities = (
        analyze_gds_em_with_real_currents(
            context['gds'], rms_measured, pex_info=info, metal_rms=True, via_dc_currents_ma=measured, top_cell=top_cell,
        ) if rms_measured else {'nets': {}}
    )
    margins = {}
    for port, current in measured.items():
        matches = [row for name, row in capacities['nets'].items() if name.casefold() == port.casefold()]
        if len(matches) == 1 and matches[0].get('status') == 'measured':
            margins[port] = matches[0]['max_em_safe_current_ma'] / current
    rms_margins = {}
    for port, current in rms_measured.items():
        matches = [r for n, r in rms_capacities['nets'].items() if n.casefold() == port.casefold()]
        if len(matches) == 1 and matches[0].get('status') == 'measured':
            rms_margins[port] = matches[0]['max_em_safe_current_ma'] / current
    spof = timed_probe('n_spof', analyze_single_via_fault_tolerance, context['gds'], top_cell=top_cell)
    density = local_max_metal_density(context['gds'], top_cell=top_cell)
    cases = currents.get('kirchhoff_cases', {})
    complete = bool(cases) and all(r['status'] == 'measured' for r in cases.values())
    exact = [r['kirchhoff_em_margin'] for r in cases.values() if r.get('kirchhoff_em_margin') is not None]
    branch_margin = min(exact) if complete and exact else None
    provenance = current_context.get('branch_geometry_provenance', {})
    has_geometry = bool(current_context.get('pex_branch_geometry')) or any(r.get('geometry') for r in info.get('resistors', []))
    fallback = not has_geometry and provenance.get('status') not in ('fail_closed', 'partial', 'provided', 'derived')
    mesh_cases = currents.get('gds_mesh_cases', {})
    mesh_complete = (
        bool(mesh_cases) and set(mesh_cases) == set(currents['covered_cases'])
        and all(r.get('status') == 'measured' and r.get('EM_min_margin') is not None for r in mesh_cases.values())
    )
    mesh_margin = min(r['EM_min_margin'] for r in mesh_cases.values()) if mesh_complete else None
    primary = mesh_margin if fallback else branch_margin
    if context.get('allow_corner_subset'):
        cnames = {c.name.upper() for c in corners}
        corner_scope = str(
            context.get('corner_envelope_scope')
            or ('nominal_tt_only' if cnames == {'TT'} else 'selected_corner_subset')
        )
    else:
        corner_scope = validate_direct_corner_envelope(context['task'], corners)
    em_result = {
        'status': 'measured' if primary is not None else 'fail_closed',
        'reason': (
            (f'Direct {corner_phrase} native terminal currents solved on the GDS resistive mesh' if fallback
             else f'Direct {corner_phrase} native branch currents and geometry assessed')
            if primary is not None else 'Incomplete current/geometry/official-limit coverage'
        ),
        'em_branch_mode': 'gds_kirchhoff_mesh' if fallback else 'kirchhoff_branch_exact',
        'em_capture_scope': corner_scope,
        'corners': [c.name for c in corners],
        'EM_min_margin': primary,
        'kirchhoff_em_margin': primary,
        'gds_mesh_cases': mesh_cases,
        'branch_geometry_provenance': provenance,
        'terminal_binding_provenance': currents.get('terminal_binding_provenance'),
        'terminal_binding_unresolved': currents.get('terminal_binding_unresolved'),
        'substrate_terminal_binding': currents.get('substrate_terminal_binding'),
        'kcl_residual_a': max((r.get('kcl_residual_a', 0.0) for r in mesh_cases.values()), default=0.0),
        'dinic_capacity_upper_bound_margin': min(margins.values(), default=None),
        **temperature_audit(primary),
        'dinic_em_margin': min(margins.values(), default=None),
        'per_port_EM_margin': margins,
        'per_port_RMS_margin': rms_margins,
        'N_SPOF': spof['overall']['small_p_failure_slope_n_spof'],
        'n_spof_feol_licon': spof.get('n_spof_feol_licon'),
        'local_max_metal_density': density['local_max_metal_density'],
        'metal_density_audit': density,
        'dc_envelope_port_currents_a': currents.get('max_abs_current_a', {}),
        'rms_port_currents_a': currents.get('max_rms_current_a', {}),
        'kirchhoff_cases': cases,
        'evidence': ['native-current-envelope/alb_native_currents.json'],
        'capacities': capacities,
        'current_case_count': len(currents['covered_cases']),
        **({'em_klu_dc_kcl_sparse_fallback': klu_dc_kcl_fallbacks} if klu_dc_kcl_fallbacks else {}),
    }
    write_json(folder / 'em-native.json', em_result, overwrite=True)
    return em_result


def _emit_topology_matched_variants(netlist, scenario_perturbations, *, pdk_sources=None):
    """Build baseline + scenario decks with zero-padding retirement and static Vsrc topology invariant verification.

    - Model-rewriting shells (`fractional_r`, `fractional_c`, CD clones): keep explicit zero-scale
      model clones in `variants['baseline']` so real zero-model identity simulation always executes.
    - Pure series-voltage-source shells (`vth_v`, `body_v`, `vbe_v`): NEVER emit `Valb_native_*`
      Vsrcs with `DC 0`! When no R/C model clones exist, `variants['baseline'] == netlist`
      (byte-identical -> reuses State-0 SB with 0.0000% drift and zero extra simulation).
    - Every perturbed netlist that inserts non-zero `Valb_native_*` Vsrcs is statically verified
      by `verify_series_vsrc_topology_invariant(...)` before returning.
    """
    from beyonddrc_stage2.native_perturbation_adapter import emit_perturbed_netlist

    model_rewrite_union = {}
    for pert in scenario_perturbations.values():
        for dev, fields in pert.items():
            for field in fields:
                if field in _MODEL_REWRITE_FIELDS:
                    model_rewrite_union.setdefault(dev, {})[field] = 0.0

    has_rc_clones = bool(model_rewrite_union)
    if has_rc_clones:
        variants = {'baseline': emit_perturbed_netlist(netlist, model_rewrite_union, pdk_sources=pdk_sources)[0]}
    else:
        variants = {'baseline': netlist}

    for label, pert in scenario_perturbations.items():
        filtered = {}
        # Preserve zero-scale model clones for any R/C device cloned in baseline
        for dev, fields in model_rewrite_union.items():
            filtered[dev] = dict(fields)
        expected_pin2 = {}
        expected_pin4 = {}
        for dev, fields in pert.items():
            for field, val in fields.items():
                fval = float(val)
                if field in _SERIES_VSRC_FIELDS:
                    if fval == 0.0:
                        continue
                    filtered.setdefault(dev, {})[field] = fval
                    if field == 'body_v':
                        expected_pin4[dev] = fval
                    else:
                        expected_pin2[dev] = fval
                else:
                    filtered.setdefault(dev, {})[field] = fval
        if filtered:
            emitted = emit_perturbed_netlist(netlist, filtered, pdk_sources=pdk_sources)[0]
            if expected_pin2:
                verify_series_vsrc_topology_invariant(
                    netlist, emitted, expected_pin2, pin_index=2,
                    allow_rc_clones=(has_rc_clones or bool(expected_pin4)),
                )
            if expected_pin4:
                verify_series_vsrc_topology_invariant(
                    netlist, emitted, expected_pin4, pin_index=4,
                    allow_rc_clones=(has_rc_clones or bool(expected_pin2)),
                )
            variants[label] = emitted
        else:
            variants[label] = netlist
    return variants


def _lpt_ordered_corners(corners):
    """Order corners heaviest/stiffest first (SS -> FF -> TT -> others) for LPT worker scheduling."""
    rank = {'SS': 0, 'FF': 1, 'SF': 2, 'FS': 3, 'TT': 4}
    return sorted(list(corners), key=lambda c: (rank.get(c.name.upper(), 5), c.name))


def _plan_multi_process_dependencies(native_plan):
    """Return sorted uppercase process names if any native measurement spans >1 process corner."""
    if not isinstance(native_plan, dict):
        return ()
    procs = set()
    for dep in native_plan.get('measurement_dependencies', ()) or ():
        if not isinstance(dep, dict):
            continue
        for pt in dep.get('native_points', ()) or ():
            if isinstance(pt, (list, tuple)) and pt and isinstance(pt[0], str):
                p = pt[0].strip().upper()
                if p in ('TT', 'SS', 'FF', 'SF', 'FS'):
                    procs.add(p)
    return tuple(sorted(procs)) if len(procs) > 1 else ()


_DIRECT_SUBSTRATE_DC_SIGNED_SIDES = ('+W', '-W', '+E', '-E', '+S', '-S', '+N', '-N')


def _resolve_bipolar_substrate_dc_scenarios(substrate_body_members):
    """Resolve 8 canonical bipolar (+-I) W/E/S/N DC substrate scenarios from 8 signed or 4 unsigned PDE edges.

    Emits canonical scenario labels `'+:W'`, `'-:W'`, ..., `'-:N'` so `per_member_corner` keys follow
    the exact cross-PR canonical format `f'{cname}:{rho_prefix}:{sign}:{side}'` (matching PR #386).
    """
    sides = ('W', 'E', 'S', 'N')
    signed_patterns = (
        lambda p, s: (f'{p}:+:{s}', f'{p}:-:{s}'),
        lambda p, s: (f'{p}:+{s}', f'{p}:-{s}'),
        lambda p, s: (f'{p}:{s}+', f'{p}:{s}-'),
        lambda p, s: (f'{p}:{s}:+', f'{p}:{s}:-'),
        lambda p, s: (f'{p}:{s}_pos', f'{p}:{s}_neg'),
    )
    for candidate in (f'rho{DIRECT_SUBSTRATE_DC_RHO}', f'rho{int(DIRECT_SUBSTRATE_DC_RHO)}'):
        for pat in signed_patterns:
            if all(k in substrate_body_members for s in sides for k in pat(candidate, s)):
                scenarios = {}
                for s in sides:
                    pos_k, neg_k = pat(candidate, s)
                    scenarios[f'+:{s}'] = (substrate_body_members[pos_k], 1.0)
                    scenarios[f'-:{s}'] = (substrate_body_members[neg_k], 1.0)
                return candidate, scenarios, True
        if all(f'{candidate}:{s}' in substrate_body_members for s in sides):
            scenarios = {}
            for s in sides:
                coeffs = substrate_body_members[f'{candidate}:{s}']
                scenarios[f'+:{s}'] = (coeffs, 1.0)
                scenarios[f'-:{s}'] = (coeffs, -1.0)
            return candidate, scenarios, False
    raise ValueError('Missing nominal 10x substrate DC PDE members (W/E/S/N)')


def _resolve_direct_substrate_dc_members(substrate_body_members):
    """Resolve nominal 10x DC substrate transfer coefficients for all 8 signed sides (±W/±E/±S/±N).

    Prefers explicit signed members (rho10:+W/-W/... or rho10:+:W/-:W/...) produced from per_signed_side;
    falls back to exact linear negation V(-I) = -V(+I) for legacy 4-side maps (rho10:W/E/S/N).
    """
    from beyonddrc_stage2 import native_perturbation_adapter as adapter

    candidates = (f'rho{DIRECT_SUBSTRATE_DC_RHO}', f'rho{int(DIRECT_SUBSTRATE_DC_RHO)}')
    for candidate in candidates:
        if all(f'{candidate}:{s}' in substrate_body_members for s in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES):
            coeffs = {s: substrate_body_members[f'{candidate}:{s}'] for s in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES}
            return candidate, coeffs, 'explicit_signed'
        if all(f'{candidate}:{s[0]}:{s[1:]}' in substrate_body_members for s in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES):
            coeffs = {s: substrate_body_members[f'{candidate}:{s[0]}:{s[1:]}'] for s in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES}
            return candidate, coeffs, 'explicit_signed'
    for candidate in candidates:
        if all(f'{candidate}:{s}' in substrate_body_members for s in ('W', 'E', 'S', 'N')):
            coeffs = {}
            for side in ('W', 'E', 'S', 'N'):
                pos = substrate_body_members[f'{candidate}:{side}']
                coeffs['+' + side] = pos
                coeffs['-' + side] = adapter.scale_perturbations(pos, -1.0)
            return candidate, coeffs, 'derived_by_linearity'
    raise ValueError('Missing nominal 10x substrate DC PDE members (±W/±E/±S/±N or W/E/S/N)')


def _substrate_metric_slice(row):
    fields = ('status', 'baseline', 'perturbed', 'amplitude', 'margin_0', 'adverse_delta',
              'secant_slope', 'normalized_pure_slope', 'passes_contract', 'g_fail',
              'response_space', 'g_fail_infinite')
    return {key: row[key] for key in fields if key in row}


def _run_direct_substrate_dc(
    task, text, out, corners, native_plan, bundle, substrate_body_members,
    *, runner, alter_batch, workers, skip_tran, nominal_baselines,
    actual_pitch_um=None, unbcsm=None, re_eval_sb_fn=None,
    stress_options=None,
):
    """3D FVM DC PDE at nominal 10x deep-substrate ratio, bipolar ±W/±E/±S/±N across TT/SS/FF."""
    from beyonddrc_stage2 import native_perturbation_adapter as adapter
    from beyonddrc_stage2.sim_runtime import ordered_map, reject_retired_alter_batch
    from beyonddrc_stage2.substrate_thermal_pde_probe import SUBSTRATE_DC_MODEL_VERSION
    reject_retired_alter_batch(alter_batch)

    rho_prefix, coeffs_by_signed_side, polarity_source = _resolve_direct_substrate_dc_members(
        substrate_body_members,
    )
    amp_a = _safe_body_current(coeffs_by_signed_side, DIRECT_SUBSTRATE_DC_AMPLITUDE_A)
    perts = {
        signed_side: adapter.scale_perturbations(coeffs_by_signed_side[signed_side], amp_a)
        for signed_side in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES
    }
    variants = _emit_topology_matched_variants(text, perts)

    def _make_sub_at_scale(signed_side, g_mid):
        pert = adapter.scale_perturbations(coeffs_by_signed_side[signed_side], float(g_mid))
        return _emit_topology_matched_variants(text, {signed_side: pert})[signed_side]

    def _eval_corner(corner):
        c_bundle = adapter.applicable_bundle(bundle, native_plan, corner)
        _, resp = _run_variants_with_guards(
            task, text, variants,
            out / 'electrical_substrate_3d' / corner.name, corner, native_plan, c_bundle,
            label='Substrate DC', runner=runner, alter_batch=alter_batch, workers=workers,
            skip_tran=skip_tran, nominal_baselines=nominal_baselines,
            unbcsm=unbcsm, re_eval_sb_fn=re_eval_sb_fn,
            scenario_amps={s: amp_a for s in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES},
            make_variant_at_scale=_make_sub_at_scale,
            stress_options=stress_options,
            nominal_amplitudes={k: DIRECT_SUBSTRATE_DC_AMPLITUDE_A for k in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES},
            safe_amplitude=lambda g: _safe_body_current(coeffs_by_signed_side, g),
        )
        resp['corner'] = corner.name
        return corner.name, resp

    raw_rows = dict(ordered_map(_eval_corner, _lpt_ordered_corners(corners), workers))
    corner_rows = [(c.name, raw_rows[c.name]) for c in corners]
    per_member = {}
    for cname, resp in corner_rows:
        per_scen = resp.get('per_scenario') if isinstance(resp, dict) else None
        if not isinstance(per_scen, dict):
            continue
        for signed_side in _DIRECT_SUBSTRATE_DC_SIGNED_SIDES:
            if signed_side not in per_scen:
                continue
            sign, side = signed_side[0], signed_side[1:]
            row = dict(per_scen[signed_side])
            row['per_metric'] = {
                metric: _substrate_metric_slice(values['per_scenario'][signed_side])
                for metric, values in resp.get('per_metric', {}).items()
                if signed_side in values.get('per_scenario', {})
            }
            if 'amplitude_levels' in resp:
                row['amplitude_levels'] = [
                    {'multiplier': level['multiplier'],
                     **level.get('per_scenario', {}).get(signed_side, {}),
                     'per_metric': {m: _substrate_metric_slice(v['per_scenario'][signed_side])
                                    for m, v in level.get('per_metric', {}).items()
                                    if signed_side in v.get('per_scenario', {})}}
                    for level in resp['amplitude_levels']
                ]
            per_member[f'{cname}:{rho_prefix}:{sign}:{side}'] = row
    agg = _aggregate_direct_responses(
        [resp for _, resp in corner_rows],
        ok_reason=f'Direct {_corner_scope_phrase(corners)} 3D FVM substrate DC stress (±W/±E/±S/±N)',
        fail_reason='Missing/failed direct substrate DC response',
    )
    return {
        **agg,
        'substrate_dc_model': SUBSTRATE_DC_MODEL_VERSION,
        **({'actual_pitch_um': float(actual_pitch_um)} if actual_pitch_um is not None else {}),
        'rho_epi_over_sub': DIRECT_SUBSTRATE_DC_RHO,
        'amplitude_a': next((v.get('actual_amplitude', amp_a) for v in per_member.values()), amp_a),
        'requested_amplitude_a': next((v.get('requested_amplitude', DIRECT_SUBSTRATE_DC_AMPLITUDE_A)
                                       for v in per_member.values()), DIRECT_SUBSTRATE_DC_AMPLITUDE_A),
        'actual_amplitude_a': next((v.get('actual_amplitude', amp_a) for v in per_member.values()), amp_a),
        'clamped': any(v.get('clamped', amp_a != DIRECT_SUBSTRATE_DC_AMPLITUDE_A) for v in per_member.values()),
        'bipolar_injection': True,
        'input_map_presigned': (polarity_source == 'explicit_signed'),
        'injection_signs': ['+', '-'],
        'polarity_source': polarity_source,
        'signed_sides': list(_DIRECT_SUBSTRATE_DC_SIGNED_SIDES),
        'corners': [c.name for c in corners],
        'bench_scope': 'op_ac_dc' if skip_tran else 'full_with_tran',
        'execution': adapter._family_execution(out / 'electrical_substrate_3d', workers, alter_batch),
        **_stress_family_metadata(per_member),
        'per_member_corner': per_member,
    }


def _callable_accepts_kwarg(fn, name: str) -> bool:
    """Return True iff `fn` accepts keyword argument `name` (or `**kwargs`)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if name in params:
        return params[name].kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _validate_sim_timeout_sec(raw_timeout):
    """Validate optional positive finite `sim_timeout_sec`."""
    if raw_timeout is None:
        return None
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
        raise ValueError(f'sim_timeout_sec must be a positive number, got {raw_timeout!r}')
    val = float(raw_timeout)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f'sim_timeout_sec must be a positive number, got {raw_timeout!r}')
    return val


def _parse_sim_timeout_env_str(raw_val):
    """Parse optional `ALB_SIM_TIMEOUT_SEC` string value into validated positive float."""
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if not s:
        return None
    try:
        val = float(s)
    except ValueError as exc:
        raise ValueError(f'Invalid ALB_SIM_TIMEOUT_SEC value: {raw_val!r}') from exc
    return _validate_sim_timeout_sec(val)


def _resolve_effective_sim_timeout_sec(explicit_timeout, caller_extra_env):
    """Resolve effective `sim_timeout_sec`: explicit arg -> caller_extra_env -> os.environ -> None."""
    if explicit_timeout is not None:
        return _validate_sim_timeout_sec(explicit_timeout)
    if caller_extra_env:
        env_val = _parse_sim_timeout_env_str(caller_extra_env.get('ALB_SIM_TIMEOUT_SEC'))
        if env_val is not None:
            return env_val
    return _parse_sim_timeout_env_str(os.environ.get('ALB_SIM_TIMEOUT_SEC'))


def _wrap_runner_with_timeout(base_runner, sim_timeout_sec):
    """Wire `sim_timeout_sec` into runner kwargs (`sim_timeout_sec`/`timeout`) and `ALB_SIM_TIMEOUT_SEC` env."""
    if sim_timeout_sec is None:
        return base_runner
    from beyonddrc_stage2 import native_perturbation_adapter as adapter

    sim_timeout_int = max(1, int(math.ceil(float(sim_timeout_sec))))
    outer_timeout_default = None
    try:
        sig = inspect.signature(base_runner)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        explicit_sim_timeout = 'sim_timeout_sec' in params
        explicit_timeout = 'timeout' in params
        explicit_timeout_sec = 'timeout_sec' in params
        accepts_sim_timeout = explicit_sim_timeout or (
            has_var_kw and not explicit_timeout and not explicit_timeout_sec
        )
        accepts_timeout = (not accepts_sim_timeout) and (explicit_timeout or has_var_kw)
        accepts_timeout_sec = (not accepts_sim_timeout) and explicit_timeout_sec and not accepts_timeout
        if explicit_timeout:
            t_default = params['timeout'].default
            if isinstance(t_default, (int, float)) and not isinstance(t_default, bool):
                outer_timeout_default = float(t_default)
    except (TypeError, ValueError):
        accepts_sim_timeout = False
        accepts_timeout = False
        accepts_timeout_sec = False

    def _timeout_runner(task, netlist, output, corner, plan, **kwargs):
        call_kw = dict(kwargs)
        if accepts_sim_timeout:
            if 'sim_timeout_sec' not in call_kw:
                call_kw['sim_timeout_sec'] = sim_timeout_int
            # Do NOT clamp multi-bench outer `timeout` (e.g. run_native default 7200s)
            # down to per-sim `sim_timeout_sec` (e.g. 1200s). Only raise outer timeout
            # if `sim_timeout_sec` itself exceeds the runner's numeric default timeout.
            if (
                'timeout' not in call_kw
                and outer_timeout_default is not None
                and float(sim_timeout_sec) > outer_timeout_default
            ):
                call_kw['timeout'] = float(sim_timeout_sec)
        elif accepts_timeout and 'timeout' not in call_kw:
            call_kw['timeout'] = float(sim_timeout_sec)
        elif accepts_timeout_sec and 'timeout_sec' not in call_kw:
            call_kw['timeout_sec'] = float(sim_timeout_sec)
        with adapter.native_extra_env_scope({'ALB_SIM_TIMEOUT_SEC': str(sim_timeout_int)}):
            return base_runner(task, netlist, output, corner, plan, **call_kw)

    return _timeout_runner


CANONICAL_DIRECT_FAMILIES = (
    'yield_lifetime',
    'spatial_mismatch',
    'substrate_3d',
)


def _resolve_direct_corners(task, *, corner_mode=None, selected_corners=None):
    """Resolve effective native corners with strict offline default and explicit online subset support."""
    from beyonddrc_stage2.runtime_helpers import native_corners

    all_corners = tuple(native_corners(task, include_skewed=False))
    if selected_corners is not None:
        raw_list = list(selected_corners)
        if not raw_list:
            raise ValueError('selected_corners must be non-empty when provided')
        chosen = []
        for item in raw_list:
            if isinstance(item, protocol.Corner):
                matches = [c for c in all_corners if c == item]
            elif isinstance(item, dict) and item.get('name'):
                cname = str(item['name']).strip().upper()
                matches = [
                    c for c in all_corners
                    if c.name.upper() == cname
                    and (item.get('voltage_v') is None or abs(c.voltage_v - float(item['voltage_v'])) < 1e-6)
                    and (item.get('temperature_c') is None or abs(c.temperature_c - float(item['temperature_c'])) < 1e-6)
                ]
            else:
                cname = str(item).strip().upper()
                matches = [c for c in all_corners if c.name.upper() == cname]
            if not matches:
                raise ValueError(f'Requested corner {item!r} is not in native schedule for {Path(task).name}')
            for m in matches:
                if m not in chosen:
                    chosen.append(m)
        corners = tuple(chosen)
        full_names = {c.name.upper() for c in all_corners}
        chosen_names = {c.name.upper() for c in corners}
        if chosen_names == full_names:
            scope = validate_direct_corner_envelope(task, corners)
            return corners, scope, False
        scope = 'nominal_tt_only' if chosen_names == {'TT'} else 'selected_corner_subset'
        return corners, scope, True

    if corner_mode is not None:
        mode = str(corner_mode).strip().lower()
        if mode not in ('all', 'nominal'):
            raise ValueError(f'Unsupported corner_mode: {corner_mode!r}')
        if mode == 'nominal':
            tt = select_tt_corner(all_corners)
            return (tt,), 'nominal_tt_only', True

    scope = validate_direct_corner_envelope(task, all_corners)
    return all_corners, scope, False
