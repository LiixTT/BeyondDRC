"""Native observations for adb33. Keep the original units until metric export."""

from pathlib import Path


def run(native, corners, plan):
    return cmfb(native, corners)


def cmfb(native, corners):
    native["_alb_selected_names"] = {corner["name"].lower() for corner in corners}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        benches = ["cmfb_recovery", "reset", "noise", "loop"]
        if point[0] == "tt":
            benches += ["ranges"]
        if point[0] in ("tt", "ff", "ss"):
            benches += ["cmrr_psrr"]
        for bench in benches:
            native["run"]((point, bench))
    captured = native["score"](Path(native["OUTPUT"]))
    if any(captured["missing"].values()):
        raise ValueError("Incomplete native CMFB observation: " + str(captured["missing"]))
    rows = {
        corner["name"]: {
            "metrics": captured["totals"][corner["name"].lower()],
            "native_results": captured["results"][corner["name"].lower()],
        }
        for corner in corners
    }
    return rows, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"}
