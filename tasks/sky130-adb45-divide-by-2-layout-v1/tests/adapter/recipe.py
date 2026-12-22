"""Native observations for adb45. Keep the original units until metric export."""


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = divider(native, point)
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def divider(native, point):
    raw = native["run_corner"](point[0])
    d, r = raw["div"], raw["rst"]
    derived = {
        "input_frequency_hz": 1 / d["input_period_s"],
        "input_frequency_ghz": 1e-9 / d["input_period_s"],
        "output_frequency_ghz": 1e-9 / d["output_period_s"],
        "output_period_s": [d["output_period_s"]] + [d[f"output_period_{i}_s"] for i in range(1, 4)],
        "output_low_v": [
            d["low_sample_v"],
            d["low_sample_2_v"],
            r["asserted_window_max_v"],
            r["release_hold_max_v"],
        ],
        "output_high_v": [d["high_sample_v"], d["high_sample_2_v"], r["pre_assert_v"], r["next_edge_v"]],
        "duty_cycle_pct": [
            100 * d[f"{edge}_width_{i}_s"] / d[f"output_period_{i}_s"]
            for edge in ("high", "low")
            for i in range(1, 4)
        ],
        "clock_to_output_delay_ps": [1e12 * d[f"clk_to_out_{i}_s"] for i in range(1, 5)]
        + [1e12 * d[f"clk_to_out_f{i}_s"] for i in range(1, 4)],
        "c2q_skew_ps": 1e12 * max(abs(d[f"clk_to_out_{i}_s"] - d[f"clk_to_out_f{i}_s"]) for i in range(1, 4)),
        "edge_asymmetry_ps": 1e12 * max(abs(d[f"trise_{i}_s"] - d[f"tfall_{i}_s"]) for i in range(1, 4)),
    }
    for edge in ("trise", "tfall"):
        derived[f"output_{edge}_ps"] = [1e12 * d[f"{edge}_{i}_s"] for i in range(1, 4)]
    return {**raw, "derived": derived}
