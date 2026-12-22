"""Native observations for adb06. Keep the original units until metric export."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import math


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = ring_amplifier(native)
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def ring_amplifier(native):
    # Preserve exact RCX/instrumented instance names and netlist ordering
    # (calling canonicalize_design_netlist renames X/C/R to X0..Xn/C0..Cn and
    # re-sorts X cards when zero-V V_alb perturbation sources rename nodes).
    design = Path(native["DESIGN"]).resolve()
    repl = {
        '.include "/app/circuit.spi"': f'.include "{design}"',
        '.include "/app/schematic.spice"': f'.include "{design}"',
        "/opt/sky130/continuous/sky130.lib.spice": str(native["MODEL"]),
        "/foss/pdks/sky130A/libs.tech/ngspice/sky130.lib.spice": str(native["MODEL"]),
    }

    def _run_one(item):
        label, filename = item
        with native["tempfile"].TemporaryDirectory(prefix="ring-" + label + "-") as work:
            return label, native["run_spice"](native["HERE"] / filename, work, repl)

    avail = int(native["available_cpus"]()) if "available_cpus" in native else 1
    workers = max(1, min(len(native["BENCHES"]), avail))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = dict(executor.map(_run_one, native["BENCHES"].items()))
    a, b, c, d = (results[key] for key in ("A", "B", "C", "D"))
    gain = (a["vd_a"] - d["vd_d"]) / 0.04
    derived = {
        "gain_pos_vv": (a["vd_a"] - b["vd_b"]) / 0.01,
        "gain_bipolar_vv": gain,
        "zero_input_residual_mv": abs(c["vd_c"]) * 1000,
        "static_error_pct": max(a["static_error_a"], d["static_error_d"]) * 100,
        "cm_error_mv": max(a["vout_cm_a"], d["vout_cm_d"]) * 1000,
        "power_uw": max(a["power_a"], d["power_d"]) * 1e6,
        "settling_time_ns": (max(a["settle_a"], d["settle_d"]) - 1.05e-6) * 1e9,
        "ripple_mv": max(a["ripple_a"], d["ripple_d"]) * 1000,
    }
    for name, group, field in (("cmrr_sc_db", "CMRR", "vd_cm"), ("psrr_sc_db", "PSRR", "vd_ps")):
        derived[name] = 20 * math.log10(max(abs(gain), 1e-12) / max(abs(results[group][field]) / 0.1, 1e-12))
    return {"derived": derived, "native": results}
