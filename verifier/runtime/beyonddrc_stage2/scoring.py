"""Frozen Paper-Final Stage-2 (L2) Scoring & Human-Reference Comparator.

Implements Equations (1)-(4) and Appendix C of the BeyondDRC specification:
  - Channel 1 (Via): Tarjan BEOL single-via bridge cuts N_sv (mcon..via4;
    FEOL licon1 is tracked separately as a diagnostic), p_open = 0.01,
    S_via = 0.99 ** N_sv, win/loss margin tau_surv = 0.10.
  - Channel 2 (EM): 90 C SKY130 TLEF Kirchhoff mesh margin m_EM (with exact
    Black 125 C derating factor exp(-0.7/(2*k_B)*(1/363.15 - 1/398.15))
    ~= 0.374122 reported alongside), S_EM = exp(-1 / m_EM^2),
    win/loss margin tau_surv = 0.10.
  - Channels 3-5 (Sub3D, Grad3, WPE): Direct physical-stress worst-case
    contract-aligned cost B_cost with FINAL Rules A-E:
      * [0, MAX] single-sided bounds treated as max-only;
      * adb47 up_dn_mismatch_core deadzone/scale floor = 0.02;
      * adb36 omits redundant vos_diff_v;
      * 1e-6 relative deadzone on adverse drift;
      * boolean/flag gates omitted from continuous stress comparison;
      * SCALED CSV/JSON unit deduplication (adb09/adb16/adb33).
    Materiality gate tau = 10% on the worse layout's drift relative to
    max(|M0 - center|, width), 1% relative cost-difference tie guard (eps=0.01),
    Pareto aggregation across metrics within each channel and across all 5
    channels -> Stress-Win score in {0.0, 0.5, 1.0} (0%, 50%, 100%).
"""
from __future__ import annotations

from collections import defaultdict
import math
from typing import Any

from . import electrical_response as protocol

BLACK_125C_DERATING = math.exp(
    -0.7 / (2.0 * 8.617333262e-5) * (1.0 / 363.15 - 1.0 / 398.15)
)
REQUIRED_CHANNELS = ("Via", "EM", "Sub3D", "Grad3", "WPE")
VALID_RECORD_SCHEMAS = frozenset({
    "beyonddrc.stage2.v1",
    "beyonddrc.stage2.baseline.v1",
})
VALID_TOP_STATUSES = frozenset({"complete", "partial_abstention"})
VALID_VIA_EM_STATUSES = frozenset({"measured", "fail_closed", "timed_out"})
VALID_FIELD_STATUSES = frozenset({
    "measured",
    "fail_closed",
    "timed_out",
    "collapsed_no_bisect",
})

VIA_P_OPEN = 0.01
SURVIVAL_TAU = 0.10
MATERIALITY_TAU = 0.10
COST_TIE_EPS = 0.01
DEADZONE_REL = 1e-6

CHANNEL_AMPS = {
    "Grad3": 3e-6,
    "WPE": 0.01,
    "Sub3D": 0.0001,
}

BOOLEAN_FLAG_METRICS = frozenset({
    "all_postlayout_electrical_checks_pass",
    "complete_signoff",
    "monotonic_32_codes_pvt",
})

# Exact same-name CSV/JSON metric unit scales verified against structured sources.
SCALED_UNITS: dict[str, dict[str, tuple[str, str, float]]] = {
    "adb09": {
        "target_tone_vpp": ("mVpp", "Vpp", 0.001),
    },
    "adb16": {
        "input_noise_vrms": ("uVrms", "Vrms", 1e-6),
        "output_common_mode_error_v": ("mV", "V", 0.001),
        "power_w": ("mW", "W", 0.001),
        "settling_error_fraction": ("%", "ratio", 0.01),
        "settling_static_error_v": ("mV", "V", 0.001),
        "settling_time_s": ("ns", "s", 1e-9),
        "ugb_hz": ("MHz", "Hz", 1e6),
    },
    "adb33": {
        "cmfb_residual_20ns_v": ("mV", "V", 0.001),
        "cmfb_residual_100ns_v": ("mV", "V", 0.001),
        "output_noise_vrms": ("uVrms", "Vrms", 1e-6),
        "power_w": ("mW", "W", 0.001),
    },
}

UNIT_BY_SUFFIX: dict[str, str] = {
    "v": "V", "w": "W", "a": "A", "s": "s", "hz": "Hz", "mv": "mV", "ua": "uA",
    "uw": "uW", "ns": "ns", "ps": "ps", "us": "us", "mw": "mW", "mhz": "MHz",
    "db": "dB", "dbc": "dBc", "vv": "V/V", "vpp": "Vpp", "vrms": "Vrms",
    "uvrms": "uVrms", "deg": "deg", "pct": "%", "lsb": "LSB", "kohm": "kOhm",
    "percent": "%", "ratio": "ratio", "fraction": "ratio", "v_per_us": "V/us",
    "v_us": "V/us", "v_ns": "V*ns", "ppm_per_c": "ppm/°C", "mhz_per_v": "MHz/V",
    "pct_per_v": "%/V", "v_at_30ma": "V", "duty_cycle": "ratio",
    "ugbw_min_ratio_max": "ratio", "up_dn_mismatch_core": "ratio",
    "up_dn_mismatch_full": "ratio",
}


def _is_real_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def circuit_slug(task_id: str) -> str:
    parts = str(task_id).split("-")
    return parts[1] if len(parts) >= 2 and parts[1].startswith("adb") else str(task_id)


def via_survival(n_sv: int | float | None) -> float | None:
    if n_sv is None or isinstance(n_sv, bool):
        return None
    if isinstance(n_sv, int):
        if n_sv < 0:
            return None
        # 0.99 ** 100000 ~= 1e-436.5 < IEEE-754 float min subnormal (~5e-324); saturate before float().
        if n_sv >= 100_000:
            return 0.0
        val = float(n_sv)
    else:
        try:
            val = float(n_sv)
        except OverflowError:
            return None
        if not math.isfinite(val) or val < 0.0:
            return None
        if val >= 100_000.0:
            return 0.0
    return (1.0 - VIA_P_OPEN) ** val


def em_survival(em_margin: float | None) -> float | None:
    if em_margin is None or isinstance(em_margin, bool):
        return None
    try:
        val = float(em_margin)
    except OverflowError:
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    if val <= 1e-150:
        return 0.0
    if val >= 1e150:
        return 1.0
    return math.exp(-1.0 / (val * val))


def em_125c_margin(em_90c: float | None) -> float | None:
    if em_90c is None or isinstance(em_90c, bool):
        return None
    try:
        val = float(em_90c)
    except OverflowError:
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return BLACK_125C_DERATING * val


def upper_only(lo: float | None, hi: float | None) -> bool:
    return lo == 0.0 and hi is not None and math.isfinite(hi) and hi > 0.0


def _infer_unit(metric_name: str) -> str:
    for suffix in sorted(UNIT_BY_SUFFIX, key=len, reverse=True):
        if metric_name == suffix or metric_name.endswith("_" + suffix):
            return UNIT_BY_SUFFIX[suffix]
    return ""


def _stored_loss(p: dict[str, Any], amp: float) -> float | None:
    if p.get("g_fail_infinite"):
        return 0.0
    g = p.get("g_fail")
    if _is_finite_number(g) and float(g) > 0.0:
        return float(amp) / float(g)
    return None


def _clean_deadzone(delta: float, x: float, limit: float) -> float:
    scale = max(abs(x), abs(limit))
    if delta > 0.0 and scale > 0.0 and (delta / scale) < DEADZONE_REL:
        return 0.0
    return delta


def _physical_cost(direction: str, x: float, center: float | None) -> float:
    if direction == "band":
        assert center is not None
        return abs(x - center)
    return -x if direction == "min" else x


def _metric_scales(x: float, limit: float) -> tuple[float, float]:
    safe = max(abs(x), abs(limit))
    own = abs(x) if x != 0.0 else abs(limit)
    return safe, own


def describe_spec(circuit: str, spec: Any) -> dict[str, Any] | None:
    name = spec.metric
    if (
        spec.kind == "boolean_gate"
        or name in BOOLEAN_FLAG_METRICS
        or str(spec.unit).lower() in ("flag", "bool")
        or (circuit == "adb36" and name == "vos_diff_v")
    ):
        return None
    lo, hi = spec.lower, spec.upper
    if circuit == "adb47" and name in ("up_dn_mismatch_core", "up_dn_mismatch_core_max"):
        hi = 0.02
    side = "max" if upper_only(lo, hi) else spec.direction
    target = (lo + hi) / 2.0 if side == "band" else None
    ratio_kind = (
        "rejection" if protocol.uses_linear_leakage(spec)
        else ("obe" if name.startswith("obe_") else None)
    )
    factor = 1.0
    label = spec.unit
    if name in SCALED_UNITS.get(circuit, {}):
        csv_unit, target_label, mult = SCALED_UNITS[circuit][name]
        if spec.key.startswith("limits:") and spec.unit == csv_unit:
            factor = mult
            label = target_label
    if not label:
        label = _infer_unit(name)
    center = (lo + hi) / 2.0 if side == "band" else 0.0
    width = (hi - lo) / 2.0 if side == "band" else abs(lo if side == "min" else hi)
    return {
        "metric": name,
        "direction": side,
        "lower": lo,
        "upper": hi,
        "target": target,
        "center": center,
        "width": width,
        "ratio": ratio_kind,
        "fold": protocol.is_symmetric_duty_cycle(spec),
        "unit": label,
        "factor": factor,
    }


def calibrate_final_loss(circuit: str, spec: Any, p: dict[str, Any], amp: float) -> float | None:
    """Compute FINAL Rules A-E single-leaf margin exhaustion s."""
    x, y = float(p["baseline"]), float(p["perturbed"])
    original = _stored_loss(p, amp)
    if original is None or not math.isfinite(original) or original < 0.0:
        return None
    flag = (
        spec.kind == "boolean_gate"
        or spec.metric in BOOLEAN_FLAG_METRICS
        or str(spec.unit).lower() in ("bool", "flag")
    )
    omit = circuit == "adb36" and spec.key.split(":")[-1].split(".")[-1] == "vos_diff_v"
    align = circuit == "adb47" and spec.metric in ("up_dn_mismatch_core", "up_dn_mismatch_core_max")
    is_upper = upper_only(spec.lower, spec.upper)
    if spec.kind in ("boolean_gate", "sign_gate", "gate"):
        return None if flag else original
    if flag or omit:
        return None
    delta = float(p["adverse_delta"])
    if p.get("response_space") == "linear_leakage_ratio":
        x_eval = protocol.linear_leakage_ratio(x)
        bound = protocol.leakage_limit(spec)
    elif protocol.is_symmetric_duty_cycle(spec):
        x_eval = protocol.canonicalize_symmetric_duty_cycle(spec, x)
        bound = spec.upper
    else:
        x_eval = x
        bound = spec.lower if spec.direction == "min" or (spec.direction == "band" and y < x) else spec.upper
    if is_upper or align:
        hi = 0.02 if align else float(spec.upper)
        diff = max(0.0, y - x_eval)
        if diff == 0.0:
            loss = 0.0
        else:
            margin_0 = hi - x_eval
            loss = (amp / (margin_0 / (diff / amp))) if margin_0 > 0.0 else math.inf
        limit, drift = hi, diff
    else:
        loss, limit, drift = original, float(bound), delta
    scale = max(abs(x_eval), abs(limit))
    ratio = (drift / scale) if scale > 0.0 else 0.0
    return 0.0 if ratio < DEADZONE_REL else loss


def extract_channel_sites(
    channel: str,
    group: dict[str, Any],
    corners: list[str],
) -> tuple[str, dict[str, dict[str, Any]], list[str], list[str]]:
    """Extract verified direct-amplitude leaf observations for Grad3, WPE, or Sub3D."""
    amp = CHANNEL_AMPS[channel]
    if channel == "Grad3":
        dirs = ("+X", "-X", "+Y", "-Y")
        raw = group.get("per_corner", {})
        found = {}
        for c, member in raw.items():
            for d, q in (member.get("per_scenario") or {}).items():
                if d in dirs:
                    leaves = {
                        nm: (v.get("per_scenario") or {}).get(d, {})
                        for nm, v in (member.get("per_metric") or {}).items()
                    }
                    found[(c, d)] = (q, leaves)
    elif channel == "WPE":
        dirs = ("1x",)
        raw = {
            k.split(":")[0]: v
            for k, v in (group.get("per_member_corner") or {}).items()
            if k.endswith(":wpe")
        }
        found = {}
        for c, member in raw.items():
            for d, q in (member.get("per_scenario") or {}).items():
                if d in dirs:
                    leaves = {
                        nm: (v.get("per_scenario") or {}).get(d, {})
                        for nm, v in (member.get("per_metric") or {}).items()
                    }
                    found[(c, d)] = (q, leaves)
    elif channel == "Sub3D":
        dirs = tuple(s + d for s in "+-" for d in "NESW")
        raw = group.get("per_member_corner") or {}
        found = {}
        for tag, member in raw.items():
            parts = tag.split(":")
            c = parts[0]
            d = "".join(parts[-2:])
            if d in dirs:
                leaves = {nm: v for nm, v in (member.get("per_metric") or {}).items()}
                found[(c, d)] = (member, leaves)
    else:
        raise ValueError(f"Unsupported electrical stress channel: {channel!r}")

    expected = [(c, d) for c in corners for d in dirs]
    missing, collapsed, valid = [], [], {}
    for c, d in expected:
        q, leaves = found.get((c, d), ({}, {}))
        site = f"{c}/{d}"
        if q.get("clamped") or not math.isclose(
            float(q.get("actual_amplitude", q.get("amplitude", amp))), amp, rel_tol=1e-12
        ):
            missing.append(site)
            continue
        if q.get("collapsed"):
            collapsed.append(site)
            continue
        if q.get("status") != "measured" or not leaves or any(
            p.get("status") != "measured"
            or p.get("clamped")
            or not math.isclose(float(p.get("amplitude", 0.0)), amp, rel_tol=1e-12)
            or not math.isclose(float(p.get("actual_amplitude", amp)), amp, rel_tol=1e-12)
            for p in leaves.values()
        ):
            missing.append(site)
            continue
        valid[site] = leaves

    status = "collapsed_no_bisect" if collapsed else ("fail_closed" if missing else "measured")
    return status, valid, missing, collapsed


def reduce_channel_metrics(
    circuit: str,
    channel: str,
    group: dict[str, Any],
    corners: list[str],
    specs: dict[str, Any],
) -> dict[str, Any]:
    """Reduce raw Stage-2 channel observations into frozen paper metric records + s."""
    amp = CHANNEL_AMPS[channel]
    status, sites, missing, collapsed = extract_channel_sites(channel, group, corners)
    if status != "measured":
        return {
            "status": status,
            "s": None,
            "retention": 0.0 if status == "collapsed_no_bisect" else None,
            "n_sites": len(sites),
            "missing_sites": missing,
            "collapsed_sites": collapsed,
            "metrics": {},
        }

    keys = sorted({k for leaves in sites.values() for k in leaves})
    infos = {k: describe_spec(circuit, specs[k]) for k in keys if k in specs}

    by_metric: dict[str, list[dict[str, Any]]] = defaultdict(list)
    meta_by_metric: dict[str, dict[str, Any]] = {}
    s_values: list[float] = []

    for site, leaves in sites.items():
        for k, p in leaves.items():
            spec = specs.get(k)
            if spec is not None:
                leaf_s = calibrate_final_loss(circuit, spec, p, amp)
                if leaf_s is not None and math.isfinite(leaf_s):
                    s_values.append(leaf_s)
            info = infos.get(k)
            if info is None or info["factor"] != 1.0:
                continue
            x, y = float(p["baseline"]), float(p["perturbed"])
            lo, hi, center = info["lower"], info["upper"], info["target"]
            side = info["direction"]
            if side == "min":
                raw_drift, bound, b_cost = max(0.0, x - y), float(lo), -y
            elif side == "max":
                raw_drift, bound, b_cost = max(0.0, y - x), float(hi), y
            else:
                raw_drift, bound, b_cost = abs(y - x), float(lo if y < x else hi), abs(y - float(center))
            base = x
            if info["fold"]:
                base = float(center) + abs(x - float(center))
                raw_drift = max(0.0, (float(center) + b_cost) - base)
                bound = float(hi)
            a_val = _clean_deadzone(raw_drift, base, bound)
            lower_active = side == "min" or (side == "band" and not info["fold"] and y < x)
            l_spec = float(info["lower"] if lower_active else info["upper"])
            safe_scale, _ = _metric_scales(x, l_spec)
            m0_cost = _physical_cost(side, x, center)
            row = {
                "site": site,
                "key": k,
                "x": x,
                "y": y,
                "A": a_val,
                "B": y,
                "B_cost": b_cost,
                "M0_cost": m0_cost,
                "L_spec": l_spec,
                "R": (a_val / safe_scale) if safe_scale > 0.0 else 0.0,
            }
            mname = info["metric"]
            by_metric[mname].append(row)
            if mname not in meta_by_metric:
                meta_by_metric[mname] = {
                    "direction": side,
                    "center": info["center"],
                    "width": info["width"],
                    "lower": lo,
                    "upper": hi,
                    "unit": info["unit"],
                }

    metrics_out: dict[str, dict[str, Any]] = {}
    for mname in sorted(by_metric):
        seq = by_metric[mname]
        a_row = max(seq, key=lambda z: z["A"])
        b_row = max(seq, key=lambda z: z["B_cost"])
        m0_row = max(seq, key=lambda z: z["M0_cost"])
        r_row = max(seq, key=lambda z: z["R"])
        metrics_out[mname] = {
            **meta_by_metric[mname],
            "M0": m0_row["x"],
            "M0_cost": m0_row["M0_cost"],
            "A": a_row["A"],
            "B": b_row["B"],
            "B_cost": b_row["B_cost"],
            "R": r_row["R"],
            "A_at": {"site": a_row["site"], "key": a_row["key"], "x": a_row["x"], "y": a_row["y"]},
            "B_at": {"site": b_row["site"], "key": b_row["key"], "x": b_row["x"], "y": b_row["y"]},
        }

    s_max = float(max(s_values)) if s_values else 0.0
    return {
        "status": "measured",
        "s": s_max,
        "retention": float(max(0.0, 1.0 - s_max)),
        "n_sites": len(sites),
        "missing_sites": [],
        "collapsed_sites": [],
        "metrics": metrics_out,
    }


def _compare_cost(x: float | None, y: float | None, eps: float = COST_TIE_EPS) -> int:
    """Return 2 if x < y (A better), 1 if tied within eps, 0 if x > y (B better)."""
    if x is None or y is None:
        return 1 + int(x is not None) - int(y is not None)
    if abs(x - y) <= eps * max(abs(x), abs(y), 1e-30):
        return 1
    return 2 * int(x < y)


def _pareto(votes: list[int]) -> int:
    return int(1 in votes) - int(-1 in votes)


def _win_survival(u: float | None, v: float | None, tau: float = SURVIVAL_TAU) -> int:
    if u is None or v is None:
        return 0
    return int((u - v) >= tau) - int((v - u) >= tau)


def compare_field_channel(
    cand_ch: dict[str, Any],
    ref_ch: dict[str, Any],
    *,
    tau: float = MATERIALITY_TAU,
    eps: float = COST_TIE_EPS,
) -> dict[str, Any]:
    """Compare candidate vs reference on one electrical stress channel (Sub3D/Grad3/WPE)."""
    sa = cand_ch.get("status", "fail_closed")
    sb = ref_ch.get("status", "fail_closed")
    if sa in ("fail_closed", "timed_out") or sb in ("fail_closed", "timed_out"):
        return {"outcome": 0, "reason": "fail_closed_tie", "metric_votes": {}}
    if "collapsed_no_bisect" in (sa, sb):
        outcome = int(sb == "collapsed_no_bisect") - int(sa == "collapsed_no_bisect")
        return {"outcome": outcome, "reason": "collapse_dominance", "metric_votes": {}}

    cand_metrics = cand_ch.get("metrics") or {}
    ref_metrics = ref_ch.get("metrics") or {}
    shared = sorted(set(cand_metrics) & set(ref_metrics))
    votes: list[int] = []
    metric_votes: dict[str, int] = {}

    for mname in shared:
        u = cand_metrics[mname]
        v = ref_metrics[mname]
        if not isinstance(u, dict) or not isinstance(v, dict):
            raise ValueError(f"Metric {mname!r} entries must be JSON objects")
        # Validate shared metric metadata BEFORE checking B_cost so nulling B_cost
        # cannot bypass metadata parity, and enforce exact equality so forward and
        # reverse comparisons are strictly symmetric.
        u_dir = u.get("direction")
        v_dir = v.get("direction")
        if u_dir not in ("min", "max", "band") or v_dir not in ("min", "max", "band"):
            raise ValueError(
                f"Metric {mname!r} has invalid direction metadata: candidate={u_dir!r}, reference={v_dir!r}"
            )
        if u_dir != v_dir:
            raise ValueError(
                f"Metric {mname!r} direction mismatch: candidate={u_dir!r}, reference={v_dir!r}"
            )
        u_center = u.get("center")
        v_center = v.get("center")
        if not _is_finite_number(u_center) or not _is_finite_number(v_center):
            raise ValueError(
                f"Metric {mname!r} has invalid center metadata: candidate={u_center!r}, reference={v_center!r}"
            )
        if float(u_center) != float(v_center):
            raise ValueError(
                f"Metric {mname!r} center mismatch: candidate={u_center!r}, reference={v_center!r}"
            )
        u_width = u.get("width")
        v_width = v.get("width")
        if (
            not _is_finite_number(u_width)
            or not _is_finite_number(v_width)
            or float(u_width) < 0.0
            or float(v_width) < 0.0
        ):
            raise ValueError(
                f"Metric {mname!r} has invalid width metadata: candidate={u_width!r}, reference={v_width!r}"
            )
        if float(u_width) != float(v_width):
            raise ValueError(
                f"Metric {mname!r} width mismatch: candidate={u_width!r}, reference={v_width!r}"
            )
        if u.get("B_cost") is None or v.get("B_cost") is None:
            raise ValueError(
                f"Metric {mname!r} is missing required 'B_cost': candidate={u.get('B_cost')!r}, reference={v.get('B_cost')!r}"
            )
        direction = u_dir
        center = float(u_center)
        width = float(u_width)

        def _is_material(entry: dict[str, Any]) -> bool:
            if direction == "band":
                shift = max(0.0, float(entry["B_cost"]) - float(entry["M0_cost"]))
            else:
                a_raw = entry.get("A")
                if not _is_finite_number(a_raw) or float(a_raw) < 0.0:
                    raise ValueError(
                        f"Metric {mname!r} is missing valid non-negative one-sided drift 'A': {a_raw!r}"
                    )
                shift = float(a_raw)
            denom = max(abs(float(entry["M0"]) - center), width, 1e-30)
            return shift >= tau * denom

        worse = u if float(u["B_cost"]) > float(v["B_cost"]) else v
        if _is_material(worse):
            vote = _compare_cost(float(u["B_cost"]), float(v["B_cost"]), eps=eps) - 1
            votes.append(vote)
            metric_votes[mname] = vote

    return {
        "outcome": _pareto(votes),
        "reason": "pareto_material_metrics",
        "metric_votes": metric_votes,
    }


def resolve_stage1_pass(record: dict[str, Any] | None, *, default: bool = True) -> bool:
    """Resolve Stage-1 pass eligibility from `stage1_pass` and/or `candidate_stage1_pass`.

    Raises ValueError if either key has a non-boolean value or if both keys are
    present with contradictory boolean values.
    """
    if record is None:
        return False
    if not isinstance(record, dict):
        raise ValueError("Stage-2 record must be a JSON object or None")
    has_s1 = "stage1_pass" in record
    has_cs1 = "candidate_stage1_pass" in record
    if has_s1 and not isinstance(record["stage1_pass"], bool):
        raise ValueError(f"Field 'stage1_pass' must be a boolean, got {record['stage1_pass']!r}")
    if has_cs1 and not isinstance(record["candidate_stage1_pass"], bool):
        raise ValueError(
            f"Field 'candidate_stage1_pass' must be a boolean, got {record['candidate_stage1_pass']!r}"
        )
    if has_s1 and has_cs1 and record["stage1_pass"] != record["candidate_stage1_pass"]:
        raise ValueError(
            f"Contradictory Stage-1 eligibility fields: stage1_pass={record['stage1_pass']!r}, "
            f"candidate_stage1_pass={record['candidate_stage1_pass']!r}"
        )
    if has_s1:
        return bool(record["stage1_pass"])
    if has_cs1:
        return bool(record["candidate_stage1_pass"])
    return bool(default)


def _resolve_explicit_stage1_pass(
    record: dict[str, Any],
    override: bool | None,
    *,
    role: str,
) -> bool:
    """Resolve Stage-1 pass eligibility while strictly validating any explicit override."""
    has_explicit_field = ("stage1_pass" in record) or ("candidate_stage1_pass" in record)
    inferred = resolve_stage1_pass(record, default=True)
    if override is None:
        return inferred
    if not isinstance(override, bool):
        raise ValueError(
            f"Explicit {role}_stage1_pass must be a boolean or None, got {override!r}"
        )
    if has_explicit_field and override != inferred:
        raise ValueError(
            f"Contradictory {role}_stage1_pass override ({override!r}) for record with "
            f"stage1_pass={inferred!r}"
        )
    return override


def _reject_fatal_record(record: dict[str, Any], *, role: str) -> None:
    """Reject fatal error or incomplete records regardless of Stage-1 eligibility."""
    label = role.capitalize()
    if record.get("error") is not None:
        raise ValueError(f"{label} Stage-2 payload is in error state: {record.get('error')!r}")
    if "status" in record:
        top_status = record.get("status")
        if not isinstance(top_status, str) or top_status not in VALID_TOP_STATUSES:
            raise ValueError(
                f"{label} Stage-2 payload has invalid 'status': {top_status!r} "
                f"(expected one of {sorted(VALID_TOP_STATUSES)})"
            )


def _extract_n_sv(record: dict[str, Any]) -> int | None:
    via_ch = (record.get("channels") or {}).get("Via")
    if not isinstance(via_ch, dict) or via_ch.get("status") != "measured":
        return None
    top_v = record.get("N_sv")
    ch_v = via_ch.get("N_sv")
    if top_v is not None:
        return int(top_v)
    if ch_v is not None:
        return int(ch_v)
    return None


def _extract_em_90c(record: dict[str, Any]) -> float | None:
    em_ch = (record.get("channels") or {}).get("EM")
    if not isinstance(em_ch, dict) or em_ch.get("status") != "measured":
        return None
    top_v = record.get("em_90c_margin")
    ch_v = em_ch.get("em_90c_margin")
    if top_v is not None:
        return float(top_v)
    if ch_v is not None:
        return float(ch_v)
    return None


def _has_measured_stage2_channels(
    record: dict[str, Any],
    *,
    require_electrical: bool = False,
) -> bool:
    """Return True iff the record contains valid measured physical stress channel(s).

    When ``require_electrical=True`` (used for reference baselines), requires BOTH
    measured ``Via`` AND at least one measured/collapsed post-extraction electrical
    channel (``EM``, ``Sub3D``, ``Grad3``, or ``WPE``). When ``require_electrical=False``
    (historical multi-entrant replay), requires at least one valid measured/collapsed
    channel (so real Stage-1-passing layouts whose 4 electrical channels all failed
    closed still score on ``Via``).
    """
    chs = record.get("channels")
    if not isinstance(chs, dict):
        return False
    via_ch = chs.get("Via")
    via_ok = (
        isinstance(via_ch, dict)
        and via_ch.get("status") == "measured"
        and _extract_n_sv(record) is not None
    )
    em_ch = chs.get("EM")
    elec_ok = (
        isinstance(em_ch, dict)
        and em_ch.get("status") == "measured"
        and _extract_em_90c(record) is not None
    )
    if not elec_ok:
        for name in ("Sub3D", "Grad3", "WPE"):
            ch = chs.get(name)
            if not isinstance(ch, dict):
                continue
            st = ch.get("status")
            if st == "collapsed_no_bisect":
                elec_ok = True
                break
            if st == "measured":
                metrics = ch.get("metrics")
                if isinstance(metrics, dict) and any(
                    isinstance(m, dict) and m.get("B_cost") is not None for m in metrics.values()
                ):
                    elec_ok = True
                    break
    if require_electrical:
        return via_ok and elec_ok
    return via_ok or elec_ok


def validate_stage2_record(
    record: Any,
    *,
    role: str = "reference",
    expected_task_id: str | None = None,
    expected_contract_sha256: str | None = None,
    require_schema: bool = False,
    require_measured: bool = True,
    require_electrical: bool = False,
) -> dict[str, Any]:
    """Validate structural, schema, contract, and channel integrity of a Stage-2 record."""
    label = role.capitalize()
    if not isinstance(record, dict):
        raise ValueError(f"{label} Stage-2 payload must be a JSON object")

    # Validate Stage-1 eligibility field types and consistency if present.
    resolve_stage1_pass(record, default=True)

    # Validate schema when required or present.
    if require_schema or "schema" in record:
        schema = record.get("schema")
        if not isinstance(schema, str) or schema not in VALID_RECORD_SCHEMAS:
            raise ValueError(
                f"{label} Stage-2 payload has invalid 'schema': {schema!r} "
                f"(expected one of {sorted(VALID_RECORD_SCHEMAS)})"
            )

    # Validate task_id.
    tid = record.get("task_id")
    if not isinstance(tid, str) or not tid.strip():
        raise ValueError(f"{label} Stage-2 payload is missing required string 'task_id'")
    if expected_task_id is not None and tid != expected_task_id:
        raise ValueError(
            f"{label} task_id mismatch: expected {expected_task_id!r}, got {tid!r}"
        )

    # Validate contract_sha256 whenever expected or present.
    rec_csha = record.get("contract_sha256")
    if expected_contract_sha256 is not None:
        if not isinstance(rec_csha, str) or not rec_csha.strip():
            raise ValueError(f"{label} Stage-2 payload is missing required 'contract_sha256'")
        if rec_csha != expected_contract_sha256:
            raise ValueError(
                f"{label} contract_sha256 mismatch: expected {expected_contract_sha256!r}, got {rec_csha!r}"
            )
    elif rec_csha is not None:
        if not isinstance(rec_csha, str) or not rec_csha.strip():
            raise ValueError(f"{label} Stage-2 payload has invalid 'contract_sha256': {rec_csha!r}")

    # Reject error/incomplete top-level states.
    _reject_fatal_record(record, role=role)
    top_status = record.get("status")

    # Validate all 5 channel blocks strictly (no empty {} channel dicts).
    channels = record.get("channels")
    if not isinstance(channels, dict):
        raise ValueError(f"{label} Stage-2 payload is missing required 'channels' object")
    missing_chs = [c for c in REQUIRED_CHANNELS if not isinstance(channels.get(c), dict)]
    if missing_chs:
        raise ValueError(f"{label} Stage-2 payload is missing channel blocks: {missing_chs}")

    # Via channel validation.
    via_ch = channels["Via"]
    via_status = via_ch.get("status")
    if not isinstance(via_status, str) or via_status not in VALID_VIA_EM_STATUSES:
        raise ValueError(
            f"{label} channel 'Via' has invalid 'status': {via_status!r}"
        )
    top_nsv = record.get("N_sv")
    ch_nsv = via_ch.get("N_sv")
    if top_nsv is not None and (not _is_real_int(top_nsv) or top_nsv < 0):
        raise ValueError(f"{label} top-level 'N_sv' must be a non-negative integer, got {top_nsv!r}")
    if ch_nsv is not None and (not _is_real_int(ch_nsv) or ch_nsv < 0):
        raise ValueError(f"{label} channel 'Via.N_sv' must be a non-negative integer, got {ch_nsv!r}")
    if top_nsv is not None and ch_nsv is not None and top_nsv != ch_nsv:
        raise ValueError(f"{label} contradictory N_sv values: top={top_nsv!r}, channel={ch_nsv!r}")
    eff_nsv = top_nsv if top_nsv is not None else ch_nsv
    if via_status == "measured":
        if eff_nsv is None:
            raise ValueError(f"{label} channel 'Via' is 'measured' but lacks integer 'N_sv'")
    elif eff_nsv is not None:
        raise ValueError(
            f"{label} channel 'Via' has status={via_status!r} but carries conflicting N_sv={eff_nsv!r}"
        )

    # EM channel validation.
    em_ch = channels["EM"]
    em_status = em_ch.get("status")
    if not isinstance(em_status, str) or em_status not in VALID_VIA_EM_STATUSES:
        raise ValueError(
            f"{label} channel 'EM' has invalid 'status': {em_status!r}"
        )
    top_em = record.get("em_90c_margin")
    ch_em = em_ch.get("em_90c_margin")
    if top_em is not None and (not _is_finite_number(top_em) or float(top_em) <= 0.0):
        raise ValueError(f"{label} top-level 'em_90c_margin' must be a finite positive number, got {top_em!r}")
    if ch_em is not None and (not _is_finite_number(ch_em) or float(ch_em) <= 0.0):
        raise ValueError(f"{label} channel 'EM.em_90c_margin' must be a finite positive number, got {ch_em!r}")
    if top_em is not None and ch_em is not None and not math.isclose(
        float(top_em), float(ch_em), rel_tol=1e-12, abs_tol=1e-15
    ):
        raise ValueError(f"{label} contradictory em_90c_margin values: top={top_em!r}, channel={ch_em!r}")
    eff_em = top_em if top_em is not None else ch_em
    if em_status == "measured":
        if eff_em is None:
            raise ValueError(f"{label} channel 'EM' is 'measured' but lacks positive finite 'em_90c_margin'")
    elif eff_em is not None:
        raise ValueError(
            f"{label} channel 'EM' has status={em_status!r} but carries conflicting em_90c_margin={eff_em!r}"
        )

    # Sub3D / Grad3 / WPE channel validation.
    for cname in ("Sub3D", "Grad3", "WPE"):
        ch = channels[cname]
        ch_status = ch.get("status")
        if not isinstance(ch_status, str) or ch_status not in VALID_FIELD_STATUSES:
            raise ValueError(
                f"{label} channel {cname!r} has invalid 'status': {ch_status!r}"
            )
        if ch_status == "measured":
            metrics = ch.get("metrics")
            if not isinstance(metrics, dict) or not metrics:
                raise ValueError(
                    f"{label} channel {cname!r} is 'measured' but lacks non-empty 'metrics' object"
                )
            valid_metric_count = 0
            for mname, mentry in metrics.items():
                if not isinstance(mentry, dict):
                    raise ValueError(f"{label} channel {cname!r} metric {mname!r} must be an object")
                mdir = mentry.get("direction")
                if mdir not in ("min", "max", "band"):
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has invalid 'direction': {mdir!r}"
                    )
                if not _is_finite_number(mentry.get("center")):
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has invalid 'center': {mentry.get('center')!r}"
                    )
                if not _is_finite_number(mentry.get("width")) or float(mentry["width"]) < 0.0:
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has invalid 'width': {mentry.get('width')!r}"
                    )
                for req_num in ("B", "B_cost", "M0", "M0_cost", "A"):
                    if not _is_finite_number(mentry.get(req_num)):
                        raise ValueError(
                            f"{label} channel {cname!r} metric {mname!r} has invalid {req_num!r}: "
                            f"{mentry.get(req_num)!r}"
                        )
                a_val = float(mentry["A"])
                if a_val < 0.0:
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has negative adverse drift 'A': {a_val!r}"
                    )
                center_val = float(mentry["center"])
                b_val = float(mentry["B"])
                b_cost = float(mentry["B_cost"])
                exp_b_cost = _physical_cost(mdir, b_val, center_val)
                if not math.isclose(b_cost, exp_b_cost, rel_tol=1e-9, abs_tol=1e-12):
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has inconsistent 'B_cost'={b_cost!r} "
                        f"for direction={mdir!r}, B={b_val!r}, center={center_val!r} (expected {exp_b_cost!r})"
                    )
                m0_val = float(mentry["M0"])
                m0_cost = float(mentry["M0_cost"])
                exp_m0_cost = _physical_cost(mdir, m0_val, center_val)
                if not math.isclose(m0_cost, exp_m0_cost, rel_tol=1e-9, abs_tol=1e-12):
                    raise ValueError(
                        f"{label} channel {cname!r} metric {mname!r} has inconsistent 'M0_cost'={m0_cost!r} "
                        f"for direction={mdir!r}, M0={m0_val!r}, center={center_val!r} (expected {exp_m0_cost!r})"
                    )
                valid_metric_count += 1
            if valid_metric_count == 0:
                raise ValueError(
                    f"{label} channel {cname!r} is 'measured' but contains no valid scored metrics"
                )
        else:
            metrics = ch.get("metrics")
            if metrics is not None and (not isinstance(metrics, dict) or len(metrics) > 0):
                raise ValueError(
                    f"{label} channel {cname!r} has status={ch_status!r} but carries non-empty 'metrics'"
                )

    if top_status == "complete":
        if any(channels[c].get("status") in ("fail_closed", "timed_out") for c in REQUIRED_CHANNELS):
            raise ValueError(
                f"{label} Stage-2 payload claims status='complete' while one or more channels abstained"
            )

    if require_measured and not _has_measured_stage2_channels(
        record, require_electrical=require_electrical
    ):
        if require_electrical:
            raise ValueError(
                f"{label} Stage-2 payload lacks both measured Via and at least one measured/collapsed electrical channel"
            )
        raise ValueError(f"{label} Stage-2 payload has no measured physical stress channels")
    return record


def validate_reference_payload(
    reference: Any,
    *,
    expected_task_id: str | None = None,
    expected_contract_sha256: str | None = None,
    require_schema: bool = True,
    require_measured: bool = True,
    require_electrical: bool = True,
) -> dict[str, Any]:
    """Validate a Stage-2 reference JSON payload before head-to-head comparison."""
    return validate_stage2_record(
        reference,
        role="reference",
        expected_task_id=expected_task_id,
        expected_contract_sha256=expected_contract_sha256,
        require_schema=require_schema,
        require_measured=require_measured,
        require_electrical=require_electrical,
    )


def compare_to_reference(
    candidate: dict[str, Any],
    reference: dict[str, Any],
    *,
    candidate_stage1_pass: bool | None = None,
    reference_stage1_pass: bool | None = None,
    expected_task_id: str | None = None,
    expected_contract_sha256: str | None = None,
) -> dict[str, Any]:
    """Compute exact paper Eq. (1)-(3) Stage-1-gated 5-channel outcome & Stress-Win%.

    Equation (3) Stage-1 priority gating:
      - Both fail Stage-1           -> W = 0.0 (mutual failure, zero credit)
      - Candidate fails, ref passes -> W = 0.0 (loss)
      - Candidate passes, ref fails -> W = 1.0 (win)
      - Both pass Stage-1           -> 5-channel Pareto score (1 + P) / 2 in {0.0, 0.5, 1.0}
    """
    if not isinstance(candidate, dict):
        raise ValueError("Candidate payload must be a dict")
    if not isinstance(reference, dict):
        raise ValueError("Reference payload must be a dict")

    # Fatal/incomplete records are never valid entrants, even when stage1_pass=False.
    _reject_fatal_record(candidate, role="candidate")
    _reject_fatal_record(reference, role="reference")

    # Validate explicit eligibility arguments and internal record eligibility fields strictly.
    cand_pass = _resolve_explicit_stage1_pass(candidate, candidate_stage1_pass, role="candidate")
    ref_pass = _resolve_explicit_stage1_pass(reference, reference_stage1_pass, role="reference")

    eff_task_id = expected_task_id or candidate.get("task_id") or reference.get("task_id")
    if eff_task_id is not None:
        if candidate.get("task_id") is not None and candidate.get("task_id") != eff_task_id:
            raise ValueError(
                f"Candidate task_id mismatch: expected {eff_task_id!r}, got {candidate.get('task_id')!r}"
            )
        if reference.get("task_id") is not None and reference.get("task_id") != eff_task_id:
            raise ValueError(
                f"Reference task_id mismatch: expected {eff_task_id!r}, got {reference.get('task_id')!r}"
            )

    cand_csha = candidate.get("contract_sha256")
    ref_csha = reference.get("contract_sha256")
    if cand_csha is not None and (not isinstance(cand_csha, str) or not cand_csha.strip()):
        raise ValueError(f"Candidate payload has invalid 'contract_sha256': {cand_csha!r}")
    if ref_csha is not None and (not isinstance(ref_csha, str) or not ref_csha.strip()):
        raise ValueError(f"Reference payload has invalid 'contract_sha256': {ref_csha!r}")
    if cand_csha is not None and ref_csha is not None and cand_csha != ref_csha:
        raise ValueError(
            f"Contract SHA-256 mismatch between candidate ({cand_csha!r}) and reference ({ref_csha!r})"
        )
    if expected_contract_sha256 is not None:
        if not isinstance(cand_csha, str) or not cand_csha.strip():
            raise ValueError("Candidate Stage-2 payload is missing required 'contract_sha256'")
        if cand_csha != expected_contract_sha256:
            raise ValueError(
                f"Candidate contract_sha256 mismatch: expected {expected_contract_sha256!r}, got {cand_csha!r}"
            )
        if not isinstance(ref_csha, str) or not ref_csha.strip():
            raise ValueError("Reference Stage-2 payload is missing required 'contract_sha256'")
        if ref_csha != expected_contract_sha256:
            raise ValueError(
                f"Reference contract_sha256 mismatch: expected {expected_contract_sha256!r}, got {ref_csha!r}"
            )

    if ref_pass:
        validate_stage2_record(
            reference,
            role="reference",
            expected_task_id=eff_task_id,
            expected_contract_sha256=expected_contract_sha256,
            require_schema=False,
            require_measured=True,
        )
    if cand_pass:
        validate_stage2_record(
            candidate,
            role="candidate",
            expected_task_id=eff_task_id,
            expected_contract_sha256=expected_contract_sha256,
            require_schema=False,
            require_measured=True,
        )

    cand_area = candidate.get("area_um2")
    ref_area = reference.get("area_um2")
    area_ratio = (
        float(cand_area) / float(ref_area)
        if _is_finite_number(cand_area)
        and _is_finite_number(ref_area)
        and float(ref_area) > 0.0
        else None
    )

    if not cand_pass or not ref_pass:
        if not cand_pass and not ref_pass:
            pareto_val = -1
            stress_win_score = 0.0
            label = "loss"
            gating_reason = "mutual_stage1_failure"
            channel_outcomes = {k: 0 for k in REQUIRED_CHANNELS}
        elif not cand_pass:
            pareto_val = -1
            stress_win_score = 0.0
            label = "loss"
            gating_reason = "candidate_stage1_failed"
            channel_outcomes = {k: -1 for k in REQUIRED_CHANNELS}
        else:
            pareto_val = 1
            stress_win_score = 1.0
            label = "win"
            gating_reason = "reference_stage1_failed"
            channel_outcomes = {k: 1 for k in REQUIRED_CHANNELS}
        return {
            "scoring_protocol": "beyonddrc_stage2_eq1_eq4_v1",
            "gating_reason": gating_reason,
            "candidate_stage1_pass": cand_pass,
            "reference_stage1_pass": ref_pass,
            "materiality_tau": MATERIALITY_TAU,
            "survival_tau": SURVIVAL_TAU,
            "cost_tie_eps": COST_TIE_EPS,
            "reference_gds_sha256": reference.get("gds_sha256") or reference.get("reference_gds_sha256"),
            "channel_outcomes": channel_outcomes,
            "channel_details": {k: {"outcome": channel_outcomes[k], "reason": gating_reason} for k in REQUIRED_CHANNELS},
            "overall_outcome": label,
            "pareto_value": pareto_val,
            "stress_win_score": stress_win_score,
            "stress_win_pct": round(100.0 * stress_win_score, 2),
            "area_ratio_vs_reference": round(area_ratio, 6) if area_ratio is not None else None,
        }

    cand_nsv = _extract_n_sv(candidate)
    ref_nsv = _extract_n_sv(reference)
    cand_em = _extract_em_90c(candidate)
    ref_em = _extract_em_90c(reference)

    via_out = _win_survival(via_survival(cand_nsv), via_survival(ref_nsv))
    em_out = _win_survival(em_survival(cand_em), em_survival(ref_em))
    cand_chs = candidate["channels"]
    ref_chs = reference["channels"]

    sub_cmp = compare_field_channel(cand_chs["Sub3D"], ref_chs["Sub3D"])
    grad_cmp = compare_field_channel(cand_chs["Grad3"], ref_chs["Grad3"])
    wpe_cmp = compare_field_channel(cand_chs["WPE"], ref_chs["WPE"])

    channel_outcomes = {
        "Via": via_out,
        "EM": em_out,
        "Sub3D": sub_cmp["outcome"],
        "Grad3": grad_cmp["outcome"],
        "WPE": wpe_cmp["outcome"],
    }
    vals = [channel_outcomes[k] for k in REQUIRED_CHANNELS]
    pareto_val = _pareto(vals)
    stress_win_score = (1.0 + pareto_val) / 2.0
    label = "win" if pareto_val > 0 else ("loss" if pareto_val < 0 else "tie")

    return {
        "scoring_protocol": "beyonddrc_stage2_eq1_eq4_v1",
        "gating_reason": "both_stage1_passed",
        "candidate_stage1_pass": True,
        "reference_stage1_pass": True,
        "materiality_tau": MATERIALITY_TAU,
        "survival_tau": SURVIVAL_TAU,
        "cost_tie_eps": COST_TIE_EPS,
        "reference_gds_sha256": reference.get("gds_sha256") or reference.get("reference_gds_sha256"),
        "channel_outcomes": channel_outcomes,
        "channel_details": {
            "Via": {
                "outcome": via_out,
                "candidate_N_sv": cand_nsv,
                "reference_N_sv": ref_nsv,
                "candidate_S_via": via_survival(cand_nsv),
                "reference_S_via": via_survival(ref_nsv),
            },
            "EM": {
                "outcome": em_out,
                "candidate_em_90c_margin": cand_em,
                "reference_em_90c_margin": ref_em,
                "candidate_S_em_90c": em_survival(cand_em),
                "reference_S_em_90c": em_survival(ref_em),
            },
            "Sub3D": sub_cmp,
            "Grad3": grad_cmp,
            "WPE": wpe_cmp,
        },
        "overall_outcome": label,
        "pareto_value": pareto_val,
        "stress_win_score": stress_win_score,
        "stress_win_pct": round(100.0 * stress_win_score, 2),
        "area_ratio_vs_reference": round(area_ratio, 6) if area_ratio is not None else None,
    }


def aggregate_stress_win(
    records_by_entrant: dict[str, dict[str, dict[str, Any] | None]],
    *,
    tasks: list[str] | tuple[str, ...] | None = None,
    entrants: list[str] | tuple[str, ...] | None = None,
) -> dict[str, dict[str, Any]]:
    """Compute exact paper Equation (4) multi-entrant round-robin Stress-Win%.

    Parameters
    ----------
    records_by_entrant:
        Mapping ``entrant_id -> {task_id: stage2_record_or_None}``. A missing
        entry, ``None``, or a record with ``stage1_pass is False`` or
        ``candidate_stage1_pass is False`` denotes a Stage-1 failure on that task.
    tasks:
        Ordered list of task identifiers over which to macro-average. Defaults
        to the sorted union of all keys across ``records_by_entrant``.
    entrants:
        Ordered list of entrant identifiers in the round-robin pool (must have
        at least 2 entrants). Defaults to ``sorted(records_by_entrant)``.
    """
    pool = list(entrants) if entrants is not None else sorted(records_by_entrant)
    if len(set(pool)) != len(pool):
        raise ValueError("Duplicate entrant identifiers are not allowed in Equation (4) aggregation")
    if len(pool) < 2:
        raise ValueError("Equation (4) round-robin aggregation requires at least 2 entrants")
    task_list = (
        list(tasks)
        if tasks is not None
        else sorted({tid for emap in records_by_entrant.values() for tid in emap})
    )
    if len(set(task_list)) != len(task_list):
        raise ValueError("Duplicate task identifiers are not allowed in Equation (4) aggregation")
    if not task_list:
        raise ValueError("Equation (4) round-robin aggregation requires at least 1 task")

    def _passed(rec: dict[str, Any] | None) -> bool:
        if rec is None:
            return False
        if not isinstance(rec, dict):
            raise ValueError(f"Entrant record must be a dict or None, got {type(rec).__name__}")
        _reject_fatal_record(rec, role="entrant")
        return resolve_stage1_pass(rec, default=True)

    out: dict[str, dict[str, Any]] = {}
    n_opp = len(pool) - 1
    for i in pool:
        imap = records_by_entrant.get(i) or {}
        per_task_scores: dict[str, float] = {}
        passed_scores: list[float] = []
        ch_totals = {c: 0.0 for c in REQUIRED_CHANNELS}
        pass_count = 0
        for tid in task_list:
            rec_i = imap.get(tid)
            pass_i = _passed(rec_i)
            if pass_i:
                pass_count += 1
            pair_sum = 0.0
            for j in pool:
                if j == i:
                    continue
                rec_j = (records_by_entrant.get(j) or {}).get(tid)
                pass_j = _passed(rec_j)
                cmp_res = compare_to_reference(
                    rec_i if isinstance(rec_i, dict) else {"task_id": tid},
                    rec_j if isinstance(rec_j, dict) else {"task_id": tid},
                    candidate_stage1_pass=pass_i,
                    reference_stage1_pass=pass_j,
                    expected_task_id=tid,
                )
                pair_sum += float(cmp_res["stress_win_score"])
                if not pass_i and not pass_j:
                    for c in REQUIRED_CHANNELS:
                        ch_totals[c] += 0.0
                else:
                    for c in REQUIRED_CHANNELS:
                        ch_totals[c] += (1.0 + float(cmp_res["channel_outcomes"][c])) / 2.0
            task_avg = pair_sum / n_opp
            per_task_scores[tid] = task_avg
            if pass_i:
                passed_scores.append(task_avg)

        mean_score = sum(per_task_scores.values()) / len(task_list)
        given_pass = (sum(passed_scores) / len(passed_scores)) if passed_scores else 0.0
        denom_all = len(task_list) * n_opp
        out[i] = {
            "pass_count": pass_count,
            "task_count": len(task_list),
            "pass_at_1_pct": round(100.0 * pass_count / len(task_list), 2),
            "stress_win_score": mean_score,
            "stress_win_pct": round(100.0 * mean_score, 2),
            "stress_win_given_pass_pct": round(100.0 * given_pass, 2),
            "per_channel_win_pct": {
                c: round(100.0 * ch_totals[c] / denom_all, 2) for c in REQUIRED_CHANNELS
            },
            "per_task_scores": per_task_scores,
        }
    return out
