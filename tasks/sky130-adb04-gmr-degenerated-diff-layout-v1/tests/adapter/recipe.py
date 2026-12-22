"""Native observations for adb04. Keep the original units until metric export."""

from __future__ import annotations


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        native_point = (point[0], point[2])
        row = {"ac": native["run_ac"](native_point), "dynamic": native["run_dynamic"](native_point)}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
