"""Native observations for adb13. Keep the original units until metric export."""

import itertools
import math


def run(native, corners, plan):
    result = differential_amplifier(native, corners)
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def differential_amplifier(native, corners):
    # Native gain spread is an all-PVT observation. Its dependency is explicitly
    # separate from the <=3 anchors used for independently scoped CSV metrics.
    observed = {}
    for point in itertools.product(native["CORNERS"], native["SUPPLIES"], native["TEMPERATURES"]):
        with native["tempfile"].TemporaryDirectory(prefix="alb-gain-spread-") as work:
            row = native["run_pvt"](work, *point)
        if not row or not math.isfinite(row["gain_1mhz_vv"]):
            raise ValueError("Incomplete native joint gain-spread observation")
        observed[point] = row
    gains = [row["gain_1mhz_vv"] for row in observed.values()]
    spread = max(gains) / max(min(gains), 1e-12)
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        with native["tempfile"].TemporaryDirectory(prefix="alb-startup-") as work:
            startup = native["run_startup"](work, *point)
        with native["tempfile"].TemporaryDirectory(prefix="alb-linearity-") as work:
            linearity = native["run_linearity"](work, *point)
        if not startup or linearity is None or not math.isfinite(linearity):
            raise ValueError("Incomplete native startup/linearity observations")
        result[corner["name"]] = {
            "pvt": observed[point],
            "startup": startup,
            "derived": {"gain_spread_ratio": spread, "dc_linearity_err_pct": linearity * 100},
            "joint_gain_spread_observations": [{"point": p, "values": row} for p, row in observed.items()],
        }
    return result
