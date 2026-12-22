"""Native observations for adb39. Keep the original units until metric export."""


def run(native, corners, plan):
    result = line_driver(native, corners)
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def line_driver(native, corners):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        loop = native["run_loopgain"](point)
        thd = native["run_thd"](point)
        row = {
            "loop": loop,
            "thd": thd,
            "swing": native["run_swing"](point),
            "derived": {"drive_ratio": thd["peak_supply_current_a"] / max(loop["power_w"] / point[1], 1e-15)},
        }
        if point == native["NOMINAL"]:
            row["cpn"] = native["run_cmrr_psrr_noise"](point)
        result[corner["name"]] = row
    return result
