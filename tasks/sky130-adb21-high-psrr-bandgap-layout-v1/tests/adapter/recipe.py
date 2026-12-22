"""Native observations for adb21. Keep the original units until metric export."""


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        rows = native["run_points"]([point])
        if len(rows) != 1 or rows[0]["point"] != point or (not native["finite"](rows[0])):
            raise ValueError("Incomplete native bandgap observations")
        row = rows[0]
        row["drift_ppm"] = (row["vbg_temp_max"] - row["vbg_temp_min"]) / row["vbg_temp_avg"] / 125 * 1000000.0
        row["ext_drift_ppm"] = (row["vbg_ext_max"] - row["vbg_ext_min"]) / (row["vbg_dc"] * 165) * 1000000.0
        row["startup_error"] = abs(row["vbg_tran_final"] - row["vbg_dc"]) / abs(row["vbg_dc"])
        row["startup_window_pp_mv"] = (row["vbg_window_max"] - row["vbg_window_min"]) * 1000.0
        result[corner["name"]] = {"derived": row}
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
