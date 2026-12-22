"""Native observations for adb41. Keep the original units until metric export."""

from __future__ import annotations


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {
            bench: native["run_bench"]((bench, point))
            for bench in ("op_ac", "noise", "cmrr", "psrr", "swing", "settling", "slew")
        }
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
