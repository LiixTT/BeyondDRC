"""Native observations for adb30. Keep the original units until metric export."""

from dataclasses import asdict
import math


def run(native, corners, plan):
    return mixer(native, corners)


def mixer(native, corners):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {}
        for group, axis in (("rf", "RF_POINTS"), ("linearity", "LINEARITY_POINTS")):
            points = [p for p in native[axis] if (p.section, p.supply, p.temperature) == point]
            if not points:
                continue
            if len(points) != 1:
                raise ValueError("Ambiguous native RF frequency/imbalance schedule")
            values = native["run_bench"](group, native[group + "_substitutions"](points[0]))
            if not native["finite"](values, native["RF_METRICS" if group == "rf" else "LINEARITY_METRICS"]):
                raise ValueError("Incomplete native mixer observations")
            row[group] = mixer_linearity(values, native["db_ratio"]) if group == "linearity" else values
            row[group + "_schedule"] = asdict(points[0])
        result[corner["name"]] = row
    return result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"}


def mixer_linearity(row, db_ratio):
    fundamental = {
        level: (row[level + "_fundamental_one_v"] + row[level + "_fundamental_two_v"]) / 2
        for level in ("low", "high")
    }
    im3 = {level: max(row[level + "_im3_lower_v"], row[level + "_im3_upper_v"]) for level in ("low", "high")}
    inputs = {
        level: (row[level + "_input_one_v"] + row[level + "_input_two_v"]) / 2 for level in ("low", "high")
    }
    step = db_ratio(inputs["high"], inputs["low"])
    if not math.isfinite(step) or step == 0:
        raise ValueError("Invalid native two-tone input step")
    return {
        **row,
        "iip3_dbm": min(
            db_ratio(inputs[level], 1) + db_ratio(fundamental[level], im3[level]) / 2
            for level in ("low", "high")
        )
        + 10 * math.log10(1 / (2 * 100 * 1e-3)),
        "two_tone_gain_difference_db": max(
            abs(db_ratio(row[level + "_fundamental_one_v"], row[level + "_fundamental_two_v"]))
            for level in ("low", "high")
        ),
        "fundamental_slope": db_ratio(fundamental["high"], fundamental["low"]) / step,
        "im3_slope": db_ratio(im3["high"], im3["low"]) / step,
        "compression_db": row["small_conversion_gain_db"] - row["large_conversion_gain_db"],
    }
