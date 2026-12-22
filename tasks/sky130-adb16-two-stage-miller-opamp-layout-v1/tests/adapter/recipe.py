"""Native observations for adb16. Keep the original units until metric export."""


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        if point not in native["REPRESENTATIVE_POINTS"]:
            raise ValueError("Selected amplifier anchor is not a native representative point")
        row = {
            group: native["run_bench"]((group, point))
            for group in ("op_ac", "noise", "cmrr", "psrr", "swing", "settling", "slew")
        }
        row["derived"] = {"ugb_recross_count": int("ugb_recross_hz" in row["op_ac"])}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
