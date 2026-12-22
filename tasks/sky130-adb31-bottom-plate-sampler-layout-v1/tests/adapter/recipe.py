"""Native observations for adb31. Keep the original units until metric export."""


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {}
        if point == native["NOMINAL"]:
            acquisition = []
            for target in (0.8, -0.8):
                values, error, elapsed = native["run_measured"]("tb_static.spi", point, target)
                if error:
                    raise ValueError("Native acquisition failed: " + str(error))
                acquisition.append(
                    {
                        "target_v": target,
                        "values": values,
                        "error_v": abs(values["stored_differential_v"] - target),
                        "elapsed_s": elapsed,
                    }
                )
            row["acquisition"] = acquisition
        if point in native["HOLD_POINTS"]:
            values, error, _ = native["run_measured"]("tb_hold.spi", point)
            if error:
                raise ValueError("Native hold measurement failed: " + str(error))
            row["hold"] = values
        if point in native["FFT_PVT"]:
            vectors, error, _ = native["run_raw"]("tb_fft.spi", point)
            if error or vectors is None:
                raise ValueError("Native FFT waveform unavailable: " + str(error))
            row["fft"] = native["analyze_fft"](vectors, point[1])
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
