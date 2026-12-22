"""Native observations for adb24. Keep the original units until metric export."""


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {"tune": native["run_tune"](point), "push": native["run_push"](point[0])}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
