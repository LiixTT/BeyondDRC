"""Native observations for adb14. Keep the original units until metric export."""

from pathlib import Path
import re


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = oscillator(native, point)
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})


def _rewrite_oscillator_deck_high_precision(source: str, supply: float) -> str:
    """Convert dot-card .tran + .measure tran into .control with set numdgt=15.

    ngspice batch `.measure` hardcodes 6-digit scientific formatting (`%.6e`),
    quantizing ~10us edge timestamps to 0.1ns steps (creating ~0.2% artificial
    rise/fall jump on zero-perturbation checks). Running the exact same `tran`
    and `meas` commands inside `.control` with `set numdgt=15` preserves full
    double-precision timestamps.
    """
    if re.search(r"(?im)^\s*\.control\b", source):
        return source
    body = []
    ctrl = ["set numdgt=15"]
    names = []
    saw_tran = False
    for raw in source.splitlines():
        st = raw.strip()
        low = st.lower()
        if low.startswith(".tran "):
            saw_tran = True
            ctrl.append(st[1:])
        elif low.startswith(".measure tran "):
            rest = st[len(".measure ") :]
            rest = (
                rest.replace("{supply/2}", f"{supply / 2.0:.17g}")
                .replace("{0.1*supply}", f"{0.1 * supply:.17g}")
                .replace("{0.9*supply}", f"{0.9 * supply:.17g}")
            )
            m = re.match(r"tran\s+([A-Za-z_]\w*)\s+", rest, re.I)
            if m:
                names.append(m.group(1))
            ctrl.append("meas " + rest)
        elif low == ".end":
            continue
        else:
            body.append(raw)
    if not saw_tran or not names:
        return source
    for name in names:
        ctrl.append(f"print {name}")
    ctrl.append("quit")
    return "\n".join(body) + "\n.control\n" + "\n".join(ctrl) + "\n.endc\n.end\n"


def _run_oscillator_point(native, point):
    """Execute adb14 tb_osc.spi with 15-digit .control meas precision when available."""
    here = native.get("HERE")
    run_source = native.get("_run_source")
    parse_measures = native.get("parse_measures")
    tempfile_mod = native.get("tempfile")
    if here is None or run_source is None or parse_measures is None or (tempfile_mod is None):
        return native["run_point"](point)
    benches = Path(here) / "benches" if (Path(here) / "benches").is_dir() else Path(here)
    deck_path = benches / "tb_osc.spi"
    if not deck_path.is_file():
        return native["run_point"](point)
    corner, supply, temperature = point
    default_model = native["DEFAULT_MODEL"]
    model = native["MODEL"]
    default_design = native["DEFAULT_DESIGN"]
    design = native["DESIGN"]
    replacements = {
        f'.lib "{default_model}" tt': f'.lib "{model}" {corner}',
        f'.lib "{default_model}" ff': f'.lib "{model}" {corner}',
        f'.include "{default_design}"': f'.include "{design}"',
        ".param supply=1.80": f".param supply={supply}",
        ".param supply=1.62": f".param supply={supply}",
        ".param temperature=27": f".param temperature={temperature}",
        ".temp 27": f".temp {temperature}",
        ".temp 85": f".temp {temperature}",
    }
    source = deck_path.read_text()
    for old, new in replacements.items():
        source = source.replace(old, str(new))
    source = _rewrite_oscillator_deck_high_precision(source, float(supply))
    with tempfile_mod.TemporaryDirectory(prefix="osc-2m-") as work:
        result = run_source(source, work, timeout=120, init="set ngbehavior=hsa\nset num_threads=1\n")
        values = parse_measures(result.stdout) if result.returncode == 0 else {}
    return {"point": point, "name": f"{corner}/{supply:.2f}V/{temperature:+d}C", "values": values}


def oscillator(native, point):
    raw = _run_oscillator_point(native, point)
    derived = native["characterize"](raw)
    if derived is None:
        raise ValueError("Incomplete native oscillator observations")
    derived["swing_fraction"] = derived["swing"] / point[1]
    dependencies = {}
    if point[0] == "ff":
        for name, dependency in (("low", ("ff", 1.62, 27)), ("high", native["PUSH_HIGH"])):
            dependencies[name] = _run_oscillator_point(native, dependency)
        low, high = (10 / dependencies[name]["values"]["period_10"] for name in ("low", "high"))
        derived["supply_pushing"] = 100 * abs(high - low) / (0.5 * (low + high) * (1.98 - 1.62))
    return {"derived": derived, "native": raw, "measurement_dependencies": dependencies}
