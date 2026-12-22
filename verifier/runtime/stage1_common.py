"""Shared Stage-1 tool wrappers, SPICE parsing and bounding-box reporting."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import subprocess
import time


def run(argv, output, timeout=1800):
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with output.open("w") as log:
        proc = subprocess.run(
            [str(value) for value in argv],
            text=True,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    return {
        "argv": [str(value) for value in argv],
        "exit_code": proc.returncode,
        "log": str(output),
        "elapsed_sec": time.monotonic() - started,
    }


def load_json(path):
    path = Path(path)
    return json.loads(path.read_text()) if path.is_file() else None


def tool_result(root, name, command, timeout):
    record = run(command, root / "logs" / (name + ".log"), timeout)
    data = load_json(root / name / "result.json")
    record["result"] = data
    return record, data


def spice_number(value: str) -> float:
    match = re.fullmatch(
        r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[-+]?\d+)?)([a-z]*)",
        value.lower(),
    )
    if match is None:
        raise ValueError(f"nonliteral SPICE value: {value}")
    factors = {
        "": 1.0,
        "t": 1e12,
        "g": 1e9,
        "meg": 1e6,
        "k": 1e3,
        "m": 1e-3,
        "u": 1e-6,
        "n": 1e-9,
        "p": 1e-12,
        "f": 1e-15,
    }
    suffix = match.group(2)
    number = float(match.group(1)) * factors[suffix]
    if not math.isfinite(number):
        raise ValueError("nonfinite SPICE value")
    return number


def parameters(tokens: list[str]) -> dict[str, str]:
    result = {}
    for token in tokens:
        if "=" not in token:
            continue
        key, value = token.split("=", 1)
        result[key.lower()] = value
    return result


def passive_family(model: str) -> str:
    if model.startswith("sky130_fd_pr__res_"):
        return "R"
    if model.startswith("sky130_fd_pr__cap_"):
        return "C"
    if model.startswith("sky130_fd_pr__ind_"):
        return "L"
    raise ValueError(f"unsupported passive model: {model}")


def close(left: float, right: float, tolerance: float, abs_tol: float = 0.0) -> bool:
    return math.isclose(left, right, rel_tol=tolerance, abs_tol=abs_tol)


def layout_bounds(gds_path: Path, top_cell: str | None = None, *, single_top=False, short_keys=False) -> dict:
    try:
        try:
            import klayout.db as kdb
        except ImportError:
            import pya as kdb
        ly = kdb.Layout()
        ly.read(str(gds_path))
        top = None
        if top_cell:
            top = ly.cell(str(top_cell))
            if top is None:
                tc_low = str(top_cell).lower()
                for c in ly.each_cell():
                    if str(c.name).lower() == tc_low:
                        top = c
                        break
        if top is None:
            try:
                top = ly.top_cell()
            except Exception:
                if single_top:
                    return {}
                tops = list(ly.top_cells())
                if tops:
                    top = max(
                        tops,
                        key=lambda c: 0 if c.bbox().empty() else int(c.bbox().width()) * int(c.bbox().height()),
                    )
        if top is None:
            return {}
        dbu = ly.dbu
        bb = top.bbox()
        if bb.empty():
            return {}
        w_um = bb.width() * dbu
        h_um = bb.height() * dbu
        area_um2 = w_um * h_um
        aspect_w_h = w_um / max(h_um, 1e-6)
        return {
            ("width_um" if short_keys else "bbox_w_um"): round(w_um, 4),
            ("height_um" if short_keys else "bbox_h_um"): round(h_um, 4),
            "area_um2": round(area_um2, 4),
            "aspect_ratio_w_h": round(aspect_w_h, 4),
        }
    except Exception:
        # A diagnostic read failure must not override the actual gate results.
        return {}
