"""Native observations for adb15. Keep the original units until metric export."""

from pathlib import Path
import re


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        observed = _run_charge_pump_point(native, (point[0], point[2]))
        native["checks"]([observed], {(point[0], point[2])})
        row = {"derived": observed}
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def _rewrite_charge_pump_deck_gear(source: str) -> str:
    """Enforce Gear integration, reltol=1e-4, and 15-digit .control precision on adb15 enabled deck.

    `tb_charge_pump.spi` drives 1 ps clock edges into a 2.43 V flying-cap pump with
    steady-state ripple ~2.02 mV. Under `reltol=0.001` (LTE ~2.43 mV > physical ripple)
    and default trapezoidal integration, single-step numerical ringing injects +1.5..2.3 mV
    non-monotonic ripple/overshoot spikes across 0x/1x/2x sweeps. Switching both baseline
    and perturbed L2 runs to `method=gear reltol=1e-4` + `set numdgt=15` converges within
    9 uV of explicit sub-ns tmax references without touching the frozen task package.
    """
    lines = source.splitlines()
    has_numdgt = any((re.match("^\\s*set\\s+numdgt\\s*=", ln, re.I) for ln in lines))
    out = []
    in_control = False
    for ln in lines:
        st = ln.strip()
        low = st.lower()
        if low == ".control":
            in_control = True
            out.append(ln)
            continue
        if low == ".endc":
            in_control = False
            out.append(ln)
            continue
        if not in_control and re.match("^\\.options?\\b", low) and ("reltol=" in low):
            updated = re.sub("\\breltol\\s*=\\s*[^\\s]+", "reltol=1e-4", ln, flags=re.I)
            if not re.search("\\bmethod\\s*=", updated, re.I):
                updated = re.sub("^(\\s*\\.options?\\s+)", "\\1method=gear ", updated, count=1, flags=re.I)
            out.append(updated)
            continue
        out.append(ln)
        if in_control and (not has_numdgt) and (low == "set noaskquit"):
            out.append("set numdgt=15")
            has_numdgt = True
    return "\n".join(out) + "\n"


def _rewrite_charge_pump_deck_numdgt_only(source: str) -> str:
    """Ensure 15-digit .control precision on adb15 disabled deck while keeping native reltol.

    `tb_charge_pump_pd.spi` triggers `Timestep too small` around t=0.24..0.28 ps under
    forced Gear + `reltol=1e-4`, so it retains its native `.options` line (`reltol=0.001`).
    """
    lines = source.splitlines()
    if any((re.match("^\\s*set\\s+numdgt\\s*=", ln, re.I) for ln in lines)):
        return source
    out = []
    in_control = False
    inserted = False
    for ln in lines:
        low = ln.strip().lower()
        if low == ".control":
            in_control = True
        elif low == ".endc":
            in_control = False
        out.append(ln)
        if in_control and (not inserted) and (low == "set noaskquit"):
            out.append("set numdgt=15")
            inserted = True
    return "\n".join(out) + "\n"


def _run_charge_pump_point(native, point):
    """Execute adb15 enabled deck with Gear + reltol=1e-4 and disabled deck with native reltol."""
    here = native.get("HERE")
    run_spice = native.get("run_spice")
    point_name = native.get("point_name")
    tempfile_mod = native.get("tempfile")
    required_globals = ("DEFAULT_MODEL", "MODEL", "DEFAULT_DESIGN", "DESIGN")
    if (
        here is None
        or run_spice is None
        or point_name is None
        or (tempfile_mod is None)
        or any((k not in native for k in required_globals))
    ):
        return native["run_point"](point)
    bdir = Path(here) / "benches" if (Path(here) / "benches").is_dir() else Path(here)
    en_deck = bdir / "tb_charge_pump.spi"
    pd_deck = bdir / "tb_charge_pump_pd.spi"
    if not en_deck.is_file() or not pd_deck.is_file():
        return native["run_point"](point)
    corner, temperature = point
    default_model = native["DEFAULT_MODEL"]
    model = native["MODEL"]
    default_design = native["DEFAULT_DESIGN"]
    design = native["DESIGN"]

    def _exec_deck(deck_path: Path, prefix: str, *, use_gear: bool):
        raw_text = deck_path.read_text()
        rewritten = (
            _rewrite_charge_pump_deck_gear(raw_text)
            if use_gear
            else _rewrite_charge_pump_deck_numdgt_only(raw_text)
        )
        replacements = {
            raw_text: rewritten,
            f'.lib "{default_model}" ff': f'.lib "{model}" {corner}',
            f'.include "{default_design}"': f'.include "{design}"',
            ".temp 40": f".temp {temperature}",
        }
        with tempfile_mod.TemporaryDirectory(prefix=prefix) as work:
            return run_spice(deck_path, work, replacements)

    enabled = _exec_deck(en_deck, "charge-pump-unregulated-enabled-", use_gear=True)
    disabled = _exec_deck(pd_deck, "charge-pump-unregulated-disabled-", use_gear=False)
    return {"point": point, "name": point_name(point), **enabled, **disabled}
