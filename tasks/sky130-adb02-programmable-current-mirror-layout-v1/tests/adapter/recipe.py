"""Native observations for adb02. Keep the original units until metric export."""

from __future__ import annotations
import math


def corner_id(corner):
    return f"{corner['name'].upper()}@{corner['voltage_v']:.17g}V@{corner['temperature_c']:.17g}C"


def run(native, corners, plan):
    """Use the native calculations, without the early-stop/rounded writer."""
    rows, currents = ({}, {})
    for corner in corners:
        name = corner["name"].lower()
        cw = native["run_codes_weights"](name)
        compliance = native["run_compliance"](name)
        dynamic = native["run_dynamic"](name)
        if (
            not native["cw_complete"](cw)
            or not native["comp_complete"](compliance)
            or (not native["dyn_complete"](dynamic))
        ):
            raise ValueError("Incomplete native adb02 observations: " + name)
        points = native["cw_points"]([cw])
        comp = native["comp_points"]([compliance])
        dynamic["psrr_100khz_db"] = -20 * math.log10(max(float(dynamic["y_psrr_100khz"]), 1e-15) / 0.001)
        row = {"cw": points, "compliance": comp, "dynamic": dynamic}
        if name == "tt":
            row["noise"] = native["run_noise"](name)
        rows[corner["name"]] = row
        currents[corner_id(corner)] = {
            "status": "partial",
            "method": "native_op",
            "source": "run_codes_weights return values before formatting",
            "reason": "Native code currents retained; compliance/transient port envelope still required",
            "codes": {
                code: {key: cw[f"{key}_{code}"] for key in ("ivdd_nom", "iout_nom", "idigb0", "idigb1")}
                for code in native["CODES"]
            },
        }
    return (rows, currents)
