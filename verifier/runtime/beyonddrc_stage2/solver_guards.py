"""Reusable ngspice solver robustness guards against multi-solver audit artifacts.

Stdlib-only module (safe to copy beside private characterization drivers as
`alb_solver_guards.py`). Implements three surgical guards uncovered by the
46-case multi-solver audit:

1. `adb21` bandgap `TRAN_OP` fallback guard:
   Detect ngspice silent pseudo-transient OP fallback (`Transient op started`,
   `transient operating point`, `No convergence in DC operating point`,
   `Dynamic gmin stepping failed`), generate bounded alternate OP recovery
   decks (source-stepping `gminsteps=0`, tight tolerances, KLU, `noopiter`),
   and fail closed if no clean non-`TRAN_OP` operating point is achieved.

2. `adb36` `.dc` multi-root continuation guard:
   Detect isolated in-rail and out-of-rail multi-root branch jumps across DC
   sweeps (without peeking at acceptance thresholds), verify forward/reverse
   sweep & endpoint OP consistency, and evaluate dual `sparse(gminsteps=0)` +
   `tight(gminsteps=0)` recovery decisions (failing closed on contested roots
   while preserving genuine circuit defects).

3. General / `adb06` tolerance cross-check guard:
   Inject tight SPICE tolerances (`reltol=1e-6, abstol=1e-15, vntol=1e-9`)
   via deck rewriting or `ALB_TOLERANCE_OVERRIDE`, detect extreme/borderline
   perturbation sensitivity (`s >= 1.0` / borderline `s` / relative shift
   `>= 10%`), run tight-tolerance or KLU cross-check verification, and flag
   solver discrepancies (verdict flips or reading drift) instead of silently
   accepting default-tolerance Sparse artifacts.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import re
from typing import Any, Callable, Mapping, Sequence


# ---------------------------------------------------------------------------
# Shared SPICE option / tolerance injection helpers
# ---------------------------------------------------------------------------

DEFAULT_TIGHT_TOLERANCES: dict[str, str] = {
    'reltol': '1e-6',
    'abstol': '1e-15',
    'vntol': '1e-9',
}

_ALLOWED_TOLERANCE_KEYS = frozenset({
    'reltol',
    'abstol',
    'vntol',
    'chgtol',
    'gmin',
    'gminsteps',
    'srcsteps',
    'itl1',
    'itl2',
    'itl4',
})

_SPICE_NUMBER_RE = re.compile(
    r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?(?:meg|[tgkmunpf])?$',
    re.IGNORECASE,
)

_VDD_LINE_RE = re.compile(
    r'(?i)^VDD\s+vdd\s+vss\s+(?:DC\s+)?(\S+)(?:\s+AC\s+\S+)?$'
)
_VDD_TOKEN_RE = re.compile(
    r'(?i)^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf])?v?$'
)
_SI_SCALE = {
    't': 1e12,
    'g': 1e9,
    'meg': 1e6,
    'k': 1e3,
    'm': 1e-3,
    'u': 1e-6,
    'n': 1e-9,
    'p': 1e-12,
    'f': 1e-15,
}


def parse_vdd_supply(source: str) -> float:
    """Parse the unique positive finite `VDD vdd vss <val>` supply voltage from a SPICE deck."""
    vdd_lines = [
        line.strip()
        for line in (source or '').splitlines()
        if re.match(r'(?i)^\s*vdd\b', line)
    ]
    if len(vdd_lines) != 1:
        raise ValueError('Missing or ambiguous VDD supply in SPICE deck')
    line_m = _VDD_LINE_RE.fullmatch(vdd_lines[0])
    if not line_m:
        raise ValueError(f'Invalid VDD supply syntax in SPICE deck: {vdd_lines[0]}')
    tok_m = _VDD_TOKEN_RE.fullmatch(line_m.group(1))
    if not tok_m:
        raise ValueError(f'Invalid VDD supply token in SPICE deck: {line_m.group(1)}')
    scale = _SI_SCALE.get((tok_m.group(2) or '').lower(), 1.0)
    value = float(tok_m.group(1)) * scale
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f'Non-positive or non-finite VDD supply in SPICE deck: {line_m.group(1)}')
    return value


def _validate_tolerance_map(raw: Mapping[str, Any]) -> dict[str, str]:
    validated: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        if key not in _ALLOWED_TOLERANCE_KEYS:
            raise ValueError(f'Unsupported SPICE tolerance option key: {k!r}')
        if isinstance(v, bool):
            raise ValueError(f'Invalid boolean value for SPICE tolerance option {key!r}')
        val = str(v).strip()
        if not val or not _SPICE_NUMBER_RE.fullmatch(val):
            raise ValueError(f'Invalid numeric value for SPICE tolerance option {key!r}: {v!r}')
        # Reject overflow / non-finite scientific notation
        tok_m = _VDD_TOKEN_RE.fullmatch(val)
        if tok_m is None or not math.isfinite(float(tok_m.group(1))):
            raise ValueError(f'Non-finite value for SPICE tolerance option {key!r}: {v!r}')
        validated[key] = val
    if not validated:
        raise ValueError('Tolerance override mapping must not be empty')
    return validated


def parse_tolerance_override_env(env: Mapping[str, str] | None = None) -> dict[str, str] | None:
    """Parse `ALB_TOLERANCE_OVERRIDE` from environment.

    Supported formats:
      - unset / empty -> None
      - `'tight'` -> `DEFAULT_TIGHT_TOLERANCES` (`reltol=1e-6, abstol=1e-15, vntol=1e-9`)
      - JSON object string, e.g. `'{"reltol": "1e-6", "abstol": "1e-15", "vntol": "1e-9"}'`
      - Space/comma-separated `key=value` pairs, e.g. `'reltol=1e-6 abstol=1e-15 vntol=1e-9'`
    """
    environ = os.environ if env is None else env
    raw = str(environ.get('ALB_TOLERANCE_OVERRIDE', '') or '').strip()
    if not raw:
        return None
    if raw.lower() == 'tight':
        return dict(DEFAULT_TIGHT_TOLERANCES)
    if raw.startswith('{'):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError('ALB_TOLERANCE_OVERRIDE JSON must decode to an object')
        return _validate_tolerance_map(parsed)
    pairs: dict[str, str] = {}
    for token in re.split(r'[\s,]+', raw):
        if not token:
            continue
        if '=' not in token:
            raise ValueError(f'Invalid ALB_TOLERANCE_OVERRIDE token: {token!r}')
        k, v = token.split('=', 1)
        pairs[k] = v
    return _validate_tolerance_map(pairs)


def inject_tight_tolerances(
    source: str,
    tolerances: Mapping[str, Any] | None = None,
    *,
    return_changed: bool = False,
):
    """Inject or tighten SPICE tolerance options in-place on `.options` / `option` lines.

    Replaces existing `key=...` assignments in-place (ngspice ignores duplicate keys on
    earlier lines when overridden, or ignores a second key on the same line) and appends
    any missing keys onto the deck's `.options` line (or inserts a `.options ...` line
    before `.control` / after the title line if none exists).
    """
    tol_map = (
        dict(DEFAULT_TIGHT_TOLERANCES)
        if tolerances is None
        else _validate_tolerance_map(tolerances)
    )
    if not source:
        return (source, False) if return_changed else source

    lines = source.splitlines(keepends=True)
    in_control = False
    replaced_keys: set[str] = set()
    first_dot_opt_idx: int | None = None
    first_control_idx: int | None = None
    out: list[str] = []

    for idx, ln in enumerate(lines):
        if idx == 0:
            # Line 0 is always the SPICE deck title.
            out.append(ln)
            continue
        stripped = ln.strip()
        low = stripped.lower()
        if re.match(r'^\.control\b', low):
            in_control = True
            if first_control_idx is None:
                first_control_idx = len(out)
            out.append(ln)
            continue
        if re.match(r'^\.endc\b', low):
            in_control = False
            out.append(ln)
            continue
        if stripped.startswith(('*', ';', '$')):
            out.append(ln)
            continue
        is_dot_opt = (not in_control) and bool(re.match(r'^\.options?\b', low))
        is_ctrl_opt = in_control and bool(re.match(r'^options?\b', low))
        if is_dot_opt or is_ctrl_opt:
            updated = ln
            for key, val in tol_map.items():
                pat = re.compile(rf'\b{re.escape(key)}\s*=\s*[^\s;]+', re.IGNORECASE)
                if pat.search(updated):
                    updated = pat.sub(f'{key}={val}', updated)
                    replaced_keys.add(key)
            if is_dot_opt and first_dot_opt_idx is None:
                first_dot_opt_idx = len(out)
            out.append(updated)
            continue
        out.append(ln)

    missing = [f'{k}={v}' for k, v in tol_map.items() if k not in replaced_keys]
    if missing:
        suffix = ' '.join(missing)
        if first_dot_opt_idx is not None:
            target = out[first_dot_opt_idx]
            newline = '\r\n' if target.endswith('\r\n') else ('\n' if target.endswith('\n') else '')
            body = target[:-len(newline)] if newline else target
            out[first_dot_opt_idx] = f'{body} {suffix}{newline}'
        else:
            opt_line = f'.options {suffix}\n'
            if first_control_idx is not None:
                out.insert(first_control_idx, opt_line)
            else:
                insert_pos = 1 if out else 0
                if insert_pos == 1 and not out[0].endswith('\n'):
                    out[0] = out[0] + '\n'
                out.insert(insert_pos, opt_line)

    result = ''.join(out)
    if return_changed:
        return result, (result != source)
    return result


def inject_gminsteps_zero(source: str, *, noopiter: bool = False) -> str:
    """Enable source stepping (`gminsteps=0`) and optional `noopiter` on a SPICE deck."""
    if not source:
        return source
    updated = inject_tight_tolerances(source, {'gminsteps': '0'})
    if not noopiter:
        return updated
    lines = updated.splitlines(keepends=True)
    in_control = False
    for idx, ln in enumerate(lines):
        if idx == 0:
            continue
        low = ln.strip().lower()
        if re.match(r'^\.control\b', low):
            in_control = True
            continue
        if re.match(r'^\.endc\b', low):
            in_control = False
            continue
        if not in_control and re.match(r'^\.options?\b', low):
            if re.search(r'\bnoopiter\b', ln, re.IGNORECASE):
                return updated
            newline = '\r\n' if ln.endswith('\r\n') else ('\n' if ln.endswith('\n') else '')
            body = ln[:-len(newline)] if newline else ln
            lines[idx] = f'{body} noopiter{newline}'
            return ''.join(lines)
    # Fallback if somehow no .options line was present
    insert_pos = 1 if lines else 0
    lines.insert(insert_pos, '.options gminsteps=0 noopiter\n')
    return ''.join(lines)


# ---------------------------------------------------------------------------
# Guard 1: adb21 Bandgap TRAN_OP Fallback Guard
# ---------------------------------------------------------------------------

_TRAN_OP_MARKER_RE = re.compile(
    r'(?im)(?:'
    r'Note:\s+Transient\s+op\s+(?:started|finished)\b'
    r'|\btransient\s+operating\s+point\b'
    r'|\bpseudo[- ]?transient\b'
    r'|\bTRAN_OP\b'
    r')'
)
_NO_DC_CONV_RE = re.compile(
    r'(?im)(?:'
    r'No\s+convergence\s+in\s+DC\s+operating\s+point\b'
    r'|DC\s+solution\s+failed\b'
    r'|operating\s+point\s+failed\b'
    r')'
)
_DYN_GMIN_FAILED_RE = re.compile(
    r'(?im)Dynamic\s+gmin\s+stepping\s+failed\b'
)
_STEPPING_RECOVERED_RE = re.compile(
    r'(?im)^\s*Note:\s+(?:True\s+gmin|Source)\s+stepping\s+completed\b'
)
_ANY_STEPPING_FAILED_RE = re.compile(
    r'(?im)(?:Dynamic\s+gmin|True\s+gmin|Source)\s+stepping\s+failed\b'
)


@dataclass(frozen=True)
class TranOpDetection:
    """Structured result of scanning an ngspice OP log for TRAN_OP / DC-OP fallbacks."""

    detected: bool
    transient_op: bool
    no_dc_convergence: bool
    dynamic_gmin_failed: bool
    reasons: tuple[str, ...]


def detect_tran_op_fallback(
    log_text: str,
    *,
    allow_recovered_gmin: bool = False,
) -> TranOpDetection:
    """Detect silent `TRAN_OP` / pseudo-transient / DC-OP convergence fallback in ngspice logs.

    Parameters
    ----------
    log_text:
        Combined ngspice stdout/stderr log text.
    allow_recovered_gmin:
        When False (default, used for `adb21` OP sweeps), `Dynamic gmin stepping failed`
        is always flagged so the caller re-solves cleanly via source stepping (`gminsteps=0`).
        When True, `Dynamic gmin stepping failed` is suppressed ONLY if a subsequent
        `Note: (True gmin|Source) stepping completed` appears with no later failure and
        zero `transient_op` / `no_dc_convergence` markers.
    """
    text = log_text or ''
    transient_op = bool(_TRAN_OP_MARKER_RE.search(text))
    no_dc_conv = bool(_NO_DC_CONV_RE.search(text))
    dyn_gmin_failed = bool(_DYN_GMIN_FAILED_RE.search(text))

    effective_gmin_failed = dyn_gmin_failed
    if dyn_gmin_failed and allow_recovered_gmin and not transient_op and not no_dc_conv:
        completed = list(_STEPPING_RECOVERED_RE.finditer(text))
        if completed:
            last_ok = completed[-1].start()
            if not any(m.start() > last_ok for m in _ANY_STEPPING_FAILED_RE.finditer(text)):
                effective_gmin_failed = False

    reasons: list[str] = []
    if transient_op:
        reasons.append('transient_op_fallback')
    if no_dc_conv:
        reasons.append('no_dc_op_convergence')
    if effective_gmin_failed:
        reasons.append('dynamic_gmin_stepping_failed')
    return TranOpDetection(
        detected=bool(reasons),
        transient_op=transient_op,
        no_dc_convergence=no_dc_conv,
        dynamic_gmin_failed=effective_gmin_failed,
        reasons=tuple(reasons),
    )


def build_adb21_op_recovery_decks(deck_source: str) -> list[tuple[str, str, str]]:
    """Build ordered `(label, preferred_solver, deck_source)` recovery attempts for `adb21` OP.

    Each attempt uses real ngspice DC operating-point solving with alternate homotopy
    or tighter tolerances; callers MUST still reject any retry whose log triggers
    `detect_tran_op_fallback(...)`.
    """
    gmin0_src = inject_gminsteps_zero(deck_source)
    tight_gmin0_src = inject_tight_tolerances(gmin0_src, DEFAULT_TIGHT_TOLERANCES)
    noopiter_tight_src = inject_tight_tolerances(
        inject_gminsteps_zero(deck_source, noopiter=True),
        DEFAULT_TIGHT_TOLERANCES,
    )
    return [
        ('sparse_gmin0', 'sparse', gmin0_src),
        ('sparse_tight_gmin0', 'sparse', tight_gmin0_src),
        ('klu_gmin0', 'klu', gmin0_src),
        ('sparse_noopiter_tight', 'sparse', noopiter_tight_src),
    ]


# ---------------------------------------------------------------------------
# Guard 2: adb36 `.dc` Multi-Root Continuation Guard
# ---------------------------------------------------------------------------

def _extract_dc_point(row: Mapping[str, Any]) -> tuple[float, float, float]:
    x = float(row['command_v'] if 'command_v' in row else row['x'])
    vp = float(row['voutp_v'] if 'voutp_v' in row else row['p'])
    vn = float(row['voutn_v'] if 'voutn_v' in row else row['n'])
    return x, vp, vn


def detect_dc_branch_jumps(
    records: Sequence[Mapping[str, Any]],
    *,
    vdd: float = 1.8,
    rail_margin_v: float = 0.01,
    cm_jump_tol_v: float = 0.05,
    diff_jump_tol_v: float = 0.05,
    check_diff_reversal: bool = False,
) -> list[dict[str, Any]]:
    """Detect isolated multi-root / continuation branch jumps in a DC sweep.

    Spec-threshold-free: inspects only physical supply rails and local curve
    continuity (`voutp`, `voutn`, and output common mode `0.5 * (voutp + voutn)`).
    """
    n = len(records)
    if n == 0:
        return []
    pts = [_extract_dc_point(r) for r in records]
    xs = [p[0] for p in pts]
    vps = [p[1] for p in pts]
    vns = [p[2] for p in pts]
    cms = [0.5 * (vp + vn) for vp, vn in zip(vps, vns)]
    diffs = [vp - vn for vp, vn in zip(vps, vns)]

    anomalies: list[dict[str, Any]] = []
    for j in range(n):
        x, vp, vn = xs[j], vps[j], vns[j]
        cm_j, diff_j = cms[j], diffs[j]
        reasons: list[str] = []

        if not (math.isfinite(vp) and math.isfinite(vn)):
            reasons.append('non_finite')
        elif not (-rail_margin_v <= vp <= vdd + rail_margin_v and -rail_margin_v <= vn <= vdd + rail_margin_v):
            reasons.append('out_of_rail')

        neighbor_cm_mid = cm_j
        neighbor_cm_span = 0.0
        neighbor_diff_mid = diff_j
        neighbor_diff_span = 0.0

        if 0 < j < n - 1:
            cm_l, cm_r = cms[j - 1], cms[j + 1]
            diff_l, diff_r = diffs[j - 1], diffs[j + 1]
            if all(math.isfinite(v) for v in (cm_l, cm_r, diff_l, diff_r)):
                neighbor_cm_mid = 0.5 * (cm_l + cm_r)
                neighbor_cm_span = abs(cm_r - cm_l)
                neighbor_diff_mid = 0.5 * (diff_l + diff_r)
                neighbor_diff_span = abs(diff_r - diff_l)
                if neighbor_cm_span <= cm_jump_tol_v and abs(cm_j - neighbor_cm_mid) > max(
                    cm_jump_tol_v, 5.0 * neighbor_cm_span
                ):
                    reasons.append('isolated_cm_branch_jump')
                if (
                    check_diff_reversal
                    and diff_l < diff_r
                    and not (diff_l <= diff_j <= diff_r)
                    and abs(diff_j - neighbor_diff_mid) > max(diff_jump_tol_v, 5.0 * neighbor_diff_span)
                ):
                    reasons.append('isolated_diff_monotonicity_reversal')
        elif n >= 3:
            if j == 0:
                cm_1, cm_2 = cms[1], cms[2]
                diff_1, diff_2 = diffs[1], diffs[2]
            else:
                cm_1, cm_2 = cms[n - 2], cms[n - 3]
                diff_1, diff_2 = diffs[n - 2], diffs[n - 3]
            if all(math.isfinite(v) for v in (cm_1, cm_2, diff_1, diff_2)):
                neighbor_cm_mid = 2.0 * cm_1 - cm_2
                neighbor_cm_span = abs(cm_2 - cm_1)
                neighbor_diff_mid = 2.0 * diff_1 - diff_2
                neighbor_diff_span = abs(diff_2 - diff_1)
                if neighbor_cm_span <= cm_jump_tol_v and abs(cm_j - neighbor_cm_mid) > max(
                    cm_jump_tol_v, 5.0 * neighbor_cm_span
                ):
                    reasons.append('endpoint_cm_branch_jump')
                if (
                    check_diff_reversal
                    and abs(diff_j - neighbor_diff_mid) > max(diff_jump_tol_v, 5.0 * neighbor_diff_span)
                ):
                    reasons.append('endpoint_diff_jump')

        if reasons:
            anomalies.append({
                'index': j,
                'command_v': x,
                'voutp_v': vp,
                'voutn_v': vn,
                'cm_v': cm_j,
                'diff_v': diff_j,
                'tracking_error_v': abs(diff_j - x) if math.isfinite(diff_j) else math.inf,
                'neighbor_cm_mid': neighbor_cm_mid,
                'neighbor_cm_span': neighbor_cm_span,
                'neighbor_diff_mid': neighbor_diff_mid,
                'neighbor_diff_span': neighbor_diff_span,
                'reasons': reasons,
            })
    return anomalies


def evaluate_dc_point_recovery(
    original_record: Mapping[str, Any],
    sparse_gmin0: Mapping[str, Any],
    tight_gmin0: Mapping[str, Any],
    *,
    neighbor_cm_mid: float,
    neighbor_cm_span: float,
    vdd: float = 1.8,
    rail_margin_v: float = 0.01,
    agree_tol_v: float = 1e-3,
    cm_jump_tol_v: float = 0.05,
) -> dict[str, Any]:
    """Decide whether an isolated anomalous DC point is recovered, confirmed, or contested.

    Policy (matching the audit proof):
      - Both `sparse(gminsteps=0)` and `tight(gminsteps=0)` must succeed cleanly
        without `TRAN_OP` fallback and return finite in-rail `(voutp_v, voutn_v)`.
      - Both must agree with each other within `agree_tol_v`; otherwise fail closed
        (`status='contested_fail_closed'`).
      - If the agreed root matches the original reading within `agree_tol_v`, return
        `status='confirmed_original'` (real circuit behavior, never masked).
      - If the agreed root lies on the continuous neighbor common-mode branch, return
        `status='recovered'` with the verified `sparse(gminsteps=0)` values.
      - Otherwise fail closed (`status='contested_fail_closed'`).
    """
    _, orig_vp, orig_vn = _extract_dc_point(original_record)
    for label, rec in (('sparse_gmin0', sparse_gmin0), ('tight_gmin0', tight_gmin0)):
        if not rec.get('ok'):
            return {
                'status': 'contested_fail_closed',
                'reason': f'{label} recovery solve failed: {rec.get("reasons") or rec.get("returncode")}',
            }
        if rec.get('tran_op'):
            return {
                'status': 'contested_fail_closed',
                'reason': f'{label} recovery solve fell back to TRAN_OP',
            }
        vp = float(rec['voutp_v'])
        vn = float(rec['voutn_v'])
        if not (math.isfinite(vp) and math.isfinite(vn)):
            return {
                'status': 'contested_fail_closed',
                'reason': f'{label} recovery solve produced non-finite outputs',
            }
        if not (-rail_margin_v <= vp <= vdd + rail_margin_v and -rail_margin_v <= vn <= vdd + rail_margin_v):
            return {
                'status': 'contested_fail_closed',
                'reason': f'{label} recovery solve remained out-of-rail ({vp:.6g}V, {vn:.6g}V)',
            }

    vp_s, vn_s = float(sparse_gmin0['voutp_v']), float(sparse_gmin0['voutn_v'])
    vp_t, vn_t = float(tight_gmin0['voutp_v']), float(tight_gmin0['voutn_v'])
    solver_diff = max(abs(vp_s - vp_t), abs(vn_s - vn_t))
    if solver_diff > agree_tol_v:
        return {
            'status': 'contested_fail_closed',
            'reason': (
                f'sparse_gmin0 ({vp_s:.6g}, {vn_s:.6g}) and tight_gmin0 ({vp_t:.6g}, {vn_t:.6g}) '
                f'disagree by {solver_diff:.6g}V > {agree_tol_v:.6g}V'
            ),
            'solver_diff_v': solver_diff,
        }

    orig_diff = max(abs(vp_s - orig_vp), abs(vn_s - orig_vn))
    if orig_diff <= agree_tol_v:
        return {
            'status': 'confirmed_original',
            'reason': 'Both sparse(gminsteps=0) and tight(gminsteps=0) confirm original root',
            'voutp_v': orig_vp,
            'voutn_v': orig_vn,
            'solver_diff_v': solver_diff,
        }

    cm_rec = 0.5 * (vp_s + vn_s)
    cm_band = max(cm_jump_tol_v, 5.0 * max(0.0, float(neighbor_cm_span)))
    if abs(cm_rec - float(neighbor_cm_mid)) <= cm_band:
        return {
            'status': 'recovered',
            'reason': 'Sparse(gminsteps=0) and tight(gminsteps=0) agree on continuous in-rail branch',
            'voutp_v': vp_s,
            'voutn_v': vn_s,
            'solver_diff_v': solver_diff,
            'cm_delta_v': abs(cm_rec - float(neighbor_cm_mid)),
        }

    return {
        'status': 'contested_fail_closed',
        'reason': (
            f'Agreed gminsteps=0 root ({vp_s:.6g}, {vn_s:.6g}, cm={cm_rec:.6g}V) '
            f'still deviates from neighbor cm={neighbor_cm_mid:.6g}V by > {cm_band:.6g}V'
        ),
        'solver_diff_v': solver_diff,
    }


def verify_dc_sweep_consistency(
    forward_points: Sequence[Mapping[str, Any]],
    *,
    reverse_points: Sequence[Mapping[str, Any]] | None = None,
    endpoint_ops: Mapping[int, Mapping[str, Any]] | None = None,
    vdd: float = 1.8,
    agree_tol_v: float = 1e-3,
    cm_jump_tol_v: float = 0.05,
) -> dict[str, Any]:
    """Cross-check a `.dc` sweep for continuation branch jumps, forward/reverse mismatch, and endpoint OP consistency."""
    branch_jumps = detect_dc_branch_jumps(
        forward_points,
        vdd=vdd,
        cm_jump_tol_v=cm_jump_tol_v,
        check_diff_reversal=True,
    )
    fwd_pts = [_extract_dc_point(r) for r in forward_points]
    sweep_mismatches: list[dict[str, Any]] = []
    max_fr_diff = 0.0

    if reverse_points is not None:
        rev_pts = [_extract_dc_point(r) for r in reverse_points]
        # Match reverse points to forward grid by nearest command_v within 1e-9
        rev_by_cmd = sorted(rev_pts, key=lambda p: p[0])
        if len(rev_by_cmd) != len(fwd_pts):
            sweep_mismatches.append({
                'reason': 'point_count_mismatch',
                'forward_count': len(fwd_pts),
                'reverse_count': len(rev_by_cmd),
            })
        else:
            for idx, (xf, vpf, vnf) in enumerate(fwd_pts):
                xr, vpr, vnr = rev_by_cmd[idx]
                if not math.isclose(xf, xr, rel_tol=0.0, abs_tol=1e-9):
                    sweep_mismatches.append({
                        'index': idx,
                        'reason': 'command_grid_mismatch',
                        'forward_x': xf,
                        'reverse_x': xr,
                    })
                    continue
                diff_v = max(abs(vpf - vpr), abs(vnf - vnr))
                if diff_v > max_fr_diff:
                    max_fr_diff = diff_v
                if diff_v > agree_tol_v:
                    sweep_mismatches.append({
                        'index': idx,
                        'command_v': xf,
                        'forward': (vpf, vnf),
                        'reverse': (vpr, vnr),
                        'max_diff_v': diff_v,
                        'forward_error_v': abs((vpf - vnf) - xf),
                        'reverse_error_v': abs((vpr - vnr) - xr),
                    })

    endpoint_mismatches: list[dict[str, Any]] = []
    max_ep_diff = 0.0
    if endpoint_ops:
        for idx, op_row in endpoint_ops.items():
            if idx < 0 or idx >= len(fwd_pts):
                endpoint_mismatches.append({'index': idx, 'reason': 'index_out_of_range'})
                continue
            xf, vpf, vnf = fwd_pts[idx]
            _, vpo, vno = _extract_dc_point(op_row)
            diff_v = max(abs(vpf - vpo), abs(vnf - vno))
            if diff_v > max_ep_diff:
                max_ep_diff = diff_v
            if diff_v > agree_tol_v:
                endpoint_mismatches.append({
                    'index': idx,
                    'command_v': xf,
                    'sweep': (vpf, vnf),
                    'independent_op': (vpo, vno),
                    'max_diff_v': diff_v,
                })

    consistent = not branch_jumps and not sweep_mismatches and not endpoint_mismatches
    return {
        'consistent': consistent,
        'branch_jumps': branch_jumps,
        'sweep_mismatches': sweep_mismatches,
        'endpoint_mismatches': endpoint_mismatches,
        'max_forward_reverse_diff_v': max_fr_diff,
        'max_endpoint_diff_v': max_ep_diff,
    }


# ---------------------------------------------------------------------------
# Guard 3: General / adb06 Tolerance Cross-Check Guard
# ---------------------------------------------------------------------------

def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _spec_attr(spec: Any, name: str, default: Any = None) -> Any:
    if isinstance(spec, Mapping):
        return spec.get(name, default)
    return getattr(spec, name, default)


def _uses_linear_leakage(spec: Any) -> bool:
    metric = str(_spec_attr(spec, 'metric', '') or '').lower()
    unit = str(_spec_attr(spec, 'unit', '') or '').strip().lower()
    direction = str(_spec_attr(spec, 'direction', '') or '').lower()
    if unit != 'db':
        return False
    if any(tok in metric for tok in ('cmrr', 'psrr', 'isolation', 'feedthrough', 'obe', 'rejection', 'supply_gain')):
        return direction in ('min', 'max')
    return False


def _linear_leakage_ratio(value_db: float, direction: str) -> float:
    # CMRR/PSRR min specs are positive dB (e.g. >= 35 dB -> leakage = 10^(-dB/20));
    # supply_gain/obe max specs are negative dB (e.g. <= -50 dB -> leakage = 10^(dB/20)).
    exponent = (-value_db / 20.0) if direction == 'min' else (value_db / 20.0)
    return 10.0 ** exponent


def compute_perturbation_sensitivity(
    spec: Any,
    baseline_value: float,
    perturbed_value: float,
) -> dict[str, Any]:
    """Compute normalized perturbation sensitivity `s = adverse_delta / headroom` and relative shift.

    Compatible with both `electrical_response.MetricSpec` instances and plain spec dicts
    (`direction`, `lower`, `upper`, optional `metric`, `unit`, `key`).
    """
    b = _finite_float(baseline_value)
    p = _finite_float(perturbed_value)
    if b is None or p is None:
        return {
            'baseline': b,
            'perturbed': p,
            's': None,
            'relative_shift': None,
            'headroom': None,
            'adverse_delta': None,
            'baseline_passes': False,
            'perturbed_passes': False,
            'space': 'invalid',
        }
    rel_shift = abs(p - b) / max(abs(b), 1e-30)
    direction = str(_spec_attr(spec, 'direction', '') or '').lower()
    lower = _finite_float(_spec_attr(spec, 'lower'))
    upper = _finite_float(_spec_attr(spec, 'upper'))

    if _uses_linear_leakage(spec) and (
        (direction == 'min' and lower is not None) or (direction == 'max' and upper is not None)
    ):
        limit_db = lower if direction == 'min' else upper
        assert limit_db is not None
        l_limit = _linear_leakage_ratio(limit_db, direction)
        l_base = _linear_leakage_ratio(b, direction)
        l_pert = _linear_leakage_ratio(p, direction)
        headroom = l_limit - l_base
        adverse = max(0.0, l_pert - l_base)
        base_ok = l_base <= l_limit
        pert_ok = l_pert <= l_limit
        space = 'linear_leakage_ratio'
    elif direction == 'min' and lower is not None:
        headroom = b - lower
        adverse = max(0.0, b - p)
        base_ok = b >= lower
        pert_ok = p >= lower
        space = 'native'
    elif direction == 'max' and upper is not None:
        headroom = upper - b
        adverse = max(0.0, p - b)
        base_ok = b <= upper
        pert_ok = p <= upper
        space = 'native'
    elif direction == 'band' and lower is not None and upper is not None:
        base_ok = lower <= b <= upper
        pert_ok = lower <= p <= upper
        if p > b:
            headroom = upper - b
            adverse = p - b
        elif p < b:
            headroom = b - lower
            adverse = b - p
        else:
            headroom = min(upper - b, b - lower)
            adverse = 0.0
        space = 'native'
    else:
        return {
            'baseline': b,
            'perturbed': p,
            's': None,
            'relative_shift': rel_shift,
            'headroom': None,
            'adverse_delta': None,
            'baseline_passes': None,
            'perturbed_passes': None,
            'space': 'unsupported',
        }

    s_val = (adverse / headroom) if (headroom is not None and headroom > 0.0) else None
    return {
        'baseline': b,
        'perturbed': p,
        's': s_val,
        'relative_shift': rel_shift,
        'headroom': headroom,
        'adverse_delta': adverse,
        'baseline_passes': base_ok,
        'perturbed_passes': pert_ok,
        'space': space,
    }


def should_trigger_tolerance_crosscheck(
    *,
    s: float | None = None,
    baseline: float | None = None,
    perturbed: float | None = None,
    s_threshold: float = 1.0,
    borderline_s_min: float = 0.85,
    rel_shift_threshold: float = 0.10,
) -> tuple[bool, tuple[str, ...]]:
    """Return `(should_crosscheck, reasons)` for a single-site perturbation observation."""
    reasons: list[str] = []
    s_f = _finite_float(s)
    b_f = _finite_float(baseline)
    p_f = _finite_float(perturbed)

    if s_f is not None:
        if s_f >= s_threshold:
            reasons.append('extreme_sensitivity_s_ge_1')
        elif s_f >= borderline_s_min:
            reasons.append('borderline_sensitivity')

    if b_f is not None and p_f is not None:
        rel_shift = abs(p_f - b_f) / max(abs(b_f), 1e-30)
        if rel_shift >= rel_shift_threshold:
            reasons.append('large_relative_shift_ge_10pct')

    return bool(reasons), tuple(reasons)


def evaluate_crosscheck_discrepancy(
    default_reading: Mapping[str, Any],
    crosscheck_reading: Mapping[str, Any],
    *,
    rel_tol: float = 0.05,
    s_threshold: float = 1.0,
) -> dict[str, Any]:
    """Compare default-solver reading against a tight-tolerance or KLU cross-check reading."""
    mode = str(crosscheck_reading.get('mode', 'tight'))
    if crosscheck_reading.get('error'):
        return {
            'mode': mode,
            'status': 'crosscheck_failed',
            'discrepancy_detected': True,
            'verdict_flip': False,
            'baseline_rel_diff': None,
            'perturbed_rel_diff': None,
            'reasons': ['crosscheck_execution_error'],
            'error': str(crosscheck_reading['error']),
        }

    def_b = _finite_float(default_reading.get('baseline'))
    def_p = _finite_float(default_reading.get('perturbed'))
    def_s = _finite_float(default_reading.get('s'))
    chk_b = _finite_float(crosscheck_reading.get('baseline'))
    chk_p = _finite_float(crosscheck_reading.get('perturbed'))
    chk_s = _finite_float(crosscheck_reading.get('s'))

    if def_b is None or def_p is None or chk_b is None or chk_p is None:
        return {
            'mode': mode,
            'status': 'crosscheck_failed',
            'discrepancy_detected': True,
            'verdict_flip': False,
            'baseline_rel_diff': None,
            'perturbed_rel_diff': None,
            'reasons': ['non_finite_reading'],
        }

    base_rel_diff = abs(chk_b - def_b) / max(abs(def_b), 1e-30)
    pert_rel_diff = abs(chk_p - def_p) / max(abs(def_p), 1e-30)
    verdict_flip = False
    if def_s is not None and chk_s is not None:
        verdict_flip = (def_s >= s_threshold) != (chk_s >= s_threshold)

    reasons: list[str] = []
    if verdict_flip:
        reasons.append('verdict_flip')
    if base_rel_diff > rel_tol:
        reasons.append('baseline_relative_drift')
    if pert_rel_diff > rel_tol:
        reasons.append('perturbed_relative_drift')

    discrepancy = bool(reasons)
    return {
        'mode': mode,
        'status': 'solver_discrepancy' if discrepancy else 'confirmed_real',
        'discrepancy_detected': discrepancy,
        'verdict_flip': verdict_flip,
        'baseline_rel_diff': base_rel_diff,
        'perturbed_rel_diff': pert_rel_diff,
        'default_s': def_s,
        'crosscheck_s': chk_s,
        'reasons': reasons,
    }


def build_crosscheck_env(mode: str, *, base_extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build isolated `extra_env` dict for tight-tolerance Sparse or KLU cross-check runs."""
    mode_key = str(mode or '').strip().lower()
    env = dict(base_extra_env or {})
    env['ALB_DISABLE_SOLVER_HEDGE'] = '1'
    env['ALB_SINGLE_SOLVER_ONLY'] = '1'
    if mode_key == 'tight':
        env['ALB_TOLERANCE_OVERRIDE'] = 'tight'
        env['ALB_PINNED_SOLVER_MAP'] = json.dumps({'*': 'sparse'})
    elif mode_key == 'klu':
        env.pop('ALB_TOLERANCE_OVERRIDE', None)
        env['ALB_PINNED_SOLVER_MAP'] = json.dumps({'*': 'klu'})
    elif mode_key == 'sparse':
        env.pop('ALB_TOLERANCE_OVERRIDE', None)
        env['ALB_PINNED_SOLVER_MAP'] = json.dumps({'*': 'sparse'})
    else:
        raise ValueError(f'Unsupported cross-check mode: {mode!r} (expected "tight", "klu", or "sparse")')
    return env


def verify_perturbation_with_crosscheck(
    *,
    spec: Any,
    default_baseline: float,
    default_perturbed: float,
    run_crosscheck_fn: Callable[[str, dict[str, str]], Mapping[str, Any]],
    modes: Sequence[str] = ('tight',),
    s_threshold: float = 1.0,
    borderline_s_min: float = 0.85,
    rel_shift_threshold: float = 0.10,
    discrepancy_rel_tol: float = 0.05,
    base_extra_env: Mapping[str, str] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Verify extreme/borderline perturbation sensitivities with tight-tolerance / KLU cross-checks.

    When `s >= 1.0`, borderline `s >= borderline_s_min`, or relative shift `>= 10%`
    (or `force=True`), invokes `run_crosscheck_fn(mode, extra_env)` for each requested
    mode and flags solver discrepancies (such as `adb06/sol Grad3` `psrr_sc_db`
    `53.55 -> 34.54 dB` under default Sparse vs `37.89 -> 37.94 dB` under tight Sparse)
    instead of silently accepting default-tolerance solver artifacts.
    """
    default_stats = compute_perturbation_sensitivity(spec, default_baseline, default_perturbed)
    triggered, trigger_reasons = should_trigger_tolerance_crosscheck(
        s=default_stats['s'],
        baseline=default_stats['baseline'],
        perturbed=default_stats['perturbed'],
        s_threshold=s_threshold,
        borderline_s_min=borderline_s_min,
        rel_shift_threshold=rel_shift_threshold,
    )
    if not triggered and not force:
        return {
            'triggered': False,
            'trigger_reasons': [],
            'default': default_stats,
            'crosschecks': {},
            'discrepancy_detected': False,
            'status': 'clean_no_trigger',
            'recommended_reading': {**default_stats, 'source': 'default'},
        }

    crosschecks: dict[str, dict[str, Any]] = {}
    any_discrepancy = False
    any_confirmed = False
    any_failed = False

    for mode in modes:
        mode_key = str(mode).strip().lower()
        extra_env = build_crosscheck_env(mode_key, base_extra_env=base_extra_env)
        try:
            raw_res = run_crosscheck_fn(mode_key, extra_env)
            if not isinstance(raw_res, Mapping):
                raise TypeError('run_crosscheck_fn must return a mapping with baseline and perturbed')
            if raw_res.get('error'):
                reading = {'mode': mode_key, 'error': str(raw_res['error'])}
            else:
                stats = compute_perturbation_sensitivity(spec, raw_res['baseline'], raw_res['perturbed'])
                reading = {'mode': mode_key, **stats}
        except Exception as exc:
            reading = {'mode': mode_key, 'error': f'{type(exc).__name__}: {exc}'}

        comp = evaluate_crosscheck_discrepancy(
            default_stats,
            reading,
            rel_tol=discrepancy_rel_tol,
            s_threshold=s_threshold,
        )
        entry = {'reading': reading, 'comparison': comp}
        crosschecks[mode_key] = entry
        if comp['status'] == 'solver_discrepancy':
            any_discrepancy = True
        elif comp['status'] == 'confirmed_real':
            any_confirmed = True
        else:
            any_failed = True

    if any_discrepancy:
        status = 'solver_discrepancy'
    elif any_confirmed and not any_failed:
        status = 'confirmed_real'
    elif any_confirmed and any_failed:
        # e.g. tight confirmed while KLU failed (like adb03/adb06 KLU UIC failures);
        # still flag the partial failure clearly so callers see it.
        status = 'confirmed_with_crosscheck_failure'
    else:
        status = 'crosscheck_failed'

    recommended: dict[str, Any] | None = None
    if 'tight' in crosschecks and not crosschecks['tight']['reading'].get('error'):
        recommended = {**crosschecks['tight']['reading'], 'source': 'tight'}
    elif any_confirmed:
        for mode_key, entry in crosschecks.items():
            if entry['comparison']['status'] == 'confirmed_real':
                recommended = {**entry['reading'], 'source': mode_key}
                break

    return {
        'triggered': True,
        'trigger_reasons': list(trigger_reasons) if trigger_reasons else (['forced'] if force else []),
        'default': default_stats,
        'crosschecks': crosschecks,
        'discrepancy_detected': bool(any_discrepancy or any_failed),
        'status': status,
        'recommended_reading': recommended,
    }
