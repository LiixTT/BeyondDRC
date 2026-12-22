"""Native observations for adb44. Keep the original units until metric export."""

from __future__ import annotations


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {"pvt": native["run_pvt_batch"]([point])[0]}
        row.update(
            {
                bench: native["run_bench"]((bench, point))
                for bench in ("cmrr", "psrr_plus", "psrr_minus", "step")
            }
        )
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
