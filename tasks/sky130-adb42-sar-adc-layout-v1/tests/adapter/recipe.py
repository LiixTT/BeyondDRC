"""Native observations for adb42. Keep the original units until metric export."""


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = comparator(native, point)
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def comparator(native, point):
    case = next(c for c in native["CORNERS"] if (c[1], c[2], c[4]) == point)
    raw = native["run_corner"](case)
    derived, dependencies = dict(raw), {}
    if point[0] == "tt":
        dependencies = {c[0]: native["run_corner"](c) for c in native["DRIFT_CASES"]}
        derived["vos_cm_drift_mv"] = abs(
            dependencies["tt_1p80v_vcm1p00v_27c"]["comp_vos_mv"] - raw["comp_vos_mv"]
        )
        derived["vos_ps_drift_mv"] = abs(
            dependencies["tt_1p62v_vcm0p81v_27c"]["comp_vos_mv"] - raw["comp_vos_mv"]
        )
    return {"derived": derived, "native": raw, "measurement_dependencies": dependencies}
