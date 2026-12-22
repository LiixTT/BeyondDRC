"""Native observations for adb22. Keep the original units until metric export."""


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        case = next((c for c in native["CASES"] if tuple(c[1:4]) == point))
        row = {group: native["run_bench"]((group, case)) for group in ("static", "fft")}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
