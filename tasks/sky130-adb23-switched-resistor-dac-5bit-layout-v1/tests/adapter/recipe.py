"""Native observations for adb23. Keep the original units until metric export."""


def run(native, corners, plan):
    return dac(native, corners)


def dac(native, corners):
    original = native["analyze_ramp"]

    def capture(values, case, require_power):
        row = original(values, case, require_power)
        if "monotonic" in row:
            codes = [float(values[f"code{i}_v"]) for i in range(32)]
            row.update(
                step_exclusive_min_v=min(b - a for a, b in zip(codes, codes[1:])),
                monotonic_numeric=float(row["monotonic"]),
                native_code_voltages=codes,
            )
        return row

    native["analyze_ramp"] = capture
    result = {}
    try:
        for corner in corners:
            point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
            cases = [case for case in native["POINTS"] if case[1:4] == point]
            if len(cases) != 1:
                raise ValueError("Ambiguous native DAC case at selected anchor")
            row = {}
            for group, bench in (
                ("ramp", "code_ramp"),
                ("transition", "major_carry"),
                ("rout", "output_resistance"),
            ):
                observed = native["run_temp_batch"](bench, cases)
                if len(observed) != 1 or observed[0]["name"] != cases[0][0]:
                    raise ValueError("Incomplete native DAC batch")
                row[group] = observed[0]
            result[corner["name"]] = row
    finally:
        native["analyze_ramp"] = original
    return result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"}
