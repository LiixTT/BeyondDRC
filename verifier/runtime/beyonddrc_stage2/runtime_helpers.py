"""Shared runtime, geometry, RCX extraction, and footprint helpers for BeyondDRC Stage-2."""
from __future__ import annotations

import ast
import csv
from fractions import Fraction
import hashlib
import json
import math
import numbers
import os
from pathlib import Path
import re
import uuid

from . import electrical_response as protocol

STATUSES = ("measured", "partial", "not_applicable", "fail_closed")
DEFAULT_SIM_TIMEOUT_SEC = 600
DEFAULT_PEX_TIMEOUT_SEC = 600

_FATAL_SIMULATION = re.compile(
    r"(?im)(^\s*(?:fatal|error)\b|timestep too small|simulation(?:\(s\))?\s+(?:interrupted|aborted)|"
    r"doAnalyses:.*(?:failed|no convergence)|operating point failed)"
)

# Authoritative SKY130 manufacturing geometry layers (excludes text/label/pin/prBoundary/areaid/annotation layers).
SKY130_MANUFACTURING_LAYERS = frozenset({
    # Wells, substrate isolation & deep implants
    (64, 18),   # dnwell.drawing
    (64, 20),   # nwell.drawing
    (64, 44),   # pwell.drawing
    (19, 44),   # pwbm.drawing
    (124, 20),  # pwde.drawing
    (124, 21),  # natfet.drawing
    # FEOL active, tap, poly, contacts & all implants/masks
    (11, 44),   # ldntm.drawing
    (18, 20),   # hvtr.drawing
    (61, 20),   # nsm.drawing
    (65, 20),   # diff.drawing
    (65, 44),   # tap.drawing
    (66, 20),   # poly.drawing
    (66, 44),   # licon1.drawing
    (74, 20),   # rdl / uhvi.drawing
    (74, 21),   # vhvi.drawing
    (74, 22),   # uhvi.drawing
    (75, 20),   # hvi.drawing
    (76, 20),   # pad.drawing
    (76, 44),   # mf.drawing
    (78, 44),   # hvtp.drawing
    (79, 20),   # urpm.drawing
    (80, 20),   # tunm.drawing
    (82, 20),   # npn.drawing
    (82, 24),   # inductor.drawing
    (82, 44),   # pnp.drawing
    (82, 64),   # vpp.drawing
    (86, 20),   # rpm.drawing
    (92, 44),   # ncm.drawing
    (93, 44),   # nsdm.drawing
    (94, 20),   # psdm.drawing
    (95, 20),   # npc.drawing
    (125, 20),  # hvntm.drawing
    (125, 44),  # lvtn.drawing
    # Conductor resistor-ID physical masks
    (65, 13), (66, 13), (67, 13), (68, 13), (69, 13), (70, 13), (71, 13), (72, 13),
    # BEOL local interconnect, metals, vias & MIM capacitors
    (67, 20),   # li1.drawing
    (67, 44),   # mcon.drawing
    (68, 20),   # met1.drawing
    (68, 44),   # via.drawing
    (69, 20),   # met2.drawing
    (69, 44),   # via2.drawing
    (70, 20),   # met3.drawing
    (70, 44),   # via3.drawing
    (71, 20),   # met4.drawing
    (71, 44),   # via4.drawing
    (72, 20),   # met5.drawing
    (89, 44),   # capm.drawing
    (97, 44),   # capm2.drawing
    (98, 44),   # chvtrm / cap2m.drawing
})

DEVICE_LAYERS = ((65, 20), (66, 13), (89, 44), (97, 44))


def timed_probe(dimension, function, *args, **kwargs):
    """Pass-through probe hook preserving exact call signature."""
    return function(*args, **kwargs)


def digest(path, *, chunk_size=1024 * 1024):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        while True:
            block = stream.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def result(status, reason, **values):
    if status not in STATUSES or not reason:
        raise ValueError("Explicit status and reason required")
    return {"status": status, "reason": reason, **values}


def sanitize_nonfinite(value, *, path="$", sanitized=None):
    """Recursively replace NaN/+Inf/-Inf floats with None and record each path and reason."""
    if sanitized is None:
        sanitized = []
    if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
        return value, sanitized
    if isinstance(value, numbers.Real):
        fval = float(value)
        if not math.isfinite(fval):
            kind = "nan" if math.isnan(fval) else ("pos_inf" if fval > 0 else "neg_inf")
            sanitized.append({"path": path, "value": str(fval), "reason": f"nonfinite_float_{kind}"})
            return None, sanitized
        return fval if not isinstance(value, float) else value, sanitized
    if isinstance(value, dict):
        cleaned = {}
        for k, v in value.items():
            child_path = f"{path}.{k}"
            cleaned[k], _ = sanitize_nonfinite(v, path=child_path, sanitized=sanitized)
        return cleaned, sanitized
    if isinstance(value, (list, tuple)):
        cleaned = []
        for idx, item in enumerate(value):
            child_path = f"{path}[{idx}]"
            citem, _ = sanitize_nonfinite(item, path=child_path, sanitized=sanitized)
            cleaned.append(citem)
        return cleaned, sanitized
    return value, sanitized


def sanitize_record(record):
    """Sanitize non-finite diagnostic floats in a record and record explicit reasons if any."""
    cleaned, sanitized = sanitize_nonfinite(record)
    if sanitized and isinstance(cleaned, dict):
        cleaned["nonfinite_sanitized"] = {
            "count": len(sanitized),
            "reason": "nonfinite_floats_replaced_with_null",
            "fields": sanitized,
        }
    return cleaned, sanitized


def write_json(path, value, *, overwrite=False, stream_default=None):
    """Serialize strictly to a sibling temporary file, fsync, and commit atomically."""
    target = Path(path)
    if not overwrite and target.exists():
        raise FileExistsError(f"Refusing to overwrite existing JSON file: {target}")
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            if stream_default is None:
                stream.write(json.dumps(value, indent=2, allow_nan=False) + "\n")
            else:
                # Leave large evidence on disk and decode one diagnostic at a time.
                json.dump(value, stream, indent=2, allow_nan=False, default=stream_default)
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def extract_rcx(task, gds, out, *, extra_ports=(), pex_timeout_sec=None):
    """Run native Magic RC extraction via analog-env pex --mode rc."""
    from .sim_runtime import run_isolated_subprocess
    contract = json.loads((task / "tests/contract.json").read_text())
    top = contract.get("submission", {}).get("top_cell")
    ports = contract.get("submission", {}).get("ports")
    if not isinstance(top, str) or not isinstance(ports, list) or not all(isinstance(p, str) for p in ports):
        raise ValueError("Contract lacks explicit top_cell/ports for native RC extraction")
    inner_timeout = (
        int(pex_timeout_sec) if pex_timeout_sec is not None
        else int(os.environ.get("ALB_PEX_TIMEOUT_SEC", str(DEFAULT_PEX_TIMEOUT_SEC)))
    )
    if inner_timeout <= 0:
        raise ValueError("pex_timeout_sec must be a positive integer")
    outer_timeout = inner_timeout + max(60, inner_timeout // 10)
    extraction = out / "native_pex"
    command = [
        "analog-env", "pex", "--gds", str(gds.resolve()), "--top", top,
        "--ports", *ports, *extra_ports, "--mode", "rc", "--output", str(extraction),
        "--timeout", str(inner_timeout),
    ]
    run = run_isolated_subprocess(command, cwd=out, text=True, timeout=outer_timeout)
    (out / "native_pex.log").write_text(run.stdout or "")
    paths = list(extraction.glob("**/netlist/rcx/*.spice"))
    if run.returncode or len(paths) != 1:
        raise ValueError("Native RC extraction failed or did not produce exactly one RCX netlist")
    path = paths[0]
    evidence = {
        "gds_sha256": digest(gds), "rcx_sha256": digest(path),
        "rcx_path": str(path), "source": {}, "method": "native_rc_extraction",
        "pex_timeout_sec": inner_timeout, "pex_outer_timeout_sec": outer_timeout,
    }
    pairs = [
        (p, p.with_name(p.stem + ".res.ext"))
        for p in extraction.glob("**/intermediates/*.ext")
        if not p.name.endswith(".res.ext") and p.with_name(p.stem + ".res.ext").is_file()
    ]
    if len(pairs) != 1:
        raise ValueError("Native RC extraction lacks one retained .ext/.res.ext pair")
    for key, artifact in zip(("ext", "res_ext"), pairs[0]):
        evidence[key + "_path"] = str(artifact.resolve())
        evidence[key + "_sha256"] = digest(artifact)
    return path, evidence


def native_corners(task, *, include_skewed=False):
    """Resolve extreme PVT corners from hash-guarded driver schedules or task benches."""
    from .native_adapter_plans import REGISTRY, driver_schedule
    known = {r["task_id"] for r in json.loads(REGISTRY.read_text())["tasks"]}
    if task.name in known:
        return protocol.select_task_extreme_corners(
            driver_schedule(task)["native_corners"], include_skewed=include_skewed
        )
    path = task / "tests/benches/conditions.csv"
    rows = list(csv.DictReader(path.read_text().splitlines())) if path.exists() else []
    corners = []

    def contract_points(value):
        if isinstance(value, dict):
            process = value.get("corner", value.get("process", value.get("name")))
            voltage = value.get("voltage_v", value.get("vdd_v", value.get("supply_v")))
            temperature = value.get("temperature_c", value.get("temp_c"))
            if (
                isinstance(process, str)
                and process.upper() in ("TT", "SS", "FF", "SF", "FS")
                and voltage is not None
                and temperature is not None
            ):
                corners.append(protocol.Corner(process, float(voltage), float(temperature)))
            for child in value.values():
                contract_points(child)
        elif isinstance(value, list):
            for child in value:
                contract_points(child)

    contract_path = task / "tests/contract.json"
    if contract_path.exists():
        contract_points(json.loads(contract_path.read_text()))
    for row in rows:
        names = {k.lower(): v for k, v in row.items() if k is not None}
        process = names.get("corner", names.get("process"))
        voltage = names.get("vdd_v", names.get("supply_v"))
        temperature = names.get("temperature_c", names.get("temp_c"))
        if process and voltage is not None and temperature is not None:
            corners.append(protocol.Corner(process, float(voltage), float(temperature)))
        elif names.get("job") and process:
            deck = (path.parent / (names["job"] + ".spi")).read_text()
            params = dict(re.findall(r"(?im)^\s*\.param\s+(\w+)\s*=\s*([-+\d.eE]+)\s*$", deck))
            deck = re.sub(r"\{(\w+)\}", lambda m: params.get(m[1], m[0]), deck)
            temps = re.findall(r"(?im)^\s*\.temp\s+([-+\d.eE]+)\s*$", deck)
            supplies = re.findall(
                r"(?im)^\s*VDD\s+\S+\s+\S+\s+(?:DC\s+)?([-+\d.eE]+)(?:\s+AC\s+\S+)?\s*$", deck
            )
            if len(temps) != 1 or len(supplies) != 1:
                raise ValueError("Native job lacks unambiguous literal supply/temperature")
            corners.append(protocol.Corner(process, float(supplies[0]), float(temps[0])))
        elif names.get("corners"):
            tree = ast.parse((path.parent / "characterize.py").read_text())
            assignments = {
                n.targets[0].id: n.value
                for n in tree.body
                if isinstance(n, ast.Assign)
                and len(n.targets) == 1
                and isinstance(n.targets[0], ast.Name)
            }
            stresses = ast.literal_eval(assignments["PVT_STRESSES"])
            for token in names["corners"].split("|"):
                if "/" in token:
                    proc, supply, temp = token.split("/")
                    corners.append(
                        protocol.Corner(proc, float(supply.removesuffix("V")), float(temp.removesuffix("C")))
                    )
                else:
                    corners.extend(protocol.Corner(token, float(v), float(t)) for v, t in stresses)
    if not corners:
        raise ValueError("Native conditions lack explicit numeric corner/supply/temperature rows")
    return protocol.select_task_extreme_corners(corners, include_skewed=include_skewed)


def _twice_contour_area(points):
    pts = list(points)
    return abs(sum(a.x * b.y - a.y * b.x for a, b in zip(pts, pts[1:] + pts[:1])))


def summarize_footprint(width, height, device_area, dbu):
    """Exact rational 5-field manufacturing-layer footprint summary."""
    if width <= 0 or height <= 0 or not 0 <= device_area <= width * height:
        raise ValueError("Invalid polygon footprint")
    scale = Fraction(str(dbu))
    if scale <= 0:
        raise ValueError("Invalid database unit")
    return {
        "area_um2": float(width * height * scale * scale),
        "bbox_w_um": float(width * scale),
        "bbox_h_um": float(height * scale),
        "aspect_ratio": float(max(Fraction(width, height), Fraction(height, width))),
        "device_area_utilization": float(Fraction(device_area, width * height)),
    }


def gds_footprint(path, *, top_cell=None):
    """Canonical 55-layer SKY130 manufacturing geometry footprint + exact area_um2."""
    import klayout.db as k
    layout = k.Layout()
    layout.read(str(path))
    tops = list(layout.top_cells())
    if top_cell:
        top = layout.cell(top_cell)
        if top is None:
            raise ValueError(f"GDS top cell not found: {top_cell!r}")
    else:
        if len(tops) != 1:
            raise ValueError("Area requires exactly one GDS top cell")
        top = tops[0]
    box = k.Box()
    devices = k.Region()
    for idx in layout.layer_indexes():
        info = layout.get_info(idx)
        key = (info.layer, info.datatype)
        if key not in SKY130_MANUFACTURING_LAYERS:
            continue
        reg = k.Region(top.begin_shapes_rec(idx))
        if reg.is_empty():
            continue
        box += reg.bbox()
        if key in DEVICE_LAYERS:
            devices.insert(reg)
    if box.empty() or box.area() <= 0:
        raise ValueError("Empty GDS area on manufacturing layers")
    twice_area = 0
    for polygon in devices.merged().each():
        twice_area += _twice_contour_area(polygon.each_point_hull())
        twice_area -= sum(
            _twice_contour_area(polygon.each_point_hole(i))
            for i in range(polygon.holes())
        )
    fp = summarize_footprint(box.width(), box.height(), Fraction(twice_area, 2), layout.dbu)
    return result(
        "measured",
        "GDS top-cell manufacturing-layer bounding box",
        area_um2=fp["area_um2"],
        bbox_dbu=[box.left, box.bottom, box.right, box.top],
        dbu_um=layout.dbu,
        manufacturing_layers_only=True,
        footprint=fp,
    )


def resistor_bodies(gds, *, top_cell=None):
    """Read precision poly-resistor model identity from the SKY130 recognition layers."""
    import klayout.db as k
    from .uncertainty_common import select_gds_top_cell
    layout = k.Layout()
    layout.read(str(gds))
    top = select_gds_top_cell(layout, top_cell, error_msg="Require a unique GDS top")
    dbu = layout.dbu

    def mask(layer, datatype=20):
        return k.Region(top.begin_shapes_rec(layout.layer(layer, datatype))).merged()

    bodies = mask(66) & mask(66, 13) & mask(94)
    rpm, urpm = mask(86), mask(79)
    out = []
    for kind, region in (("high", (bodies & rpm) - urpm), ("xhigh", (bodies & urpm) - rpm)):
        for polygon in region.each():
            b = polygon.bbox()
            lengths = {round(e.length() * dbu, 9) for e in polygon.each_edge()}
            widths = [w for w in (0.35, 0.69, 1.41, 2.85, 5.73) if any(abs(v - w) < 0.01 for v in lengths)]
            if len(widths) != 1:
                raise ValueError("Ambiguous precision-resistor width")
            width = widths[0]
            suffix = f"{width:.2f}".replace(".", "p")
            out.append({
                "instance": f"geometry_resistor_{len(out)}",
                "model": f"sky130_fd_pr__res_{kind}_po_{suffix}",
                "kind": "res",
                "width_um": width,
                "model_source": "SKY130 LVS rpm/urpm/psdm and fixed-width edges",
                "polygon": polygon,
                "bbox_um": [v * dbu for v in (b.left, b.bottom, b.right, b.top)],
                "center_um": [(b.left + b.right) * dbu / 2, (b.bottom + b.top) * dbu / 2],
                "area_um2": polygon.area() * dbu ** 2,
            })
    return out
