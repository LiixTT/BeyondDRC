"""Native observations for adb29. Keep the original units until metric export."""


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        index = native["SUPPLIES"].index(point[1]) * len(native["TEMPERATURES"]) + native[
            "TEMPERATURES"
        ].index(point[2])
        row = {}
        for group, bench, fields in (
            ("light", "tb_ac_light.spi", "LIGHT_METRICS"),
            ("heavy", "tb_ac_heavy.spi", "HEAVY_METRICS"),
            ("step", "tb_step.spi", "STEP_METRICS"),
        ):
            observed = native["run_batch"](bench, native[fields], point[0], (index,))
            if len(observed) != 1 or observed[0]["name"] != native["point_name"](point[0], index):
                raise ValueError("Native load batch identity mismatch")
            row[group] = observed[0]
        row["guard"] = native["run_guard"](point[0])
        row["derived"] = {
            "ugb_recross_count": sum(
                (int(row[group]["returns_above_0db"]) for group in ("light", "heavy", "guard"))
            )
        }
        if point in native["REPRESENTATIVE"]:
            row["cpn"] = native["run_cpn"](point)
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
