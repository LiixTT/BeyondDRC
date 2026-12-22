"""Native observations for adb09. Keep the original units until metric export."""

import math


def run(native, corners, plan):
    return divider(native, corners)


def divider(native, corners):
    result = {}
    for corner in corners:
        name = corner["name"].lower()
        speeds = []
        for label, frequency in native["SPEEDS"]:
            observed = native["_run_one_speed_point"]((name, label, frequency))
            if observed["error"]:
                raise ValueError("Native divider transient failed: " + str(observed["error"]))
            metrics = observed["metrics"]
            # Native 999 values signal missing crossings, never measured slopes.
            for field in ("c2q_delay_ps", "amp_imbalance_pct", "phase_skew_deg", "c2c_jitter_pct"):
                if not math.isfinite(metrics[field]) or metrics[field] == 999.0:
                    raise ValueError("Native divider observable unavailable: " + field)
            speeds.append(observed)
        power, error = native["run_power"](name)
        if error or power is None or not math.isfinite(power):
            raise ValueError("Native divider power measurement unavailable")
        result[corner["name"]] = {"speeds": speeds, "power_w": power}
    return result, {
        "status": "fail_closed",
        "reason": "Full native switching-average port-current envelope not yet bound",
    }
