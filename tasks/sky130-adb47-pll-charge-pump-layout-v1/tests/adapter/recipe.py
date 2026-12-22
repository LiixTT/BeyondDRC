"""Native observations for adb47. Keep the original units until metric export."""

from __future__ import annotations


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        dc, pulse = (native["run_dc"](point), native["run_pulse"](point))
        for branch in ("up", "dn"):
            pulse[f"charge_10ns_{branch}_signed_error_fraction"] = (
                pulse[f"q_{branch}10_c"] / (dc[f"{branch}_current_mid_a"] * native["PULSE_WIDTH_S"]) - 1
            )
        pulse["charge_10ns_error_fraction"] = max(
            (abs(pulse[f"charge_10ns_{branch}_signed_error_fraction"]) for branch in ("up", "dn"))
        )
        pulse["narrow_1ns_error_fraction"] = max(
            (pulse[f"narrow_{branch}_error_fraction"] for branch in ("up", "dn"))
        )
        row = {"dc": dc, "pulse": pulse}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
