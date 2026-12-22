"""BeyondDRC Stage-2 contract parser and post-stress electrical response evaluator.

Stdlib-only module. Loads task verification contracts (`contract.json` +
`benches/conditions.csv` + `benches/limits.csv`) and evaluates normalized
post-stress electrical responses across PVT corners.
"""
from __future__ import annotations

import csv
from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
import re


@dataclass(frozen=True)
class Corner:
    name: str
    voltage_v: float
    temperature_c: float


STANDARD_THREE_CORNERS = (Corner("TT", 1.8, 27), Corner("SS", 1.62, 125), Corner("FF", 1.98, -40))


@dataclass(frozen=True)
class MetricSpec:
    key: str
    metric: str
    direction: str
    lower: float | None = None
    upper: float | None = None
    unit: str = ""
    scope: str = ""
    source: str = ""
    error: str | None = None
    kind: str = "electrical"
    log_quantity: str | None = None
    response_shape: str | None = None
    expression: str = ""


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


# Contract acquisition: JSON numerical thresholds + native frozen CSV rows.

_METADATA_NUMBERS = {"checked_metrics", "required_cycles", "temperature_c", "vdd_v", "rsig_ohm",
                     "scored_frequency_points_hz"}
_MEASUREMENT_SETTINGS = {
    "sfdr_fft_cycles", "sfdr_warmup_cycles", "settling_measurement_band_v", "settling_band_lsb",
    "near_rail_vcm_distance_v", "pvt_points", "reference_calibration", "settling_band_pct",
    "cm_recovery_band_v", "dc_pvt_count", "pulse_pvt_count", "settling_tolerance_v",
}
_GATE_KINDS = {"gate", "boolean_gate", "sign_gate"}
_BOOLEAN_METRICS = {"ugb_recross", "ugb_recross_count", "complete_signoff"}
_SIGN_METRICS = {"output_current_positive", "step_exclusive_min_v", "rise_fall_time_exclusive_ns"}


def _gate_kind(metric, unit=""):
    if metric in _BOOLEAN_METRICS or unit.lower() in ("bool", "flag"):
        return "boolean_gate"
    if metric in _SIGN_METRICS:
        return "sign_gate"
    return "electrical"

_BOUND = re.compile(r"(?:^|_)(min|max)(?:_|$)")


def _number(value):
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is not a numerical threshold")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("Nonfinite threshold")
    return result


def _json_specs(electrical, prefix="electrical"):
    """Walk every numerical leaf; unknown numerical fields block, never vanish."""
    specs, metadata = [], []
    paired = {}
    for name, value in electrical.items():
        path = f"{prefix}.{name}"
        if name in _METADATA_NUMBERS or (prefix == "electrical" and name in _MEASUREMENT_SETTINGS):
            metadata.append({"source": path, "value": value, "kind": "bench_config_metadata", "reason": "configuration/count, not a threshold"})
            continue
        if isinstance(value, dict):
            if any(k in value for k in ("min", "max", "minimum", "maximum", "lower", "upper")):
                try:
                    lo = _number(value.get("min", value.get("minimum", value.get("lower"))))
                    hi = _number(value.get("max", value.get("maximum", value.get("upper"))))
                    direction = value.get("direction") or ("band" if lo is not None and hi is not None else "min" if lo is not None else "max")
                    specs.append(MetricSpec(path, name, direction, lo, hi, value.get("unit", ""),
                                            source=path, kind=_gate_kind(name), log_quantity=value.get("log_quantity"),
                                            response_shape=value.get("response_shape") or ("absolute" if value.get("absolute") else "non_negative" if value.get("non_negative") else None),
                                            expression=value.get("expression", "")))
                except (ValueError, TypeError) as exc:
                    specs.append(MetricSpec(path, name, "unknown", source=path, error=str(exc)))
            else:
                child, meta = _json_specs(value, path)
                specs.extend(child)
                metadata.extend(meta)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            match = _BOUND.search(name)
            if not match:
                specs.append(MetricSpec(path, name, "unknown", source=path, error="Numerical field lacks threshold direction"))
                continue
            # Preserve exact metric spelling and units after removing only the bound token.
            tokens = name.split("_")
            direction = match.group(1)
            tokens.remove(direction)
            metric = "_".join(tokens)
            entry = paired.setdefault(metric, {"source": [], "bounds": {}})
            entry["bounds"][direction] = value
            entry["source"].append(path)
        elif isinstance(value, list):
            if len(value) == 2 and all(finite(v) for v in value):
                specs.append(MetricSpec(path, name, "band", value[0], value[1], source=path))
                continue
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    child, meta = _json_specs({str(index): item}, path)
                    specs.extend(child)
                    metadata.extend(meta)
                elif isinstance(item, (int, float)):
                    specs.append(MetricSpec(f"{path}.{index}", name, "unknown", source=path,
                                            error="Numerical array has no threshold schema"))
    for name, entry in paired.items():
        b = entry["bounds"]
        specs.append(MetricSpec(f"{prefix}.{name}", name, "band" if len(b) == 2 else next(iter(b)),
                                b.get("min"), b.get("max"),
                                "dBm" if "dbm" in name.lower().split("_") else "dB" if "db" in name.lower().split("_") else "",
                                source=", ".join(entry["source"]), kind=_gate_kind(name)))
    return specs, metadata


def _compound_csv_specs(row, key, source, json_specs):
    """Resolve published summary rows against authoritative structured thresholds.

    A compound row is not one observable. Retain every constituent with the
    JSON unit/threshold, and refuse unknown compounds or conflicting CSV values.
    """
    mappings = {
        "pvt_gain_bandwidth": (("dc_gain_db", 1), ("ugb_hz", 1e-6)),
        "pvt_output_common_mode": (("output_common_mode_error_v", 1e3), ("vos_diff_v", 1e3), ("obe_1mhz_db", 1)),
        "closed_loop_settling": (("settling_time_s", 1e9), ("settling_static_error_v", 1e3), ("slew_asym_ratio", 100)),
        "common_mode_recovery": (("cm_recovery_time_s", 1e9), ("cm_recovery_final_error_v", 1e3)),
        "cmrr_psrr_noise": (("cmrr_1khz_db", 1), ("cmrr_1mhz_db", 1), ("psrr_1khz_db", 1), ("psrr_1mhz_db", 1), ("input_noise_vrms", 1e6)),
        "representative_cmrr_psrr": (("cmrr_1khz_db", 1), ("cmrr_1mhz_db", 1), ("psrr_1khz_db", 1), ("psrr_1mhz_db", 1)),
    }
    mapping = mappings.get(row["metric"])
    if not mapping:
        raise ValueError("Unknown compound CSV metric")
    bounds = [(direction, _number(value.strip())) for direction, column in
              (("min", "min_limit"), ("max", "max_limit"))
              for value in (row.get(column) or "").split("/") if value.strip()]
    if len(bounds) != len(mapping):
        raise ValueError("Compound CSV arity mismatch")
    lookup = {s.metric: s for s in json_specs}
    out = []
    for (name, conversion), (direction, value) in zip(mapping, bounds):
        spec = lookup.get(name)
        if spec is None or spec.direction != direction:
            raise ValueError("Compound metric absent from structured contract: " + name)
        threshold = spec.lower if direction == "min" else spec.upper
        if not math.isclose(threshold * conversion, value, rel_tol=1e-12, abs_tol=1e-12):
            raise ValueError("Compound/structured threshold conflict: " + name)
        out.append(MetricSpec(key + ":" + name, name, direction, spec.lower, spec.upper,
                              spec.unit, row.get("scope", ""), source + " -> " + spec.source,
                              kind=spec.kind, log_quantity=spec.log_quantity,
                              response_shape=spec.response_shape, expression=spec.expression))
    return out


def _csv_specs(path, json_specs=()):
    specs = []
    with path.open(newline="") as stream:
        for line, row in enumerate(csv.DictReader(stream), 2):
            source = f"benches/limits.csv:{line}"
            key = f"limits:{line}:{row.get('metric', '')}"
            metric, unit = row.get("metric", ""), row.get("unit", "")
            scope = row.get("case_id", row.get("scope", ""))
            kind = _gate_kind(metric, unit)
            try:
                if any(" / " in str(row.get(k, "")) for k in ("min_limit", "max_limit")):
                    specs.extend(_compound_csv_specs(row, key, source, json_specs))
                    continue
                lo = _number(row.get("minimum", row.get("min_limit")))
                hi = _number(row.get("maximum", row.get("max_limit")))
                direction = row.get("direction")
                if "limit" in row:
                    if direction == "min":
                        lo = _number(row["limit"])
                    elif direction == "max":
                        hi = _number(row["limit"])
                if direction in ("range", "between") or (direction == "exact" and kind == "boolean_gate"):
                    direction = "band"
                if not direction:
                    direction = "band" if lo is not None and hi is not None else "min" if lo is not None else "max"
                if direction not in ("min", "max", "band") or not metric:
                    raise ValueError("Unknown CSV threshold schema/direction")
                # Unquoted trailing description commas are harmless; malformed bound columns fail above.
                specs.append(MetricSpec(key, metric, direction, lo, hi, unit, scope, source,
                                        kind=kind, log_quantity=row.get("log_quantity") or None,
                                        response_shape=row.get("response_shape") or None, expression=row.get("expression", "")))
            except (ValueError, TypeError, AttributeError) as exc:
                specs.append(MetricSpec(key, metric, "unknown", unit=unit, scope=scope, source=source, error=str(exc)))
    return specs


def discover_native_skewed_corners(path):
    """Log declared SF/FS labels; labels alone never invent voltage/temperature."""
    path = Path(path)
    found = set()

    def scan(value, corner_context=False):
        if isinstance(value, dict):
            for key, child in value.items():
                if str(key).upper() in ('SF', 'FS'):
                    found.add(str(key).upper())
                scan(child, corner_context or any(t in str(key).lower() for t in ('corner', 'process', 'pvt')))
        elif isinstance(value, list):
            for child in value:
                scan(child, corner_context)
        elif isinstance(value, str) and corner_context:
            found.update(re.findall(r'\b(?:SF|FS)\b', value.upper()))

    if path.exists():
        try:
            scan(json.loads(path.read_text()))
        except (ValueError, OSError):
            pass  # Actual contract acquisition reports malformed inputs separately.
    conditions = path.parent / 'benches/conditions.csv'
    if conditions.exists():
        with conditions.open(newline='') as stream:
            for row in csv.DictReader(stream):
                scan(row)
    return sorted(found)


def load_contract(path):
    """Read a contract and its adjacent native limits; retain all rows and units.

    JSON and CSV aliases are intentionally not guessed or collapsed. Values supplied
    for normalization must use each emitted key and that row's declared unit.
    A hash mismatch is a provenance block even when thresholds remain inspectable.
    """
    path = Path(path)
    if path.is_dir():
        path = path / "contract.json"
    raw = path.read_bytes()
    data = json.loads(raw)
    if data.get("public_online_contract") is True and isinstance(data.get("public_specs"), list):
        issues = []
        limits = path.parent / "benches" / "limits.csv"
        digest = None
        if limits.exists():
            digest = hashlib.sha256(limits.read_bytes()).hexdigest()
            expected = (data.get("electrical") or {}).get("limits_sha256")
            if expected and expected != digest:
                issues.append("limits_sha256_mismatch")
        specs = [MetricSpec(**row) for row in data["public_specs"]]
        return {"task_id": data.get("task_id", path.parent.parent.name),
                "native_skewed_corners": discover_native_skewed_corners(path),
                "contract_sha256": hashlib.sha256(raw).hexdigest(), "limits_sha256": digest,
                "specs": specs, "metadata": list(data.get("metadata") or []), "issues": issues}
    electrical = data.get("electrical", {})
    specs, metadata = _json_specs(electrical)
    issues = []
    limits = path.parent / "benches" / "limits.csv"
    digest = None
    if limits.exists():
        digest = hashlib.sha256(limits.read_bytes()).hexdigest()
        expected = electrical.get("limits_sha256")
        if expected and expected != digest:
            issues.append("limits_sha256_mismatch")
        specs.extend(_csv_specs(limits, specs))
    elif electrical.get("limits_sha256") or not specs:
        issues.append("missing_native_limits")
    return {"task_id": data.get("task_id", path.parent.parent.name),
            "native_skewed_corners": discover_native_skewed_corners(path),
            "contract_sha256": hashlib.sha256(raw).hexdigest(), "limits_sha256": digest,
            "specs": specs, "metadata": metadata, "issues": issues}


def discover_contracts(root):
    root = Path(root)
    if root.is_file():
        return [root]
    return sorted(root.rglob("contract.json"))


def contract_coverage(root=None):
    """Default to all analog contracts; an explicit root is unrestricted."""
    rows = []
    paths = (sorted((Path(__file__).resolve().parents[2] / "tasks").glob("sky130-adb*/tests/contract.json"))
             if root is None else discover_contracts(root))
    for path in paths:
        bundle = load_contract(path)
        specs = bundle["specs"]
        invalid = [{"key": s.key, "reason": scale(s)["reason"]} for s in specs
                   if scale(s)["status"] == "blocked"]
        rows.append({"task_id": bundle["task_id"], "contract": str(path),
                     "contract_sha256": bundle["contract_sha256"], "limits_sha256": bundle["limits_sha256"],
                     "json_thresholds": sum(s.key.startswith("electrical.") for s in specs),
                     "native_limit_rows": sum(s.key.startswith("limits:") for s in specs),
                     "distinct_native_metrics": len({s.metric for s in specs if s.key.startswith("limits:")}),
                     "normalizable_rows": sum(scale(s)["status"] == "ok" for s in specs),
                     "gate_rows": sum(s.kind in _GATE_KINDS for s in specs),
                     "blocked_rows": invalid, "issues": bundle["issues"], "metadata": bundle["metadata"]})
    totals = {key: sum(r[key] for r in rows) for key in
              ("json_thresholds", "native_limit_rows", "distinct_native_metrics", "normalizable_rows", "gate_rows")}
    totals["blocked_rows"] = sum(len(r["blocked_rows"]) for r in rows)
    totals["unblocked_contracts"] = sum(not r["blocked_rows"] and not r["issues"] for r in rows)
    return {"protocol": "1.1", "contracts": len(rows), "totals": totals, "per_contract": rows}


# Normalization: fixed contract scales and directional drift.


def scale(spec):
    """Fixed |T| for nonzero linear thresholds; distinct amplitude/power logs."""
    if spec.error:
        return {"status": "blocked", "reason": spec.error, "D_m": None}
    if spec.kind in _GATE_KINDS:
        return {"status": "gate", "reason": "L1 boolean gate, not continuous sensitivity", "D_m": None}
    lo, hi = spec.lower, spec.upper
    if any(v is not None and not finite(v) for v in (lo, hi)):
        return {"status": "blocked", "reason": "Nonfinite threshold", "D_m": None}
    if spec.direction == "band" and lo is not None and hi is not None and hi > lo:
        width = hi / 2 - lo / 2
        if finite(width) and width > 0:
            return {"status": "ok", "kind": "band", "D_m": width}
    if spec.direction in ("min", "max"):
        threshold = lo if spec.direction == "min" else hi
        unit = spec.unit.strip().lower()
        if threshold is not None and unit in ("db", "dbc", "dbm"):
            quantity = spec.log_quantity or ("power" if unit == "dbm" else "amplitude")
            if quantity not in ("power", "amplitude") or (unit == "dbm" and quantity != "power"):
                return {"status": "blocked", "reason": "Invalid logarithmic quantity", "D_m": None}
            return {"status": "ok", "kind": f"db_relative_{quantity}", "D_m": None,
                    "factor": math.log(10) / (10 if quantity == "power" else 20)}
        if threshold is not None and threshold != 0:
            return {"status": "ok", "kind": "linear_threshold", "D_m": abs(threshold)}
    return {"status": "blocked", "reason": "Protocol has no positive fixed scale for these bounds", "D_m": None}


def normalize_metrics(contract, baseline, perturbed, *, mode="symmetric"):
    """Mappings use spec.key and declared units. Incomplete barrels are null.

    For a band, adverse drift is increased distance from its fixed midpoint.
    Crossing the midpoint is handled by comparing distances, not a local sign.
    """
    if mode not in ("symmetric", "adverse"):
        raise ValueError("mode must be symmetric or adverse")
    specs = contract["specs"] if isinstance(contract, dict) else list(contract)
    issues = list(contract.get("issues", [])) if isinstance(contract, dict) else []
    if len({s.key for s in specs}) != len(specs):
        raise ValueError("Duplicate metric keys")
    detail = {}
    ratios = []
    for spec in specs:
        info = scale(spec)
        y0, y1 = baseline.get(spec.key), perturbed.get(spec.key)
        row = {**asdict(spec), **info, "baseline": y0 if finite(y0) else None,
               "perturbed": y1 if finite(y1) else None, "r_m": None,
               "lower": spec.lower if finite(spec.lower) else None,
               "upper": spec.upper if finite(spec.upper) else None}
        if not finite(y0) or not finite(y1):
            row.update(status="blocked", reason="Missing/nonfinite required observation")
        elif spec.kind in _GATE_KINDS and not spec.error:
            passed = ((spec.lower is None or y1 >= spec.lower) and
                      (spec.upper is None or y1 <= spec.upper))
            if spec.kind == "sign_gate":
                passed = passed and (spec.lower is None or y1 > spec.lower) and (spec.upper is None or y1 < spec.upper)
            row.update(status="gate" if passed else "blocked", gate_pass=passed)
        elif info["status"] == "ok":
            delta = y1 - y0
            drift = abs(delta)
            if mode == "adverse":
                if spec.direction == "band":
                    center = spec.lower / 2 + spec.upper / 2
                    drift = max(0.0, abs(y1 - center) - abs(y0 - center))
                else:
                    drift = max(0.0, delta if spec.direction == "max" else -delta)
            ratio = drift * info["factor"] if "factor" in info else drift / info["D_m"]
            if not math.isfinite(ratio):
                row.update(status="blocked", reason="Nonfinite normalized drift")
            else:
                row.update(delta=delta, adverse_or_absolute_drift=drift, r_m=ratio)
                ratios.append(ratio)
        detail[spec.key] = row
    blocked = [k for k, r in detail.items() if r["status"] == "blocked"]
    complete = bool(ratios) and not blocked and not issues
    return {"mode": mode, "status": "ok" if complete else "blocked", "per_metric": detail,
            "blocked_metrics": blocked, "issues": issues,
            "barrel_max": max(ratios) if complete else None,
            "worst_metric": max((k for k, r in detail.items() if r["r_m"] is not None),
                                key=lambda k: detail[k]["r_m"]) if complete else None}


# Task-native extreme envelope: at most three existing signed-off corners.


def compute_failure_radius(margin_0, adverse_slope, *, zero_tol=1e-18):
    """First-order radius in the physical perturbation's native units.

    Zero-shift immunity: if baseline meets contract (`margin_0 >= 0`) and
    `adverse_slope == 0`, return `math.inf` (even at the `margin_0 == 0`
    boundary). Any positive adverse shift with `margin_0 == 0`, or any
    contract-violating baseline (`margin_0 < 0`), returns `0.0`.
    """
    if not all(finite(x) for x in (margin_0, adverse_slope, zero_tol)) or zero_tol < 0:
        raise ValueError("Finite inputs and nonnegative zero tolerance required")
    if margin_0 < 0:
        return 0.0
    if adverse_slope == 0:
        return math.inf
    if margin_0 == 0:
        return 0.0
    if adverse_slope <= zero_tol:
        return math.inf
    return margin_0 / adverse_slope


def radius_json(radius):
    if radius < 0 or math.isnan(radius):
        raise ValueError("Invalid radius")
    return {"g_fail": None if math.isinf(radius) else radius,
            "g_fail_infinite": math.isinf(radius)}


def uses_linear_leakage(spec):
    """Only rejection-ratio dB metrics use the v1.2 cancellation-safe space."""
    return (spec.kind == "electrical" and
            bool(re.search(r"(?:^|_)(?:cmrr|psrr)(?:_|$)", spec.metric.lower())) and
            (spec.unit.lower() == "db" or spec.metric.lower().endswith("_db")))


def linear_leakage_ratio(rejection_db):
    """Convert a finite rejection observation before differencing, never after."""
    if not finite(rejection_db):
        raise ValueError("Finite rejection in dB required")
    try:
        value = 10.0 ** (-rejection_db / 20.0)
    except OverflowError as exc:
        raise ValueError("Unrepresentable linear leakage ratio") from exc
    if not finite(value) or value <= 0:
        raise ValueError("Unrepresentable linear leakage ratio")
    return value


def leakage_limit(spec):
    if not uses_linear_leakage(spec) or spec.direction != "min" or not finite(spec.lower):
        raise ValueError("Rejection ratio requires a finite lower dB threshold")
    return linear_leakage_ratio(spec.lower)


def is_symmetric_duty_cycle(spec):
    """True iff spec is a 50%-centered duty-cycle band ([50-h, 50+h]% or [0.5-h, 0.5+h] ratio)."""
    if (spec.direction != "band"
            or "duty_cycle" not in spec.key.lower()
            or not (finite(spec.lower) and finite(spec.upper))
            or spec.upper <= spec.lower):
        return False
    center = 0.5 * (spec.lower + spec.upper)
    return (math.isclose(center, 50.0, rel_tol=0.0, abs_tol=1e-9)
            or math.isclose(center, 0.5, rel_tol=0.0, abs_tol=1e-9))


def canonicalize_symmetric_duty_cycle(spec, value):
    """Fold complementary Q/QB phase-inverted duty cycles onto center + |value - center|.

    For symmetric 50%-centered divider duty-cycle bands (e.g. adb45 divide-by-2 [46%, 54%]),
    startup phase inversion maps duty <-> 2*center - duty without changing physical asymmetry
    or contract margin (upper - folded == min(upper - value, value - lower)).
    """
    if not is_symmetric_duty_cycle(spec) or not finite(value):
        return value
    center = 0.5 * (spec.lower + spec.upper)
    return center + abs(value - center)


def contract_margin(spec, y):
    """Native baseline margin, independent of derivative availability."""
    if not finite(y) or spec.error:
        return None
    bounds = ([spec.lower] if spec.direction == 'min' else
              [spec.upper] if spec.direction == 'max' else
              [spec.lower, spec.upper] if spec.direction == 'band' else [])
    if not bounds or not all(finite(bound) for bound in bounds):
        return None
    if spec.direction == 'band' and spec.upper < spec.lower:
        return None
    margins = ([y - spec.lower] if spec.direction == 'min' else
               [spec.upper - y] if spec.direction == 'max' else
               [y - spec.lower, spec.upper - y])
    return min(margins)


def _cusp_sensitive(spec, values, h, *, rtol=.05, atol=1e-9):
    """Identify adverse extrema and persistent one-sided slope asymmetry."""
    if (spec.response_shape in ('absolute', 'non_negative', 'envelope', 'max_error', 'magnitude')
            or re.search(r'abs\s*\(', spec.expression, re.I)
            or re.search(r'(?:abs|error|offset|ripple|thd|envelope|magnitude)', spec.metric, re.I)):
        return True
    for plus, minus in (('plus', 'minus'), ('plus_half', 'minus_half')):
        dp, dm = values[plus] - values['baseline'], values[minus] - values['baseline']
        if ((spec.direction == 'max' and dp > 0 and dm > 0) or
                (spec.direction == 'min' and dp < 0 and dm < 0) or
                (spec.direction == 'band' and dp * dm > 0)):
            return True
    # Both slopes use positive disturbance magnitude: smooth linear terms
    # cancel in their sum. Quadratic curvature halves at h/2; a hinge's
    # noncancelling sum persists. Subtract that expected curvature before
    # dispatching smooth signed responses away from the central difference.
    sums = []
    for plus, minus, step in (('plus', 'minus', h), ('plus_half', 'minus_half', h/2)):
        dp = (values[plus] - values['baseline']) / step
        dm = (values[minus] - values['baseline']) / step
        sums.append(dp + dm)
    tolerance = atol + rtol * max(abs(dp), abs(dm))
    curvature_tolerance = atol + rtol * max(abs(sums[1]), abs(sums[0]/2))
    return abs(sums[1]) > tolerance and abs(sums[1] - sums[0]/2) > curvature_tolerance


def _adverse_rate(spec, y, slope):
    if spec.direction == 'band':
        # Compare the rates of consuming the bound actually approached.
        margin = spec.upper - y if slope > 0 else y - spec.lower
        return abs(slope) / margin if margin > 0 else math.inf if slope else 0.0
    return max(0.0, slope if spec.direction == 'max' else -slope)


def _one_sided_response(spec, values, h):
    pairs = {side: ((values[side] - values['baseline']) / h,
                    (values[side + '_half'] - values['baseline']) / (h / 2))
             for side in ('plus', 'minus')}
    # Slopes are per increasing disturbance magnitude, including the -g side.
    winners = {max(pairs, key=lambda side: _adverse_rate(spec, values['baseline'], pairs[side][i]))
               for i in (0, 1)}
    side = max(pairs, key=lambda side: _adverse_rate(spec, values['baseline'], pairs[side][1]))
    coarse, fine = pairs[side]
    if spec.direction != 'band':
        sign = -1 if spec.direction == 'min' else 1
        coarse, fine = sign * max(0.0, sign * coarse), sign * max(0.0, sign * fine)
    return coarse, fine, side, {s: pairs[s] for s in winners}


def response_metrics(bundle, samples, h, *, mode='symmetric', rtol=.05, atol=1e-9, leakage_phasors=None):
    """All-contract centered/one-way derivatives with an explicit h/2 check.

    Samples are mappings keyed by exact MetricSpec.key, in the declared units.
    A missing metric, gate failure or unstable derivative blocks the family.
    """
    if not finite(h) or h<=0 or not finite(rtol) or rtol<0 or not finite(atol) or atol<0 or mode not in ('symmetric','adverse'):raise ValueError('Invalid difference scheme')
    levels=('baseline','plus','plus_half') if mode=='adverse' else ('baseline','plus','minus','plus_half','minus_half')
    slopes={};leakage_slopes={};detail={};baseline=samples.get('baseline',{})
    one_sided_metrics = set()
    for spec in bundle['specs']:
        margin = contract_margin(spec, baseline.get(spec.key))
        if spec.kind not in _GATE_KINDS and margin is not None and margin < 0:
            detail[spec.key] = {'status': 'baseline_contract_failed', 'margin_0': margin,
                                'reason': 'Baseline violates contract'}
            continue
        vals={level:samples.get(level,{}).get(spec.key) for level in levels}
        if not all(finite(v) for v in vals.values()):
            detail[spec.key]={'status':'fail_closed','reason':'Missing/nonfinite full-contract response'};continue
        if spec.kind in _GATE_KINDS:
            passed=all((spec.lower is None or (v>spec.lower if spec.kind=='sign_gate' else v>=spec.lower))
                       and (spec.upper is None or (v<spec.upper if spec.kind=='sign_gate' else v<=spec.upper)) for v in vals.values())
            detail[spec.key]={'status':'measured' if passed else 'fail_closed','reason':'Gate checked at all difference levels'}
            continue
        def differences(values):
            coarse=(values['plus']-values['baseline'])/h if mode=='adverse' else (values['plus']-values['minus'])/(2*h)
            fine=(values['plus_half']-values['baseline'])/(h/2) if mode=='adverse' else (values['plus_half']-values['minus_half'])/h
            return coarse, fine
        native_coarse,native_fine=differences(vals)
        coarse,fine=native_coarse,native_fine
        tolerance,space=atol,'native'
        method = 'forward_difference' if mode == 'adverse' else 'central_difference'
        side_checks = {}
        selected_side = None
        if mode == 'symmetric' and not uses_linear_leakage(spec) and _cusp_sensitive(spec, vals, h, rtol=rtol, atol=atol):
            coarse, fine, selected_side, side_checks = _one_sided_response(spec, vals, h)
            method = 'worst_adverse_one_sided_slope'
            one_sided_metrics.add(spec.key)
        if uses_linear_leakage(spec):
            try:
                transformed={k:linear_leakage_ratio(v) for k,v in vals.items()}
                if leakage_phasors is not None and spec.key in leakage_phasors:
                    phasors = leakage_phasors[spec.key]
                    complex_values = {}
                    for level in levels:
                        raw = phasors[level]
                        value = complex(*raw) if isinstance(raw, (list, tuple)) else complex(raw)
                        if not finite(value.real) or not finite(value.imag):
                            raise ValueError('Nonfinite leakage phasor')
                        if not math.isclose(abs(value), transformed[level], rel_tol=1e-6, abs_tol=1e-15):
                            raise ValueError('Leakage phasor magnitude disagrees with dB sample')
                        complex_values[level] = value
                    coarse, fine = map(abs, differences(complex_values))
                    method = 'complex_derivative_magnitude'
                    if mode == 'symmetric':
                        leakage_spec = MetricSpec(spec.key, 'leakage', 'max', upper=leakage_limit(spec))
                        c_side, f_side, side, checks = _one_sided_response(leakage_spec, transformed, h)
                        # A supplied complex observable can itself be an
                        # envelope. Its central derivative cannot erase an
                        # observed adverse magnitude cusp either.
                        if c_side > coarse or f_side > fine:
                            coarse, fine = max(coarse, c_side), max(fine, f_side)
                            selected_side, side_checks = side, checks
                            method = 'complex_derivative_with_adverse_cusp_guard'
                elif mode == 'symmetric':
                    leakage_spec = MetricSpec(spec.key, 'leakage', 'max', upper=leakage_limit(spec))
                    coarse, fine, selected_side, side_checks = _one_sided_response(leakage_spec, transformed, h)
                    method = 'maximum_one_sided_slope'
                else:
                    coarse, fine = differences(transformed)
                    method = 'one_way_adverse_slope'
                tolerance=atol*leakage_limit(spec)
                space='linear_leakage_ratio'
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                detail[spec.key]={'status':'fail_closed','reason':str(exc)};continue
        stable=math.isfinite(fine) and math.isfinite(coarse) and abs(fine-coarse)<=tolerance+rtol*max(abs(fine),abs(coarse))
        # Never compare maxima from different sides and mistake a side swap for
        # convergence. Check both winners if coarse/fine select different sides.
        stable = stable and all(finite(c) and finite(f) and abs(f-c) <= tolerance+rtol*max(abs(f), abs(c))
                                for c, f in side_checks.values())
        detail[spec.key]={'status':'measured' if stable else 'fail_closed','coarse':coarse,'fine':fine,
                          'space':space,'absolute_tolerance':tolerance,
                          'native_coarse':native_coarse,'native_fine':native_fine,
                          'reason':'h/2 convergence' if stable else 'Unresolved derivative'}
        detail[spec.key].update(method=method, adverse_side=selected_side)
        if stable:
            slopes[spec.key]=fine if spec.key in one_sided_metrics else native_fine
            if space=='linear_leakage_ratio':leakage_slopes[spec.key]=fine
    report=robustness_metrics(bundle,baseline,slopes,mode=mode,leakage_slopes=leakage_slopes,
                              one_sided_metrics=one_sided_metrics)
    if report['status'] != 'baseline_contract_failed' and any(d['status']!='measured' for d in detail.values()):
        report.update(status='fail_closed',reason='Incomplete or unstable finite differences',g_fail=None,
                      g_fail_infinite=False,normalized_pure_slope=None)
    return {**report,'difference_check':detail,'step':h,'mode':mode}


def robustness_metrics(contract, baseline, slopes, *, mode="symmetric", zero_tol=1e-18,
                       leakage_slopes=None, one_sided_metrics=()):
    """All contract rows at one corner; slopes are signed dy/dg, not drifts.

    A band uses the nearest bound for symmetric perturbations. For a one-way
    perturbation uses the bound actually approached: (upper-y)/s for s>0,
    (y-lower)/(-s) for s<0. A band always has a finite bound in either direction.
    CMRR/PSRR require separate signed dL/dg slopes obtained by transforming the
    samples first. Raw dy_dB/dg is retained only for fixed-scale attribution.
    """
    if mode not in ("symmetric", "adverse"):
        raise ValueError("Unknown perturbation mode")
    rows, radii, normalized = {}, [], []
    for spec in contract["specs"]:
        y, slope = baseline.get(spec.key), slopes.get(spec.key)
        info = scale(spec)
        row = {"status": "fail_closed", "reason": "Missing/nonfinite required observation",
               "g_fail": None, "g_fail_infinite": False, "normalized_pure_slope": None}
        baseline_margin = contract_margin(spec, y)
        # An exactly zero adverse response needs no positive normalization
        # scale. Only waive the missing-scale condition, never invalid bounds,
        # failed baselines, absent samples or the separate leakage derivative.
        zero_adverse = (finite(slope) and (slope == 0 or
                        (mode == 'adverse' and spec.direction in ('min', 'max') and
                         (-slope if spec.direction == 'min' else slope) <= 0)))
        unscaled_immunity = (zero_adverse and baseline_margin is not None and baseline_margin >= 0
                             and not uses_linear_leakage(spec) and
                             info.get('reason') == 'Protocol has no positive fixed scale for these bounds')
        if spec.kind not in _GATE_KINDS and baseline_margin is not None and baseline_margin < 0:
            row.update(status='baseline_contract_failed', reason='Baseline violates contract',
                       margin_0=baseline_margin, g_fail=0.0)
        elif info["status"] == "blocked" and not unscaled_immunity:
            row["reason"] = info["reason"]
        elif uses_linear_leakage(spec) and not finite((leakage_slopes or {}).get(spec.key)):
            row["reason"] = "CMRR/PSRR require finite differences in linear leakage space"
        elif finite(y) and (finite(slope) or spec.kind in _GATE_KINDS):
            margins = ([y - spec.lower] if spec.direction == "min" else
                       [spec.upper - y] if spec.direction == "max" else
                       [y - spec.lower, spec.upper - y])
            margin = min(margins)
            if spec.kind in _GATE_KINDS:
                row.update(status="measured" if (margin > 0 if spec.kind == "sign_gate" else margin >= 0) else "fail_closed",
                           reason="L1 Boolean gate", margin_0=margin)
            else:
                direction = -1 if spec.direction == "min" else 1
                if spec.direction == "band":
                    direction = 1 if y >= (spec.lower + spec.upper) / 2 else -1
                adverse = abs(slope) if mode == "symmetric" else max(0.0, direction * slope)
                radius_margin = margin
                if spec.direction == 'band' and (mode == 'adverse' or spec.key in one_sided_metrics):
                    # A boundary baseline has zero radius even when the
                    # response points inward toward the opposite bound.
                    if margin > 0:
                        radius_margin = spec.upper - y if slope > 0 else y - spec.lower
                    adverse = abs(slope)
                pure = (0.0 if adverse == 0 else
                        adverse * info["factor"] if "factor" in info else adverse / info["D_m"])
                radius_slope, response_slope = adverse, slope
                response_space = "native"
                if uses_linear_leakage(spec):
                    try:
                        limit, leakage = leakage_limit(spec), linear_leakage_ratio(y)
                    except ValueError as exc:
                        row["reason"] = str(exc)
                        rows[spec.key] = row
                        continue
                    margin = limit - leakage
                    radius_margin = margin
                    response_slope = leakage_slopes[spec.key]
                    radius_slope = abs(response_slope) if mode == "symmetric" else max(0.0, response_slope)
                    response_space = "linear_leakage_ratio"
                    pure = radius_slope / limit
                    row.update(baseline_db=y, threshold_db=spec.lower,
                               baseline_leakage_ratio=leakage, leakage_limit=limit,
                               native_signed_slope_db=slope)
                radius = compute_failure_radius(radius_margin, radius_slope, zero_tol=zero_tol)
                if finite(pure):
                    row.update(status="measured", reason="Contract-bound first-order response",
                               margin_0=margin, signed_slope=response_slope, adverse_slope=radius_slope,
                               directional_margin=radius_margin,
                               response_space=response_space,
                               normalized_pure_slope_space="linear_leakage_contract_scale" if uses_linear_leakage(spec) else "native_fixed_contract_scale",
                               normalized_pure_slope=pure, **radius_json(radius))
                    radii.append(radius)
                    normalized.append(pure)
                else:
                    row["reason"] = "Normalized slope overflow"
        rows[spec.key] = row
    failed_baseline = [key for key, row in rows.items() if row['status'] == 'baseline_contract_failed']
    blocked = [key for key, row in rows.items() if row["status"] != "measured"]
    complete = bool(radii) and not blocked and not contract.get("issues")
    return {"status": "baseline_contract_failed" if failed_baseline else "measured" if complete else "fail_closed", "per_metric": rows,
            "reason": "Baseline violates contract" if failed_baseline else "Full contract covered" if complete else "Incomplete contract response",
            "baseline_failed_metrics": failed_baseline,
            "blocked_metrics": blocked, "issues": contract.get("issues", []),
            **(radius_json(0.0) if failed_baseline else radius_json(min(radii)) if complete else {"g_fail": None, "g_fail_infinite": False}),
            "normalized_pure_slope": max(normalized) if complete else None}


def direct_response_metrics(contract, baseline, perturbed_samples, amplitudes, *, zero_tol=1e-18):
    """Direct physical-amplitude secant evaluator for BeyondDRC Stage-2.

    Evaluates actual nonlinear post-layout observations at explicit positive physical
    amplitudes g_p (no 4-point finite differences), returning secant equivalent failure
    radius g_fail = min_{p,m}(g_p * margin_{0,m} / delta_adv,m(p)), contract-normalized
    pure secant slope, and exact nonlinear contract survival at each injected corner.
    """
    if not isinstance(perturbed_samples, dict) or not perturbed_samples:
        raise ValueError("Nonempty perturbed_samples mapping required")
    if not isinstance(amplitudes, dict) or set(amplitudes) != set(perturbed_samples):
        raise ValueError("amplitudes must match perturbed_samples keys exactly")
    if not finite(zero_tol) or zero_tol < 0:
        raise ValueError("Nonnegative finite zero_tol required")
    for label, amp in amplitudes.items():
        if not finite(amp) or amp <= 0:
            raise ValueError("Positive finite physical amplitude required: " + str(label))
    scenario_names = list(perturbed_samples)
    per_metric = {}
    scenario_radii = {label: [] for label in scenario_names}
    scenario_slopes = {label: [] for label in scenario_names}
    scenario_pass = {label: True for label in scenario_names}
    scenario_worst = {label: (math.inf, None) for label in scenario_names}
    all_radii, all_slopes = [], []

    for spec in contract["specs"]:
        y0 = baseline.get(spec.key)
        info = scale(spec)
        margin_0 = contract_margin(spec, y0)
        row = {
            "status": "fail_closed",
            "reason": "Missing/nonfinite required observation",
            "g_fail": None,
            "g_fail_infinite": False,
            "normalized_pure_slope": None,
            "passes_all_scenarios": None,
            "per_scenario": {},
        }
        if not finite(y0) or margin_0 is None:
            per_metric[spec.key] = row
            continue
        if spec.kind in _GATE_KINDS:
            base_ok = (margin_0 > 0) if spec.kind == "sign_gate" else (margin_0 >= 0)
            if not base_ok:
                row.update(status="baseline_contract_failed", reason="Baseline violates contract gate",
                           margin_0=margin_0, g_fail=0.0, passes_all_scenarios=False)
                per_metric[spec.key] = row
                continue
            missing_gate = False
            gate_all_pass = True
            gate_radii = []
            for label in scenario_names:
                yp = perturbed_samples[label].get(spec.key)
                if not finite(yp):
                    missing_gate = True
                    row["per_scenario"][label] = {"status": "fail_closed", "reason": "Missing/nonfinite gate sample"}
                    continue
                mp = contract_margin(spec, yp)
                ok_p = (mp > 0) if spec.kind == "sign_gate" else (mp >= 0)
                gate_all_pass = gate_all_pass and ok_p
                scenario_pass[label] = scenario_pass[label] and ok_p
                r_p = math.inf if ok_p else float(amplitudes[label])
                gate_radii.append(r_p)
                scenario_radii[label].append(r_p)
                if r_p < scenario_worst[label][0]:
                    scenario_worst[label] = (r_p, spec.key)
                row["per_scenario"][label] = {
                    "status": "measured", "baseline": y0, "perturbed": yp,
                    "amplitude": float(amplitudes[label]), "passes_contract": ok_p,
                    **radius_json(r_p),
                }
            if not missing_gate:
                g_m = min(gate_radii) if gate_radii else math.inf
                row.update(status="measured", reason="L1 gate checked across injected physical corners",
                           margin_0=margin_0, passes_all_scenarios=gate_all_pass,
                           normalized_pure_slope=0.0, **radius_json(g_m))
                all_radii.append(g_m)
                all_slopes.append(0.0)
            per_metric[spec.key] = row
            continue
        if margin_0 < 0:
            row.update(status="baseline_contract_failed", reason="Baseline violates contract",
                       margin_0=margin_0, g_fail=0.0, passes_all_scenarios=False)
            per_metric[spec.key] = row
            continue
        metric_radii, metric_slopes = [], []
        metric_ok = True
        metric_all_pass = True
        leakage_mode = uses_linear_leakage(spec)
        sym_duty_mode = is_symmetric_duty_cycle(spec)
        y0_eval = canonicalize_symmetric_duty_cycle(spec, y0) if sym_duty_mode else y0
        if leakage_mode:
            try:
                l_limit = leakage_limit(spec)
                l0 = linear_leakage_ratio(y0)
            except ValueError as exc:
                row["reason"] = str(exc)
                per_metric[spec.key] = row
                continue
        for label in scenario_names:
            g_p = float(amplitudes[label])
            yp = perturbed_samples[label].get(spec.key)
            if not finite(yp):
                metric_ok = False
                row["per_scenario"][label] = {"status": "fail_closed", "reason": "Missing/nonfinite perturbed sample"}
                continue
            yp_eval = canonicalize_symmetric_duty_cycle(spec, yp) if sym_duty_mode else yp
            mp = contract_margin(spec, yp_eval)
            passes_p = bool(mp is not None and mp >= 0)
            metric_all_pass = metric_all_pass and passes_p
            scenario_pass[label] = scenario_pass[label] and passes_p
            if leakage_mode:
                try:
                    lp = linear_leakage_ratio(yp)
                except ValueError as exc:
                    metric_ok = False
                    row["per_scenario"][label] = {"status": "fail_closed", "reason": str(exc)}
                    continue
                eff_margin = l_limit - l0
                delta_adv = max(0.0, lp - l0)
                secant_slope = delta_adv / g_p
                pure = secant_slope / l_limit
                space = "linear_leakage_ratio"
            else:
                if sym_duty_mode:
                    # Folded onto [center, upper]: moving closer to center is improvement (delta_adv = 0),
                    # moving further from center approaches upper (and equivalently lower by symmetry).
                    eff_margin = 0.0 if margin_0 <= 0 else (spec.upper - y0_eval)
                    delta_adv = max(0.0, yp_eval - y0_eval)
                elif spec.direction == "min":
                    eff_margin = y0 - spec.lower
                    delta_adv = max(0.0, y0 - yp)
                elif spec.direction == "max":
                    eff_margin = spec.upper - y0
                    delta_adv = max(0.0, yp - y0)
                elif spec.direction == "band":
                    if yp > y0:
                        delta_adv = yp - y0
                        eff_margin = 0.0 if margin_0 <= 0 else (spec.upper - y0)
                    elif yp < y0:
                        delta_adv = y0 - yp
                        eff_margin = 0.0 if margin_0 <= 0 else (y0 - spec.lower)
                    else:
                        delta_adv = 0.0
                        eff_margin = margin_0
                else:
                    metric_ok = False
                    row["per_scenario"][label] = {"status": "fail_closed", "reason": "Unsupported metric direction"}
                    continue
                secant_slope = delta_adv / g_p
                unscaled_immunity = (
                    secant_slope == 0.0
                    and margin_0 >= 0
                    and info.get("reason") == "Protocol has no positive fixed scale for these bounds"
                )
                if info["status"] == "blocked" and not unscaled_immunity:
                    metric_ok = False
                    row["per_scenario"][label] = {"status": "fail_closed", "reason": info["reason"]}
                    continue
                pure = (
                    0.0 if secant_slope == 0.0 else
                    (secant_slope * info["factor"] if "factor" in info else secant_slope / info["D_m"])
                )
                space = "native"
            if not finite(pure):
                metric_ok = False
                row["per_scenario"][label] = {"status": "fail_closed", "reason": "Normalized slope overflow"}
                continue
            radius_p = compute_failure_radius(eff_margin, secant_slope, zero_tol=zero_tol)
            metric_radii.append(radius_p)
            metric_slopes.append(pure)
            scenario_radii[label].append(radius_p)
            scenario_slopes[label].append(pure)
            if radius_p < scenario_worst[label][0]:
                scenario_worst[label] = (radius_p, spec.key)
            row["per_scenario"][label] = {
                "status": "measured",
                "baseline": y0,
                "perturbed": yp,
                "amplitude": g_p,
                "margin_0": eff_margin,
                "adverse_delta": delta_adv,
                "secant_slope": secant_slope,
                "normalized_pure_slope": pure,
                "response_space": space,
                "passes_contract": passes_p,
                **radius_json(radius_p),
            }
        if metric_ok and metric_radii:
            g_m = min(metric_radii)
            s_m = max(metric_slopes)
            row.update(
                status="measured",
                reason="Direct physical-amplitude secant response",
                margin_0=(l_limit - l0) if leakage_mode else margin_0,
                normalized_pure_slope=s_m,
                passes_all_scenarios=metric_all_pass,
                response_space="linear_leakage_ratio" if leakage_mode else "native",
                **radius_json(g_m),
            )
            all_radii.append(g_m)
            all_slopes.append(s_m)
        per_metric[spec.key] = row

    failed_baseline = [k for k, r in per_metric.items() if r["status"] == "baseline_contract_failed"]
    blocked = [k for k, r in per_metric.items() if r["status"] != "measured"]
    complete = bool(all_radii) and not blocked and not contract.get("issues")
    per_scenario = {}
    for label in scenario_names:
        if complete and scenario_radii[label]:
            per_scenario[label] = {
                "status": "measured",
                "amplitude": float(amplitudes[label]),
                "passes_contract": bool(scenario_pass[label]),
                "worst_metric": scenario_worst[label][1],
                "normalized_pure_slope": max(scenario_slopes[label]) if scenario_slopes[label] else 0.0,
                **radius_json(min(scenario_radii[label])),
            }
        else:
            per_scenario[label] = {
                "status": "baseline_contract_failed" if failed_baseline else "fail_closed",
                "amplitude": float(amplitudes[label]),
                "passes_contract": False if failed_baseline else None,
                "g_fail": 0.0 if failed_baseline else None,
                "g_fail_infinite": False,
                "normalized_pure_slope": None,
            }
    return {
        "status": "baseline_contract_failed" if failed_baseline else ("measured" if complete else "fail_closed"),
        "reason": "Baseline violates contract" if failed_baseline else ("Direct physical-amplitude contract covered" if complete else "Incomplete direct physical-amplitude response"),
        "evaluation_mode": "direct_physical_amplitude",
        "amplitudes": {k: float(v) for k, v in amplitudes.items()},
        "per_metric": per_metric,
        "per_scenario": per_scenario,
        "passes_all_injected_corners": bool(all(scenario_pass.values())) if complete else (False if failed_baseline else None),
        "baseline_failed_metrics": failed_baseline,
        "blocked_metrics": blocked,
        "issues": contract.get("issues", []),
        **(radius_json(0.0) if failed_baseline else radius_json(min(all_radii)) if complete else {"g_fail": None, "g_fail_infinite": False}),
        "normalized_pure_slope": max(all_slopes) if complete else None,
    }


def select_task_extreme_corners(native_corners, *, nominal_voltage_v=1.8, include_skewed=False):
    """Select existing TT/SS/FF points only; no invented voltage/temperature.

    TT: nearest nominal voltage, then 27 C. SS: lowest voltage, then hottest.
    FF: highest voltage, then coldest. Numerical ties use voltage/temperature
    order, independently of input ordering. Explicit skewed selection uses <=4.
    The nominal supply is explicit for tasks with a non-1.8 V nominal design.
    """
    if not finite(nominal_voltage_v) or nominal_voltage_v <= 0:
        raise ValueError("Positive nominal supply required")
    corners = set()
    for item in native_corners:
        c = item if isinstance(item, Corner) else Corner(**item)
        if c.name.upper() not in ("TT", "SS", "FF", "FS", "SF"):
            raise ValueError("Unknown native process corner")
        if not finite(c.voltage_v) or c.voltage_v <= 0 or not finite(c.temperature_c):
            raise ValueError("Invalid native PVT")
        corners.add(Corner(c.name.upper(), c.voltage_v, c.temperature_c))
    if not any(c.name == "TT" for c in corners):
        raise ValueError("Native TT nominal point is required")
    keys = {"TT": lambda c: (abs(c.voltage_v - nominal_voltage_v), abs(c.temperature_c - 27), c.voltage_v, c.temperature_c),
            "SS": lambda c: (c.voltage_v, -c.temperature_c),
            "FF": lambda c: (-c.voltage_v, c.temperature_c)}
    selected = [min((c for c in corners if c.name == name), key=key)
                for name, key in keys.items() if any(c.name == name for c in corners)]
    if include_skewed:
        # Explicit names permit SF and FS together (TT + SF + FS + one extreme).
        names = ('SF', 'FS') if include_skewed is True else tuple(include_skewed)
        if not names or set(names) - {'SF', 'FS'} or len(set(names)) != len(names):
            raise ValueError('Skewed selection must contain unique SF/FS names')
        skewed = [min((c for c in corners if c.name == name), key=keys['TT'])
                  for name in names if any(c.name == name for c in corners)]
        # Keep TT, requested skewed processes, then SS and FF in that order.
        selected = selected[:1] + skewed + selected[1:4-len(skewed)]
    return tuple(selected)


def corner_envelope(values, metric, *, native_corners, nominal_voltage_v=1.8, include_skewed=False):
    """values maps selected process labels to numbers or PVT-tagged records.

    Bare values assert the caller used the selected native points. Metadata must
    match exactly. Null is a blocked result, never an optimistic partial extremum.
    """
    selected = select_task_extreme_corners(native_corners, nominal_voltage_v=nominal_voltage_v, include_skewed=include_skewed)
    unknown = set(values) - {c.name for c in selected}
    if unknown:
        raise ValueError(f"Unknown corners: {sorted(unknown)}")
    valid, missing = {}, []
    for corner in selected:
        value = values.get(corner.name)
        if isinstance(value, dict):
            if (value.get("voltage_v") != corner.voltage_v or
                    value.get("temperature_c") != corner.temperature_c):
                value = None
            else:
                value = value.get("value")
        if finite(value) and value >= 0:
            valid[corner.name] = value
        else:
            missing.append(corner.name)
    if missing:
        return {"status": "blocked", "value": None, "worst_corner": None,
                "missing_corners": missing, "per_corner": valid,
                "selected_corners": [asdict(c) for c in selected]}
    reducer = min if metric == "EM_min_margin" or metric.endswith("g_fail") else max
    worst = reducer(valid, key=valid.get)
    return {"status": "ok", "value": valid[worst], "worst_corner": worst,
            "missing_corners": [], "per_corner": valid,
            "selected_corners": [asdict(c) for c in selected]}




# Frozen Stage-2 physical reference constants (5-channel protocol).
BLACK_CURRENT_DERATING = math.exp(
    -0.7 / (2.0 * 8.617333262e-5) * (1.0 / 363.15 - 1.0 / 398.15)
)
G_REF = {
    "spatial_gradient_linear": {"value": 3e-6, "unit": "V/um"},
    "wpe": {"value": 0.01, "unit": "V*um^2"},
    "substrate_dc": {"value": 0.0001, "unit": "A"},
}
