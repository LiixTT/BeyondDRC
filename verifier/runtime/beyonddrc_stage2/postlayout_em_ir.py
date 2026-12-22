#!/usr/bin/env python3
"""Zero-assumption post-layout EM & IR-drop physics probe (standalone Stage-3 / external audit).

Unlike heuristic 2D-grid estimators that guess per-device branch currents via W/L ratios
and fabricate missing layer limits (e.g. ``li1`` EM), this probe separates two exact,
physical measurements. v1.3 promotes kirchhoff_branch_em to the primary EM
metric when exact branch geometry and node voltages are available; the GDS
Dinic result remains an auxiliary capacity upper bound, never a signoff proof:

1. **Exact Post-Layout RC-PEX IR-Drop & Branch-Current Extraction** (from ``ngspice`` ``.op``
   solved directly on Magic ``extresist`` RC netlists ``pex.spice``):
   - Measures exact DC voltage drop ``|V(pin) - V(node)|`` at every extracted device terminal
     node (including ``met5..li1 + via4..mcon + licon + diff`` resistance already modeled by
     Magic ``extresist``).
   - Computes exact current through every extracted parasitic resistor ``I_R = (V1 - V2) / R``
     and exact Kirchhoff current entering each port pin and device terminal (zero ``W/L``
     splitting assumptions), with an explicit KCL conservation check.

2. **GDS resistive-mesh Kirchhoff EM** (via ``gds_connectivity``):
   - Solves G V = I using official sheet/via resistances and simultaneous signed
     physical contact currents. Missing terminal splits block signoff.
   - Uses a disclosed rectilinear finite-volume discretization; exact Kirchhoff
     currents on this mesh are not claimed to be an exact continuum field.

3. **Auxiliary GDS Max-Flow / Min-Cut relaxation**:
   - Uses exact integer/rational GDS geometry (no rasterization error) and ONLY official
     SkyWater Tech LEF ``DCCURRENTDENSITY AVERAGE`` limits at ``Tj = 90 C``
     (``met1..met5`` and ``mcon..via4``; ``li1`` is explicitly left unassessed rather than
     fabricated because SkyWater publishes no official ``li1`` EM limit).
   - Computes an upper bound on EM-safe DC current ``I_safe_max`` from pin-labeled metal to
     active-device-contacted ``li1`` (via Dinic max-flow / min-cut over exact via-cut
     interfaces and in-layer metal rectangle seams).
   - **Necessary-condition theorem**: if ``I_real > I_safe_max``, an EM violation is
     mathematically unavoidable under *any* branch current distribution, with provable lower
     bound ``min_overstress_ratio = I_real / I_safe_max`` and exact bottleneck cut-set.

Standalone post-layout electromigration and Kirchhoff resistive mesh module for BeyondDRC Stage-2.
frozen task packages.
"""
from __future__ import annotations

import argparse
from collections import defaultdict, deque
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
from typing import Any

_CACHE_INIT_LOCK = threading.Lock()


def _cache_lock(cache: dict[str, Any]) -> threading.RLock:
    lock = cache.get("_lock")
    if lock is None:
        with _CACHE_INIT_LOCK:
            lock = cache.get("_lock")
            if lock is None:
                lock = threading.RLock()
                cache["_lock"] = lock
    return lock

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_ROOT = _REPO_ROOT / "docker" / "analog-env" / "runtime"
if str(_RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_ROOT))

from beyonddrc_stage2.gds_connectivity import Connectivity, STACK, SpatialIndex, read_gds  # noqa: E402

SCHEMA_VERSION = "postlayout_em_ir.v1"
EM_2D_MODEL_VERSION = "manhattan_4quadrant_v2"

# Official SkyWater PDK Tech LEF (sky130_fd_sc_hd.tlef) DC average current density limits
# at Tj = 90 C. `li1` has NO published SkyWater LEF EM limit and is intentionally omitted.
SKY130_LEF_EM_METAL_MA_PER_UM: dict[str, float] = {
    "met1": 2.8,
    "met2": 2.8,
    "met3": 6.8,
    "met4": 6.8,
    "met5": 10.17,
}
SKY130_LEF_EM_VIA_MA: dict[str, float] = {
    "mcon": 0.36,
    "via": 0.29,
    "via2": 0.48,
    "via3": 0.48,
    "via4": 2.49,
}
SKY130_LEF_EM_SOURCE = (
    "SkyWater sky130_fd_sc_hd.tlef DCCURRENTDENSITY AVERAGE and metal ACCURRENTDENSITY RMS at Tj=90C "
    "(met1..met5 and mcon..via4 only; li1 has no published LEF limit and is not fabricated)"
)

# Official RMS metal limits use the same mA/um units and 90 C reference.
SKY130_LEF_EM_RMS_METAL_MA_PER_UM = {
    "met1": 6.1, "met2": 6.1, "met3": 14.9, "met4": 14.9, "met5": 22.34,
}
BLACK_CONSTANTS = {"activation_energy_ev": 0.7, "current_exponent": 2.0,
                   "boltzmann_ev_per_k": 8.617333262e-5,
                   "reference_k": 363.15, "hot_k": 398.15}


def black_current_derating():
    c = BLACK_CONSTANTS
    return math.exp(-c["activation_energy_ev"] / (c["current_exponent"] * c["boltzmann_ev_per_k"])
                    * (1 / c["reference_k"] - 1 / c["hot_k"]))


def temperature_audit(margin):
    return {"em_margin_90c": margin,
            "em_margin_125c": None if margin is None else margin * black_current_derating(),
            "black_equation": {**BLACK_CONSTANTS, "current_derating_factor": black_current_derating(),
                "formula": "exp(-Ea/(n*kB)*(1/Tref-1/Thot))", "condition": "equal MTTF"}}


def parse_lef_em_limits(text):
    """Parse scalar official LEF limits; tables need explicit interpolation, never a guess."""
    out = {}
    for match in re.finditer(r"(?ims)^\s*LAYER\s+(\w+)\s*$(.*?)^\s*END\s+\1\s*$", text):
        name, block = match.groups()
        row = {}
        for field, keyword in (("dc_avg_ma_per_um", "DCCURRENTDENSITY AVERAGE"),
                               ("ac_rms_ma_per_um", "ACCURRENTDENSITY RMS")):
            values = re.findall(keyword.replace(" ", r"\s+") + r"\s+([0-9.eE+-]+)\s*;", block, re.I)
            if len(values) > 1: raise ValueError("Duplicate LEF current density")
            if values:
                value = float(values[0])
                if not math.isfinite(value) or value <= 0: raise ValueError("Invalid LEF current density")
                row[field] = value
        if row: out[name.lower()] = row
    return out


_SPICE_SUFFIX_SCALE: dict[str, float] = {
    "": 1.0,
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "meg": 1e6,
    "g": 1e9,
    "t": 1e12,
}
_NUM_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnumkgt]?)[a-z]*$",
    re.IGNORECASE,
)
_EXTRESIST_SUFFIX_RE = re.compile(r"(?:\.(?:t|n)\d+|#)+$", re.IGNORECASE)
_DEVICE_TERM_RE = re.compile(r"\.t\d+$", re.IGNORECASE)


def parse_spice_number(token: str) -> float:
    """Parse a SPICE numeric token with optional engineering suffix."""
    text = token.strip()
    m = _NUM_RE.match(text)
    if not m:
        raise ValueError(f"Unrecognized SPICE numeric value: {token!r}")
    val = float(m.group(1)) * _SPICE_SUFFIX_SCALE[m.group(2).lower()]
    if not math.isfinite(val):
        raise ValueError(f"Non-finite SPICE numeric value: {token!r}")
    return val


def base_net_name(node: str) -> str:
    """Strip Magic extresist resistive subnet suffixes (``.t<N>``, ``.n<N>``, ``#``)."""
    cleaned = node.strip()
    if "." in cleaned:
        # Remove dut instance prefix if present (only strip extresist .tN / .nN / #)
        pass
    return _EXTRESIST_SUFFIX_RE.sub("", cleaned)


def logical_spice_lines(text: str) -> list[str]:
    """Join SPICE continuation lines (``+``) and drop comments/blank lines."""
    lines: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("*"):
            continue
        if stripped.startswith("+"):
            if not lines:
                raise ValueError("Orphan SPICE continuation line")
            lines[-1] = lines[-1] + " " + stripped[1:].strip()
        else:
            lines.append(stripped)
    return lines


def parse_pex_subckt(pex_path: str | Path, top_cell: str | None = None) -> dict[str, Any]:
    """Parse a Magic ``extresist`` RC PEX SPICE netlist.

    Returns top cell name, ordered ports, parasitic resistors (``R*``), and device
    terminal mappings grouped by case-folded base net name.
    """
    from beyonddrc_stage2.external_probe_common import classify_resistor_provenance
    path = Path(pex_path)
    lines = logical_spice_lines(path.read_text(encoding="utf-8", errors="replace"))
    subckts: dict[str, dict[str, Any]] = {}
    current: dict[str, Any] | None = None

    for line in lines:
        tokens = line.split()
        head = tokens[0].lower()
        if head == ".subckt":
            if len(tokens) < 3:
                raise ValueError(f"Malformed .subckt header: {line!r}")
            name = tokens[1]
            ports = [t for t in tokens[2:] if "=" not in t and t.lower() != "params:"]
            current = {
                "name": name,
                "ports": ports,
                "resistors": [],
                "devices": [],
                "nodes_by_base": defaultdict(set),
                "device_nodes_by_base": defaultdict(set),
            }
            subckts[name.lower()] = current
            continue
        if head == ".ends":
            current = None
            continue
        if current is None or head.startswith("."):
            continue

        prefix = head[0]
        if prefix == "r" and len(tokens) >= 4:
            # Parasitic resistor: Rname n1 n2 value [optional params]
            try:
                r_ohm = parse_spice_number(tokens[3])
            except ValueError:
                continue
            if r_ohm <= 0.0:
                continue
            n1, n2 = tokens[1], tokens[2]
            b1, b2 = base_net_name(n1).lower(), base_net_name(n2).lower()
            net_base = b1 if b1 == b2 else None
            rec = {
                "name": tokens[0],
                "n1": n1,
                "n2": n2,
                "r_ohm": r_ohm,
                "base_net": net_base,
                "provenance": classify_resistor_provenance(tokens[0], line),
            }
            params = {key.lower(): value for key, value in re.findall(r"(alb_layer|alb_width_um|alb_cuts)=([^\s]+)", line, re.I)}
            if params:
                rec["geometry"] = {"layer": params.get("alb_layer", "").lower(),
                                   "source": "explicit PEX geometry annotation"}
                for key, field in (("alb_width_um", "width_um"), ("alb_cuts", "cuts")):
                    if key in params: rec["geometry"][field] = float(params[key])
            current["resistors"].append(rec)
            current["nodes_by_base"][b1].add(n1)
            current["nodes_by_base"][b2].add(n2)
        elif prefix in ("x", "m", "q", "d") and len(tokens) >= 4:
            # Normalize whitespace around '=' (SPICE allows `m = 2` / `w = 50`) so
            # parameter keys/values are never silently skipped or truncated.
            norm_tokens = re.sub(r"\s*=\s*", "=", line).split()
            # Device instance: terminals are tokens before model name (and before key=val params)
            end_idx = next((i for i, t in enumerate(norm_tokens[1:], start=1) if "=" in t), len(norm_tokens))
            if end_idx < 3:
                continue
            model = norm_tokens[end_idx - 1]
            term_nodes = norm_tokens[1 : end_idx - 1]
            params = {}
            dup_params = set()
            malformed_params = False
            for tok in norm_tokens[end_idx:]:
                if "=" in tok:
                    pk, pv = tok.split("=", 1)
                    pkl = pk.lower()
                    if not pkl or not pv:
                        malformed_params = True
                        continue
                    if pkl in params:
                        dup_params.add(pkl)
                    params[pkl] = pv
                else:
                    malformed_params = True
            if dup_params:
                params["__dup_keys__"] = sorted(dup_params)
            if malformed_params:
                params["__malformed__"] = True
            current["devices"].append({"name": norm_tokens[0], "model": model, "nodes": term_nodes, "params": params})
            for nd in term_nodes:
                b = base_net_name(nd).lower()
                current["nodes_by_base"][b].add(nd)
                current["device_nodes_by_base"][b].add(nd)

    if not subckts:
        raise ValueError(f"No .subckt found in PEX netlist: {path}")
    if top_cell is not None:
        key = top_cell.lower()
        if key not in subckts:
            raise ValueError(f"Top cell {top_cell!r} not found in {path} (available: {sorted(subckts)})")
        chosen = subckts[key]
    elif len(subckts) == 1:
        chosen = next(iter(subckts.values()))
    else:
        # Pick the last .subckt (Magic puts top cell last in hierarchical output)
        chosen = list(subckts.values())[-1]

    return {
        "pex_path": str(path),
        "top": chosen["name"],
        "ports": list(chosen["ports"]),
        "resistors": chosen["resistors"],
        "devices": chosen["devices"],
        "nodes_by_base": {k: sorted(v) for k, v in chosen["nodes_by_base"].items()},
        "device_nodes_by_base": {k: sorted(v) for k, v in chosen["device_nodes_by_base"].items()},
    }


def compute_pex_ir_and_currents(
    pex_info: dict[str, Any],
    node_voltages: dict[str, float],
    *,
    supply_v: float | None = None,
    target_nets: list[str] | None = None,
) -> dict[str, Any]:
    """Compute exact post-layout IR drop and Kirchhoff currents from ``ngspice`` ``.op`` voltages.

    Zero ``W/L`` splitting or geometry rasterization assumptions: every resistor current is
    exact Ohm's law ``(V1 - V2) / R`` on the solved post-layout RC netlist, and every port /
    device-terminal current is exact Kirchhoff summation.
    """
    if supply_v is not None and (not math.isfinite(supply_v) or supply_v <= 0):
        raise ValueError(f"supply_v must be positive and finite, got {supply_v!r}")

    v_map: dict[str, float] = {}
    for raw_k, raw_v in node_voltages.items():
        if not isinstance(raw_v, (int, float)) or isinstance(raw_v, bool) or not math.isfinite(float(raw_v)):
            continue
        k = raw_k.strip().lower()
        if k.startswith("v(") and k.endswith(")"):
            k = k[2:-1].strip()
        v_map[k] = float(raw_v)

    def lookup_v(node: str) -> float | None:
        key = node.lower()
        if key in v_map:
            return v_map[key]
        return None

    ports_lower = {p.lower(): p for p in pex_info["ports"]}
    if target_nets is not None:
        nets_to_check = [n.lower() for n in target_nets]
    else:
        nets_to_check = sorted(set(ports_lower) | set(pex_info["nodes_by_base"]))

    # Index resistors by base net
    res_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in pex_info["resistors"]:
        if r["base_net"] is not None:
            res_by_net[r["base_net"]].append(r)

    # Index device names attached to each node
    devs_at_node: dict[str, list[str]] = defaultdict(list)
    for dev in pex_info["devices"]:
        for nd in dev["nodes"]:
            devs_at_node[nd.lower()].append(dev["name"])

    per_net: dict[str, Any] = {}
    for net_key in nets_to_check:
        display_name = ports_lower.get(net_key, net_key)
        pin_v = lookup_v(display_name)
        all_nodes = pex_info["nodes_by_base"].get(net_key, [])
        dev_nodes = pex_info["device_nodes_by_base"].get(net_key, [])
        net_res = res_by_net.get(net_key, [])

        if pin_v is None:
            per_net[display_name] = {
                "status": "missing_voltage",
                "reason": f"Pin node {display_name!r} missing from .op voltage dump",
            }
            continue

        # Exact IR drop over device terminal nodes (and all subnet nodes)
        drops: list[tuple[float, str, float]] = []
        missing_dev_nodes: list[str] = []
        for nd in dev_nodes:
            nv = lookup_v(nd)
            if nv is None:
                missing_dev_nodes.append(nd)
                continue
            drops.append((abs(pin_v - nv), nd, nv))

        # Exact Ohm's law on every parasitic resistor in this net
        node_net_current_out: dict[str, float] = defaultdict(float)  # +A leaving node into R mesh
        max_r_i_a = 0.0
        max_r_rec: dict[str, Any] | None = None
        p_loss_w = 0.0
        missing_res_nodes = 0
        for r in net_res:
            v1 = lookup_v(r["n1"])
            v2 = lookup_v(r["n2"])
            if v1 is None or v2 is None:
                missing_res_nodes += 1
                continue
            i_12 = (v1 - v2) / r["r_ohm"]  # current flowing n1 -> n2 in Amps
            node_net_current_out[r["n1"].lower()] += i_12
            node_net_current_out[r["n2"].lower()] -= i_12
            p_loss_w += (i_12 * i_12) * r["r_ohm"]
            if abs(i_12) > max_r_i_a:
                max_r_i_a = abs(i_12)
                max_r_rec = {
                    "resistor": r["name"],
                    "n1": r["n1"],
                    "n2": r["n2"],
                    "r_ohm": r["r_ohm"],
                    "current_ma": round(abs(i_12) * 1e3, 6),
                    "drop_mv": round(abs(v1 - v2) * 1e3, 6),
                }

        # Exact total DC current leaving the port pin node into the resistive mesh
        pin_current_a = node_net_current_out.get(net_key, 0.0)

        # Exact Kirchhoff current entering devices at every device-attached node (excluding pure pin if separate)
        dev_currents_ma: dict[str, float] = {}
        sum_dev_current_in_a = 0.0
        for nd in dev_nodes:
            nk = nd.lower()
            if nk == net_key:
                continue
            # Current flowing INTO the device = - (net current leaving node into resistor mesh)
            i_into_dev = -node_net_current_out.get(nk, 0.0)
            sum_dev_current_in_a += i_into_dev
            if abs(i_into_dev) > 1e-12:
                dev_currents_ma[nd] = round(i_into_dev * 1e3, 6)

        kcl_residual_ma = abs(pin_current_a - sum_dev_current_in_a) * 1e3
        if drops:
            worst_drop_v, worst_node, worst_v = max(drops, key=lambda x: x[0])
            mean_drop_v = math.fsum(x[0] for x in drops) / len(drops)
        else:
            worst_drop_v, worst_node, worst_v, mean_drop_v = 0.0, display_name, pin_v, 0.0

        per_net[display_name] = {
            "status": "measured" if not missing_dev_nodes and missing_res_nodes == 0 else "partial",
            "pin_voltage_v": round(pin_v, 6),
            "pin_current_ma": round(pin_current_a * 1e3, 6),
            "abs_pin_current_ma": round(abs(pin_current_a) * 1e3, 6),
            "max_ir_drop_mv": round(worst_drop_v * 1e3, 6),
            "mean_ir_drop_mv": round(mean_drop_v * 1e3, 6),
            "max_ir_drop_pct": (round(100.0 * worst_drop_v / supply_v, 6) if supply_v else None),
            "worst_node": worst_node,
            "worst_node_voltage_v": round(worst_v, 6),
            "worst_node_devices": sorted(set(devs_at_node.get(worst_node.lower(), []))),
            "resistive_power_loss_uw": round(p_loss_w * 1e6, 6),
            "max_resistor_branch": max_r_rec,
            "parasitic_resistor_count": len(net_res),
            "subnet_node_count": len(all_nodes),
            "device_terminal_node_count": len(dev_nodes),
            "kcl_residual_ma": round(kcl_residual_ma, 6),
            "missing_device_nodes": missing_dev_nodes,
            "missing_resistor_endpoints": missing_res_nodes,
            "top_device_terminal_currents_ma": dict(
                sorted(dev_currents_ma.items(), key=lambda kv: -abs(kv[1]))[:12]
            ),
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "source": "exact_rc_pex_ngspice_op",
        "top": pex_info["top"],
        "supply_v": supply_v,
        "nets": per_net,
    }


def window_rms(time, values, start=None, stop=None):
    """Exact integral of the square of a piecewise-linear trace (not trapezoid(I²))."""
    try:
        import numpy as np
    except ImportError:
        np = None
    if np is not None:
        t = np.asarray(time, dtype=float)
        v = np.asarray(values, dtype=float)
        if t.ndim != 1 or v.ndim != 1 or len(t) != len(v) or len(t) < 2:
            raise ValueError("Finite complete current trace required")
        lo = float(t[0]) if start is None else float(start)
        hi = float(t[-1]) if stop is None else float(stop)
        if not (math.isfinite(lo) and math.isfinite(hi) and np.isfinite(t).all() and np.isfinite(v).all()):
            raise ValueError("Finite complete current trace required")
        if np.any(np.diff(t) <= 0) or not (float(t[0]) <= lo < hi <= float(t[-1])):
            raise ValueError("Invalid RMS window")
        lo_idx = int(np.searchsorted(t, lo, side="right"))
        hi_idx = int(np.searchsorted(t, hi, side="left"))
        i0 = lo_idx - 1
        v_start = float(v[i0]) if i0 == len(t) - 1 else float(v[i0] + (v[i0 + 1] - v[i0]) * (lo - t[i0]) / (t[i0 + 1] - t[i0]))
        i1 = int(np.searchsorted(t, hi, side="right")) - 1
        v_stop = float(v[i1]) if i1 == len(t) - 1 else float(v[i1] + (v[i1 + 1] - v[i1]) * (hi - t[i1]) / (t[i1 + 1] - t[i1]))
        mid_t = t[lo_idx:hi_idx]
        mid_v = v[lo_idx:hi_idx]
        pts_t = np.empty(len(mid_t) + 2, dtype=float)
        pts_v = np.empty(len(mid_v) + 2, dtype=float)
        pts_t[0], pts_t[-1] = lo, hi
        pts_v[0], pts_v[-1] = v_start, v_stop
        if len(mid_t):
            pts_t[1:-1] = mid_t
            pts_v[1:-1] = mid_v
        dt = pts_t[1:] - pts_t[:-1]
        a = pts_v[:-1]
        b = pts_v[1:]
        integral = float(np.sum(dt * (a * a + a * b + b * b) / 3.0))
        return math.sqrt(max(0.0, integral) / (hi - lo))
    import bisect
    start = time[0] if start is None else start
    stop = time[-1] if stop is None else stop
    if len(time) != len(values) or len(time) < 2 or not all(math.isfinite(v) for v in (*time, *values, start, stop)):
        raise ValueError("Finite complete current trace required")
    if any(b <= a for a, b in zip(time, time[1:])) or not time[0] <= start < stop <= time[-1]:
        raise ValueError("Invalid RMS window")
    def at(t):
        i = bisect.bisect_right(time, t) - 1
        if i == len(time) - 1: return values[i]
        return values[i] + (values[i+1] - values[i]) * (t-time[i]) / (time[i+1]-time[i])
    points = [(start, at(start))] + [(t, v) for t, v in zip(time, values) if start < t < stop] + [(stop, at(stop))]
    integral = math.fsum((b-a)*(x*x+x*y+y*y)/3 for (a,x),(b,y) in zip(points,points[1:]))
    return math.sqrt(integral / (stop-start))


def _prepare_kirchhoff_branch_setup(pex_info, geometry, prepared):
    """Populate immutable PEX/geometry setup cache once per plot/instance."""
    if prepared:
        return prepared
    geom = {k.casefold(): v for k, v in (geometry or {}).items()}
    names = [r['name'].casefold() for r in pex_info['resistors']]
    if len(set(names)) != len(names):
        raise ValueError('Duplicate PEX resistor name')
    if set(geom) - set(names):
        raise ValueError('Geometry names absent from PEX')
    from beyonddrc_stage2.external_probe_common import classify_resistor_provenance
    provenance_rows = []
    beol_meta = []
    counts = dict.fromkeys(('substrate', 'rgate', 'beol_contact'), 0)
    for r in pex_info['resistors']:
        provenance = classify_resistor_provenance(r['name'])
        if r.get('provenance', provenance) != provenance:
            raise ValueError('Resistor provenance disagrees with reserved namespace')
        provenance_rows.append((r, provenance))
        counts[provenance] += 1
        if provenance == 'beol_contact':
            r_ohm = r['r_ohm']
            if not math.isfinite(r_ohm) or r_ohm <= 0:
                r_valid = False
            else:
                r_valid = True
            g = geom.get(r['name'].casefold(), r.get('geometry', {}))
            layer = g.get('layer')
            dc_limit = rms_limit = None
            geom_reason = None
            is_via = False
            if not g.get('source'):
                geom_reason = 'missing_layer_geometry_provenance'
            elif layer in SKY130_LEF_EM_METAL_MA_PER_UM:
                width = g.get('width_um')
                if not isinstance(width, (int, float)) or isinstance(width, bool) or not math.isfinite(width) or width <= 0:
                    geom_reason = 'missing_valid_metal_width'
                else:
                    dc_limit = width * SKY130_LEF_EM_METAL_MA_PER_UM[layer]
                    rms_limit = width * SKY130_LEF_EM_RMS_METAL_MA_PER_UM[layer]
            elif layer in SKY130_LEF_EM_VIA_MA:
                is_via = True
                cuts = g.get('cuts')
                if not isinstance(cuts, (int, float)) or isinstance(cuts, bool) or not math.isfinite(cuts) or cuts < 1 or int(cuts) != cuts:
                    geom_reason = 'missing_valid_via_cuts'
                elif cuts != 1:
                    geom_reason = 'via_array_requires_individual_cut_currents'
                else:
                    dc_limit = SKY130_LEF_EM_VIA_MA[layer]
            else:
                geom_reason = 'no_official_layer_limit'
            beol_meta.append({
                'r': r,
                'n1_cf': r['n1'].casefold(),
                'n2_cf': r['n2'].casefold(),
                'net': r.get('base_net') or '<cross-net>',
                'r_ohm': r_ohm,
                'r_valid': r_valid,
                'geom': g,
                'geom_reason': geom_reason,
                'dc_limit': dc_limit,
                'rms_limit': rms_limit,
                'is_via': is_via,
            })
    prepared.update(geometry=geom, rows=provenance_rows, beol_meta=beol_meta, counts=counts)
    return prepared


def _build_branch_row_from_metrics(meta, avg, signed, rms):
    r = meta['r']
    row = {
        'resistor': r['name'], 'n1': r['n1'], 'n2': r['n2'],
        'net': r.get('base_net'), 'status': 'unassessed', 'kirchhoff_em_margin': None,
        'i_avg_ma': None if avg is None else 1000.0 * avg,
        'signed_i_avg_ma': 1000.0 * signed,
        'i_rms_ma': 1000.0 * rms,
        'geometry': meta['geom'],
    }
    if meta['geom_reason'] is not None:
        row['reason'] = meta['geom_reason']
        return row
    dc_limit = meta['dc_limit']
    rms_limit = meta['rms_limit']
    dc_margin = dc_limit / (avg * 1000.0) if avg else None
    rms_margin = rms_limit / (rms * 1000.0) if rms and rms_limit else None
    active = [v for v in (dc_margin, rms_margin) if v is not None]
    margin = min(active) if active else None
    missing_dc = avg is None
    row.update(
        status='unassessed' if missing_dc else 'measured',
        reason='missing_dc_average_current' if missing_dc else None,
        via_rms_status='not_in_pdk_lef' if meta['is_via'] else None,
        dc_limit_ma=dc_limit, rms_limit_ma=rms_limit,
        margin_avg=dc_margin, margin_rms=rms_margin,
        zero_current=(avg == 0 and rms == 0),
        kirchhoff_em_margin=None if missing_dc else margin,
        observed_margin=margin, **temperature_audit(None if missing_dc else margin),
    )
    return row


def _vectorized_window_stats_2d(time_arr, vals_2d, start, stop):
    """Exact piecewise-linear `(avg_abs, signed_avg, rms)` across rows of `vals_2d` `(B, T)`."""
    import numpy as np
    t = time_arr
    lo_idx = int(np.searchsorted(t, start, side='right'))
    hi_idx = int(np.searchsorted(t, stop, side='left'))
    i0 = lo_idx - 1
    if i0 == len(t) - 1:
        v_start = vals_2d[:, i0]
    else:
        alpha0 = (start - t[i0]) / (t[i0 + 1] - t[i0])
        v_start = vals_2d[:, i0] + (vals_2d[:, i0 + 1] - vals_2d[:, i0]) * alpha0
    i1 = int(np.searchsorted(t, stop, side='right')) - 1
    if i1 == len(t) - 1:
        v_stop = vals_2d[:, i1]
    else:
        alpha1 = (stop - t[i1]) / (t[i1 + 1] - t[i1])
        v_stop = vals_2d[:, i1] + (vals_2d[:, i1 + 1] - vals_2d[:, i1]) * alpha1
    mid_t = t[lo_idx:hi_idx]
    n_pts = len(mid_t) + 2
    pts_t = np.empty(n_pts, dtype=float)
    pts_t[0], pts_t[-1] = start, stop
    if len(mid_t):
        pts_t[1:-1] = mid_t
    dt = pts_t[1:] - pts_t[:-1]
    pts_v = np.empty((vals_2d.shape[0], n_pts), dtype=float)
    pts_v[:, 0] = v_start
    pts_v[:, -1] = v_stop
    if len(mid_t):
        pts_v[:, 1:-1] = vals_2d[:, lo_idx:hi_idx]
    a = pts_v[:, :-1]
    b = pts_v[:, 1:]
    span = stop - start
    signed = (np.sum((a + b) * dt, axis=1) * 0.5) / span
    abs_a = np.abs(a)
    abs_b = np.abs(b)
    cross = (a * b) < 0.0
    if np.any(cross):
        seg_abs = np.where(
            cross,
            (a * a + b * b) / (2.0 * np.where(cross, abs_a + abs_b, 1.0)),
            (abs_a + abs_b) * 0.5,
        )
    else:
        seg_abs = (abs_a + abs_b) * 0.5
    avg_abs = np.sum(seg_abs * dt, axis=1) / span
    sq_int = np.sum((a * a + a * b + b * b) * dt, axis=1) / 3.0
    rms = np.sqrt(np.maximum(0.0, sq_int) / span)
    return avg_abs, signed, rms


def kirchhoff_branch_em_ac_batch(pex_info, node_voltages_arrays, n_freqs, *, geometry=None,
                                 dc_node_voltages=None, _prepared=None):
    """Vectorized exact equivalent of calling `kirchhoff_branch_em(..., ac_phasors=True, include_rows=False)` per frequency."""
    import numpy as np
    prepared = {} if _prepared is None else _prepared
    _prepare_kirchhoff_branch_setup(pex_info, geometry, prepared)
    beol_meta = prepared['beol_meta']
    counts = dict(prepared['counts'])
    voltages = {
        k.casefold().removeprefix('v(').removesuffix(')'): np.asarray(v, dtype=np.complex128)
        for k, v in node_voltages_arrays.items()
    }
    dc_voltages = (
        {k.casefold(): float(v) for k, v in dc_node_voltages.items()}
        if dc_node_voltages is not None else None
    )
    n_beol = len(beol_meta)
    for meta in beol_meta:
        if not meta['r_valid']:
            raise ValueError('Invalid PEX resistance')

    # Classify resistors once across all frequencies (missing voltage / missing bias / valid).
    valid_indices = []
    missing_v_indices = []
    missing_dc_indices = []
    dc_signed_list = []
    for idx, meta in enumerate(beol_meta):
        if meta['n1_cf'] not in voltages or meta['n2_cf'] not in voltages:
            missing_v_indices.append(idx)
            continue
        if dc_voltages is not None:
            if meta['n1_cf'] not in dc_voltages or meta['n2_cf'] not in dc_voltages:
                missing_dc_indices.append(idx)
                continue
            s_dc = (dc_voltages[meta['n1_cf']] - dc_voltages[meta['n2_cf']]) / meta['r_ohm']
            if not math.isfinite(s_dc):
                raise ValueError('Nonfinite native AC bias current')
            dc_signed_list.append(s_dc)
        valid_indices.append(idx)

    # Pre-group net membership in exact resistor order.
    net_order = []
    net_to_local = {}
    for idx, meta in enumerate(beol_meta):
        net = meta['net']
        if net not in net_to_local:
            net_to_local[net] = len(net_order)
            net_order.append(net)

    n_valid = len(valid_indices)
    dc_signed_arr = np.asarray(dc_signed_list, dtype=float) if (dc_voltages is not None and n_valid) else None
    dc_abs_arr = np.abs(dc_signed_arr) if dc_signed_arr is not None else None
    r_valid_arr = np.asarray([beol_meta[i]['r_ohm'] for i in valid_indices], dtype=float) if n_valid else np.empty(0, dtype=float)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    # Precompute static geometry limit arrays over valid_indices.
    has_geom_arr = np.asarray([beol_meta[i]['geom_reason'] is None for i in valid_indices], dtype=bool)
    dc_lim_arr = np.asarray([
        beol_meta[i]['dc_limit'] if beol_meta[i]['dc_limit'] is not None else np.nan
        for i in valid_indices
    ], dtype=float)
    rms_lim_arr = np.asarray([
        beol_meta[i]['rms_limit'] if beol_meta[i]['rms_limit'] is not None else np.nan
        for i in valid_indices
    ], dtype=float)
    any_has_geom = bool(np.any(has_geom_arr))

    # Build static per-net counts & first-missing rows (independent of frequency!).
    static_net_counts = {net: 0 for net in net_order}
    static_net_unassessed = {net: 0 for net in net_order}
    static_missing_rows = {}
    for idx in missing_v_indices:
        meta = beol_meta[idx]
        r = meta['r']
        static_missing_rows[idx] = {
            'resistor': r['name'], 'n1': r['n1'], 'n2': r['n2'],
            'net': r.get('base_net'), 'status': 'unassessed', 'kirchhoff_em_margin': None,
            'reason': 'missing_node_voltage',
        }
    for idx in missing_dc_indices:
        meta = beol_meta[idx]
        r = meta['r']
        static_missing_rows[idx] = {
            'resistor': r['name'], 'n1': r['n1'], 'n2': r['n2'],
            'net': r.get('base_net'), 'status': 'unassessed', 'kirchhoff_em_margin': None,
            'reason': 'missing_ac_bias_voltage',
        }
    for idx, meta in enumerate(beol_meta):
        net = meta['net']
        static_net_counts[net] += 1
        if idx in static_missing_rows or meta['geom_reason'] is not None or dc_voltages is None:
            static_net_unassessed[net] += 1
    total_count = n_beol
    total_unassessed = sum(static_net_unassessed.values())

    # Pre-index valid_indices positions by net for fast per-net argmin/argmax.
    valid_pos_by_net = {net: [] for net in net_order}
    for pos, orig_idx in enumerate(valid_indices):
        valid_pos_by_net[beol_meta[orig_idx]['net']].append(pos)
    valid_pos_arr_by_net = {net: np.asarray(lst, dtype=np.intp) for net, lst in valid_pos_by_net.items()}

    # First missing row per net (if a net has ONLY missing rows, worst falls back to first row with rms=-1.).
    first_missing_by_net = {}
    first_missing_total = None
    for idx in range(n_beol):
        if idx in static_missing_rows:
            if first_missing_total is None:
                first_missing_total = static_missing_rows[idx]
            net = beol_meta[idx]['net']
            if net not in first_missing_by_net:
                first_missing_by_net[net] = static_missing_rows[idx]

    # Collect unique node arrays referenced by valid_indices to build (n_valid, chunk) fast.
    if n_valid:
        uniq_nodes = {}
        n1_uid = np.empty(n_valid, dtype=np.intp)
        n2_uid = np.empty(n_valid, dtype=np.intp)
        node_arrays = []
        for pos, orig_idx in enumerate(valid_indices):
            meta = beol_meta[orig_idx]
            for arr_out, ncf in ((n1_uid, meta['n1_cf']), (n2_uid, meta['n2_cf'])):
                uid = uniq_nodes.get(ncf)
                if uid is None:
                    uid = len(node_arrays)
                    uniq_nodes[ncf] = uid
                    node_arrays.append(voltages[ncf])
                arr_out[pos] = uid
        node_mat = np.vstack(node_arrays)  # (U, n_freqs)

    def _finish_summary(cnt, unass, min_m, worst_row):
        complete = bool(cnt) and not unass
        margin = min_m if complete else None
        return {
            'status': 'measured' if complete else 'blocked',
            'kirchhoff_em_margin': margin,
            'observed_min_margin': min_m,
            'unassessed_branches': unass,
            'branch_count': cnt,
            **temperature_audit(margin),
            'assessed_count': cnt - unass,
            'unassessed_count': unass,
            'worst_branch': worst_row,
        }

    results = [None] * n_freqs
    chunk_f = 64
    for f0 in range(0, n_freqs, chunk_f):
        f1 = min(n_freqs, f0 + chunk_f)
        if n_valid:
            diff_c = node_mat[n1_uid, f0:f1] - node_mat[n2_uid, f0:f1]
            i_ac = diff_c / r_valid_arr[:, None]
            abs_i = np.abs(i_ac)
            if not np.isfinite(abs_i).all():
                raise ValueError('Nonfinite AC current')
            rms_mat = abs_i * inv_sqrt2
            if dc_signed_arr is not None:
                rms_mat = np.hypot(dc_signed_arr[:, None], rms_mat)
            if any_has_geom:
                with np.errstate(divide='ignore', invalid='ignore'):
                    rms_m = np.where(
                        has_geom_arr[:, None] & (rms_mat > 0.0) & np.isfinite(rms_lim_arr[:, None]),
                        rms_lim_arr[:, None] / (rms_mat * 1000.0),
                        np.inf,
                    )
                    if dc_abs_arr is not None:
                        dc_m = np.where(
                            has_geom_arr[:, None] & (dc_abs_arr[:, None] > 0.0) & np.isfinite(dc_lim_arr[:, None]),
                            dc_lim_arr[:, None] / (dc_abs_arr[:, None] * 1000.0),
                            np.inf,
                        )
                        obs_m_mat = np.minimum(dc_m, rms_m)
                    else:
                        obs_m_mat = rms_m
            else:
                obs_m_mat = None

        for local_f in range(f1 - f0):
            fi = f0 + local_f
            per_net_out = {}
            tot_min = None
            tot_worst = None
            tot_best_rms = -1.0
            if n_valid:
                rms_col = rms_mat[:, local_f]
                m_col = obs_m_mat[:, local_f] if obs_m_mat is not None else None
            else:
                rms_col = None
                m_col = None

            for net in net_order:
                pos_arr = valid_pos_arr_by_net[net]
                n_min = None
                n_worst = None
                if len(pos_arr):
                    if m_col is not None:
                        sub_m = m_col[pos_arr]
                        best_k = int(np.argmin(sub_m))
                        cand_m = float(sub_m[best_k])
                        if math.isfinite(cand_m):
                            n_min = cand_m
                            win_pos = int(pos_arr[best_k])
                            win_orig = valid_indices[win_pos]
                            avg_v = float(dc_abs_arr[win_pos]) if dc_abs_arr is not None else None
                            sig_v = float(dc_signed_arr[win_pos]) if dc_signed_arr is not None else 0.0
                            n_worst = _build_branch_row_from_metrics(beol_meta[win_orig], avg_v, sig_v, float(rms_col[win_pos]))
                    if n_min is None:
                        sub_r = rms_col[pos_arr]
                        best_k = int(np.argmax(sub_r))
                        win_pos = int(pos_arr[best_k])
                        win_orig = valid_indices[win_pos]
                        avg_v = float(dc_abs_arr[win_pos]) if dc_abs_arr is not None else None
                        sig_v = float(dc_signed_arr[win_pos]) if dc_signed_arr is not None else 0.0
                        n_worst = _build_branch_row_from_metrics(beol_meta[win_orig], avg_v, sig_v, float(rms_col[win_pos]))
                elif net in first_missing_by_net:
                    n_worst = first_missing_by_net[net]
                per_net_out[net] = _finish_summary(static_net_counts[net], static_net_unassessed[net], n_min, n_worst)

            # Compute overall tot_min / tot_worst directly in exact beol_meta order so exact ties match kirchhoff_branch_em().
            if n_valid:
                if m_col is not None:
                    best_all = int(np.argmin(m_col))
                    cand_all = float(m_col[best_all])
                    if math.isfinite(cand_all):
                        tot_min = cand_all
                        win_orig = valid_indices[best_all]
                        avg_v = float(dc_abs_arr[best_all]) if dc_abs_arr is not None else None
                        sig_v = float(dc_signed_arr[best_all]) if dc_signed_arr is not None else 0.0
                        tot_worst = _build_branch_row_from_metrics(beol_meta[win_orig], avg_v, sig_v, float(rms_col[best_all]))
                if tot_min is None:
                    best_all = int(np.argmax(rms_col))
                    win_orig = valid_indices[best_all]
                    avg_v = float(dc_abs_arr[best_all]) if dc_abs_arr is not None else None
                    sig_v = float(dc_signed_arr[best_all]) if dc_signed_arr is not None else 0.0
                    tot_worst = _build_branch_row_from_metrics(beol_meta[win_orig], avg_v, sig_v, float(rms_col[best_all]))
            elif first_missing_total is not None:
                tot_worst = first_missing_total

            base_res = {
                **_finish_summary(total_count, total_unassessed, tot_min, tot_worst),
                'primary_metric': None,
                'source': 'I_R=(V(n1)-V(n2))/R; no current-sharing assumption',
                'nets': per_net_out,
                'provenance_counts': counts,
                'row_output': 'summary only; every resistor evaluated',
                'excluded_count': counts['substrate'] + counts['rgate'],
            }
            # Preserve exact self-referencing key schema of kirchhoff_branch_em(..., ac_phasors=True).
            ac_diag = {
                **base_res,
                'primary_metric': 'kirchhoff_em_margin',
            }
            results[fi] = {
                **ac_diag,
                'status': 'diagnostic',
                'kirchhoff_em_margin': None,
                **temperature_audit(None),
                'primary_metric': None,
                'transfer_function_unit_ac_diagnostic': ac_diag,
                'main_em_eligible': False,
            }
    return results


def kirchhoff_branch_em(pex_info, node_voltages, *, geometry=None, time=None,
                        start=None, stop=None, ac_phasors=False, dc_node_voltages=None, _prepared=None, include_rows=True):
    """True all-net branch audit. Voltages are V, R is ohm, geometry is um/cuts.

    geometry maps exact resistor names to layer, width_um OR cuts, and source.
    A numeric Magic R card alone contains no layer/width provenance. Such cards
    remain unassessed; neither net labels nor resistance imply cross section.
    AC phasors represent peak amplitudes at ONE native frequency; RMS=|I|/sqrt(2).
    With native bias voltages, total RMS=sqrt(I_DC²+|I_AC|²/2).
    Do not combine independent frequencies as simultaneous excitation.
    include_rows=False evaluates every resistor but retains only aggregate
    counts, margins, and one worst branch per net, avoiding sweep-sized rows.
    """
    from beyonddrc_stage2.native_raw import window_average
    voltages = {k.casefold().removeprefix('v(').removesuffix(')'): v for k,v in node_voltages.items()}
    dc_voltages = {k.casefold(): v for k,v in (dc_node_voltages or {}).items()}
    # A caller-owned, plot-local cache for immutable PEX/geometry setup.
    # Never cache current samples, DC bias, margins, or per-case output rows.
    prepared={} if _prepared is None else _prepared
    _prepare_kirchhoff_branch_setup(pex_info, geometry, prepared)
    geom=prepared['geometry']

    # Fast vectorized path for transient `include_rows=False` (100x faster on large PEX meshes).
    if time is not None and not ac_phasors and not include_rows:
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            t_arr = np.asarray(time, dtype=float)
            if t_arr.ndim != 1 or len(t_arr) < 2 or not np.isfinite(t_arr).all() or np.any(np.diff(t_arr) <= 0):
                raise ValueError('Finite complete native time/current vectors required')
            lo = float(t_arr[0]) if start is None else float(start)
            hi = float(t_arr[-1]) if stop is None else float(stop)
            if not (math.isfinite(lo) and math.isfinite(hi) and float(t_arr[0]) <= lo < hi <= float(t_arr[-1])):
                raise ValueError('Native averaging window outside strictly increasing trace')
            beol_meta = prepared['beol_meta']
            counts = dict(prepared['counts'])
            def _acc():
                return {'count': 0, 'unassessed': 0, 'minimum': None, 'worst': None, 'largest_rms': -1.}
            total = _acc(); per_net = {}
            def _add(group, row):
                group['count'] += 1; group['unassessed'] += row['status'] != 'measured'
                margin = row.get('observed_margin'); rms_v = row.get('i_rms_ma', -1.)
                if margin is not None and (group['minimum'] is None or margin < group['minimum']):
                    group['minimum'] = margin; group['worst'] = row
                elif group['minimum'] is None and (group['worst'] is None or rms_v > group['largest_rms']):
                    group['worst'] = row
                group['largest_rms'] = max(group['largest_rms'], rms_v)

            present_meta = []
            missing_rows = []
            v_np_cache = {}
            n_t = len(t_arr)
            for meta in beol_meta:
                if not meta['r_valid']:
                    raise ValueError('Invalid PEX resistance')
                n1_cf, n2_cf = meta['n1_cf'], meta['n2_cf']
                if n1_cf not in voltages or n2_cf not in voltages:
                    r = meta['r']
                    missing_rows.append((meta['net'], {
                        'resistor': r['name'], 'n1': r['n1'], 'n2': r['n2'],
                        'net': r.get('base_net'), 'status': 'unassessed', 'kirchhoff_em_margin': None,
                        'reason': 'missing_node_voltage',
                    }))
                    continue
                for ncf in (n1_cf, n2_cf):
                    if ncf not in v_np_cache:
                        arr = np.asarray(voltages[ncf], dtype=float)
                        if arr.ndim != 1 or len(arr) != n_t:
                            raise ValueError('Voltage/trace length mismatch')
                        if not np.isfinite(arr).all():
                            raise ValueError('Finite complete native time/current vectors required')
                        v_np_cache[ncf] = arr
                present_meta.append(meta)

            # Process present resistors in chunks of 256 to keep peak RAM tiny.
            chunk_b = 256
            present_results = {}
            for off in range(0, len(present_meta), chunk_b):
                batch = present_meta[off:off + chunk_b]
                nb = len(batch)
                vals_2d = np.empty((nb, n_t), dtype=float)
                for j, meta in enumerate(batch):
                    vals_2d[j] = (v_np_cache[meta['n1_cf']] - v_np_cache[meta['n2_cf']]) / meta['r_ohm']
                avg_a, sig_a, rms_a = _vectorized_window_stats_2d(t_arr, vals_2d, lo, hi)
                for j, meta in enumerate(batch):
                    present_results[id(meta)] = (float(avg_a[j]), float(sig_a[j]), float(rms_a[j]))

            miss_iter = iter(missing_rows)
            miss_next = next(miss_iter, None)
            for meta in beol_meta:
                net = meta['net']
                if net not in per_net:
                    per_net[net] = _acc()
                mid = id(meta)
                if mid in present_results:
                    av, sg, rm = present_results[mid]
                    row = _build_branch_row_from_metrics(meta, av, sg, rm)
                else:
                    row = miss_next[1]
                    miss_next = next(miss_iter, None)
                _add(total, row); _add(per_net[net], row)

            def _sum(group):
                complete = bool(group['count']) and not group['unassessed']
                margin = group['minimum'] if complete else None
                return {
                    'status': 'measured' if complete else 'blocked',
                    'kirchhoff_em_margin': margin,
                    'observed_min_margin': group['minimum'],
                    'unassessed_branches': group['unassessed'],
                    'branch_count': group['count'],
                    **temperature_audit(margin),
                    'assessed_count': group['count'] - group['unassessed'],
                    'unassessed_count': group['unassessed'],
                    'worst_branch': group['worst'],
                }
            return {
                **_sum(total),
                'primary_metric': 'kirchhoff_em_margin',
                'source': 'I_R=(V(n1)-V(n2))/R; no current-sharing assumption',
                'nets': {n: _sum(group) for n, group in per_net.items()},
                'provenance_counts': counts,
                'row_output': 'summary only; every resistor evaluated',
                'excluded_count': counts['substrate'] + counts['rgate'],
            }
    def assess(r):
        row = {'resistor': r['name'], 'n1': r['n1'], 'n2': r['n2'],
               'net': r.get('base_net'), 'status': 'unassessed', 'kirchhoff_em_margin': None}
        if not math.isfinite(r['r_ohm']) or r['r_ohm'] <= 0: raise ValueError('Invalid PEX resistance')
        if any(n.casefold() not in voltages for n in (r['n1'], r['n2'])):
            row['reason'] = 'missing_node_voltage'; return row
        a, b = [voltages[n.casefold()] for n in (r['n1'], r['n2'])]
        if ac_phasors:
            i = (complex(a)-complex(b))/r['r_ohm']
            if not math.isfinite(abs(i)): raise ValueError('Nonfinite AC current')
            avg, signed, rms = None, 0., abs(i)/math.sqrt(2)
            if dc_node_voltages is not None:
                if any(n.casefold() not in dc_voltages for n in (r['n1'],r['n2'])):
                    row['reason']='missing_ac_bias_voltage'; return row
                signed=(dc_voltages[r['n1'].casefold()]-dc_voltages[r['n2'].casefold()])/r['r_ohm']
                if not math.isfinite(signed): raise ValueError('Nonfinite native AC bias current')
                avg=abs(signed); rms=math.hypot(signed,rms)
        elif time is not None:
            if len(a) != len(time) or len(b) != len(time): raise ValueError('Voltage/trace length mismatch')
            values = [(x-y)/r['r_ohm'] for x,y in zip(a,b)]
            lo = time[0] if start is None else start; hi = time[-1] if stop is None else stop
            avg = window_average(time, values, lo, hi, absolute=True)
            signed = window_average(time, values, lo, hi)
            rms = window_rms(time, values, lo, hi)
        else:
            signed = (float(a)-float(b))/r['r_ohm']; avg = abs(signed); rms = avg
            if not math.isfinite(avg): raise ValueError('Nonfinite DC current')
        row.update(i_avg_ma=None if avg is None else 1000*avg,
                   signed_i_avg_ma=1000*signed, i_rms_ma=1000*rms)
        g = geom.get(r['name'].casefold(), r.get('geometry', {}))
        layer = g.get('layer'); row['geometry'] = g
        if not g.get('source'):
            row['reason'] = 'missing_layer_geometry_provenance'; return row
        dc_limit = rms_limit = None
        if layer in SKY130_LEF_EM_METAL_MA_PER_UM:
            width = g.get('width_um')
            if not isinstance(width,(int,float)) or isinstance(width,bool) or not math.isfinite(width) or width <= 0:
                row['reason'] = 'missing_valid_metal_width'; return row
            dc_limit = width * SKY130_LEF_EM_METAL_MA_PER_UM[layer]
            rms_limit = width * SKY130_LEF_EM_RMS_METAL_MA_PER_UM[layer]
        elif layer in SKY130_LEF_EM_VIA_MA:
            cuts = g.get('cuts')
            if not isinstance(cuts,(int,float)) or isinstance(cuts,bool) or not math.isfinite(cuts) or cuts < 1 or int(cuts) != cuts:
                row['reason'] = 'missing_valid_via_cuts'; return row
            # Only independently resolved cuts are physically exact: an array
            # total does not prove equal current sharing between its cuts.
            if cuts != 1:
                row['reason'] = 'via_array_requires_individual_cut_currents'; return row
            dc_limit = SKY130_LEF_EM_VIA_MA[layer]
        else:
            row['reason'] = 'no_official_layer_limit'; return row
        dc_margin = dc_limit/(avg*1000) if avg else None
        rms_margin = rms_limit/(rms*1000) if rms and rms_limit else None
        active = [v for v in (dc_margin,rms_margin) if v is not None]
        margin = min(active) if active else None
        # LEF has a DC AVERAGE via rule, but no via RMS rule. Absence
        # of a nonexistent rule is diagnostic, never a failed DC assessment.
        missing_dc = avg is None
        row.update(status='unassessed' if missing_dc else 'measured',
                   reason='missing_dc_average_current' if missing_dc else None,
                   via_rms_status='not_in_pdk_lef' if layer in SKY130_LEF_EM_VIA_MA else None,
                   dc_limit_ma=dc_limit, rms_limit_ma=rms_limit,
                   margin_avg=dc_margin, margin_rms=rms_margin,
                   zero_current=(avg == 0 and rms == 0),
                   kirchhoff_em_margin=None if missing_dc else margin,
                   observed_margin=margin, **temperature_audit(None if missing_dc else margin))
        return row
    def accumulator():
        return {'count':0,'unassessed':0,'minimum':None,'worst':None,'largest_rms':-1.}
    total=accumulator();per_net={};rows=[];excluded=[]
    counts=dict.fromkeys(('substrate','rgate','beol_contact'),0)
    def add(group,row):
        group['count']+=1;group['unassessed']+=row['status']!='measured'
        margin=row.get('observed_margin');rms=row.get('i_rms_ma',-1.)
        if margin is not None and (group['minimum'] is None or margin<group['minimum']):
            group['minimum']=margin;group['worst']=row
        elif group['minimum'] is None and (group['worst'] is None or rms>group['largest_rms']):
            group['worst']=row
        group['largest_rms']=max(group['largest_rms'],rms)
    for r,provenance in prepared['rows']:
        counts[provenance]+=1
        if provenance!='beol_contact':
            if include_rows:
                excluded.append({'resistor':r['name'],'provenance':provenance,
                                 'reason':'Injected device/substrate resistance outside BEOL EM scope'})
            continue
        row=assess(r)
        net=row['net'] or '<cross-net>'
        if net not in per_net:per_net[net]=accumulator()
        add(total,row);add(per_net[net],row)
        if include_rows:rows.append(row)
    def summary(group):
        complete=bool(group['count']) and not group['unassessed']
        margin=group['minimum'] if complete else None
        result={'status':'measured' if complete else 'blocked','kirchhoff_em_margin':margin,
                'observed_min_margin':group['minimum'],'unassessed_branches':group['unassessed'],
                'branch_count':group['count'],**temperature_audit(margin)}
        if not include_rows:
            result.update(assessed_count=group['count']-group['unassessed'],unassessed_count=group['unassessed'],
                          worst_branch=group['worst'])
        return result
    result={**summary(total),'primary_metric':'kirchhoff_em_margin',
            'source':'I_R=(V(n1)-V(n2))/R; no current-sharing assumption',
            'nets':{n:summary(group) for n,group in per_net.items()},'provenance_counts':counts}
    if include_rows:result.update(branches=rows,excluded_resistors=excluded)
    else:result.update(row_output='summary only; every resistor evaluated',
                       excluded_count=counts['substrate']+counts['rgate'])
    if ac_phasors:
        # An AC phasor is a normalized linear response unless a physical drive
        # is proven elsewhere. It must never supply the primary EM margin.
        return {**result, 'status':'diagnostic', 'kirchhoff_em_margin':None,
                **temperature_audit(None), 'primary_metric':None,
                'transfer_function_unit_ac_diagnostic':result,
                'main_em_eligible':False}
    return result


def build_ngspice_op_probe_deck(
    pex_path: str | Path,
    tb_op_path: str | Path,
    dut_instance: str,
    *,
    target_nets: list[str] | None = None,
    top_cell: str | None = None,
    output_log_name: str = "op_probe_nodes.txt",
) -> tuple[str, dict[str, Any]]:
    """Wrap an existing ``.op`` testbench to run on ``pex.spice`` and dump exact subnet voltages."""
    pex_info = parse_pex_subckt(pex_path, top_cell=top_cell)
    tb_text = Path(tb_op_path).read_text(encoding="utf-8")
    inst_prefix = dut_instance.strip().lower()

    # Replace .include pointing to schematic/dut with pex.spice
    new_lines: list[str] = []
    replaced_include = False
    for line in tb_text.splitlines():
        s = line.strip().lower()
        if s.startswith(".include") and not replaced_include:
            new_lines.append(f'.include "{Path(pex_path).resolve()}"')
            replaced_include = True
        elif s == ".end":
            continue
        elif s.startswith(".save ") or s == ".op":
            continue
        else:
            new_lines.append(line)
    if not replaced_include:
        new_lines.insert(1, f'.include "{Path(pex_path).resolve()}"')

    ports_lower = [p.lower() for p in pex_info["ports"]]
    nets = [n.lower() for n in target_nets] if target_nets else sorted(set(ports_lower) | set(pex_info["nodes_by_base"]))
    probe_nodes: list[str] = []
    seen: set[str] = set()
    for net_key in nets:
        for nd in [net_key, *pex_info["nodes_by_base"].get(net_key, [])]:
            nl = nd.lower()
            if nl not in seen:
                seen.add(nl)
                probe_nodes.append(nd)

    ctrl = [
        ".control",
        "set noaskquit",
        "set filetype=ascii",
        "op",
        f"echo __ALB_OP_BEGIN__ > {output_log_name}",
    ]
    for nd in probe_nodes:
        # Port nodes live at top level too, while internal .tN/.nN nodes live under x<dut>.<node>
        spice_ref = f"v({nd})" if nd.lower() in ports_lower else f"v({inst_prefix}.{nd})"
        ctrl.append(f'echo "NODE {nd} $&{spice_ref}" >> {output_log_name}')
    ctrl.extend([
        f"echo __ALB_OP_END__ >> {output_log_name}",
        "quit",
        ".endc",
        ".end",
    ])
    return "\n".join(new_lines + ctrl) + "\n", pex_info


def parse_ngspice_op_probe_log(log_text: str) -> dict[str, float]:
    """Parse ``NODE <name> <voltage>`` lines written by ``build_ngspice_op_probe_deck``."""
    voltages: dict[str, float] = {}
    for line in log_text.splitlines():
        s = line.strip()
        if not s.startswith("NODE "):
            continue
        parts = s.split()
        if len(parts) < 3:
            continue
        try:
            voltages[parts[1]] = float(parts[2])
        except ValueError:
            continue
    return voltages


class _Dinic:
    """Exact Dinic max-flow / min-cut solver in pure Python."""

    def __init__(self, n: int):
        self.n = n
        self.adj: list[list[list[Any]]] = [[] for _ in range(n)]
        self.edge_meta: list[tuple[int, int, float, dict[str, Any]]] = []

    def add_undirected_edge(self, u: int, v: int, cap: float, meta: dict[str, Any]) -> None:
        if cap <= 0.0:
            return
        idx_uv = len(self.adj[u])
        idx_vu = len(self.adj[v])
        self.adj[u].append([v, cap, idx_vu, meta])
        self.adj[v].append([u, cap, idx_uv, meta])
        self.edge_meta.append((u, idx_uv, cap, meta))

    def add_directed_edge(self, u: int, v: int, cap: float, meta: dict[str, Any]) -> None:
        if cap <= 0.0:
            return
        idx_uv = len(self.adj[u])
        idx_vu = len(self.adj[v])
        self.adj[u].append([v, cap, idx_vu, meta])
        self.adj[v].append([u, 0.0, idx_uv, meta])
        self.edge_meta.append((u, idx_uv, cap, meta))

    def max_flow(self, s: int, t: int) -> tuple[float, list[dict[str, Any]]]:
        if s == t:
            return 0.0, []
        flow = 0.0
        eps = 1e-12
        while True:
            level = [-1] * self.n
            level[s] = 0
            q = deque([s])
            while q:
                u = q.popleft()
                for v, cap, _, _ in self.adj[u]:
                    if cap > eps and level[v] < 0:
                        level[v] = level[u] + 1
                        q.append(v)
            if level[t] < 0:
                break
            it = [0] * self.n
            path_nodes: list[int] = [s]
            path_edges: list[list[Any]] = []
            while path_nodes:
                u = path_nodes[-1]
                if u == t:
                    tr = min(e[1] for e in path_edges)
                    if math.isinf(tr):
                        return float("inf"), []
                    sat_idx = -1
                    for idx, e in enumerate(path_edges):
                        e[1] -= tr
                        self.adj[e[0]][e[2]][1] += tr
                        if sat_idx < 0 and e[1] <= eps:
                            sat_idx = idx
                    flow += tr
                    if sat_idx < 0:
                        sat_idx = 0
                    del path_nodes[sat_idx + 1 :]
                    del path_edges[sat_idx:]
                    it[path_nodes[-1]] += 1
                    continue

                adj_u = self.adj[u]
                n_adj = len(adj_u)
                advanced = False
                while it[u] < n_adj:
                    e = adj_u[it[u]]
                    v, cap, _, _ = e
                    if cap > eps and level[v] == level[u] + 1:
                        path_edges.append(e)
                        path_nodes.append(v)
                        advanced = True
                        break
                    it[u] += 1
                if not advanced:
                    level[u] = -1
                    path_nodes.pop()
                    if path_edges:
                        path_edges.pop()
                        it[path_nodes[-1]] += 1

        # Extract exact min-cut (reachable from s in residual graph)
        vis = [False] * self.n
        vis[s] = True
        q = deque([s])
        while q:
            u = q.popleft()
            for v, cap, _, _ in self.adj[u]:
                if cap > eps and not vis[v]:
                    vis[v] = True
                    q.append(v)

        min_cut_edges: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for u, idx_uv, orig_cap, meta in self.edge_meta:
            v = self.adj[u][idx_uv][0]
            if vis[u] != vis[v] and id(meta) not in seen_ids:
                seen_ids.add(id(meta))
                min_cut_edges.append({**meta, "capacity_ma": round(orig_cap, 6)})
        return flow, min_cut_edges


def _shared_seam_length_dbu(a: tuple, b: tuple) -> float:
    """Exact shared positive-length seam between two touching canonical union rectangles."""
    ax0, ay0, ax1, ay1 = a
    bx0, by0, bx1, by1 = b
    if ax1 == bx0 or bx1 == ax0:
        ov = min(ay1, by1) - max(ay0, by0)
        return float(ov) if ov > 0 else 0.0
    if ay1 == by0 or by1 == ay0:
        ov = min(ax1, bx1) - max(ax0, bx0)
        return float(ov) if ov > 0 else 0.0
    # Overlapping interior (should not happen in canonical union, handle gracefully)
    ox = min(ax1, bx1) - max(ax0, bx0)
    oy = min(ay1, by1) - max(ay0, by0)
    if ox > 0 and oy > 0:
        return float(max(ox, oy))
    return 0.0


def _box_touches_box(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _point_in_box(x: Any, y: Any, b: tuple) -> bool:
    return b[0] <= x <= b[2] and b[1] <= y <= b[3]


def _subdivide_metal_boxes(
    boxes: list[tuple],
    features: list[tuple],
) -> list[tuple]:
    """Subdivide single metal rectangles along their major axis between disjoint pin/via clusters.

    Splitting only along the rectangle's longer axis exposes exact cross-sectional width seams
    on undivided narrow strips (O(K) linear segments) while avoiding O(Kx * Ky) Cartesian blowup
    on large power grids/rings with hundreds of via arrays.
    """
    if len(features) < 2:
        return boxes
    feat_index = SpatialIndex([(f, f) for f in features])
    out: list[tuple] = []
    for b in boxes:
        bx0, by0, bx1, by1 = b
        inside = [
            f
            for _, f in feat_index.query(b)
            if _box_touches_box(b, f) or (f[0] == f[2] and f[1] == f[3] and _point_in_box(f[0], f[1], b))
        ]
        if len(inside) < 2:
            out.append(b)
            continue
        horizontal = (bx1 - bx0) >= (by1 - by0)
        if horizontal:
            intervals = sorted((max(bx0, f[0]), min(bx1, f[2])) for f in inside)
        else:
            intervals = sorted((max(by0, f[1]), min(by1, f[3])) for f in inside)
        cuts: list[Any] = []
        cur_hi = intervals[0][1]
        for lo, hi in intervals[1:]:
            if lo > cur_hi:
                cuts.append((cur_hi + lo) / 2)
                cur_hi = hi
            else:
                cur_hi = max(cur_hi, hi)
        if not cuts:
            out.append(b)
            continue
        if horizontal:
            xs = [bx0, *cuts, bx1]
            for i in range(len(xs) - 1):
                if xs[i] < xs[i + 1]:
                    out.append((xs[i], by0, xs[i + 1], by1))
        else:
            ys = [by0, *cuts, by1]
            for j in range(len(ys) - 1):
                if ys[j] < ys[j + 1]:
                    out.append((bx0, ys[j], bx1, ys[j + 1]))
    return sorted(out)


def gate_only_ports(pex_info: dict[str, Any]) -> set[str]:
    """Prove gate-only DC endpoints through the extracted resistor graph.

    Capacitive paths carry no DC. Every reached active terminal must be a MOS
    gate; unknown devices, resistors between named nets and body/diffusion
    terminals prevent exemption. No current-size threshold implies exemption.
    """
    graph = defaultdict(set)
    for resistor in pex_info["resistors"]:
        a, b = resistor["n1"].lower(), resistor["n2"].lower()
        graph[a].add(b); graph[b].add(a)
    result = set()
    for port in pex_info["ports"]:
        reached, stack = set(), [port.lower()]
        while stack:
            node = stack.pop()
            if node in reached:
                continue
            reached.add(node); stack.extend(graph[node] - reached)
        gates, nongates = 0, 0
        for device in pex_info["devices"]:
            mos = bool(re.search(r"nfet|pfet|nmos|pmos", device["model"], re.I))
            for index, node in enumerate(device["nodes"]):
                if node.lower() in reached:
                    if mos and index == 1:
                        gates += 1
                    else:
                        nongates += 1
        if gates and not nongates:
            result.add(port.casefold())
    return result


def transient_average_supply_current(power_avg_w: float, supply_v: float, *, evidence: str) -> dict:
    """Native transient power at the SAME supply, matching LEF AVERAGE."""
    if not evidence.strip() or not all(math.isfinite(x) for x in (power_avg_w, supply_v)) or supply_v <= 0 or power_avg_w < 0:
        raise ValueError("Measured nonnegative power, positive supply and evidence required")
    return {"status": "measured", "method": "native_transient_average", "evidence": evidence,
            "power_avg_w": power_avg_w, "supply_v": supply_v,
            "current_ma": 1000 * power_avg_w / supply_v,
            "lef_definition": "DCCURRENTDENSITY AVERAGE"}


# Typical SKY130A (five-metal, non-RERAM) values, converted from milliohms.
# open_pdks sky130/magic/sky130-extract.tech, variants (), (orig), (si),
# trtc.cor; commit 90e033ba34bd5ee3091c8ea0d61c04c5f038fd74, lines 177-209.
SKY130_SHEET_OHM = {'li1': 12.8, 'met1': .125, 'met2': .125,
                    'met3': .047, 'met4': .047, 'met5': .029}
SKY130_VIA_OHM = {'mcon': 9.3, 'via': 4.5, 'via2': 3.41, 'via3': 3.41, 'via4': .38}
SKY130_RESISTANCE_SOURCE = (
    'https://github.com/RTimothyEdwards/open_pdks/blob/'
    '90e033ba34bd5ee3091c8ea0d61c04c5f038fd74/sky130/magic/sky130-extract.tech')


# Frozen 5.0.1 technology: values are electrical conductances, NOT EM limits.
SKY130_TECHFILE = {'path': '/foss/pdks/sky130A/libs.tech/magic/sky130A.tech',
                  'sha256': '55fdebfa329544c1cb1e22a3817461603f1dea9a41638b26af8c7751b3e0cc6a',
                  'section': 'extract; style ngspice(); typical milliohm values / 1000'}
SKY130_FEOL_SHEET_OHM = {'ndiff': 120., 'pdiff': 197., 'mvndiff': 114., 'mvpdiff': 191., 'poly': 48.2}
SKY130_LICON_OHM = {'ndiff': 185., 'pdiff': 585., 'mvndiff': 185., 'mvpdiff': 585., 'poly': 152.}
MAGIC_EM_LAYERS = {'m1':'met1', 'm2':'met2', 'm3':'met3', 'm4':'met4', 'm5':'met5',
                   'li':'li1', 'li1':'li1', 'p':'poly', 'pc':'poly',
                   'ndif':'diff', 'pdif':'diff', 'ndiff':'diff', 'pdiff':'diff',
                   'ndc':'diff', 'pdc':'diff', 'psd':'tap', 'nsd':'tap', 'psc':'tap', 'nsc':'tap', 'xpc':'poly', 'mimcap':'mim1', 'mimcap2':'mim2'}
# Magic .ext `port` lines emit composite via tile types (`v0`, `v`, `v2`, `v3`, `v4`)
# whenever a GDS port text label overlaps a via cut, and MiM capacitor contact types
# (`mimcc`, `mim2cc`) when a port label overlaps a MiM top-plate contact. Standard vias
# connect an adjacent pair `(lower, upper)` of SKY130 routing conductors; MiM contacts
# connect only the upper routing metal (`met4`/`met5`) across the insulating MiM
# dielectric. `_em_port_shapes` disambiguates strictly via the original GDS Text label layer.
MAGIC_EM_VIA_PORT_LAYERS = {
    'v0': ('li1', 'met1'), 'mcon': ('li1', 'met1'), 'via0': ('li1', 'met1'),
    'v': ('met1', 'met2'), 'via': ('met1', 'met2'), 'via1': ('met1', 'met2'), 'm2c': ('met1', 'met2'),
    'v2': ('met2', 'met3'), 'via2': ('met2', 'met3'), 'm3c': ('met2', 'met3'),
    'v3': ('met3', 'met4'), 'via3': ('met3', 'met4'), 'm4c': ('met3', 'met4'),
    'v4': ('met4', 'met5'), 'via4': ('met4', 'met5'), 'm5c': ('met4', 'met5'),
    'mimcc': ('met4',), 'mim2cc': ('met5',),
}


def parse_magic_em_geometry(ext_text, res_text):
    """Parse exact extraction coordinates with a mandatory, consistent scale."""
    from fractions import Fraction
    import shlex
    def scale(text):
        values = re.findall(r'^scale\s+\d+\s+\d+\s+(\d+)\s*$', text, re.M)
        if len(values) != 1 or int(values[0]) <= 0:
            raise ValueError('Exactly one positive Magic scale header required')
        return Fraction(int(values[0]), 100000000)
    unit = scale(ext_text)
    if scale(res_text) != unit:
        raise ValueError('Magic .ext/.res.ext scale mismatch')
    def device_record(line,t):
        quoted=re.findall(r'"([^"]*)"',line)
        dims={}; dim_invalid=False
        # Only inspect parameter tokens before the first quoted terminal name.
        param_tokens=shlex.split(line.split('"',1)[0])[7:]
        is_mim = '__cap_mim_' in t[2].casefold()
        for tok in param_tokens:
            if '=' in tok:
                pk,pv=tok.split('=',1)
                pkl=pk.lower()
                if pkl in ('w','l'):
                    try:
                        val=Fraction(pv)*unit
                        if val>0 and pkl not in dims: dims[pkl]=val
                        else: dim_invalid=True
                    except (ValueError,ZeroDivisionError):
                        dim_invalid=True
                elif is_mim and (not pkl or not pv):
                    dim_invalid=True
            elif is_mim:
                # Unparsed/bare dimension tokens (e.g. `w 5000 l 2500` or `w = 5000`)
                # on a MiM record must fail closed rather than falling back to absent dims.
                dim_invalid=True
        rec={'model':t[2].casefold(),'kind':t[1],
             'locator_um':tuple(Fraction(v)*unit for v in t[3:7]),
             'terminals':[n.casefold() for n in quoted]}
        if dim_invalid or (dims and set(dims)!= {'w','l'}):
            rec['dims_um']='invalid'
        elif dims:
            rec['dims_um']=dims
        return rec
    nodes, ports, devices = {}, {}, []
    original_devices=[]
    for line in ext_text.splitlines():
        t = shlex.split(line)
        if not t: continue
        if t[0] == 'use': raise ValueError('Flattened extraction required')
        if t[0] == 'device': original_devices.append(device_record(line,t))
        if t[0] == 'node':
            nodes[t[1].casefold()] = {'xy': tuple(Fraction(v)*unit for v in t[4:6]), 'material':t[6]}
        elif t[0] == 'port':
            ports.setdefault(t[1].casefold(), []).append(
                {'xy':tuple(Fraction(v)*unit for v in t[3:5]),
                 'box':tuple(Fraction(v)*unit for v in t[3:7]),
                 'material':t[7]})
    rnodes = {}
    for line in res_text.splitlines():
        t = shlex.split(line)
        if not t: continue
        if t[0] == 'rnode':
            name=t[1].casefold(); xy=tuple(Fraction(v)*unit for v in t[4:6])
            if name in rnodes and rnodes[name] != xy: raise ValueError('Conflicting rnode coordinates')
            rnodes[name]=xy
        elif t[0] == 'device':
            devices.append(device_record(line,t))
    orig_dims_by_loc = {}
    for od in original_devices:
        if 'dims_um' not in od:
            continue
        okey = (od['model'], od['locator_um'])
        if okey in orig_dims_by_loc and orig_dims_by_loc[okey] != od['dims_um']:
            orig_dims_by_loc[okey] = 'invalid'
        else:
            orig_dims_by_loc[okey] = od['dims_um']
    for d in devices:
        okey = (d['model'], d['locator_um'])
        if okey in orig_dims_by_loc:
            if 'dims_um' not in d:
                d['dims_um'] = orig_dims_by_loc[okey]
            elif d['dims_um'] != orig_dims_by_loc[okey]:
                d['dims_um'] = 'invalid'
    locators={(d['model'],d['locator_um']) for d in devices}
    devices.extend(d for d in original_devices if (d['model'],d['locator_um']) not in locators)
    return {'unit_um':unit, 'nodes':nodes, 'rnodes':rnodes, 'ports':ports, 'devices':devices}


class _MissingEMConductor(ValueError):
    """The requested layer and net have no conductor at the extraction coordinate."""


def exact_em_landing(conn, layer, xy_um, *, net_id=None, tolerance_um=0.01):
    """Unique same-layer containment, then at most 0.01 um boundary snapping.

    No cross-layer fallback or nearest-wire search. A tolerance hit is accepted
    only if every matching rectangle belongs to the same conductor component.
    """
    from fractions import Fraction
    # GDS REAL8 encodes decimal DBU approximately; reconstruct its shortest
    # round-trip decimal before exact Magic-grid conversion (no wire snapping).
    unit=Fraction(str(float(conn.geometry.unit_um))); x,y=[Fraction(v)/unit for v in xy_um]
    tolerance=Fraction(str(tolerance_um))/unit
    for delta in (0, tolerance):
        found={}
        for box,(node,polygon) in conn.index[layer].query((x-delta,y-delta,x+delta,y+delta)):
            if polygon is not None:
                from analog_env.gds_exact_polygons import contains
                if contains(polygon,x,y) and (net_id is None or conn.net(node)==net_id):
                    found.setdefault(node,[]).append((x,y))
                continue
            if net_id is not None and conn.net(node)!=net_id: continue
            sx,sy=max(box[0],min(box[2],x)),max(box[1],min(box[3],y))
            if abs(sx-x)<=delta and abs(sy-y)<=delta:
                found.setdefault(node,[]).append((sx,sy))
        if found:
            if len(found)!=1: raise ValueError('Ambiguous same-layer terminal landing')
            node=next(iter(found)); points=set(found[node])
            if len(points)!=1: raise ValueError('Ambiguous boundary snap')
            return {'component':node, 'point_dbu':next(iter(points)), 'layer':layer,
                    'net_id':conn.net(node), 'snapped':bool(delta)}
    raise _MissingEMConductor('No '+layer+' conductor at exact extraction terminal '+str(tuple(map(float,xy_um))))


def _resolve_via_port_layer(layout, top, layer_numbers, port_name, record, via_pair):
    """Disambiguate a Magic via-tile `.ext` port strictly from its exact GDS Text label layer.

    Checks only the two adjacent SKY130 conductors in `via_pair` across official
    label/pin/drawing text datatypes `(5, 16, 20)`. Fails closed unless the GDS
    text label uniquely identifies one of the two connected metal layers at the
    port coordinate/box.
    """
    dbu = float(layout.dbu)
    px = round(float(record['xy'][0]) / dbu)
    py = round(float(record['xy'][1]) / dbu)
    box = record.get('box')
    if box is not None and len(box) == 4:
        bx0 = min(round(float(box[0]) / dbu), round(float(box[2]) / dbu))
        by0 = min(round(float(box[1]) / dbu), round(float(box[3]) / dbu))
        bx1 = max(round(float(box[0]) / dbu), round(float(box[2]) / dbu))
        by1 = max(round(float(box[1]) / dbu), round(float(box[3]) / dbu))
    else:
        bx0 = bx1 = px
        by0 = by1 = py
    target_name = str(port_name).casefold()
    matched = []
    for cand in via_pair:
        lnum = layer_numbers.get(cand)
        if lnum is None:
            continue
        found_cand = False
        for dtype in (5, 16, 20):
            lidx = layout.find_layer(lnum, dtype)
            if lidx is None or lidx < 0:
                continue
            it = top.begin_shapes_rec(lidx)
            while not it.at_end():
                sh = it.shape()
                if sh.is_text():
                    txt = sh.text.transformed(it.trans())
                    if txt.string.strip().casefold() == target_name:
                        if (bx0 - 1 <= txt.x <= bx1 + 1) and (by0 - 1 <= txt.y <= by1 + 1):
                            found_cand = True
                            break
                it.next()
            if found_cand:
                break
        if found_cand:
            matched.append(cand)
    if len(matched) == 1:
        return matched[0]
    if len(matched) > 1:
        raise ValueError('Ambiguous extraction port via layer')
    raise ValueError('Unsupported extraction port layer')


def _em_port_shapes(gds, parsed, conn, *, top_cell=None):
    """Tie actual original drawing shapes bearing extraction/GDS port labels.

    The frozen GDS files have no pin-purpose polygons. Their label-bearing
    drawing polygons supply the boundary extent; connected distant wiring is
    NOT collapsed into that port. Preserve nonrectangular polygon geometry.
    """
    import klayout.db as k
    from beyonddrc_stage2.uncertainty_common import select_gds_top_cell
    layout=k.Layout(); layout.read(str(gds))
    top=select_gds_top_cell(layout, top_cell, error_msg='Unique GDS top required')
    layer_numbers={'li1':67,'met1':68,'met2':69,'met3':70,'met4':71,'met5':72}
    result={}
    for name,records in parsed['ports'].items():
        result[name]=[]
        resolved_by_key={}
        for record in records:
            material = record['material']
            layer=MAGIC_EM_LAYERS.get(material)
            if layer is None and material in MAGIC_EM_VIA_PORT_LAYERS:
                layer = _resolve_via_port_layer(
                    layout, top, layer_numbers, name, record, MAGIC_EM_VIA_PORT_LAYERS[material],
                )
                record['resolved_layer'] = layer
                resolved_by_key.setdefault((material, record['xy']), set()).add(layer)
            if layer not in layer_numbers: raise ValueError('Unsupported extraction port layer')
            landing=exact_em_landing(conn,layer,record['xy'],tolerance_um=0)
            point=k.Point(round(float(record['xy'][0])/layout.dbu),round(float(record['xy'][1])/layout.dbu))
            polygons=k.Region(top.begin_shapes_rec(layout.layer(layer_numbers[layer],20)))
            shapes=[p for p in polygons.each() if p.inside(point)]
            if not shapes: raise ValueError('Port has no exact GDS drawing shape')
            boxes=[]
            for shape in shapes:
                for part in shape.decompose_trapezoids():
                    if not part.is_box(): raise ValueError('Oblique port shape unsupported')
                    b=part.bbox();boxes.append(tuple(v for v in (b.left,b.bottom,b.right,b.top)))
            # KLayout and our GDS reader use the same original DBU.
            if abs(layout.dbu-float(conn.geometry.unit_um))>1e-15: raise ValueError('GDS DBU mismatch')
            result[name].append({**landing,'boxes':boxes})
        node_rec = parsed.get('nodes', {}).get(name)
        if node_rec is not None and node_rec.get('material') in MAGIC_EM_VIA_PORT_LAYERS:
            matched_layers = resolved_by_key.get((node_rec['material'], node_rec['xy']))
            if matched_layers:
                if len(matched_layers) != 1:
                    raise ValueError('Ambiguous extraction port via layer')
                node_rec['resolved_layer'] = next(iter(matched_layers))
    return result


def extracted_em_connectivity(gds_path, *, top_cell=None):
    """Respect the insulating MiM dielectric; top electrodes are device boundaries.

    Capm/cap2m replace the lower side of the corresponding contact, not the
    underlying routing metal. Electrode interiors are equipotential lumped
    device boundaries, with the official mimcc/mim2cc contact resistance.
    """
    import klayout.db as k
    from beyonddrc_stage2.gds_connectivity import DisjointSet
    from beyonddrc_stage2.uncertainty_common import select_gds_top_cell
    geom = read_gds(gds_path, top_cell=top_cell)
    layout = k.Layout(); layout.read(str(gds_path))
    top = select_gds_top_cell(layout, top_cell, error_msg='Unique GDS top required')
    def rectangles(number, datatype):
        region = k.Region(top.begin_shapes_rec(layout.layer(number, datatype))).merged()
        output = []
        for polygon in region.each():
            boxes = []
            for part in polygon.decompose_trapezoids():
                if not part.is_box(): raise ValueError('Oblique physical device boundary')
                b = part.bbox(); boxes.append((b.left,b.bottom,b.right,b.top))
            output.append(boxes)
        return output
    electrodes = []; special = []
    for number, layer, cut, upper, resistance in (
            (89,'mim1','via3','met4',4.5),(97,'mim2','via4','met5',3.41)):
        parts = rectangles(number,44)
        original = geom.layers.get(cut,[]); retained = []
        for box in original:
            x,y=(box[0]+box[2])/2,(box[1]+box[3])/2
            hits=[i for i,bs in enumerate(parts) if any(_point_in_box(x,y,b) for b in bs)]
            if len(hits)>1: raise ValueError('Ambiguous MiM electrode contact')
            if hits: special.append((layer,hits[0],cut,upper,resistance,box))
            else: retained.append(box)
        geom.layers[cut]=retained
        electrodes.extend((layer,i,boxes) for i,boxes in enumerate(parts))
    geom.layers['hvi']=[b for boxes in rectangles(75,20) for b in boxes]
    from beyonddrc_stage2.gds_connectivity import difference
    # tap purpose marks a material region of active diffusion. Some GDS
    # exporters draw both purposes; this is one conductor/contact, not two
    # parallel resistors. Tap semantics take precedence in that exact overlap.
    geom.layers['diff']=difference(geom.layers.get('diff',[]),geom.layers.get('tap',[]))
    conn=Connectivity(geom); old_count=len(conn.nodes); ids={}
    for layer,i,boxes in electrodes:
        n=len(conn.nodes); ids[layer,i]=n
        conn.nodes.append((layer,boxes)); conn.parts.setdefault(layer,[]).append(n)
    old_ds=conn.ds; conn.ds=DisjointSet(len(conn.nodes))
    for n in range(old_count): conn.ds.join(n,old_ds.root(n))
    for layer in ('mim1','mim2'):
        conn.index[layer]=SpatialIndex([(b,(n,None)) for n in conn.parts.get(layer,[]) for b in conn.nodes[n][1]])
    conn.em_special_vias=[]
    for layer,i,cut,upper,resistance,box in special:
        n=ids[layer,i]; hits=conn.hits(upper,[box])
        if len(hits)!=1: raise ValueError('MiM cut lacks unique upper metal')
        conn.ds.join(n,hits[0])
        conn.em_special_vias.append((cut,n,hits[0],(box[0]+box[2])/2,(box[1]+box[3])/2,resistance))
    labels=defaultdict(set)
    for n,names in conn.net_labels.items(): labels[conn.net(n)].update(names)
    conn.net_labels=labels
    conn.power={conn.net(n) for n in conn.power}
    conn.ground={conn.net(n) for n in conn.ground}
    if conn.power & conn.ground:
        raise ValueError('Conflicting power and ground labels on one connected net')
    conn.mim_top_electrode_aware=True
    conn.em_material={}
    from beyonddrc_stage2.gds_connectivity import difference, intersection
    for n,(layer,boxes) in enumerate(conn.nodes):
        if layer=='poly': conn.em_material[n]='poly'
        elif layer in ('diff','tap'):
            candidates=[material for mask,material in (('nsdm','ndiff'),('psdm','pdiff'))
                        if not difference(boxes,conn.layers.get(mask,[]))]
            if len(candidates)!=1:
                conn.em_material[n]=None; continue
            material=candidates[0]
            hvi=geom.layers['hvi']
            if any(intersection(a,b) for a in boxes for b in hvi):
                if difference(boxes,hvi): raise ValueError('Mixed HV diffusion conductor')
                material='mv'+material
            conn.em_material[n]=material
    return geom,conn


def substrate_terminal_boundaries(info, parsed, conn, nets, *, bound_sensors=(),
                                  extra_sensors=None, capacitive_only=False):
    """Bind extracted substrate currents to individual physical rail nodes.

    A body rnode can lie under a channel, outside every same-net conductor.
    In that case retain its *actual RCX resistors* up to the first physical
    conductor boundary. Never relocate it by distance or spread it over a rail.
    Each boundary uses its own native voltage and injects at its own coordinate.
    """
    resistors=[r for r in info['resistors'] if not capacitive_only and r['name'].lower().startswith(('r_sub_tap_','r_sub_mut_'))]
    bodies={d['name'].lower()+':4':d['nodes'][3].lower() for d in info['devices']
            if not capacitive_only and 'fet' in d['model'].lower() and len(d['nodes'])==4 and d['nodes'][3].lower().endswith('__bint')}
    resistor_bodies={}
    for device in (() if capacitive_only else info['devices']):
        sensor=device['name'].lower()+':3'
        if len(device['nodes'])!=3 or sensor in bound_sensors: continue
        a,b,body=[n.lower() for n in device['nodes']]
        # Magic rsubckt records are body, recognition node, end1, end2.
        # Exact extracted terminal identity establishes the third-pin role;
        # neither pin count alone nor a model-name guess can classify a BJT.
        records=[r for r in parsed.get('devices',[]) if r['kind']=='rsubckt'
                 and r['model']==device['model'].lower() and len(r['terminals'])==4
                 and r['terminals'][0]==body and set(r['terminals'][2:])=={a,b}]
        if records:resistor_bodies[sensor]=body
    bodies.update(resistor_bodies)
    bodies.update(extra_sensors or {})
    internal=set(bodies.values()); bindings={}; destinations={}; unbound={}
    rail_nodes={r[k].lower() for r in resistors for k in ('n1','n2')}-internal
    adjacent=defaultdict(list)
    for resistor in info['resistors']:
        if resistor in resistors: continue
        a,b=(resistor[k].lower() for k in ('n1','n2'))
        if base_net_name(a).lower()!=base_net_name(b).lower(): continue
        adjacent[a].append(resistor);adjacent[b].append(resistor)
    pending=list(sorted(rail_nodes|set(resistor_bodies.values())|set((extra_sensors or {}).values())));visited=set();extended=set()
    while pending:
        original=pending.pop()
        if original in visited: continue
        visited.add(original)
        net=base_net_name(original).lower(); net_id=nets.get(net)
        record=parsed['nodes'].get(original,{})
        xy=parsed['rnodes'].get(original,record.get('xy'));hit=None
        if capacitive_only and original not in bodies.values():
            try:hit=parasitic_cap_landing(original,parsed,conn,nets)
            except ValueError:pass
        if not capacitive_only and xy is not None and net_id is not None and original not in bodies.values():
            # A substrate terminal on tap has explicit material semantics.
            # Otherwise require a unique local conductor, never arbitrary
            # selection among vertically overlapping same-net metal layers.
            try: hit=exact_em_landing(conn,'tap',xy,net_id=net_id,tolerance_um=0)
            except ValueError: pass
            if hit is None:
                candidates=[]
                for layer in SKY130_SHEET_OHM:
                    try:candidates.append(exact_em_landing(conn,layer,xy,net_id=net_id,tolerance_um=0))
                    except ValueError:pass
                explicit_material=record.get('material')
                layer=MAGIC_EM_LAYERS.get(explicit_material)
                if layer is None and explicit_material in MAGIC_EM_VIA_PORT_LAYERS:
                    cand = record.get('resolved_layer')
                    if cand in MAGIC_EM_VIA_PORT_LAYERS[explicit_material]:
                        layer = cand
                if layer:candidates=[h for h in candidates if h['layer']==layer]
                # A silicon substrate node with no explicit .ext material, no local tap/diff/poly,
                # and no local li1/met1 cannot physically contact overhead met2..met5 across dielectric.
                # Keep this physical classification strictly independent of BFS traversal order.
                if (not explicit_material and candidates
                        and all(h['layer'] not in ('tap', 'diff', 'poly', 'li1', 'met1') for h in candidates)):
                    has_feol=False
                    for feol_layer in ('diff', 'poly'):
                        try:
                            exact_em_landing(conn,feol_layer,xy,net_id=net_id,tolerance_um=0)
                            has_feol=True
                            break
                        except ValueError:
                            pass
                    if has_feol:
                        # Non-seed interior nodes with local FEOL (diff/poly) + overhead met2..met5
                        # are strictly ambiguous. Original substrate rail_nodes seeds (e.g. under-gate
                        # body rnodes of rail-tied MOSCAPs/dummies on adb02/adb41) may legitimately lie
                        # directly under same-net poly/diff + overhead routing and must follow extracted
                        # body resistors to real tap landings (never landing on upper metal, and still
                        # failing closed via post-BFS reachability if no real tap landing is reached).
                        if original not in rail_nodes:
                            unbound[original]='Ambiguous local substrate conductor layer'
                            continue
                        candidates=[]
                    else:
                        candidates=[]
                if len(candidates)==1:hit=candidates[0]
                elif candidates and original not in rail_nodes:
                    # When multiple local substrate conductor layers (li1, met1, met2, ...)
                    # form a stacked same-net power rail connected by real vias/mcon,
                    # deterministically select the lowest conductor layer (li1 < met1 < met2 < ...).
                    _stack_order={'li1':0,'met1':1,'met2':2,'met3':3,'met4':4,'met5':5}
                    _ordered=sorted(candidates,key=lambda h:_stack_order.get(h['layer'],99))
                    _can_resolve=(
                        not explicit_material
                        and all(h['layer'] in _stack_order for h in _ordered)
                        and len({h['layer'] for h in _ordered})==len(_ordered)
                        and all(h.get('net_id')==net_id for h in _ordered)
                        and hasattr(conn,'layers') and hasattr(conn,'hits')
                    )
                    if _can_resolve:
                        _stack_cut={('li1','met1'):'mcon',('met1','met2'):'via',
                                    ('met2','met3'):'via2',('met3','met4'):'via3',('met4','met5'):'via4'}
                        _by_layer={h['layer']:h for h in _ordered}
                        _linked=True
                        for _lo,_hi in zip(_ordered,_ordered[1:]):
                            _cut=_stack_cut.get((_lo['layer'],_hi['layer']))
                            if _cut is None:
                                _linked=False;break
                            _lo_c,_hi_c=_lo['component'],_hi['component']
                            if not any(_lo_c in conn.hits(_lo['layer'],[box]) and _hi_c in conn.hits(_hi['layer'],[box])
                                       for box in conn.layers.get(_cut,())):
                                _linked=False;break
                        if _linked:
                            hit=_ordered[0]
                    if hit is None:
                        unbound[original]='Ambiguous local substrate conductor layer'
                        continue
                # An original substrate rail end may lie under unrelated
                # overlapping levels of its own net. Its extracted body
                # resistors, not a chosen metal layer, resolve the landing.
        if hit is not None:
            key='substrate:'+original
            bindings[key]={**hit,'net':net,'contact_id':key,'original_node':original,
                           'boundary_kind':'substrate_local_rail_node'}
            destinations[original]=[key]
            continue
        # Hash-bound RCX topology, not geometric proximity, defines a body
        # rnode's connection to the real tap. Stop at physical boundaries so
        # GDS sheet/contact conductances are not counted twice.
        links=adjacent.get(original,[])
        if not links:
            unbound[original]='No local conductor or extracted resistor path'
            continue
        internal.add(original)
        for resistor in links:
            key=resistor['name'].lower()
            if key not in extended:resistors.append(resistor);extended.add(key)
            pending.extend(resistor[k].lower() for k in ('n1','n2') if resistor[k].lower()!=original)
    # Fail closed on any dead-end or cyclic RCX component that never reaches a real physical landing.
    graph_adj=defaultdict(set)
    for resistor in resistors:
        a,b=(resistor[k].lower() for k in ('n1','n2'))
        graph_adj[a].add(b);graph_adj[b].add(a)
    reachable=set(destinations.keys())
    stack=list(reachable)
    while stack:
        cur=stack.pop()
        for nxt in graph_adj.get(cur,()):
            if nxt not in reachable:
                reachable.add(nxt);stack.append(nxt)
    seeds=sorted(rail_nodes|set(resistor_bodies.values())|set((extra_sensors or {}).values()))
    for seed in seeds:
        if seed in reachable or seed in unbound: continue
        comp=set(); cstack=[seed]
        while cstack:
            cur=cstack.pop()
            if cur in comp: continue
            comp.add(cur); cstack.extend(graph_adj.get(cur,()))
        if not any(node in unbound for node in comp):
            unbound[seed]='No local conductor or extracted resistor path'
    return {'resistors':resistors,'body_sensors':bodies,'internal_nodes':sorted(internal),
            'rail_destinations':destinations,'bindings':bindings,'unbound':unbound,
            'extended_resistors':sorted(extended),
            'method':'extracted substrate/RCX network to individual exact local conductor boundaries; no rail-wide distribution'}


def bjt_terminal_landing(device, terminal, parsed, conn, gds, net_id, *, top_cell=None):
    """Magic msubckt B,E,C recognition -> SPICE C,B,E physical contacts."""
    import klayout.db as k
    from beyonddrc_stage2.uncertainty_common import select_gds_top_cell
    if terminal not in (1,2,3):raise ValueError('Unsupported BJT terminal arity')
    model=device['model'].lower(); pnp='__pnp_' in model
    records=[r for r in parsed['devices'] if r['model']==model and
             r['terminals'][1:]==[device['nodes'][i].lower() for i in (1,2,0)]]
    if len(records)!=1: raise ValueError('BJT has no unique extraction recognition')
    layout=k.Layout();layout.read(str(gds))
    top=select_gds_top_cell(layout, top_cell, error_msg='Unique GDS top required')
    unit=layout.dbu
    point=k.Point(*(round(float(v)/unit) for v in records[0]['locator_um'][:2]))
    recognition=[p for p in k.Region(top.begin_shapes_rec(layout.layer(82,44 if pnp else 20))).merged().each() if p.inside(point)]
    if len(recognition)!=1:raise ValueError('BJT recognition island missing/ambiguous')
    rec_reg=k.Region(recognition[0])
    target='diff' if terminal==3 else 'tap'
    material=('pdiff' if pnp else 'ndiff') if terminal in (1,3) else ('ndiff' if pnp else 'pdiff')
    candidates=[]
    collector_meta=[]
    for n in conn.parts.get(target,[]):
        if conn.em_material.get(n)!=material or (net_id is not None and conn.net(n)!=net_id): continue
        region=k.Region()
        for box in conn.nodes[n][1]:region.insert(k.Box(*box))
        if terminal==1:
            # Collector contact is the guard ring enclosing this recognition
            # island, not a remote rail rnode or the transistor's well corner.
            enclosing_holes=[
                hole for poly in region.merged().each() for i in range(poly.holes())
                for hole in (k.Polygon(list(poly.each_point_hole(i))),)
                if hole.inside(point)
            ]
            if enclosing_holes:
                min_hole_area=min(hole.area() for hole in enclosing_holes)
                touches_rec=not region.interacting(rec_reg).is_empty()
                candidates.append(n)
                collector_meta.append((n, touches_rec, min_hole_area))
        else:
            if (region-rec_reg).is_empty():
                candidates.append(n)
    if terminal==1 and len(candidates)>1:
        # Disambiguate an individual BJT collector ring nested inside an outer array
        # guard ring on the same net: prefer components intersecting/adjacent to
        # recognition[0], then strictly unique smallest-area enclosing hole.
        touching=[row for row in collector_meta if row[1]]
        pool=touching if touching else collector_meta
        if len(pool)==1:
            candidates=[pool[0][0]]
        else:
            pool_sorted=sorted(pool,key=lambda row:row[2])
            if pool_sorted[0][2]<pool_sorted[1][2]:
                candidates=[pool_sorted[0][0]]
    if len(candidates)!=1:raise ValueError('BJT terminal contact missing/ambiguous: '+str(terminal))
    n=candidates[0];points=[]
    for box in conn.layers.get('licon',[]):
        x,y=(box[0]+box[2])/2,(box[1]+box[3])/2
        if any(_point_in_box(x,y,b) for b in conn.nodes[n][1]):points.append((x,y))
    if not points:raise ValueError('BJT terminal lacks physical contact cuts')
    return {'component':n,'point_dbu':points[0],'distributed_points':sorted(set(points)),
            'layer':target,'net_id':conn.net(n),'snapped':False,
            'association':'exact Magic B/E/C recognition; equal current per terminal licon cut'}


def parasitic_cap_landing(original, parsed, conn, nets, same_node=None):
    """Exact material records first; layerless rnodes carry bounded ambiguity.

    A local stack requires a real cut containing the coordinate between every
    adjacent conductor. Same-net connectivity elsewhere is insufficient.
    """
    key=original.casefold();net=base_net_name(original).casefold()
    if (same_node or {}).get(key) is not None:return dict(same_node[key])
    if net not in nets:raise ValueError('Parasitic C endpoint has no verified net identity')
    records=([parsed['nodes'][key]] if key in parsed['nodes'] else parsed['ports'].get(key,[]))
    if records:
        record=records[0];material=record['material'];layer=MAGIC_EM_LAYERS.get(material)
        if layer is None and material in MAGIC_EM_VIA_PORT_LAYERS:
            via_pair = MAGIC_EM_VIA_PORT_LAYERS[material]
            cand = record.get('resolved_layer')
            if cand is None:
                matching_ports = [
                    p for p in parsed.get('ports', {}).get(key, ())
                    if p.get('material') == material and p.get('xy') == record.get('xy')
                ]
                if matching_ports and all(p.get('resolved_layer') in via_pair for p in matching_ports):
                    port_layers = {p['resolved_layer'] for p in matching_ports}
                    if len(port_layers) == 1:
                        cand = next(iter(port_layers))
                    else:
                        raise ValueError('Parasitic C endpoint has ambiguous resolved via layer')
            if cand in via_pair:
                layer = cand
            elif len(via_pair) == 1 and cand is None and key in parsed['nodes'] and key not in parsed.get('ports', {}):
                # Single-conductor MiM contact tile (`mimcc` -> `met4`, `mim2cc` -> `met5`):
                # insulating MiM dielectric separates the lower routing metal, so the
                # upper routing metal is the unique routed conductor at this contact.
                layer = via_pair[0]
            elif len(via_pair) == 2 and cand is None and key in parsed['nodes'] and key not in parsed.get('ports', {}):
                # Non-port internal .ext `node` on a composite via tile: resolve strictly
                # as a cut-verified local_stack only when BOTH adjacent conductors
                # (lower, upper) AND a real physical via cut box exist at record['xy']
                # on net_id=nets[net].
                lower, upper = via_pair
                cut = next((c for lo, c, hi in STACK if lo == lower and hi == upper), None)
                if cut is not None and hasattr(conn, 'index') and hasattr(conn, 'layers'):
                    if lower in conn.index and upper in conn.index:
                        try:
                            lo_hit = exact_em_landing(conn, lower, record['xy'], net_id=nets[net], tolerance_um=0)
                            hi_hit = exact_em_landing(conn, upper, record['xy'], net_id=nets[net], tolerance_um=0)
                        except ValueError:
                            lo_hit = hi_hit = None
                        if lo_hit is not None and hi_hit is not None and lo_hit['point_dbu'] == hi_hit['point_dbu']:
                            if not hasattr(conn, 'em_cut_indexes'):
                                conn.em_cut_indexes = {
                                    l: SpatialIndex([(box, None) for box in conn.layers.get(l, [])])
                                    for l in ('licon', 'mcon', 'via', 'via2', 'via3', 'via4')
                                }
                            x, y = lo_hit['point_dbu']
                            cut_boxes = [
                                box for box, _ in conn.em_cut_indexes[cut].query((x, y, x, y))
                                if _point_in_box(x, y, box)
                            ]
                            if cut_boxes:
                                hits = [lo_hit, hi_hit]
                                stack_key = net + ':' + ','.join(str(h['component']) for h in hits) + ':' + str((x, y))
                                return {
                                    **lo_hit,
                                    'c_binding_class': 'local_stack',
                                    'c_material_association': 'cut-verified internal via node local_stack',
                                    'c_ambiguity': {
                                        'kind': 'local_stack',
                                        'key': stack_key,
                                        'landings': hits,
                                        'cut_layers': [cut],
                                    },
                                }
        if layer is None:raise ValueError('Parasitic C endpoint has unsupported exact material')
        association='exact extraction material'
        try:hit=exact_em_landing(conn,layer,record['xy'],net_id=nets[net],tolerance_um=0)
        except ValueError:
            # pc/xpc is Magic's poly CONTACT material. A resistor recognition
            # mask can remove its poly end from the routed conductor graph.
            # Only an explicitly recognized rsubckt endpoint can use LI at
            # that SAME coordinate and net, matching resistor-pin binding.
            if record['material'] not in ('pc','xpc') or not any(
                    d['kind']=='rsubckt' and key in d['terminals'][2:] for d in parsed['devices']):raise
            hit=exact_em_landing(conn,'li1',record['xy'],net_id=nets[net],tolerance_um=0)
            association='exact pc/xpc resistor contact; routed poly excluded by device recognition'
        return {**hit,'c_binding_class':'ext_node' if key in parsed['nodes'] else 'ext_port',
                'c_material_association':association}
    xy=parsed['rnodes'].get(key)
    if xy is None:raise ValueError('Parasitic C endpoint lacks extraction location')
    layers=('diff','tap','poly','li1','met1','met2','met3','mim1','met4','mim2','met5')
    hits=[]
    for layer in layers:
        if layer not in conn.index:continue
        try:hits.append(exact_em_landing(conn,layer,xy,net_id=nets[net],tolerance_um=0))
        except ValueError as exc:
            if 'Ambiguous' in str(exc):raise
    if not hits:raise ValueError('Parasitic C rnode has no physical conductor')
    if len(hits)==1:return {**hits[0],'c_binding_class':'unique_rnode'}
    x,y=hits[0]['point_dbu'];by_layer={h['layer']:h for h in hits}
    if not hasattr(conn,'em_cut_indexes'):
        conn.em_cut_indexes={layer:SpatialIndex([(box,None) for box in conn.layers.get(layer,[])])
                             for layer in ('licon','mcon','via','via2','via3','via4')}
    adjacent=defaultdict(set);cuts=[]
    for lower,cut,upper in (*[(l,'licon','li1') for l in ('diff','tap','poly')],*STACK):
        if lower not in by_layer or upper not in by_layer:continue
        boxes=[box for box,_ in conn.em_cut_indexes[cut].query((x,y,x,y)) if _point_in_box(x,y,box)]
        if boxes:
            adjacent[lower].add(upper);adjacent[upper].add(lower);cuts.append(cut)
    reached={hits[0]['layer']};pending=list(reached)
    while pending:
        for layer in adjacent[pending.pop()]-reached:reached.add(layer);pending.append(layer)
    kind='local_stack' if reached==set(by_layer) else 'nonlocal'
    stack_key=net+':'+','.join(str(h['component']) for h in hits)+':'+str((x,y))
    return {**hits[0],'c_binding_class':kind,'c_ambiguity':{
        'kind':kind,'key':stack_key,'landings':hits,'cut_layers':sorted(set(cuts))}}


def _split_resistor_head(device, xy, parsed, conn, net_id, unit):
    """Resolve a body-internal Magic rnode to a unique contacted LI end on its net."""
    from beyonddrc_stage2.gds_connectivity import intersection
    from fractions import Fraction

    model = device['model'].casefold()
    if net_id is None or not model.startswith(('sky130_fd_pr__res_high_po_', 'sky130_fd_pr__res_xhigh_po_')):
        raise ValueError('Split resistor lacks a recognized high-poly model or endpoint net')
    for layer in ('poly', 'li1'):
        try:
            exact_em_landing(conn, layer, xy)
        except _MissingEMConductor:
            continue
        raise ValueError('Split resistor rnode already overlaps a different conductor')

    terminals = {name.casefold() for name in device['nodes'][:2]}
    records = [r for r in parsed['devices'] if r['model'] == model and terminals.issubset(r['terminals'])]
    if len(records) != 1 or len(terminals) != 2:
        raise ValueError('No unique split resistor extraction device')
    location = [v / unit for v in records[0]['locator_um'][:2]]
    rnode = [v / unit for v in xy]
    geometry = conn.geometry.layers
    bodies = [box for box in geometry.get('poly', ())
              if _point_in_box(*location, box) and _point_in_box(*rnode, box)]
    if len(bodies) != 1:
        raise ValueError('Split resistor locator and rnode do not identify a unique poly body')
    body = bodies[0]
    masks = (*geometry.get('rpm', ()), *geometry.get('urpm', ()))
    if not any(intersection(body, mask) == body for mask in masks):
        raise ValueError('Split resistor poly body lacks a covering high-resistance mask')

    heads = []
    for box, (node, polygon) in conn.index['li1'].query(body):
        overlap = intersection(body, box)
        if overlap is None or conn.net(node) != net_id:
            continue
        if polygon is not None:
            raise ValueError('Unsupported nonrectangular split resistor head')
        cuts = [cut for cut in geometry.get('licon', ()) if intersection(cut, overlap) == cut]
        if cuts:
            heads.append((node, overlap, cuts))
    if len(heads) != 1:
        raise ValueError('No unique contacted split resistor head on endpoint net')
    node, (left, bottom, right, top), cuts = heads[0]
    bx1, by1, bx2, by2 = body
    horizontal_end = bottom == by1 and top == by2 and ((left == bx1) != (right == bx2))
    vertical_end = left == bx1 and right == bx2 and ((bottom == by1) != (top == by2))
    if not (horizontal_end or vertical_end):
        raise ValueError('Contacted LI overlap does not identify an end of the resistor body')
    center = (unit * Fraction(left + right, 2), unit * Fraction(bottom + top, 2))
    hit = exact_em_landing(conn, 'li1', center, net_id=net_id, tolerance_um=0)
    if hit['component'] != node:
        raise ValueError('Split resistor center does not land on selected LI component')
    return center, {'binding_class': 'split_resistor_contact_center',
                    'extraction_rnode_um': tuple(map(float, xy)),
                    'head_center_um': tuple(map(float, center)), 'licon_count': len(cuts)}


def automatic_em_bindings(gds_path, rcx_path, ext_path, res_ext_path, *, hashes, top_cell=None):
    """Hash-verified extraction provenance and strict physical terminal binding.

    Unidentifiable terminals remain explicit errors; native capture may exempt
    only an exactly zero waveform. Instance ordering is never a locator.
    """
    from hashlib import sha256
    from fractions import Fraction
    paths={'gds':Path(gds_path),'rcx':Path(rcx_path),'ext':Path(ext_path),'res_ext':Path(res_ext_path)}
    for key,path in paths.items():
        if hashes.get(key+'_sha256') != sha256(path.read_bytes()).hexdigest():
            raise ValueError('EM extraction SHA256 mismatch: '+key)
    parsed=parse_magic_em_geometry(paths['ext'].read_text(),paths['res_ext'].read_text())
    geom,conn=extracted_em_connectivity(gds_path, top_cell=top_cell); info=parse_pex_subckt(rcx_path)
    pins=_em_port_shapes(gds_path,parsed,conn, top_cell=top_cell)
    units=Fraction(str(float(geom.unit_um)))
    nets={name:next(iter({p['net_id'] for p in records})) for name,records in pins.items()}
    if any(len({p['net_id'] for p in records})!=1 for records in pins.values()):
        raise ValueError('Physically disconnected port shapes')
    # Independent original .ext node material/coordinate anchors establish
    # net identity even for internal nets without GDS text labels.
    for name,row in parsed['nodes'].items():
        layer=MAGIC_EM_LAYERS.get(row['material'])
        if layer is None and row.get('material') in MAGIC_EM_VIA_PORT_LAYERS:
            cand = row.get('resolved_layer')
            if cand in MAGIC_EM_VIA_PORT_LAYERS[row['material']]:
                layer = cand
        if layer is None: continue
        try: hit=exact_em_landing(conn,layer,row['xy'])
        except ValueError: continue
        key=base_net_name(name).casefold()
        if key in nets and nets[key]!=hit['net_id']: raise ValueError('Extraction/GDS net identity conflict: '+key)
        nets[key]=hit['net_id']
    bindings={};unbound={};same_node={}
    def bind(identifier, original, layer, xy):
        net=base_net_name(original).casefold()
        hit=exact_em_landing(conn,layer,xy,net_id=nets.get(net))
        if net in nets and nets[net]!=hit['net_id']: raise ValueError('Terminal net mismatch')
        nets[net]=hit['net_id']
        value={**hit,'net':net,'contact_id':identifier, 'original_node':original}
        # Distinct electrical nodes sharing a cell are still separately sensed;
        # repeated observations of one extracted node sum at the same location.
        key=original.casefold()
        if key in same_node and same_node[key] is not None and same_node[key]['point_dbu']!=hit['point_dbu']:
            same_node[key]=None
        elif key not in same_node: same_node[key]=value
        bindings[identifier]=value
    for device in info['devices']:
        name,model=device['name'].casefold(),device['model'].casefold()
        mos='fet' in model; resistor='__res_' in model
        for terminal,original in enumerate(device['nodes'],1):
            identifier=name+':'+str(terminal); key=original.casefold()
            try:
                if mos:
                    layer='poly' if terminal==2 else ('diff' if terminal in (1,3) else 'tap')
                elif resistor:
                    layer='poly' if terminal<3 else 'tap'
                elif '__cap_mim_' in model:
                    raise ValueError('MiM needs extraction-equivalent physical electrode binding')
                elif '__pnp_' in model or '__npn_' in model:
                    net=base_net_name(original).lower()
                    hit=bjt_terminal_landing(device,terminal,parsed,conn,gds_path,nets.get(net),top_cell=top_cell)
                    nets[net]=hit['net_id']
                    bindings[identifier]={**hit,'net':net,'contact_id':identifier,'original_node':original}
                    continue
                else: raise ValueError('Unsupported device terminal semantics')
                xy=parsed['rnodes'].get(key)
                if xy is None and mos and terminal in (1,2,3):
                    # The net's global node anchor can be a remote port. Use
                    # the unique device recognition channel, never that anchor
                    # as a substitute for an unsplit device terminal location.
                    terminals={n.casefold() for n in device['nodes'][:3]}
                    records=[r for r in parsed['devices'] if r['model']==model
                             and terminals.issubset(set(r['terminals']))]
                    if len(records)!=1: raise ValueError('Unsplit MOS has no unique extraction device')
                    location=records[0]['locator_um'][:2]
                    if terminal==2:
                        xy=location
                    else:
                        from beyonddrc_stage2.gds_connectivity import components, intersection
                        rx,ry=[v/units for v in location];tol=Fraction('0.01')/units
                        channels=components([hit for a in geom.layers.get('diff',[]) for b in geom.layers.get('poly',[])
                                             for hit in [intersection(a,b)] if hit])
                        channels=[bs for bs in channels if any(_point_in_box(rx,ry,(b[0]-tol,b[1]-tol,b[2]+tol,b[3]+tol)) for b in bs)]
                        if len(channels)!=1: raise ValueError('Unsplit MOS channel is missing/ambiguous')
                        hits=[]
                        for n in conn.parts['diff']:
                            if conn.net(n)!=nets.get(base_net_name(original).casefold()): continue
                            for a in channels[0]:
                                for b in conn.nodes[n][1]:
                                    if _shared_seam_length_dbu(a,b)>0:
                                        hits.append((n,(max(a[0],b[0])+min(a[2],b[2]))/2,
                                                       (max(a[1],b[1])+min(a[3],b[3]))/2))
                        if len({n for n,_,_ in hits})!=1: raise ValueError('Unsplit MOS terminal side is ambiguous')
                        _,x,y=hits[0];xy=(x*units,y*units)
                if xy is None and resistor and terminal<3:
                    records=[r for r in parsed['devices'] if r['model']==model
                             and set(n.casefold() for n in device['nodes'][:2]).issubset(set(r['terminals']))]
                    if len(records)!=1: raise ValueError('Unsplit resistor has no unique extraction device')
                    from beyonddrc_stage2.gds_connectivity import components, intersection
                    rx,ry=[v/units for v in records[0]['locator_um'][:2]]
                    bodies=[bs for bs in components(geom.layers.get('poly',[]))
                            if any(_point_in_box(rx,ry,(b[0]-Fraction('0.01')/units,b[1]-Fraction('0.01')/units,
                                                       b[2]+Fraction('0.01')/units,b[3]+Fraction('0.01')/units)) for b in bs)]
                    if len(bodies)!=1: raise ValueError('No unique physical resistor body')
                    endpoint=base_net_name(original).casefold()
                    if endpoint not in nets:
                        anchor=parsed['nodes'].get(original.casefold())
                        if anchor and MAGIC_EM_LAYERS.get(anchor['material'])=='poly':
                            hit=exact_em_landing(conn,'li1',anchor['xy'])
                            # This is a net-identity anchor, not a terminal
                            # injection. Series resistor chains can label a
                            # different head on the same connected LI net.
                            nets[endpoint]=hit['net_id']
                    ends=[]
                    for n in conn.parts['li1']:
                        if conn.net(n)!=nets.get(base_net_name(original).casefold()): continue
                        overlaps=[intersection(a,b) for a in bodies[0] for b in conn.nodes[n][1]]
                        overlaps=[b for b in overlaps if b]
                        if overlaps: ends.append((n,overlaps))
                    if len(ends)!=1: raise ValueError('No unique resistor contact on endpoint net')
                    box=ends[0][1][0]; xy=((box[0]+box[2])*units/2,(box[1]+box[3])*units/2)
                    layer='li1'
                if xy is None: raise ValueError('No physical terminal coordinate in extraction')
                try: bind(identifier,original,layer,xy)
                except ValueError as poly_error:
                    # Contact material under the recognition mask can be LI at the original rnode.
                    if not resistor or terminal>=3: raise
                    try:
                        bind(identifier,original,'li1',xy)
                    except _MissingEMConductor:
                        if not isinstance(poly_error, _MissingEMConductor) or key not in parsed['rnodes']:
                            raise
                        center, proof = _split_resistor_head(
                            device, xy, parsed, conn, nets.get(base_net_name(original).casefold()), units)
                        bind(identifier,original,'li1',center)
                        bindings[identifier].update(proof)
            except ValueError as exc: unbound[identifier]=str(exc)
    # Indistinguishable parallel MiM instances have no instance locator in
    # Magic SPICE. Partition first by exact physical (w, l) dimensions when
    # present on both SPICE and .ext records so distinct-size parallel caps
    # (e.g. adb15 12.5x25 vs 25x25) bind only to matching physical plates;
    # equal-size peers still require a waveform equality guard.
    def _spice_mim_dim_key(device):
        params = device.get('params') or {}
        if params.get('__malformed__') or (set(params.get('__dup_keys__', ())) & {'w', 'l', 'm', 'mult'}):
            return 'invalid'
        for mult_key in ('m', 'mult'):
            if mult_key in params:
                try:
                    if Fraction(params[mult_key]) != 1:
                        return 'invalid'
                except (ValueError, ZeroDivisionError):
                    return 'invalid'
        has_w = 'w' in params; has_l = 'l' in params
        if not has_w and not has_l:
            return 'absent'
        if not (has_w and has_l):
            return 'invalid'
        try:
            w_val = Fraction(params['w'])
            l_val = Fraction(params['l'])
        except (ValueError, ZeroDivisionError):
            return 'invalid'
        if w_val <= 0 or l_val <= 0:
            return 'invalid'
        return tuple(sorted((w_val, l_val)))

    def _ext_mim_dim_key(record):
        if 'dims_um' not in record:
            return 'absent'
        dims = record['dims_um']
        if dims == 'invalid' or not isinstance(dims, dict) or 'w' not in dims or 'l' not in dims:
            return 'invalid'
        return tuple(sorted((dims['w'], dims['l'])))

    def _spice_mim_coord_um(device):
        params = device.get('params') or {}
        for xk, yk in (('probe_x', 'probe_y'), ('loc_x', 'loc_y'), ('x', 'y')):
            if xk in params and yk in params:
                try:
                    xv = Fraction(params[xk])
                    yv = Fraction(params[yk])
                except (ValueError, ZeroDivisionError):
                    return None
                return (xv, yv)
        return None

    def _match_mim_devices_by_ext_coord(sub_devices, sub_records, layer):
        """Return 1-to-1 [(device, record), ...] when explicit SPICE coordinates uniquely bind every MiM."""
        coords = [_spice_mim_coord_um(d) for d in sub_devices]
        if any(c is None for c in coords):
            return None
        rec_comps = []
        for r in sub_records:
            try:
                rec_comps.append(exact_em_landing(conn, layer, r['locator_um'][:2])['component'])
            except ValueError:
                rec_comps.append(None)
        tol = Fraction('0.01')
        matched = []
        used_recs = set()
        for dev, (dx, dy) in zip(sub_devices, coords):
            try:
                dev_comp = exact_em_landing(conn, layer, (dx, dy))['component']
            except ValueError:
                dev_comp = None
            hits = []
            for r_idx, r in enumerate(sub_records):
                rx, ry = r['locator_um'][:2]
                coord_close = abs(dx - rx) <= tol and abs(dy - ry) <= tol
                comp_same = dev_comp is not None and rec_comps[r_idx] is not None and dev_comp == rec_comps[r_idx]
                if coord_close or comp_same:
                    hits.append(r_idx)
            if len(hits) != 1 or hits[0] in used_recs:
                return None
            used_recs.add(hits[0])
            matched.append((dev, sub_records[hits[0]]))
        if len(used_recs) != len(sub_records):
            return None
        return matched

    cap_groups=defaultdict(list)
    base_cap_groups=defaultdict(list)
    for device in info['devices']:
        if '__cap_mim_' in device['model'].casefold():
            cap_groups[(device['model'].casefold(),tuple(n.casefold() for n in device['nodes']))].append(device)
            base_cap_groups[(device['model'].casefold(),tuple(base_net_name(n).casefold() for n in device['nodes']))].append(device)
    for (model,endpoints),devices in cap_groups.items():
        records=[r for r in parsed['devices'] if r['model']==model and tuple(r['terminals'][1:])==endpoints]
        if len(records)!=len(devices): continue
        dev_dims=[_spice_mim_dim_key(d) for d in devices]
        rec_dims=[_ext_mim_dim_key(r) for r in records]
        if 'invalid' in dev_dims or 'invalid' in rec_dims:
            continue
        if all(isinstance(k, tuple) for k in dev_dims) and all(isinstance(k, tuple) for k in rec_dims):
            dev_by_dim=defaultdict(list); rec_by_dim=defaultdict(list)
            for d,k in zip(devices,dev_dims): dev_by_dim[k].append(d)
            for r,k in zip(records,rec_dims): rec_by_dim[k].append(r)
            if set(dev_by_dim)!=set(rec_by_dim) or any(len(dev_by_dim[k])!=len(rec_by_dim[k]) for k in dev_by_dim):
                continue
            subgroups=[(dev_by_dim[k],rec_by_dim[k]) for k in sorted(dev_by_dim)]
        elif all(k == 'absent' for k in dev_dims) and all(k == 'absent' for k in rec_dims):
            subgroups=[(devices,records)]
        else:
            continue
        layer='mim2' if model.endswith('_2') else 'mim1'
        bottom='met4' if layer=='mim2' else 'met3'
        base_key=(model,tuple(base_net_name(n).casefold() for n in endpoints))
        has_parallel_peers = len(base_cap_groups[base_key]) > 1
        for sub_devices,sub_records in subgroups:
            coord_pairs = _match_mim_devices_by_ext_coord(sub_devices, sub_records, layer) if len(sub_devices) >= 2 else None
            if coord_pairs is not None:
                # Priority 1: unique 1-to-1 .ext coordinate binding (no longer exchangeable!)
                ordered_pairs = sorted(coord_pairs, key=lambda pair: pair[0]['name'])
                pair_mode = 'ext_coord'
                is_exchangeable = False
            else:
                ordered_pairs = list(zip(
                    sorted(sub_devices, key=lambda d: d['name']),
                    sorted(sub_records, key=lambda r: r['locator_um']),
                ))
                if len(sub_devices) == 1:
                    pair_mode = 'ext_coord' if has_parallel_peers else 'exact_single'
                    is_exchangeable = False
                else:
                    pair_mode = 'exchangeable_group'
                    is_exchangeable = True
            sorted_sub_devices = sorted(sub_devices, key=lambda d: d['name'])
            for device,record in ordered_pairs:
                try:
                    xy=record['locator_um'][:2]
                    top=exact_em_landing(conn,layer,xy)
                    boxes=conn.nodes[top['component']][1]
                    for terminal,physical_layer in ((1,layer),(2,bottom)):
                        identifier=device['name'].casefold()+':'+str(terminal)
                        bind(identifier,device['nodes'][terminal-1],physical_layer,xy)
                        # The top capacitor material is the lumped device electrode.
                        # Bottom routing metal keeps its finite sheet resistance;
                        # inject at the exact extraction device coordinate, never
                        # short all met3/met4 underneath the capacitor.
                        if physical_layer==layer: bindings[identifier]['electrode_boxes']=boxes
                        bindings[identifier]['mim_binding']=pair_mode
                        bindings[identifier]['exchangeable_sensors']=(
                            [d['name'].casefold()+':'+str(terminal) for d in sorted_sub_devices]
                            if is_exchangeable else [identifier]
                        )
                        unbound.pop(identifier,None)
                except ValueError as exc:
                    for terminal in (1,2): unbound[device['name'].casefold()+':'+str(terminal)]=str(exc)
    substrate=substrate_terminal_boundaries(info,parsed,conn,nets,bound_sensors=bindings)
    cap_unlocated={};cap_counts=defaultdict(int)
    for line in logical_spice_lines(paths['rcx'].read_text()):
        t=line.split()
        if not t[0].lower().startswith('c'): continue
        for terminal,original in enumerate(t[1:3],1):
            identifier=t[0].casefold()+':'+str(terminal)
            try:
                hit=parasitic_cap_landing(original,parsed,conn,nets,same_node)
                bindings[identifier]={**hit,'net':base_net_name(original).casefold(),
                                      'contact_id':identifier,'original_node':original,
                                      'is_parasitic_cap':True}
                cap_counts[hit.get('c_binding_class','same_node')]+=1
            except ValueError as exc:
                unbound[identifier]=str(exc)
                if str(exc)=='Parasitic C rnode has no physical conductor' or original.casefold() in substrate['internal_nodes']:
                    cap_unlocated[identifier]=original.casefold()
    # The same hash-bound resistor traversal handles zero-hit capacitive body
    # nodes. Only components with a real physical frontier join the substrate
    # solve; isolated capacitance nodes remain individually fail-closed.
    inherited={k:n for k,n in cap_unlocated.items() if n in substrate['internal_nodes']}
    substrate['body_sensors'].update(inherited)
    extra={k:n for k,n in cap_unlocated.items() if k not in inherited}
    cap_network=substrate_terminal_boundaries(info,parsed,conn,nets,extra_sensors=extra,capacitive_only=True)
    adjacency=defaultdict(set)
    for r in cap_network['resistors']:
        a,b=r['n1'].lower(),r['n2'].lower();adjacency[a].add(b);adjacency[b].add(a)
    accepted=set();visited=set()
    for seed in extra.values():
        if seed in visited:continue
        component={seed};pending=[seed]
        while pending:
            for n in adjacency[pending.pop()]-component:component.add(n);pending.append(n)
        visited.update(component)
        if component.intersection(cap_network['rail_destinations']) and not component.intersection(cap_network['unbound']):
            accepted.update(component)
    routed={k:n for k,n in extra.items() if n in accepted}
    substrate['body_sensors'].update(routed)
    existing={r['name'].casefold() for r in substrate['resistors']}
    substrate['resistors'].extend(r for r in cap_network['resistors']
        if r['n1'].lower() in accepted and r['name'].casefold() not in existing)
    substrate['internal_nodes']=sorted(set(substrate['internal_nodes'])|set(cap_network['internal_nodes']).intersection(accepted))
    for n,destinations in cap_network['rail_destinations'].items():
        if n not in accepted:continue
        substrate['rail_destinations'].setdefault(n,destinations)
        for key in destinations:substrate['bindings'].setdefault(key,cap_network['bindings'][key])
    for n in substrate['internal_nodes']:substrate['rail_destinations'].pop(n,None)
    live={key for values in substrate['rail_destinations'].values() for key in values}
    substrate['bindings']={k:v for k,v in substrate['bindings'].items() if k in live}
    substrate['extended_resistors']=sorted(set(substrate['extended_resistors'])|
        {r['name'].casefold() for r in cap_network['resistors'] if r['n1'].lower() in accepted})
    for identifier in {*inherited,*routed}:unbound.pop(identifier,None)
    cap_counts['rcx_path']=len(inherited)+len(routed)
    cap_counts['unbound']=sum(key.startswith('c') for key in unbound)
    rail_nodes={r[k].lower() for r in substrate['resistors'] for k in ('n1','n2')}-set(substrate['internal_nodes'])
    if substrate['resistors'] and rail_nodes==set(substrate['rail_destinations']):
        for sensor in substrate['body_sensors']:unbound.pop(sensor,None)
    return {'bindings':bindings,'substrate':substrate,'unbound':unbound,'net_ids':nets,'ports':pins,
            'parasitic_c_binding_counts':dict(cap_counts),
            'precomputed':(geom,conn),'magic_unit_um':float(parsed['unit_um']),
            'provenance':{**hashes,'paths':{k:str(v) for k,v in paths.items()},
                          'techfile':SKY130_TECHFILE,'status':'verified'}, 'parsed':parsed}


def public_em_data(value):
    """Omit process-local matrices/LU objects/locks from serialized EM evidence."""
    if isinstance(value,dict):
        return {k:public_em_data(v) for k,v in value.items() if k not in ('_lu_cache', '_lock')}
    if isinstance(value,(list,tuple)):return [public_em_data(v) for v in value]
    return value


def _gds_array_geometry(edges, fem_elements, index, cache):
    """Cache physical limits and gather indices, never waveform-dependent data."""
    import numpy as np
    signature=(tuple((e['layer'],e.get('width_um'),e.get('cuts'),e.get('axis'),e.get('dir'),
                      tuple(e['u_cell_um']) if e.get('u_cell_um') is not None else None,
                      tuple(e['v_cell_um']) if e.get('v_cell_um') is not None else None,
                      bool(e.get('u_tied',False)),bool(e.get('v_tied',False))) for e in edges),
               tuple((tuple(e['nodes']),tuple(map(tuple,e['grad_per_um'])),e['sheet_ohm'],e['layer']) for e in fem_elements))
    if cache.get('geometry_signature')==signature:return cache['arrays']
    selected=[i for i,e in enumerate(edges) if not e.get('fem_stiffness')]
    dc=[];rms=[]
    cell_sides=defaultdict(lambda: {'neg_x':[],'pos_x':[],'neg_y':[],'pos_y':[],'size':None,'tied':False})
    for sel_pos,i in enumerate(selected):
        edge=edges[i];layer=edge['layer']
        if layer in SKY130_LEF_EM_METAL_MA_PER_UM:
            width=edge['width_um']
            if not math.isfinite(width) or width<=0:raise ValueError('invalid_metal_width')
            dc_ma=SKY130_LEF_EM_METAL_MA_PER_UM[layer]*width
            rms_ma=SKY130_LEF_EM_RMS_METAL_MA_PER_UM[layer]*width
            if not (math.isfinite(dc_ma) and math.isfinite(rms_ma)):raise ValueError('invalid_metal_width')
            dc.append(dc_ma)
            rms.append(rms_ma)
            axis=edge.get('axis')
            if isinstance(axis,str) and axis.lower() in ('x','y'):
                ax=axis.lower()
                raw_dir=edge.get('dir',1)
                direction=1 if raw_dir>=0 else -1
                u_key=(edge['u'],layer);v_key=(edge['v'],layer)
                u_rec=cell_sides[u_key];v_rec=cell_sides[v_key]
                if edge.get('u_tied'):u_rec['tied']=True
                if edge.get('v_tied'):v_rec['tied']=True
                if edge.get('u_cell_um') is not None and u_rec['size'] is None:
                    u_rec['size']=(float(edge['u_cell_um'][0]),float(edge['u_cell_um'][1]))
                if edge.get('v_cell_um') is not None and v_rec['size'] is None:
                    v_rec['size']=(float(edge['v_cell_um'][0]),float(edge['v_cell_um'][1]))
                # direction=+1 means u -> v along +axis: edge sits on +side of u and -side of v.
                # Signed +axis current is direction * (V_u - V_v) / r_ohm = direction * currents[sel_pos].
                u_side=('pos_' if direction>0 else 'neg_')+ax
                v_side=('neg_' if direction>0 else 'pos_')+ax
                u_rec[u_side].append((sel_pos,direction,width))
                v_rec[v_side].append((sel_pos,direction,width))
        elif layer in SKY130_LEF_EM_VIA_MA and edge.get('cuts',1)==1:
            dc.append(SKY130_LEF_EM_VIA_MA[layer]);rms.append(np.nan)
        elif layer in ('li1','poly','diff','tap','licon','mim1','mim2'):
            dc.append(np.nan);rms.append(np.nan)
        else:raise ValueError('unsupported_layer_or_unresolved_via_array')
    man_cells=[];man_row=[];man_comp=[];man_edge=[];man_weight=[]
    for (node,layer) in sorted(cell_sides,key=lambda k:(index[k[0]],k[1])):
        rec=cell_sides[node,layer]
        if rec['tied']:continue
        x_sides=[(lbl,s) for lbl,s in (('W',rec['neg_x']),('E',rec['pos_x'])) if s]
        y_sides=[(lbl,s) for lbl,s in (('S',rec['neg_y']),('N',rec['pos_y'])) if s]
        if not (x_sides and y_sides):continue
        cell_size=rec['size']
        cell_dx=cell_size[0] if (cell_size is not None and cell_size[0]>0.) else None
        cell_dy=cell_size[1] if (cell_size is not None and cell_size[1]>0.) else None
        # Synthesize one 2-D quadrant corner vector (K_x, K_y) for each existing
        # perpendicular face pair (x_face in {W, E}, y_face in {S, N}) so opposite
        # faces cannot cancel at +-cross or T-junctions while remaining exact on
        # uniform diagonal fields and zero-overhead on 1-D straight wires.
        for x_lbl,x_side in x_sides:
            seam_x=sum(w for _,_,w in x_side)
            denom_x=max(cell_dy,seam_x) if cell_dy is not None else seam_x
            for y_lbl,y_side in y_sides:
                seam_y=sum(w for _,_,w in y_side)
                denom_y=max(cell_dx,seam_y) if cell_dx is not None else seam_y
                row_id=len(man_cells)
                man_cells.append({'node':node,'layer':layer,'quadrant':y_lbl+x_lbl})
                for sel_pos,direction,_ in x_side:
                    man_row.append(row_id)
                    man_comp.append(0)
                    man_edge.append(sel_pos)
                    man_weight.append(direction/denom_x)
                for sel_pos,direction,_ in y_side:
                    man_row.append(row_id)
                    man_comp.append(1)
                    man_edge.append(sel_pos)
                    man_weight.append(direction/denom_y)
    arrays={'edge_indices':np.asarray(selected,dtype=int),
            'u_idx':np.asarray([index[edges[i]['u']] for i in selected],dtype=int),
            'v_idx':np.asarray([index[edges[i]['v']] for i in selected],dtype=int),
            'r_ohm':np.asarray([edges[i]['r_ohm'] for i in selected]),
            'non_fem_mask':np.asarray([not e.get('fem_stiffness',False) for e in edges]),
            'dc_limit_ma':np.asarray(dc),'rms_limit_ma':np.asarray(rms),
            'fem_nodes':np.asarray([[index[n] for n in e['nodes']] for e in fem_elements],dtype=int).reshape(-1,3),
            'fem_grad':np.asarray([e['grad_per_um'] for e in fem_elements],dtype=float).reshape(-1,3,2),
            'fem_sheet':np.asarray([e['sheet_ohm'] for e in fem_elements]),
            'fem_dc':np.asarray([SKY130_LEF_EM_METAL_MA_PER_UM.get(e['layer'],np.nan) for e in fem_elements]),
            'fem_rms':np.asarray([SKY130_LEF_EM_RMS_METAL_MA_PER_UM.get(e['layer'],np.nan) for e in fem_elements]),
            'man_cells':man_cells,
            'man_nodes':np.asarray([index[c['node']] for c in man_cells],dtype=int),
            'man_dc':np.asarray([SKY130_LEF_EM_METAL_MA_PER_UM[c['layer']] for c in man_cells],dtype=float),
            'man_rms':np.asarray([SKY130_LEF_EM_RMS_METAL_MA_PER_UM[c['layer']] for c in man_cells],dtype=float),
            'man_row':np.asarray(man_row,dtype=int),
            'man_comp':np.asarray(man_comp,dtype=int),
            'man_edge':np.asarray(man_edge,dtype=int),
            'man_weight':np.asarray(man_weight,dtype=float)}
    cache.update(geometry_signature=signature,arrays=arrays)
    return arrays


def _manhattan_cell_density(currents, arrays):
    """Synthesize signed 2-D sheet current density (K_x, K_y) [A/um] at Manhattan cells."""
    import numpy as np
    n_man=len(arrays['man_cells'])
    out=np.zeros((n_man,2,currents.shape[1]),dtype=float)
    if n_man and len(arrays['man_row']):
        contrib=arrays['man_weight'][:,None]*currents[arrays['man_edge']]
        np.add.at(out,(arrays['man_row'],arrays['man_comp']),contrib)
    return out


def _fem_boundary_coefficients(edges, elements, index, components, keep, cache, boundary_nodes):
    """Exact unit-source response over every declared physical boundary.

    For missing same-sign boundary current with total magnitude r, linearity
    and the triangle inequality give |delta I| or ||delta J|| <= |r| times
    the largest unit response. The boundary domain includes zero-current
    contacts and every possible capacitive landing, not just active sources.
    Negative FEM cotangents need no M-matrix assumption. Only the two scalar
    DC/RMS maxima per component are retained, never the transfer matrices.
    """
    import time as clock
    import numpy as np
    arrays=cache['arrays']
    checked=np.isfinite(np.fmin(arrays['fem_dc'],arrays['fem_rms']))
    negative=any(e['r_ohm']<0 for e in edges)
    if not np.any(checked) and not negative:return [(0.,0.)]*len(components)
    if set(boundary_nodes)-set(index):raise ValueError('Unknown declared mesh boundary')
    boundary=tuple(sorted(index[n] for n in set(boundary_nodes)))
    signature=(cache['geometry_signature'],tuple(e.get('area_um2') for e in elements),boundary)
    if cache.get('boundary_fem_signature')==signature:return cache['boundary_fem_coefficients']
    started=clock.perf_counter()
    # Retain physical geometry/assembly validation. The comparison graph is
    # used only to reject invalid stiffness, never to set an EM sensitivity.
    weights=defaultdict(float);expected=defaultdict(float);actual=defaultdict(float)
    def pair(a,b):return (a,b) if a<b else (b,a)
    for edge in edges:
        key=pair(index[edge['u']],index[edge['v']])
        (actual if edge.get('fem_stiffness') else weights)[key]+=1./edge['r_ohm']
    for element in elements:
        area=element.get('area_um2');sheet=element['sheet_ohm']
        grad=np.asarray(element['grad_per_um'],dtype=float)
        if (area is None or not math.isfinite(area) or area<=0 or
                not math.isfinite(sheet) or sheet<=0 or grad.shape!=(3,2) or
                not np.isfinite(grad).all() or
                np.max(np.abs(grad.sum(axis=0)))>1e-12*np.max(np.abs(grad))):
            raise ValueError('invalid FEM energy geometry')
        trace=float(np.sum(grad*grad))
        # Cauchy-Binet avoids subtracting nearly equal Gram determinants.
        det=sum(float(grad[i,0]*grad[j,1]-grad[i,1]*grad[j,0])**2
                for i in range(3) for j in range(i))
        if not math.isfinite(det) or det<=0 or trace<=0:raise ValueError('degenerate FEM energy geometry')
        gamma=area/sheet*det/(3*trace)
        ids=[index[n] for n in element['nodes']]
        for i in range(3):
            for j in range(i):
                if ids[i]==ids[j]:continue  # exact port equipotential contraction
                key=pair(ids[i],ids[j]);weights[key]+=gamma
                expected[key]+=-area/sheet*float(grad[i]@grad[j])
    beta=0.
    for key,value in expected.items():
        deficit=max(0.,value-actual.get(key,0.))
        if deficit:
            if weights.get(key,0.)<=0:raise ValueError('uncertified FEM stiffness assembly')
            beta=max(beta,deficit/weights[key])
    # Unexpected negative stiffness also needs a comparison conductance.
    for key,value in actual.items():
        if key not in expected and value<0:
            if weights.get(key,0.)<=0:raise ValueError('uncertified FEM stiffness assembly')
            beta=max(beta,-value/weights[key])
    alpha=1.-beta
    if not math.isfinite(alpha) or alpha<=0:raise ValueError('uncertified FEM energy domination')
    matrix,_,_,_,sparse=cache['operator']
    try:
        if sparse:
            from scipy.sparse.linalg import splu
            if 'factor' not in cache:cache['factor']=splu(matrix[keep][:,keep])
            solve=cache['factor'].solve
        else:
            if 'inverse' not in cache:cache['inverse']=np.linalg.inv(matrix[np.ix_(keep,keep)])
            solve=lambda rhs:cache['inverse']@rhs
    except (ImportError,RuntimeError,np.linalg.LinAlgError) as exc:
        raise ValueError('Boundary sensitivity factorization unavailable') from exc
    kept={n:i for i,n in enumerate(keep)};coefficients=[];columns=0;max_residual=0.
    for component in components:
        members=set(component)
        fields=np.asarray([checked[i] and index[e['nodes'][0]] in members for i,e in enumerate(elements)],dtype=bool)
        man_fields=np.isin(arrays['man_nodes'],component) if len(arrays['man_nodes']) else np.zeros(0,dtype=bool)
        ordinary=np.isin(arrays['u_idx'],component)
        needs_exact=np.any(fields) or any(e['r_ohm']<0 and index[e['u']] in members for e in edges)
        if not needs_exact:coefficients.append((0.,0.));continue
        sources=[n for n in boundary if n in members and n in kept]
        if not sources:raise ValueError('Checked FEM component has no declared non-gauge boundary')
        coefficient=np.zeros(2)
        for first in range(0,len(sources),32):
            group=sources[first:first+32];columns+=len(group)
            rhs=np.zeros((len(keep),len(group)))
            rhs[[kept[n] for n in group],np.arange(len(group))]=1.
            volts=np.zeros((len(index),len(group)));volts[keep]=solve(rhs)
            for _ in range(3):
                error=rhs-(matrix@volts)[keep]
                if np.max(np.abs(error))<1e-12:break
                volts[keep]+=solve(error)
            if not np.isfinite(volts).all():raise ValueError('Nonfinite boundary sensitivity')
            max_residual=max(max_residual,float(np.max(np.abs(rhs-(matrix@volts)[keep]))))
            signed_all=(volts[arrays['u_idx']]-volts[arrays['v_idx']])/arrays['r_ohm'][:,None]
            currents=np.abs(signed_all[ordinary])
            density=np.linalg.norm(np.einsum('eic,eit->ect',arrays['fem_grad'][fields],
                volts[arrays['fem_nodes'][fields]])/arrays['fem_sheet'][fields,None,None],axis=1)
            man_density=(np.linalg.norm(_manhattan_cell_density(signed_all,arrays)[man_fields],axis=1)
                         if np.any(man_fields) else np.zeros((0,len(group))))
            if not np.isfinite(currents).all() or not np.isfinite(density).all() or not np.isfinite(man_density).all():
                raise ValueError('Nonfinite boundary field response')
            for channel,(limits,flimits,mlimits) in enumerate((
                (arrays['dc_limit_ma'],arrays['fem_dc'],arrays['man_dc']),
                (arrays['rms_limit_ma'],arrays['fem_rms'],arrays['man_rms']),
            )):
                values=limits[ordinary]*1e-3;fvalues=flimits[fields]*1e-3;mvalues=mlimits[man_fields]*1e-3
                ratios=np.divide(currents,values[:,None],out=np.zeros_like(currents),where=np.isfinite(values[:,None]))
                fratios=np.divide(density,fvalues[:,None],out=np.zeros_like(density),where=np.isfinite(fvalues[:,None]))
                mratios=np.divide(man_density,mvalues[:,None],out=np.zeros_like(man_density),where=np.isfinite(mvalues[:,None]))
                response=max(float(np.max(ratios,initial=0.)),float(np.max(fratios,initial=0.)),float(np.max(mratios,initial=0.)))
                if not math.isfinite(response):raise ValueError('Nonfinite checked boundary response')
                coefficient[channel]=max(coefficient[channel],response*(1+1e-10))
        coefficients.append(tuple(coefficient))
    cache.update(boundary_fem_signature=signature,boundary_fem_coefficients=coefficients,
                 boundary_sensitivity_seconds=clock.perf_counter()-started,
                 boundary_sensitivity_rhs_columns=columns,boundary_sensitivity_unit_residual_a=max_residual)
    return coefficients


def _graph_reff_boundary_coefficient(component, edges, index, keep, cache):
    """Exact gauge-independent all-node EM sensitivity for a positive resistor graph.

    For any positive-conductance component and any edge e=(u,v) with resistance r_e,
    by Green's reciprocity and the discrete maximum principle, any unit dipole between
    ANY two nodes (a,b) in the component—including internal GMIN shunts or undeclared
    nodes—induces at most |I_e| <= R_eff(u,v) / r_e. To prevent floating-point matrix
    ill-conditioning from ever underestimating R_eff(u,v), each candidate voltage solve
    is converted to edge currents, repaired onto a minimum-resistance spanning tree T
    into a feasible unit flow f_exact, and bounded via Thomson's dual energy principle
    with an explicit IEEE-754 rounding envelope:
        sqrt(R_eff(u,v)) <= sqrt(sum r * f_exact^2) + (tau_l1 / 2) * sqrt(sum_{T} r).
    Branch-and-bound in descending 1/limit order proves the exact global maximum.
    """
    import time as clock
    import numpy as np
    comp_key=(cache['geometry_signature'],tuple(component))
    saved=cache.setdefault('graph_reff_coefficients',{})
    if comp_key in saved:return saved[comp_key]
    members=set(component)
    for edge in edges:
        if index[edge['u']] in members or index[edge['v']] in members:
            if edge.get('fem_stiffness') or not math.isfinite(edge['r_ohm']) or edge['r_ohm']<=0:
                raise ValueError('Non-positive edge cannot use effective-resistance bound')
    matrix,_,_,row_norm,sparse=cache['operator']
    try:
        if sparse:
            from scipy.sparse.linalg import splu
            if 'factor' not in cache:cache['factor']=splu(matrix[keep][:,keep])
            solve=cache['factor'].solve
        else:
            if 'inverse' not in cache:cache['inverse']=np.linalg.inv(matrix[np.ix_(keep,keep)])
            solve=lambda rhs:cache['inverse']@rhs
    except (ImportError,RuntimeError,np.linalg.LinAlgError) as exc:
        raise ValueError('Effective-resistance sensitivity factorization unavailable') from exc
    arrays=cache['arrays']
    ordinary=np.flatnonzero(np.isin(arrays['u_idx'],component))
    nc=len(component);ec=len(ordinary)
    if nc<2 or ec<1:
        coeff=(0.,0.);saved[comp_key]=coeff;return coeff
    local_idx={n:i for i,n in enumerate(component)}
    u_all=arrays['u_idx'][ordinary];v_all=arrays['v_idx'][ordinary];r_all=arrays['r_ohm'][ordinary]
    lu_all=np.asarray([local_idx[int(n)] for n in u_all],dtype=int)
    lv_all=np.asarray([local_idx[int(n)] for n in v_all],dtype=int)
    # Build minimum-resistance spanning tree (MST) for dual Thomson flow certification.
    uf=list(range(nc))
    def _find(x):
        while uf[x]!=x:
            uf[x]=uf[uf[x]];x=uf[x]
        return x
    adj=[[] for _ in range(nc)]
    tree_eids=[]
    for local_e in np.argsort(r_all):
        le=int(local_e);a,b=int(lu_all[le]),int(lv_all[le])
        ra,rb=_find(a),_find(b)
        if ra!=rb:
            uf[ra]=rb;tree_eids.append(le)
            adj[a].append((b,le,1.));adj[b].append((a,le,-1.))
            if len(tree_eids)==nc-1:break
    if len(tree_eids)!=nc-1:
        raise ValueError('Disconnected component cannot build spanning tree')
    parent_node=[-1]*nc;parent_edge=[-1]*nc;parent_sign=[0.]*nc
    order_bfs=[0];parent_node[0]=0
    for node in order_bfs:
        for nb,le,sgn in adj[node]:
            if parent_node[nb]==-1:
                parent_node[nb]=node;parent_edge[nb]=le
                # sgn=+1 means edge is (node,nb)=(p,c), so child->parent orientation is -sgn.
                parent_sign[nb]=-sgn;order_bfs.append(nb)
    postorder=order_bfs[::-1]
    r_tree=float(np.sum(r_all[tree_eids]))
    if not math.isfinite(r_tree) or r_tree<=0.:
        raise ValueError('Nonfinite spanning-tree resistance')
    eps=float(np.finfo(float).eps)
    min_normal=float(np.finfo(float).tiny)
    safe_lo=min_normal/eps
    safe_hi=1./safe_lo
    def _gamma(k):
        ke=k*eps
        if ke>=0.5:raise ValueError('Component size exceeds certified rounding bound')
        return ke/(1.-ke)
    deg=np.zeros(nc,dtype=int)
    np.add.at(deg,lu_all,1);np.add.at(deg,lv_all,1)
    gamma_deg=np.asarray([_gamma(int(d)+2) for d in deg],dtype=float)
    sqrt_rt=math.sqrt((r_tree+nc*min_normal)*(1.+_gamma(nc+2)))
    sqrt_r_all=np.sqrt(r_all)
    energy_factor=1.+_gamma(ec+6)
    tau_sum_factor=1.+_gamma(nc+3)
    energy_underflow=(ec+2)*min_normal
    tau_underflow=(2*ec+nc+2)*min_normal
    kept={n:i for i,n in enumerate(keep)}
    comp_keep=[n for n in component if n in kept]
    comp_row_norm=float(np.max(row_norm[comp_keep])) if comp_keep else 0.
    edge_frac={}
    started=clock.perf_counter();columns=0;max_residual=0.
    def solve_batch(edge_ids):
        nonlocal columns,max_residual
        nb=len(edge_ids)
        rhs=np.zeros((len(keep),nb))
        for j,ei in enumerate(edge_ids):
            u,v=int(arrays['u_idx'][ei]),int(arrays['v_idx'][ei])
            if u in kept:rhs[kept[u],j]+=1.
            if v in kept:rhs[kept[v],j]-=1.
        volts=np.zeros((len(index),nb))
        volts[keep]=solve(rhs)
        for _ in range(3):
            error=rhs-(matrix@volts)[keep]
            if float(np.max(np.abs(error)))<1e-12:break
            volts[keep]+=solve(error)
        if not np.isfinite(volts).all():raise ValueError('Nonfinite effective-resistance sensitivity')
        err_mat=np.abs(rhs-(matrix@volts)[keep])
        col_res=np.max(err_mat,axis=0)
        col_v=np.max(np.abs(volts[comp_keep,:]),axis=0) if comp_keep else np.zeros(nb)
        col_scale=comp_row_norm*col_v+1.
        col_bwd=np.divide(col_res,col_scale,out=np.full_like(col_res,np.inf),where=col_scale>0)
        res=float(np.max(col_res))
        if not math.isfinite(res) or res>=1e-9 or float(np.max(col_bwd))>1e-12:
            raise ValueError('Effective-resistance sensitivity residual failed')
        max_residual=max(max_residual,res);columns+=nb
        # Convert volts to edge currents directly from edge list (immune to matrix diagonal
        # floating-point absorption), repair onto MST into a feasible unit flow, and certify
        # an unconditional upper bound on R_eff(u,v) via Thomson's dual energy principle.
        flow=(volts[u_all]-volts[v_all])/r_all[:,None]
        if not np.isfinite(flow).all():
            for ei in edge_ids:edge_frac[ei]=1.
            return
        deficit=np.zeros((nc,nb))
        np.add.at(deficit,lu_all,flow);np.add.at(deficit,lv_all,-flow)
        for j,ei in enumerate(edge_ids):
            deficit[local_idx[int(arrays['u_idx'][ei])],j]-=1.
            deficit[local_idx[int(arrays['v_idx'][ei])],j]+=1.
        f_exact=flow.copy()
        for c in postorder[:-1]:
            f_exact[parent_edge[c]]-=parent_sign[c]*deficit[c]
            deficit[parent_node[c]]+=deficit[c]
        out_exact=np.zeros((nc,nb));abs_out=np.zeros((nc,nb))
        np.add.at(out_exact,lu_all,f_exact);np.add.at(out_exact,lv_all,-f_exact)
        abs_f=np.abs(f_exact)
        np.add.at(abs_out,lu_all,abs_f);np.add.at(abs_out,lv_all,abs_f)
        for j,ei in enumerate(edge_ids):
            ul=local_idx[int(arrays['u_idx'][ei])];vl=local_idx[int(arrays['v_idx'][ei])]
            out_exact[ul,j]-=1.;out_exact[vl,j]+=1.
            abs_out[ul,j]+=1.;abs_out[vl,j]+=1.
        tau_l1=(np.sum(np.abs(out_exact)+gamma_deg[:,None]*abs_out,axis=0)+tau_underflow)*tau_sum_factor
        scaled_f=sqrt_r_all[:,None]*f_exact
        energy=np.sum(scaled_f*scaled_f,axis=0)+energy_underflow
        r_eff_cert=((np.sqrt(np.maximum(0.,energy)*energy_factor)+0.5*tau_l1*sqrt_rt)**2)*(1.+8.*eps)
        for j,ei in enumerate(edge_ids):
            r_ohm=float(arrays['r_ohm'][ei]);cert=float(r_eff_cert[j])
            if not math.isfinite(cert) or cert<0. or not (safe_lo<=r_ohm<=safe_hi):
                edge_frac[ei]=1.
            else:
                ratio=cert/r_ohm
                if not math.isfinite(ratio) or (cert>0. and ratio<safe_lo):
                    edge_frac[ei]=1.
                else:
                    edge_frac[ei]=min(1.,ratio*(1.+4.*eps))
    man_scale=math.sqrt(2.) if (len(arrays['man_nodes']) and np.any(np.isin(arrays['man_nodes'],component))) else 1.
    channels=[]
    for lim_ma in (arrays['dc_limit_ma'],arrays['rms_limit_ma']):
        lim_a=lim_ma[ordinary]*1e-3
        if np.any(np.isinf(lim_a)):raise ValueError('Overflowed EM limit')
        finite_mask=np.isfinite(lim_a)
        cand=ordinary[finite_mask];cand_lim=lim_a[finite_mask]
        if not len(cand):channels.append(0.);continue
        order=np.argsort(cand_lim)
        if float(cand_lim[order[0]])<=0.:raise ValueError('Underflowed EM limit')
        best=0.;pos=0
        while pos<len(order) and 1./float(cand_lim[order[pos]])>best:
            batch_pos=[]
            while pos<len(order) and len(batch_pos)<32 and 1./float(cand_lim[order[pos]])>best:
                batch_pos.append(int(order[pos]));pos+=1
            missing=[int(cand[p]) for p in batch_pos
                     if int(cand[p]) not in edge_frac and safe_lo<=float(cand_lim[p])<=safe_hi]
            if missing:solve_batch(missing)
            for p in batch_pos:
                lim_val=float(cand_lim[p])
                frac=edge_frac.get(int(cand[p]),1.) if safe_lo<=lim_val<=safe_hi else 1.
                val=frac/lim_val
                if not math.isfinite(val) or (frac>0. and val<safe_lo):
                    val=1./lim_val
                if val>best:best=val
        channels.append(best*man_scale*(1+1e-10))
    coeff=(float(channels[0]),float(channels[1]))
    saved[comp_key]=coeff
    cache.update(
        boundary_sensitivity_seconds=cache.get('boundary_sensitivity_seconds',0.)+clock.perf_counter()-started,
        boundary_sensitivity_rhs_columns=cache.get('boundary_sensitivity_rhs_columns',0)+columns,
        boundary_sensitivity_unit_residual_a=max(cache.get('boundary_sensitivity_unit_residual_a',0.),max_residual),
    )
    return coeff


def _gds_window_segments(time, start, stop, interval_edges=None):
    """Exact clipping coefficients for piecewise-linear integration."""
    import numpy as np
    grid=np.asarray(time if interval_edges is None else interval_edges,dtype=float)
    if len(grid)<2 or not np.isfinite(grid).all() or np.any(np.diff(grid)<=0):
        raise ValueError('Invalid transient time grid')
    lo=grid[0] if start is None else start;hi=grid[-1] if stop is None else stop
    if not grid[0]<=lo<hi<=grid[-1]:raise ValueError('Invalid transient observation window')
    if interval_edges is not None and len(time)!=2*(len(grid)-1):raise ValueError('Invalid interval current window')
    left=np.maximum(grid[:-1],lo);right=np.minimum(grid[1:],hi);active=right>left
    dt=(right-left)[active];width=np.diff(grid)[active]
    i=np.flatnonzero(active)*(1 if interval_edges is None else 2)
    return i,(left[active]-grid[:-1][active])/width,(right[active]-grid[:-1][active])/width,dt


_GL6_SW_CACHE = None


def _gl6_nodes_weights():
    global _GL6_SW_CACHE
    if _GL6_SW_CACHE is None:
        import numpy as np
        gl_x, gl_w = np.polynomial.legendre.leggauss(6)
        _GL6_SW_CACHE = tuple(zip((0.5 * (gl_x + 1.0)).tolist(), (0.5 * gl_w).tolist()))
    return _GL6_SW_CACHE


def _vector2d_segment_mean_norm(ux, uy, vx, vy):
    """Exact average of ||u + s*(v - u)|| on s in [0, 1] for 2-D vector segments.

    Uses the closed-form antiderivative when ||v - u|| > 0.1 * max(||u||, ||v||)
    and allocation-free 6-point Gauss-Legendre otherwise (exact to <1e-16).
    """
    import numpy as np
    dx = vx - ux
    dy = vy - uy
    length = np.hypot(dx, dy)
    norm_u = np.hypot(ux, uy)
    norm_v = np.hypot(vx, vy)
    small = length <= 0.1 * np.maximum(norm_u, norm_v)
    mean = np.empty_like(length)
    big = (length != 0.0) & (~small)
    if np.any(big):
        ux_b = ux[big]; uy_b = uy[big]; dx_b = dx[big]; dy_b = dy[big]; len_b = length[big]
        along = (ux_b * dx_b + uy_b * dy_b) / len_b
        h2 = np.maximum(0.0, ux_b * ux_b + uy_b * uy_b - along * along)
        h = np.sqrt(h2)
        def _prim(x):
            ratio = np.divide(x, h, out=np.zeros_like(x), where=h != 0.0)
            return 0.5 * (x * np.sqrt(x * x + h2) + h2 * np.arcsinh(ratio))
        mean[big] = (_prim(along + len_b) - _prim(along)) / len_b
    zero_len = (length == 0.0) & (~small)
    if np.any(zero_len):
        mean[zero_len] = norm_u[zero_len]
    if np.any(small):
        ux_s = ux[small]; uy_s = uy[small]; dx_s = dx[small]; dy_s = dy[small]
        acc = np.zeros_like(ux_s)
        for si, wi in _gl6_nodes_weights():
            acc += wi * np.hypot(ux_s + si * dx_s, uy_s + si * dy_s)
        mean[small] = acc
    return mean


def _gds_array_statistics(currents, density, segments):
    """Exact scalar absolute AVG/RMS and vector-norm AVG/RMS in NumPy."""
    import numpy as np
    if segments is None:
        c=np.abs(currents[:,0]);f=np.linalg.norm(density[:,:,0],axis=1)
        return c,c.copy(),f,f.copy()
    indices,left,right,dt=segments;duration=float(dt.sum())
    need_clip = bool(np.any(left != 0.0) or np.any(right != 1.0))
    def endpoints(values):
        a=values[...,indices]
        b=values[...,indices+1]
        if not need_clip:
            return a, b
        delta=b-a
        return a+delta*left,a+delta*right
    u,v=endpoints(currents)
    absolute=(np.abs(u)+np.abs(v))*0.5
    crossing=(u*v)<0.
    if np.any(crossing):
        uc=u[crossing]; vc=v[crossing]
        absolute[crossing]=(uc*uc+vc*vc)/(2.*(np.abs(uc)+np.abs(vc)))
    avg=(absolute@dt)/duration
    rms=np.sqrt(np.maximum(0.,((u*u+u*v+v*v)@(dt/3.))/duration))
    if len(density):
        du,dv=endpoints(density)
        ux,uy=du[:,0,:],du[:,1,:]
        vx,vy=dv[:,0,:],dv[:,1,:]
        mean=_vector2d_segment_mean_norm(ux,uy,vx,vy)
        favg=(mean@dt)/duration
        frms=np.sqrt(np.maximum(0.,((ux*ux+ux*vx+vx*vx+uy*uy+uy*vy+vy*vy)@(dt/3.))/duration))
    else:
        favg=np.zeros(0,dtype=float);frms=np.zeros(0,dtype=float)
    return avg,rms,favg,frms


def absolute_sum_current_norms(traces, time, start=None, stop=None, interval_edges=None):
    """Exact L1/L2 norms of sum(abs(piecewise-linear signed C currents)).

    Insert every individual zero crossing before integrating the squared sum.
    Interpolating unsigned sample sums instead would overstate provenance.
    """
    import numpy as np
    if not len(traces):return 0.,0.
    values=np.asarray(traces,dtype=float)
    if values.ndim!=2 or not np.isfinite(values).all():raise ValueError('Invalid capacitive provenance')
    if time is None:
        total=float(np.sum(np.abs(values[:,0])))
        return total,total
    indices,left,right,dt=_gds_window_segments(time,start,stop,interval_edges)
    if values.shape[1]!=len(time):raise ValueError('Capacitive provenance/time mismatch')
    a=values[:,indices];delta=values[:,indices+1]-a
    u=a+delta*left;v=a+delta*right;delta=v-u
    average=0.;power=0.
    for k,width in enumerate(dt):
        x=u[:,k];slope=delta[:,k];cross=x*v[:,k]<0
        roots=-x[cross]/slope[cross];jumps=2*np.abs(slope[cross])
        order=np.argsort(roots);roots=roots[order];jumps=jumps[order]
        steps=np.diff(np.r_[0.,roots,1.])
        initial=float(np.sum(np.where(x!=0,np.sign(x),np.sign(slope))*slope))
        slopes=initial+np.r_[0.,np.cumsum(jumps)]
        endpoints=float(np.sum(np.abs(x)))+np.r_[0.,np.cumsum(slopes*steps)]
        lo,hi=endpoints[:-1],endpoints[1:]
        average+=float(np.sum(steps*(lo+hi)/2))*width
        power+=float(np.sum(steps*(lo*lo+lo*hi+hi*hi)/3))*width
    duration=float(dt.sum())
    return average/duration,math.sqrt(max(0.,power/duration))


NGSPICE_GMIN_ABSTOL_KCL_FLOOR_A = 5.0e-10  # 500 pA locked absolute SPICE numerical noise floor
NGSPICE_GMIN_ABSTOL_KCL_FLOOR_MAX_DELTA_U = 1.0e-3  # Guardrail (1): floor applies only when delta_u_kcl <= 0.1%
NGSPICE_GMIN_ABSTOL_KCL_FLOOR_SOURCE = 'ngspice_gmin_abstol_500pA'


def _boundary_kcl_evidence(injections,time,start,stop,interval_edges,*,index,components,
                           arrays,fem_coefficients,metadata,capacitive_derivative,
                           refine_graph_component=None):
    """Separate observed SPICE boundary error from non-gauge solve error.

    The GMIN allowance is an explicit node-count policy bound, not an added
    current or a claim that every SPICE node has a physical shunt. C provenance
    gates the Minkowski allowance; no current is adjusted to repair KCL.
    """
    import numpy as np
    metadata=metadata or {};count=1 if time is None else len(time)
    segments=None if time is None else _gds_window_segments(time,start,stop,interval_edges)
    traces={index[n]:np.asarray(v if time is not None else [v],dtype=float) for n,v in injections.items()}
    if any(v.shape!=(count,) or not np.isfinite(v).all() for v in traces.values()):
        raise ValueError('Invalid boundary trace')
    c_traces=metadata.get('capacitive_currents_a',{})
    c_sources=metadata.get('capacitive_sources',[])
    if set(c_traces)-set(index):raise ValueError('Unknown capacitive provenance boundary')
    count_nodes=metadata.get('node_count',0);voltage=metadata.get('max_voltage_v',1.)
    if not math.isfinite(count_nodes) or count_nodes<0 or not math.isfinite(voltage):
        raise ValueError('Invalid node-count boundary metadata')
    gmin=count_nodes*max(1.,abs(voltage))*2e-12
    limits=np.asarray([arrays['dc_limit_ma'],arrays['rms_limit_ma']])*1e-3
    if np.any(np.isinf(limits)):raise ValueError('Overflowed EM limit')
    crude_comp=[]
    for component,coef in zip(components,fem_coefficients):
        if any(coef):
            crude_comp.append(np.asarray(coef,dtype=float)*(1+1e-10))
        else:
            comp_limits=limits[:,np.isin(arrays['u_idx'],component)]
            man_scale=math.sqrt(2.) if (len(arrays['man_nodes']) and np.any(np.isin(arrays['man_nodes'],component))) else 1.
            crude_comp.append(np.max(np.divide(1.,comp_limits,
                out=np.zeros_like(comp_limits),where=np.isfinite(comp_limits)),axis=1,initial=0.)*man_scale*(1+1e-10))
    reff_coefficients=[None]*len(components)
    used_reff=False
    threshold=1e-2 if capacitive_derivative else 1e-3
    def effective_sensitivities(comp_ids,norms,tol_ok,target_threshold=None):
        nonlocal used_reff
        eff_thresh=threshold if target_threshold is None else target_threshold
        def combined():
            out=np.zeros(2)
            for idx_c in comp_ids:
                c=reff_coefficients[idx_c] if reff_coefficients[idx_c] is not None else crude_comp[idx_c]
                out=np.maximum(out,c)
            return out
        sens=combined()
        if refine_graph_component is not None and tol_ok and not np.all(norms*sens<eff_thresh):
            for idx_c in comp_ids:
                if any(fem_coefficients[idx_c]) or reff_coefficients[idx_c] is not None:continue
                if np.all(norms*crude_comp[idx_c]<eff_thresh):continue
                refined=refine_graph_component(idx_c)
                if refined is not None:
                    reff_coefficients[idx_c]=np.asarray(refined,dtype=float)
                    used_reff=True
            sens=combined()
        return sens
    def summarize(component,coefficients,comp_ids,global_check=False):
        nodes=set(component)
        selected=[v for n,v in traces.items() if n in nodes]
        residual=np.sum(selected,axis=0) if selected else np.zeros(count)
        scale=max((float(np.max(np.abs(v))) for v in selected),default=0.)
        # Multiple disconnected components cannot borrow net-wide node counts.
        bound=gmin if global_check or len(components)==1 else 0.
        raw_reltol=metadata.get('netlist_reltol')
        if raw_reltol is not None:
            netlist_reltol=float(raw_reltol)
            if not math.isfinite(netlist_reltol) or netlist_reltol<=0.:
                raise ValueError('Invalid netlist_reltol metadata')
            # BSIM4 Newton voltage convergence |dV| <= reltol*|V| with gm/Id ~ 10-15 V^-1
            # induces linearized-vs-nonlinear terminal current residuals up to ~15*reltol;
            # strictly capped at 5e-3 (0.5%) and 100% folded into Policy B u_cert.
            rel_kcl_tol=max(1e-6,min(15.0*netlist_reltol,5e-3))
        else:
            netlist_reltol=None
            rel_kcl_tol=1e-6
        dc_tol=max(1e-12,scale*rel_kcl_tol,bound)
        r_avg,r_rms,_,_=_gds_array_statistics(residual[None,:],np.empty((0,2,count)),segments)
        average,rms=float(r_avg[0]),float(r_rms[0]);peak=float(np.max(np.abs(residual)))
        caps=[v for n,values in c_traces.items() if index[n] in nodes for v in values]
        caps.extend(source['current_a'] for source in c_sources
                    if source['nodes'] and all(index[n] in nodes for n in source['nodes']))
        ca,cr=absolute_sum_current_norms(caps,time,start,stop,interval_edges)
        # Explicit norm metadata is useful for direct single-component tests.
        # Native acquisition always supplies the reconstructed signed traces.
        if not c_traces and not c_sources and len(components)==1:
            ca=float(metadata.get('avg_abs_ic_net_a',0.));cr=float(metadata.get('rms_ic_net_a',0.))
        if not all(math.isfinite(v) and v>=0 for v in (ca,cr)):raise ValueError('Invalid C current norms')
        local_limits=limits[:,np.isin(arrays['u_idx'],component)]
        norms=np.asarray([average,rms] if capacitive_derivative else [peak,peak])
        tol_avg=max(dc_tol,.20*ca) if capacitive_derivative else dc_tol
        tol_rms=max(dc_tol,.25*cr) if capacitive_derivative else dc_tol
        base_tol_ok=(average<=tol_avg and rms<=tol_rms) if capacitive_derivative else (peak<=dc_tol)
        # A transient-only peak may use exact L1/L2 norms only with real C current
        # provenance, both norms within dc_tol, and a bounded single-step peak:
        # legacy (no netlist_reltol) uses 1e-3 * cr; when netlist_reltol is bound,
        # switching-step Newton residual scales with reltol (capped strictly at 5% of cr)
        # and is explicitly folded into Policy B u_cert under the locked 0.15 / u=1.0 guards.
        spike_peak_rel=1e-3 if netlist_reltol is None else max(1e-3,min(50.0*netlist_reltol,5e-2))
        spike_candidate=(not base_tol_ok and not capacitive_derivative and time is not None
                         and cr>0. and average<=dc_tol and rms<=dc_tol
                         and peak<=max(dc_tol,spike_peak_rel*cr))
        reltol_spike_used=bool(spike_candidate and netlist_reltol is not None and peak>max(dc_tol,1e-3*cr))
        if spike_candidate:
            norms=np.asarray([average,rms])
        # Option A locked 500 pA SPICE numerical noise floor (ngspice gmin/abstol):
        # ONLY engaged when base tolerance fails AND peak <= 500 pA AND delta_u_kcl <= 1e-3 (0.1%).
        # High-current paths keep their exact relative tolerance unchanged; defects (e.g. uA) remain fail_closed.
        # The spike path takes precedence and retains its strict delta_u < threshold.
        floor_candidate=(not base_tol_ok) and not spike_candidate and (peak<=NGSPICE_GMIN_ABSTOL_KCL_FLOOR_A)
        target_thresh=NGSPICE_GMIN_ABSTOL_KCL_FLOOR_MAX_DELTA_U if floor_candidate else threshold
        sensitivities=effective_sensitivities(comp_ids,norms,base_tol_ok or spike_candidate or floor_candidate,target_threshold=target_thresh)
        impacts=norms*sensitivities;fem_impacts=norms*coefficients
        delta_u_kcl=float(np.max(impacts))
        floor_used=bool(floor_candidate and delta_u_kcl<=NGSPICE_GMIN_ABSTOL_KCL_FLOOR_MAX_DELTA_U)
        kcl_folded_into_policy_b=False
        if floor_used:
            dc_tol=max(dc_tol,NGSPICE_GMIN_ABSTOL_KCL_FLOOR_A)
            tol_avg=max(tol_avg,NGSPICE_GMIN_ABSTOL_KCL_FLOOR_A)
            tol_rms=max(tol_rms,NGSPICE_GMIN_ABSTOL_KCL_FLOOR_A)
            valid=True
        else:
            tight_valid=bool((base_tol_ok or spike_candidate) and np.all(impacts<threshold))
            if tight_valid:
                valid=True
                if reltol_spike_used and delta_u_kcl>0.:
                    kcl_folded_into_policy_b=True
                elif netlist_reltol is not None and rel_kcl_tol>1e-6:
                    legacy_dc_tol=max(1e-12,scale*1e-6,bound)
                    legacy_tol_avg=max(legacy_dc_tol,.20*ca) if capacitive_derivative else legacy_dc_tol
                    legacy_tol_rms=max(legacy_dc_tol,.25*cr) if capacitive_derivative else legacy_dc_tol
                    legacy_ok=(average<=legacy_tol_avg and rms<=legacy_tol_rms) if capacitive_derivative else (peak<=legacy_dc_tol)
                    if not legacy_ok and delta_u_kcl>0.:
                        kcl_folded_into_policy_b=True
            elif (netlist_reltol is not None and (base_tol_ok or spike_candidate)
                  and delta_u_kcl<CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA):
                # Residual is within netlist reltol-aligned KCL tolerance AND within the
                # locked 15% Policy B cap: fold kcl_em_impact explicitly into Policy B's
                # certified utilization upper bound u_cert (still blocked in _finish_gds_statistics /
                # guard_capacitive_ambiguity if combined >= 0.15 or crosses u = 1.0!).
                valid=True
                kcl_folded_into_policy_b=True
            else:
                valid=False
        finite=local_limits[np.isfinite(local_limits)]
        row={'boundary_kcl_residual_a':peak,'boundary_kcl_tolerance_a':tol_avg,
            'boundary_kcl_rms_tolerance_a':tol_rms,'boundary_kcl_dc_tolerance_a':dc_tol,
            'boundary_kcl_em_ratio':delta_u_kcl,
            'boundary_kcl_fem_ratio':float(np.max(fem_impacts)),
            'boundary_kcl_fem_coefficient_per_a':float(np.max(coefficients)),
            'min_checked_em_limit_a':float(np.min(finite)) if finite.size else None,
            'gmin_bound_a':bound,'kcl_residual_avg_a':average,'kcl_residual_rms_a':rms,
            'kcl_em_impact_dc':float(impacts[0]),'kcl_em_impact_rms':float(impacts[1]),
            'avg_abs_ic_net_a':ca,'rms_ic_net_a':cr}
        if netlist_reltol is not None:
            row['kcl_netlist_reltol']=netlist_reltol
            row['kcl_relative_tolerance']=rel_kcl_tol
        if kcl_folded_into_policy_b:
            row['kcl_folded_into_policy_b']=True
        if floor_used:
            row['kcl_floor_source']=NGSPICE_GMIN_ABSTOL_KCL_FLOOR_SOURCE
        if spike_candidate and valid:
            row['kcl_transient_spike_guard_used']=True
        return row,valid
    result,valid=summarize(list(index.values()),np.max(fem_coefficients,axis=0),range(len(components)),True)
    checks=[];reason=None if valid else 'boundary_kcl_failed'
    any_floor_used=bool(result.get('kcl_floor_source'))
    any_spike_guard_used=bool(result.get('kcl_transient_spike_guard_used'))
    any_kcl_folded=bool(result.get('kcl_folded_into_policy_b'))
    for idx_c,(component,coefficients) in enumerate(zip(components,fem_coefficients)):
        row,valid=(dict(result),valid) if len(components)==1 else summarize(component,coefficients,(idx_c,))
        checks.append(row)
        if row.get('kcl_floor_source'):
            any_floor_used=True
        if row.get('kcl_transient_spike_guard_used'):
            any_spike_guard_used=True
        if row.get('kcl_folded_into_policy_b'):
            any_kcl_folded=True
        if not valid and reason is None:reason='component_boundary_kcl_failed'
        for key in ('boundary_kcl_residual_a','boundary_kcl_em_ratio','boundary_kcl_fem_ratio',
                    'kcl_residual_avg_a','kcl_residual_rms_a','kcl_em_impact_dc','kcl_em_impact_rms'):
            result[key]=max(result[key],row[key])
    result.update(kcl_residual_a=result['boundary_kcl_residual_a'],boundary_kcl_components=checks)
    if any_floor_used:
        result['kcl_floor_source']=NGSPICE_GMIN_ABSTOL_KCL_FLOOR_SOURCE
    if any_spike_guard_used:
        result['kcl_transient_spike_guard_used']=True
    if any_kcl_folded:
        result['kcl_folded_into_policy_b']=True
    if used_reff:
        result['boundary_kcl_reff_used']=True
        result['boundary_kcl_reff_coefficient_per_a']=float(max(max(c) for c in reff_coefficients if c is not None))
    if reason:result['reason']=reason
    return result


_POLICY_B_BOUNDARY_TOL = 1e-12


def _policy_b_crosses_unity(raw_nom, delta_u, distance=None):
    """True iff utilization uncertainty delta_u > 0 reaches or crosses u = 1.0 (with 1e-12 ULP guard)."""
    if not (delta_u > 0.):
        return False
    if distance is not None and math.isfinite(distance) and delta_u >= distance - _POLICY_B_BOUNDARY_TOL:
        return True
    if raw_nom is None or not math.isfinite(raw_nom) or raw_nom <= 0.:
        return False
    u_nom = 1. / raw_nom
    if u_nom <= 1.:
        if u_nom + delta_u >= 1. - _POLICY_B_BOUNDARY_TOL or delta_u >= abs(1. - u_nom) - _POLICY_B_BOUNDARY_TOL:
            return True
        if 1. / (u_nom + delta_u) <= 1.:
            return True
    else:
        if u_nom - delta_u <= 1. + _POLICY_B_BOUNDARY_TOL or delta_u >= abs(1. - u_nom) - _POLICY_B_BOUNDARY_TOL:
            return True
        if u_nom > delta_u and 1. / (u_nom - delta_u) >= 1.:
            return True
    return False


def _finish_gds_statistics(result, arrays, statistics, edges, fem_elements, *, include_branches, currents=None):
    """Materialize branch evidence once; compact mode still evaluates ALL rows."""
    import numpy as np
    avg,rms,all_favg,all_frms=[v*1000 for v in statistics]
    n_fem=len(fem_elements)
    favg,man_avg=all_favg[:n_fem],all_favg[n_fem:]
    frms,man_rms=all_frms[:n_fem],all_frms[n_fem:]
    def margins(average,rms,dc,ac):
        a=np.divide(dc,average,out=np.full_like(average,np.inf),where=(average>0)&np.isfinite(dc))
        b=np.divide(ac,rms,out=np.full_like(rms,np.inf),where=(rms>0)&np.isfinite(ac))
        return np.minimum(a,b)
    bm=margins(avg,rms,arrays['dc_limit_ma'],arrays['rms_limit_ma'])
    fm=margins(favg,frms,arrays['fem_dc'],arrays['fem_rms'])
    mm=margins(man_avg,man_rms,arrays['man_dc'],arrays['man_rms'])
    distances=[]
    for values,limits in ((avg,arrays['dc_limit_ma']),(rms,arrays['rms_limit_ma']),
                          (favg,arrays['fem_dc']),(frms,arrays['fem_rms']),
                          (man_avg,arrays['man_dc']),(man_rms,arrays['man_rms'])):
        valid=np.isfinite(limits)
        distances.append(float(np.min(np.abs(values[valid]/limits[valid]-1),initial=np.inf)))
    minimum=min(float(np.min(bm,initial=np.inf)),float(np.min(fm,initial=np.inf)),float(np.min(mm,initial=np.inf)))
    margin=minimum if math.isfinite(minimum) else None
    def selected(values):
        if include_branches or len(values)<=32:return range(len(values))
        # Only output is truncated; minima and integrals use every branch.
        ids=np.argpartition(values,31)[:32]
        return ids[np.argsort(values[ids],kind='stable')]
    def finite(value):return float(value) if math.isfinite(value) else None
    branches=[]
    for i in selected(bm):
        edge=edges[arrays['edge_indices'][i]]
        branches.append({**edge,**({'signed_current_a':currents[i].tolist()} if currents is not None else {}),
            'i_avg_ma':float(avg[i]),'i_rms_ma':float(rms[i]),
            'dc_limit_ma':finite(arrays['dc_limit_ma'][i]),'rms_limit_ma':finite(arrays['rms_limit_ma'][i]),
            'margin':finite(bm[i]),'via_rms_status':'not_in_pdk_lef' if edge['layer'] in SKY130_VIA_OHM else None})
    fields=[{**fem_elements[i],'j_avg_ma_per_um':float(favg[i]),'j_rms_ma_per_um':float(frms[i]),'margin':finite(fm[i])}
            for i in selected(fm)]
    man_fields=[{**arrays['man_cells'][i],'j_avg_ma_per_um':float(man_avg[i]),'j_rms_ma_per_um':float(man_rms[i]),
                 'dc_limit_ma_per_um':finite(arrays['man_dc'][i]),'rms_limit_ma_per_um':finite(arrays['man_rms'][i]),
                 'margin':finite(mm[i])} for i in selected(mm)]
    kcl_ratio=max(
        float(result.get('boundary_kcl_em_ratio') or 0.),
        float(result.get('kcl_em_impact_dc') or 0.),
        float(result.get('kcl_em_impact_rms') or 0.),
    )
    min_dist=finite(min(distances))
    nominal_margin=margin
    if margin is None:
        u_nom=0.
    elif margin<=0.:
        u_nom=float('inf')
    elif math.isfinite(margin):
        u_nom=1./margin
    else:
        u_nom=0.
        nominal_margin=None
    crosses=_policy_b_crosses_unity(nominal_margin,kcl_ratio,min_dist)
    if kcl_ratio>=CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA or crosses:
        return {**result,'status':'blocked','reason':'boundary_kcl_failed',
                'boundary_kcl_failure':(
                    'Boundary KCL EM uncertainty exceeds Policy B cap'
                    if kcl_ratio>=CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA
                    else 'EM uncertainty interval crosses unity'
                ),
                'EM_min_margin':None,'kirchhoff_em_margin':None,
                **({'nominal_EM_min_margin':nominal_margin} if nominal_margin is not None else {}),
                'nominal_EM_min_margin_infinite':bool(nominal_margin is None),
                **({'u_nom':float(u_nom)} if math.isfinite(u_nom) else {}),
                'boundary_kcl_em_ratio':kcl_ratio,
                'capacitive_utilization_uncertainty':0.,
                'mim_delta_utilization':0.,
                'total_utilization_uncertainty':kcl_ratio,
                'combined_ratio_uncertainty':kcl_ratio,
                'utilization_upper_bound':None,
                'crosses_signoff_boundary':bool(crosses),
                'em_ratio_distance_to_one':min_dist}
    u_cert=u_nom+kcl_ratio
    if not math.isfinite(u_cert):
        cert_margin=0.
    elif u_cert>0.:
        cert_margin=1./u_cert
    else:
        cert_margin=None
    return {**result,'EM_min_margin':cert_margin,'kirchhoff_em_margin':cert_margin,
            **({'nominal_EM_min_margin':nominal_margin} if nominal_margin is not None else {}),
            'nominal_EM_min_margin_infinite':bool(nominal_margin is None),
            **({'u_nom':float(u_nom)} if math.isfinite(u_nom) else {}),
            'boundary_kcl_em_ratio':kcl_ratio,
            'capacitive_utilization_uncertainty':0.,
            'mim_delta_utilization':0.,
            'total_utilization_uncertainty':kcl_ratio,
            'combined_ratio_uncertainty':kcl_ratio,
            'utilization_upper_bound':(float(u_cert) if math.isfinite(u_cert) else None),
            'crosses_signoff_boundary':False,
            'branches':branches,'fem_fields':fields,'manhattan_fields':man_fields,
            'em_ratio_distance_to_one':min_dist,
            **({} if include_branches else {'branch_count':len(avg),'fem_field_count':len(favg),
                'manhattan_field_count':len(man_avg),
                'branch_output':'up to 32 worst margins per branch/field family; all evaluated'}),
            **temperature_audit(cert_margin)}


def _select_exact_avg_candidates(rms, lb, dc_lim, rms_lim, *, global_d_ub, u_k_floor=0.0, top_k=32):
    """Exact Cauchy-Schwarz + Jensen candidate subset for top-k margins & min |u - 1|.

    Because lb <= avg <= rms holds identically for every element:
      - Any element whose upper utilization bound u_hi < max(u_k_lo, u_k_floor) cannot enter
        the top-k worst margins.
      - Any element whose DC interval [u_dc_lo, u_dc_hi] stays farther than global_d_ub from 1
        cannot achieve the minimum distance to unity.
    Returns sorted 1-D integer indices guaranteed to contain every element that can affect
    EM_min_margin, top-k worst branches/fields, or em_ratio_distance_to_one.
    """
    import numpy as np
    n = len(rms)
    if n <= top_k:
        return np.arange(n, dtype=np.intp)
    valid_dc = np.isfinite(dc_lim) & (dc_lim > 0.)
    valid_rms = np.isfinite(rms_lim) & (rms_lim > 0.)
    u_rms = np.zeros(n, dtype=float)
    np.divide(rms * 1000., rms_lim, out=u_rms, where=valid_rms)
    u_dc_lo = np.zeros(n, dtype=float)
    u_dc_hi = np.zeros(n, dtype=float)
    np.divide(lb * 1000., dc_lim, out=u_dc_lo, where=valid_dc)
    np.divide(rms * 1000., dc_lim, out=u_dc_hi, where=valid_dc)
    u_lo = np.maximum(u_dc_lo, u_rms)
    u_hi = np.maximum(u_dc_hi, u_rms)
    # 1. Top-k worst margin survival (largest utilization)
    u_k_lo = max(float(np.partition(u_lo, n - top_k)[n - top_k]), float(u_k_floor))
    keep = u_hi >= (u_k_lo * (1. - 1e-12) - 1e-15)
    # 2. Exact distance-to-unity survival for DC utilization
    if math.isfinite(global_d_ub) and np.any(valid_dc):
        d_lb = np.full(n, np.inf, dtype=float)
        below = valid_dc & (u_dc_hi < 1.)
        above = valid_dc & (u_dc_lo > 1.)
        spans = valid_dc & (~below) & (~above)
        d_lb[below] = 1. - u_dc_hi[below]
        d_lb[above] = u_dc_lo[above] - 1.
        d_lb[spans] = 0.
        keep |= (d_lb <= global_d_ub + 1e-12)
    elif np.any(valid_dc):
        keep |= valid_dc
    return np.flatnonzero(keep)


def _eval_basis_avg_chunks(B_edge_sel, Bx_sel, By_sel, U0, U1, dt, duration):
    """Stream exact piecewise-linear mean-absolute current & 2D norm over clipped endpoints."""
    import numpy as np
    ne = len(B_edge_sel)
    nd = len(Bx_sel)
    avg_e = np.zeros(ne, dtype=float)
    avg_d = np.zeros(nd, dtype=float)
    n_seg = U0.shape[1]
    if n_seg == 0 or (ne == 0 and nd == 0):
        return avg_e, avg_d
    row_budget = max(1, ne + 2 * nd)
    chunk_s = max(64, min(2048, 2_000_000 // row_budget))
    for s0 in range(0, n_seg, chunk_s):
        s1 = min(s0 + chunk_s, n_seg)
        u0c = U0[:, s0:s1]
        u1c = U1[:, s0:s1]
        dtc = dt[s0:s1]
        if ne:
            ue = B_edge_sel @ u0c
            ve = B_edge_sel @ u1c
            abse = (np.abs(ue) + np.abs(ve)) * 0.5
            cross = (ue * ve) < 0.
            if np.any(cross):
                uc = ue[cross]; vc = ve[cross]
                abse[cross] = (uc * uc + vc * vc) / (2. * (np.abs(uc) + np.abs(vc)))
            avg_e += abse @ dtc
        if nd:
            ux = Bx_sel @ u0c; vx = Bx_sel @ u1c
            uy = By_sel @ u0c; vy = By_sel @ u1c
            avg_d += _vector2d_segment_mean_norm(ux, uy, vx, vy) @ dtc
    return avg_e / duration, avg_d / duration


def _stream_gds_kirchhoff_basis(
    edges, injections, *, reference, time, start, stop, interval_edges,
    fem_elements, columns, slices, capacitive_derivative=False,
    _factor_cache=None, include_branches=True, boundary_metadata=None,
):
    """Exact unit-injection superposition + Gram-matrix RMS + Cauchy-Schwarz streaming solve.

    Solves G * U = E_active ONCE for the K active boundary nodes (K << T) instead of T sparse
    LU back-substitutions, computes exact piecewise-linear RMS via the KxK Gram matrix, and
    when include_branches=False evaluates exact time-domain AVG only on the mathematically
    sufficient Cauchy-Schwarz/Jensen candidate set. Returns None to fall back to the direct
    chunked solver whenever any safety or residual bound cannot be guaranteed strictly.
    """
    import numpy as np
    active_keys = sorted(injections.keys())
    k_active = len(active_keys)
    if k_active == 0 or k_active > 256 or len(time) <= max(4 * k_active, columns):
        return None
    blocked = {'status': 'blocked', 'em_branch_mode': 'gds_kirchhoff_mesh',
               'EM_min_margin': None, 'kirchhoff_em_margin': None,
               'boundary_kcl_residual_a': None, 'boundary_kcl_tolerance_a': None,
               'linear_solve_residual_a': None, 'kcl_residual_a': None,
               'gmin_bound_a': 0., 'kcl_residual_avg_a': None, 'kcl_residual_rms_a': None,
               'kcl_em_impact_dc': None, 'kcl_em_impact_rms': None,
               'avg_abs_ic_net_a': 0., 'rms_ic_net_a': 0.}
    nodes = sorted({e[k] for e in edges for k in ('u', 'v')})
    if not edges or reference not in nodes or set(active_keys) - set(nodes):
        return {**blocked, 'reason': 'missing_or_unknown_mesh_boundary'}
    index = {n: i for i, n in enumerate(nodes)}
    count = len(time)
    j_rows = []
    for nd in active_keys:
        arr = np.asarray(injections[nd], dtype=float)
        if arr.shape != (count,) or not np.isfinite(arr).all():
            return {**blocked, 'reason': 'invalid_boundary_trace'}
        j_rows.append(arr)
    J_full = np.vstack(j_rows)  # (K, T)
    max_rhs = float(np.max(np.abs(J_full)))
    solve_tolerance = min(1e-9, max(1e-15, max_rhs * (1e-6 if capacitive_derivative else 1e-9)))

    cache = {} if _factor_cache is None else _factor_cache
    lock = _cache_lock(cache)
    signature = (reference, tuple((e['u'], e['v'], e['r_ohm'], bool(e.get('fem_stiffness'))) for e in edges))
    with lock:
        if cache.get('signature') != signature:
            cache.clear(); cache['_lock'] = lock; cache['signature'] = signature
        if 'operator' not in cache:
            row, col, data = [], [], []
            adjacency = defaultdict(set)
            for edge in edges:
                u, v = index[edge['u']], index[edge['v']]
                resistance = edge['r_ohm']
                if u == v or not math.isfinite(resistance) or (resistance == 0 or (resistance < 0 and not edge.get('fem_stiffness'))):
                    return {**blocked, 'reason': 'invalid_mesh_resistance'}
                g = 1. / resistance
                row.extend((u, v, u, v)); col.extend((u, v, v, u)); data.extend((g, g, -g, -g))
                adjacency[u].add(v); adjacency[v].add(u)
            unseen = set(range(len(nodes))); components = []; gauges = []
            while unseen:
                seed = index[reference] if index[reference] in unseen else min(unseen)
                seen = {seed}; pending = [seed]
                while pending:
                    for v in adjacency[pending.pop()] - seen:
                        seen.add(v); pending.append(v)
                unseen -= seen; components.append(sorted(seen)); gauges.append(seed)
            keep = [i for i in range(len(nodes)) if i not in gauges]
            try:
                from scipy.sparse import coo_matrix
            except ImportError:
                if len(nodes) > 512:
                    return {**blocked, 'reason': 'scipy_required_for_large_mesh'}
                matrix = np.zeros((len(nodes), len(nodes)))
                np.add.at(matrix, (row, col), data)
                sparse = False
            else:
                matrix = coo_matrix((data, (row, col)), shape=(len(nodes), len(nodes))).tocsc()
                sparse = True
            row_norm = np.asarray(np.abs(matrix).sum(axis=1)).reshape(-1)
            cache['operator'] = (matrix, keep, components, row_norm, sparse)
        matrix, keep, components, row_norm, sparse = cache['operator']
        try:
            arrays = _gds_array_geometry(edges, fem_elements, index, cache)
            segments = _gds_window_segments(time, start, stop, interval_edges)
        except ValueError as exc:
            return {**blocked, 'reason': str(exc)}
        try:
            declared = set((boundary_metadata or {}).get('declared_boundary_nodes', ())) | set(active_keys)
            coefficients = _fem_boundary_coefficients(edges, fem_elements, index, components, keep, cache, declared)
            def _refine_graph(comp_idx):
                try:
                    return _graph_reff_boundary_coefficient(components[comp_idx], edges, index, keep, cache)
                except (ValueError, KeyError, ArithmeticError):
                    return None
            evidence = _boundary_kcl_evidence(
                injections, time, start, stop, interval_edges,
                index=index, components=components, arrays=arrays,
                fem_coefficients=coefficients, metadata=boundary_metadata,
                capacitive_derivative=capacitive_derivative,
                refine_graph_component=_refine_graph,
            )
        except (ValueError, KeyError, ArithmeticError) as exc:
            return {**blocked, 'reason': 'boundary_kcl_fem_bound_unavailable', 'detail': str(exc)}
        blocked.update(evidence)
        if evidence.get('reason'):
            return blocked
        try:
            if not sparse:
                if 'inverse' not in cache:
                    cache['inverse'] = np.linalg.inv(matrix[np.ix_(keep, keep)])
                solver = 'numpy_dense'
            else:
                from scipy.sparse.linalg import splu
                if 'factor' not in cache:
                    cache['factor'] = splu(matrix[keep][:, keep])
                solver = 'scipy_sparse_lu'
            basis_store = cache.setdefault('_unit_basis', {})
            basis_key = tuple(active_keys)
            basis = basis_store.get(basis_key)
            if basis is None:
                unit_rhs = np.zeros((len(nodes), k_active), dtype=float)
                for j, nd in enumerate(active_keys):
                    unit_rhs[index[nd], j] = 1.0
                U = np.zeros_like(unit_rhs)
                if not sparse:
                    U[keep] = cache['inverse'] @ unit_rhs[keep]
                else:
                    factor = cache['factor']
                    U[keep] = factor.solve(unit_rhs[keep])
                    for _ in range(3):
                        err_u = unit_rhs - matrix @ U
                        if float(np.max(np.abs(err_u[keep]))) <= 1e-15:
                            break
                        U[keep] += factor.solve(err_u[keep])
                if not np.isfinite(U).all():
                    return None
                r_unit = np.abs(matrix @ U - unit_rhs)
                col_max_err = np.max(r_unit[keep], axis=0) if keep else np.zeros(k_active, dtype=float)
                keep_set = set(keep)
                active_node_to_col = {index[nd]: j for j, nd in enumerate(active_keys)}
                comp_bounds = []
                for component in components:
                    ck = [i for i in component if i in keep_set]
                    if not ck:
                        continue
                    c_rn = float(np.max(row_norm[ck]))
                    c_err = np.max(r_unit[ck], axis=0)
                    c_rhs_cols = [active_node_to_col[i] for i in ck if i in active_node_to_col]
                    # Pick the component node with largest unit-voltage L2 norm as an exact
                    # lower-bound witness for max(|V_component(t)|) at every sample.
                    u_ck = U[ck]
                    v_row_idx = int(np.argmax(np.sum(u_ck * u_ck, axis=1)))
                    comp_bounds.append((c_rn, c_err, c_rhs_cols, u_ck[v_row_idx].copy()))
                B_edge = (U[arrays['u_idx']] - U[arrays['v_idx']]) / arrays['r_ohm'][:, None]
                B_fem = (
                    np.einsum('eic,eik->eck', arrays['fem_grad'], U[arrays['fem_nodes']]) / arrays['fem_sheet'][:, None, None]
                    if len(fem_elements) else np.empty((0, 2, k_active), dtype=float)
                )
                B_man = _manhattan_cell_density(B_edge, arrays)
                B_all = np.concatenate((B_fem, B_man), axis=0) if len(B_man) else B_fem
                basis = (B_edge, B_all, col_max_err, comp_bounds)
                basis_store[basis_key] = basis
                if len(basis_store) > 2:
                    basis_store.pop(next(iter(basis_store)))
            B_edge, B_all, col_max_err, comp_bounds = basis
        except (ValueError, RuntimeError, np.linalg.LinAlgError):
            return None
        cache_meta = {
            k: cache[k] for k in (
                'boundary_sensitivity_seconds',
                'boundary_sensitivity_rhs_columns',
                'boundary_sensitivity_unit_residual_a',
            ) if k in cache
        }

    # Exact global triangle-inequality upper bound on linear solve residual & per-component
    # normwise backward error across all samples (mirrors solve_gds_kirchhoff line 3295).
    abs_J = np.abs(J_full)
    residual_bound = float(np.max(col_max_err @ abs_J)) if count else 0.0
    backward_error_bound = 0.0
    if count and comp_bounds:
        for c_rn, c_err, c_rhs_cols, u_witness in comp_bounds:
            local_ub = float(np.max(c_err @ abs_J))
            v_lb = float(np.max(np.abs(u_witness @ J_full)))
            rhs_c = float(np.max(abs_J[c_rhs_cols])) if c_rhs_cols else 0.0
            scale_lb = c_rn * v_lb + rhs_c
            be_c = local_ub / scale_lb if scale_lb > 0.0 else (0.0 if local_ub == 0.0 else math.inf)
            if be_c > backward_error_bound:
                backward_error_bound = be_c
    if (
        not math.isfinite(residual_bound)
        or residual_bound >= 1e-9
        or (residual_bound > solve_tolerance and backward_error_bound > 1e-12)
    ):
        return None

    indices, left, right, dt = segments
    duration = float(dt.sum())
    if duration <= 0.0:
        raise ValueError('Transient observation window is empty')
    a = J_full[:, indices]
    b = J_full[:, indices + 1]
    if np.any(left != 0.0) or np.any(right != 1.0):
        d = b - a
        U0 = a + d * left
        U1 = a + d * right
    else:
        U0 = a
        U1 = b

    # Exact signed-mean injection & KxK piecewise-linear RMS Gram matrix (O(K^2 * S)).
    j_bar = ((0.5 * (U0 + U1)) @ dt) / duration
    w3 = dt / (3.0 * duration)
    U0w = U0 * w3
    U1w = U1 * w3
    G = U0w @ U0.T + U1w @ U1.T + 0.5 * (U0w @ U1.T + U1w @ U0.T)

    edge_rms = np.sqrt(np.maximum(0.0, np.sum((B_edge @ G) * B_edge, axis=1)))
    edge_lb = np.abs(B_edge @ j_bar)
    n_fem = len(fem_elements)
    n_all = len(B_all)
    if n_all:
        Bx = B_all[:, 0, :]
        By = B_all[:, 1, :]
        all_rms = np.sqrt(np.maximum(0.0, np.sum((Bx @ G) * Bx, axis=1) + np.sum((By @ G) * By, axis=1)))
        all_lb = np.hypot(Bx @ j_bar, By @ j_bar)
    else:
        Bx = np.empty((0, k_active), dtype=float)
        By = np.empty((0, k_active), dtype=float)
        all_rms = np.zeros(0, dtype=float)
        all_lb = np.zeros(0, dtype=float)

    if include_branches:
        sel_e = np.arange(len(B_edge), dtype=np.intp)
        sel_d = np.arange(n_all, dtype=np.intp)
        avg_e_sel, avg_d_sel = _eval_basis_avg_chunks(
            B_edge[sel_e], Bx[sel_d], By[sel_d], U0, U1, dt, duration,
        )
        edge_avg = avg_e_sel
        all_avg = avg_d_sel
    else:
        # Two-pass exact Cauchy-Schwarz + Jensen candidate pruning:
        # Pass 1 evaluates exact AVG on at most 32 top-u_hi seeds per family (~2 ms),
        # which immediately yields tight exact floors u_k_floor & tightened d_ub even on
        # pure-AC / flying-capacitor nets where signed mean current j_bar == 0.
        f_rms, m_rms = all_rms[:n_fem], all_rms[n_fem:]
        f_lb, m_lb = all_lb[:n_fem], all_lb[n_fem:]

        def _top_hi_seeds(r_vals, dc_lim, rms_lim, k=32):
            n = len(r_vals)
            if n == 0:
                return np.empty(0, dtype=np.intp)
            if n <= k:
                return np.arange(n, dtype=np.intp)
            u_hi = np.zeros(n, dtype=float)
            v_d = np.isfinite(dc_lim) & (dc_lim > 0.)
            v_r = np.isfinite(rms_lim) & (rms_lim > 0.)
            np.divide(r_vals * 1000., dc_lim, out=u_hi, where=v_d)
            if np.any(v_r):
                u_r = np.zeros(n, dtype=float)
                np.divide(r_vals * 1000., rms_lim, out=u_r, where=v_r)
                u_hi = np.maximum(u_hi, u_r)
            return np.sort(np.argpartition(u_hi, n - k)[n - k:])

        seed_e = _top_hi_seeds(edge_rms, arrays['dc_limit_ma'], arrays['rms_limit_ma'])
        seed_f = _top_hi_seeds(f_rms, arrays['fem_dc'], arrays['fem_rms'])
        seed_m = _top_hi_seeds(m_rms, arrays['man_dc'], arrays['man_rms'])
        seed_d = np.concatenate((seed_f, n_fem + seed_m)) if (len(seed_f) or len(seed_m)) else np.empty(0, dtype=np.intp)
        seed_avg_e, seed_avg_d = _eval_basis_avg_chunks(
            B_edge[seed_e], Bx[seed_d], By[seed_d], U0, U1, dt, duration,
        )
        edge_avg = edge_lb.copy()
        if len(seed_e):
            edge_avg[seed_e] = seed_avg_e
        all_avg = all_lb.copy()
        if len(seed_d):
            all_avg[seed_d] = seed_avg_d

        def _seed_floor(seed_idx, avg_vals, r_vals, dc_lim, rms_lim, k=32):
            if len(seed_idx) < k:
                return 0.0
            v_d = np.isfinite(dc_lim[seed_idx]) & (dc_lim[seed_idx] > 0.)
            v_r = np.isfinite(rms_lim[seed_idx]) & (rms_lim[seed_idx] > 0.)
            u = np.zeros(len(seed_idx), dtype=float)
            np.divide(avg_vals[seed_idx] * 1000., dc_lim[seed_idx], out=u, where=v_d)
            if np.any(v_r):
                u_r = np.zeros(len(seed_idx), dtype=float)
                np.divide(r_vals[seed_idx] * 1000., rms_lim[seed_idx], out=u_r, where=v_r)
                u = np.maximum(u, u_r)
            return float(np.min(u))

        fl_e = _seed_floor(seed_e, edge_avg, edge_rms, arrays['dc_limit_ma'], arrays['rms_limit_ma'])
        fl_f = _seed_floor(seed_f, all_avg[:n_fem], f_rms, arrays['fem_dc'], arrays['fem_rms'])
        fl_m = _seed_floor(seed_m, all_avg[n_fem:], m_rms, arrays['man_dc'], arrays['man_rms'])

        # Compute exact global achievable upper bound on min |u - 1| across all 6 channels.
        d_ub = math.inf
        for seed_idx, avg_vals, r_vals, lb_vals, dc_lim, rms_lim in (
            (seed_e, edge_avg, edge_rms, edge_lb, arrays['dc_limit_ma'], arrays['rms_limit_ma']),
            (seed_f, all_avg[:n_fem], f_rms, f_lb, arrays['fem_dc'], arrays['fem_rms']),
            (seed_m, all_avg[n_fem:], m_rms, m_lb, arrays['man_dc'], arrays['man_rms']),
        ):
            v_r = np.isfinite(rms_lim) & (rms_lim > 0.)
            if np.any(v_r):
                d_ub = min(d_ub, float(np.min(np.abs((r_vals[v_r] * 1000.) / rms_lim[v_r] - 1.))))
            if len(seed_idx):
                v_sd = np.isfinite(dc_lim[seed_idx]) & (dc_lim[seed_idx] > 0.)
                if np.any(v_sd):
                    s_dc = seed_idx[v_sd]
                    d_ub = min(d_ub, float(np.min(np.abs((avg_vals[s_dc] * 1000.) / dc_lim[s_dc] - 1.))))
            v_d = np.isfinite(dc_lim) & (dc_lim > 0.)
            if np.any(v_d):
                u_hi_d = (r_vals[v_d] * 1000.) / dc_lim[v_d]
                u_lo_d = (lb_vals[v_d] * 1000.) / dc_lim[v_d]
                d_ub = min(d_ub, float(np.min(np.maximum(np.abs(u_lo_d - 1.), np.abs(u_hi_d - 1.)))))

        # Pass 2 evaluates exact AVG only on remaining non-seed candidates.
        cand_e = _select_exact_avg_candidates(edge_rms, edge_lb, arrays['dc_limit_ma'], arrays['rms_limit_ma'], global_d_ub=d_ub, u_k_floor=fl_e)
        cand_f = _select_exact_avg_candidates(f_rms, f_lb, arrays['fem_dc'], arrays['fem_rms'], global_d_ub=d_ub, u_k_floor=fl_f)
        cand_m = _select_exact_avg_candidates(m_rms, m_lb, arrays['man_dc'], arrays['man_rms'], global_d_ub=d_ub, u_k_floor=fl_m)
        cand_d = np.concatenate((cand_f, n_fem + cand_m)) if (len(cand_f) or len(cand_m)) else np.empty(0, dtype=np.intp)
        rem_e = np.setdiff1d(cand_e, seed_e, assume_unique=True) if len(cand_e) else cand_e
        rem_d = np.setdiff1d(cand_d, seed_d, assume_unique=True) if len(cand_d) else cand_d
        if len(rem_e) or len(rem_d):
            rem_avg_e, rem_avg_d = _eval_basis_avg_chunks(
                B_edge[rem_e], Bx[rem_d], By[rem_d], U0, U1, dt, duration,
            )
            if len(rem_e):
                edge_avg[rem_e] = rem_avg_e
            if len(rem_d):
                all_avg[rem_d] = rem_avg_d

    boundary_residual = evidence['boundary_kcl_residual_a']
    result = {
        **evidence,
        'status': 'measured',
        'component_count': len(components),
        'em_branch_mode': 'gds_kirchhoff_mesh',
        'solver': solver,
        'kcl_residual_a': max(residual_bound, boundary_residual),
        'linear_solve_backward_error': backward_error_bound,
        'linear_solve_residual_a': residual_bound,
        'reference_node': reference,
        'boundary_sensitivity_method': (
            'declared_boundary_unit_response+graph_effective_resistance_bound'
            if fem_elements and evidence.get('boundary_kcl_reff_used') else
            'declared_boundary_unit_response' if fem_elements else
            'graph_effective_resistance_bound' if evidence.get('boundary_kcl_reff_used') else
            'ordinary_graph_bound'
        ),
        **cache_meta,
        'reference_voltage_v': 0.,
        'li1_em_status': 'not_in_pdk_lef',
        'via_rms_status': 'not_in_pdk_lef',
        'rhs_blocks': len(slices),
        'factorizations': 1,
        'waveform_storage': 'bounded RHS blocks; exact interval statistics',
    }
    return _finish_gds_statistics(
        result, arrays, (edge_avg, edge_rms, all_avg, all_rms), edges, fem_elements,
        include_branches=include_branches,
    )


def _stream_gds_kirchhoff(edges, injections, *, reference, time, start, stop,
                          interval_edges, fem_elements, columns, capacitive_derivative=False,
                          _factor_cache=None, include_branches=True, boundary_metadata=None):
    """Bound RHS memory and accumulate exact integrals without branch dicts."""
    import numpy as np
    cache={} if _factor_cache is None else _factor_cache
    evidence={}
    boundary_input=(injections,time,start,stop,interval_edges)
    result=None;duration=0.;residual=0.;backward=0.;boundary_residual=0.;blocks=0
    linear_residual=0.;boundary_tolerance=0.;boundary_ratio=0.;fem_ratio=0.;component_checks=[]
    kcl_floor_source=None;kcl_folded_into_policy_b=False
    lo=time[0] if start is None else start;hi=time[-1] if stop is None else stop
    if not time[0]<=lo<hi<=time[-1]:raise ValueError('Invalid transient observation window')
    if interval_edges is not None:
        step=max(1,columns//2)
        slices=[(2*i,2*min(i+step,len(interval_edges)-1),interval_edges[i:min(i+step,len(interval_edges)-1)+1])
                for i in range(0,len(interval_edges)-1,step)]
    else:
        step=max(1,columns-1)
        slices=[(i,min(i+step+1,len(time)),None) for i in range(0,len(time)-1,step)]
    basis_result = _stream_gds_kirchhoff_basis(
        edges, injections, reference=reference, time=time, start=start, stop=stop,
        interval_edges=interval_edges, fem_elements=fem_elements, columns=columns,
        slices=slices, capacitive_derivative=capacitive_derivative,
        _factor_cache=cache, include_branches=include_branches,
        boundary_metadata=boundary_metadata,
    )
    if basis_result is not None:
        return basis_result
    for a,b,boundaries in slices:
        left,right=max(lo,time[a]),min(hi,time[b-1]);weight=max(0.,right-left)
        row=solve_gds_kirchhoff(edges,{n:v[a:b] for n,v in injections.items()},reference=reference,
            time=time[a:b],start=left if weight else None,stop=right if weight else None,
            interval_edges=boundaries,fem_elements=fem_elements,_factor_cache=cache,_keep_waveforms=False,
            capacitive_derivative=capacitive_derivative,_array_statistics=True,
            boundary_metadata=boundary_metadata,_boundary_input=boundary_input,_boundary_evidence=evidence)
        if row['status']!='measured':return row
        residual=max(residual,row['kcl_residual_a']);backward=max(backward,row['linear_solve_backward_error'])
        boundary_residual=max(boundary_residual,row['boundary_kcl_residual_a']);blocks+=1
        linear_residual=max(linear_residual,row['linear_solve_residual_a'])
        boundary_tolerance=max(boundary_tolerance,row['boundary_kcl_tolerance_a'])
        boundary_ratio=max(boundary_ratio,row['boundary_kcl_em_ratio'])
        fem_ratio=max(fem_ratio,row['boundary_kcl_fem_ratio'])
        if row.get('kcl_floor_source'):
            kcl_floor_source=row['kcl_floor_source']
        if row.get('kcl_folded_into_policy_b'):
            kcl_folded_into_policy_b=True
        if not component_checks:component_checks=[dict(c) for c in row['boundary_kcl_components']]
        else:
            for target,current in zip(component_checks,row['boundary_kcl_components']):
                for key in ('boundary_kcl_residual_a','boundary_kcl_tolerance_a','boundary_kcl_em_ratio','boundary_kcl_fem_ratio'):
                    target[key]=max(target[key],current[key])
        statistics=row.pop('_statistics')
        if not weight:continue
        integrals=[v*weight if i%2==0 else v*v*weight for i,v in enumerate(statistics)]
        if result is None:result=row;total=integrals
        else:
            for target,value in zip(total,integrals):target+=value
        duration+=weight
    if result is None:raise ValueError('Transient observation window is empty')
    statistics=[v/duration if i%2==0 else np.sqrt(v/duration) for i,v in enumerate(total)]
    result.update(kcl_residual_a=residual,linear_solve_backward_error=backward,
                  boundary_kcl_residual_a=boundary_residual,rhs_blocks=blocks,factorizations=1,
                  linear_solve_residual_a=linear_residual,boundary_kcl_tolerance_a=boundary_tolerance,
                  boundary_kcl_em_ratio=boundary_ratio,boundary_kcl_components=component_checks,
                  boundary_kcl_fem_ratio=fem_ratio,
                  **({'kcl_floor_source':kcl_floor_source} if kcl_floor_source else {}),
                  **({'kcl_folded_into_policy_b':True} if kcl_folded_into_policy_b else {}),
                  waveform_storage='bounded RHS blocks; exact interval statistics')
    return _finish_gds_statistics(result,cache['arrays'],statistics,edges,fem_elements,include_branches=include_branches)


def solve_gds_kirchhoff(edges, injections_a, *, reference, time=None, start=None, stop=None,
                        interval_edges=None, fem_elements=(), _factor_cache=None, _keep_waveforms=True,
                        capacitive_derivative=False, include_branches=True, _array_statistics=False,
                        boundary_metadata=None, _boundary_input=None, _boundary_evidence=None):
    """Solve a resistor mesh, with signed current INTO each boundary node.

    All boundary traces must be simultaneous, never independent peak/RMS
    envelopes. Grounding is a voltage gauge only: it does not supply a missing
    current or repair KCL. Sparse factorization is reused for the whole trace.
    Exact refers to Kirchhoff currents on this mesh, not a continuum FEM solve.
    """
    import numpy as np
    blocked = {'status': 'blocked', 'em_branch_mode': 'gds_kirchhoff_mesh',
               'EM_min_margin': None, 'kirchhoff_em_margin': None,
               'boundary_kcl_residual_a':None,'boundary_kcl_tolerance_a':None,
               'linear_solve_residual_a':None,'kcl_residual_a':None,
               'gmin_bound_a':0.,'kcl_residual_avg_a':None,'kcl_residual_rms_a':None,
               'kcl_em_impact_dc':None,'kcl_em_impact_rms':None,
               'avg_abs_ic_net_a':0.,'rms_ic_net_a':0.}
    nodes = sorted({e[k] for e in edges for k in ('u', 'v')})
    if not edges or reference not in nodes or set(injections_a)-set(nodes):
        return {**blocked, 'reason': 'missing_or_unknown_mesh_boundary'}
    if time is not None and _keep_waveforms:
        columns=max(2,min(128,2000000//len(nodes)))
        if len(time)>columns:
            if any(not hasattr(v,'__len__') or len(v)!=len(time) for v in injections_a.values()):
                return {**blocked,'reason':'invalid_boundary_trace'}
            return _stream_gds_kirchhoff(edges,injections_a,reference=reference,time=time,start=start,stop=stop,
                interval_edges=interval_edges,fem_elements=fem_elements,columns=columns,
                capacitive_derivative=capacitive_derivative, _factor_cache=_factor_cache, include_branches=include_branches,
                boundary_metadata=boundary_metadata)
    index = {n: i for i, n in enumerate(nodes)}
    count = len(time) if time is not None else 1
    rhs = np.zeros((len(nodes), count))
    for node, values in injections_a.items():
        values = np.asarray(values if time is not None else [values], dtype=float)
        if values.shape != (count,) or not np.isfinite(values).all():
            return {**blocked, 'reason': 'invalid_boundary_trace'}
        rhs[index[node]] = values
    boundary_residual = float(np.max(np.abs(np.sum(rhs, axis=0))))
    max_rhs=float(np.max(np.abs(rhs)))
    # Keep the numerical/backward-error criterion independent of the SPICE
    # boundary tolerance. A grounded Laplacian row equals -sum(I), not solve
    # error; only non-gauge rows test the internal linear system.
    solve_tolerance=min(1e-9,max(1e-15,max_rhs*(1e-6 if capacitive_derivative else 1e-9)))
    blocked.update(boundary_kcl_residual_a=boundary_residual,boundary_kcl_tolerance_a=None,
                   kcl_residual_a=boundary_residual)
    if capacitive_derivative and time is None:
        return {**blocked,'reason':'capacitive_derivative_requires_transient'}
    # Mesh topology/conductance and the voltage gauge define the operator.
    # Validate the signature on reuse so a changed resistor cannot use stale LU.
    cache={} if _factor_cache is None else _factor_cache
    lock=_cache_lock(cache)
    signature=(reference,tuple((e['u'],e['v'],e['r_ohm'],bool(e.get('fem_stiffness'))) for e in edges))
    with lock:
        if cache.get('signature')!=signature:
            cache.clear();cache['_lock']=lock;cache['signature']=signature
        if 'operator' not in cache:
            row, col, data = [], [], []
            adjacency = defaultdict(set)
            for edge in edges:
                u, v = index[edge['u']], index[edge['v']]
                resistance = edge['r_ohm']
                if u == v or not math.isfinite(resistance) or (resistance == 0 or (resistance < 0 and not edge.get('fem_stiffness'))):
                    return {**blocked, 'reason': 'invalid_mesh_resistance'}
                g = 1./resistance
                row.extend((u, v, u, v)); col.extend((u, v, v, u)); data.extend((g, g, -g, -g))
                adjacency[u].add(v); adjacency[v].add(u)
            unseen=set(range(len(nodes))); components=[]; gauges=[]
            while unseen:
                seed=index[reference] if index[reference] in unseen else min(unseen)
                seen={seed};pending=[seed]
                while pending:
                    for v in adjacency[pending.pop()]-seen:
                        seen.add(v);pending.append(v)
                unseen-=seen; components.append(sorted(seen));gauges.append(seed)
            keep=[i for i in range(len(nodes)) if i not in gauges]
            try:
                from scipy.sparse import coo_matrix
            except ImportError:
                if len(nodes)>512:return {**blocked,'reason':'scipy_required_for_large_mesh'}
                matrix=np.zeros((len(nodes),len(nodes)))
                np.add.at(matrix,(row,col),data)
                sparse=False
            else:
                matrix=coo_matrix((data,(row,col)),shape=(len(nodes),len(nodes))).tocsc();sparse=True
            row_norm=np.asarray(np.abs(matrix).sum(axis=1)).reshape(-1)
            cache['operator']=(matrix,keep,components,row_norm,sparse)
        matrix,keep,components,row_norm,sparse=cache['operator']
        try:
            arrays=_gds_array_geometry(edges,fem_elements,index,cache)
            segments=None if time is None else _gds_window_segments(time,start,stop,interval_edges)
        except ValueError as exc:return {**blocked,'reason':str(exc)}
        # Streaming blocks share evidence evaluated on the FULL active window.
        evidence={} if _boundary_evidence is None else _boundary_evidence
        if not evidence:
            source=_boundary_input or (injections_a,time,start,stop,interval_edges)
            try:
                declared=set((boundary_metadata or {}).get('declared_boundary_nodes',()))|set(injections_a)
                coefficients=_fem_boundary_coefficients(edges,fem_elements,index,components,keep,cache,declared)
                def _refine_graph(comp_idx):
                    try:
                        return _graph_reff_boundary_coefficient(components[comp_idx],edges,index,keep,cache)
                    except (ValueError,KeyError,ArithmeticError):
                        return None
                evidence.update(_boundary_kcl_evidence(*source,index=index,components=components,
                    arrays=arrays,fem_coefficients=coefficients,metadata=boundary_metadata,
                    capacitive_derivative=capacitive_derivative,
                    refine_graph_component=_refine_graph))
            except (ValueError,KeyError,ArithmeticError) as exc:
                return {**blocked,'reason':'boundary_kcl_fem_bound_unavailable','detail':str(exc)}
        blocked.update(evidence)
        if evidence.get('reason'):return blocked
        boundary_residual=evidence['boundary_kcl_residual_a']
        volts = np.zeros_like(rhs)
        try:
            if not sparse:
                if 'inverse' not in cache:
                    cache['inverse']=np.linalg.inv(matrix[np.ix_(keep,keep)])
                volts[keep]=cache['inverse']@rhs[keep]
                solver = 'numpy_dense'
            else:
                from scipy.sparse.linalg import splu
                if 'factor' not in cache:
                    cache['factor']=splu(matrix[keep][:,keep])
                factor=cache['factor']
                volts[keep] = factor.solve(rhs[keep])
                # Reuse the same LU for residual correction on ill-conditioned
                # sheet/contact meshes; no second factorization or KCL repair.
                for _ in range(3):
                    error=rhs-matrix@volts
                    if float(np.max(np.abs(error[keep])))<=solve_tolerance:break
                    volts[keep]+=factor.solve(error[keep])
                solver = 'scipy_sparse_lu'
        except (ValueError, RuntimeError, np.linalg.LinAlgError) as exc:
            return {**blocked, 'reason': 'mesh_solve_failed: '+str(exc)}
        cache_meta={k:cache[k] for k in ('boundary_sensitivity_seconds','boundary_sensitivity_rhs_columns',
                                         'boundary_sensitivity_unit_residual_a') if k in cache}
    error=np.abs(matrix@volts-rhs)
    residual=float(np.max(error[keep]))
    # Per-connected-component normwise backward error accounts for cancellation on a
    # high-conductance rail. The independent boundary KCL guard above remains
    # strict; this numerical test never discards a terminal current.
    backward_error=0.
    keep_set=set(keep)
    for component in components:
        component=[i for i in component if i in keep_set]
        scale=float(np.max(row_norm[component])*np.max(np.abs(volts[component]))+np.max(np.abs(rhs[component])))
        local=float(np.max(error[component]))
        backward_error=max(backward_error,local/scale if scale else (0. if local==0 else math.inf))
    if not np.isfinite(volts).all() or not math.isfinite(residual) or residual >= 1e-9 or (residual>solve_tolerance and backward_error>1e-12):
        return {**blocked, 'reason': 'linear_solve_residual_failed', 'kcl_residual_a': max(residual,boundary_residual),
                'linear_solve_residual_a':residual,'linear_solve_backward_error':backward_error}
    currents=(volts[arrays['u_idx']]-volts[arrays['v_idx']])/arrays['r_ohm'][:,None]
    density=np.einsum('eic,eit->ect',arrays['fem_grad'],volts[arrays['fem_nodes']])/arrays['fem_sheet'][:,None,None]
    man_density=_manhattan_cell_density(currents,arrays)
    all_density=np.concatenate((density,man_density),axis=0) if len(man_density) else density
    statistics=_gds_array_statistics(currents,all_density,segments)
    result={**evidence,'status':'measured','component_count':len(components),'em_branch_mode':'gds_kirchhoff_mesh',
            'solver':solver,'kcl_residual_a':max(residual,boundary_residual),
            'linear_solve_backward_error':backward_error,'linear_solve_residual_a':residual,'reference_node':reference,
            'boundary_sensitivity_method':(
                'declared_boundary_unit_response+graph_effective_resistance_bound'
                if fem_elements and evidence.get('boundary_kcl_reff_used') else
                'declared_boundary_unit_response' if fem_elements else
                'graph_effective_resistance_bound' if evidence.get('boundary_kcl_reff_used') else
                'ordinary_graph_bound'),
            **cache_meta,
            'reference_voltage_v':0.,'li1_em_status':'not_in_pdk_lef','via_rms_status':'not_in_pdk_lef'}
    if _array_statistics:return {**result,'_statistics':statistics}
    return _finish_gds_statistics(result,arrays,statistics,edges,fem_elements,include_branches=include_branches,
                                  currents=currents if _keep_waveforms else None)


def polygon_sheet_fem(boxes, polygons, features, *, unit_um, sheet_ohm, layer, pitch_um=.07):
    """Conforming P1 isotropic FEM on exact clipped GDS polygons.

    Only non-Manhattan components use this mesh. Rational clipping preserves
    their boundaries. Numerical resolution (70 nm default) is disclosed and
    is not an invented conductor width or EM limit. Local J is grad(V)/Rsh.
    """
    from fractions import Fraction
    from analog_env.gds_exact_polygons import rectangle, clip, bounds, signed_area, cross, contains
    pieces=[]; pitch=max(1,int(round(pitch_um/float(unit_um))))
    def half_plane(poly,a,b,inside):
        out=[]
        for p,q in zip(poly,poly[1:]+poly[:1]):
            cp,cq=cross(a,b,p),cross(a,b,q)
            if (cp>=0 if inside else cp<=0):out.append(p)
            if (cp<0)!=(cq<0):
                t=Fraction(cp,cp-cq);out.append((p[0]+t*(q[0]-p[0]),p[1]+t*(q[1]-p[1])))
        return list(dict.fromkeys(out))
    def subtract(subject,mask):
        out=[]; remaining=subject
        for a,b in zip(mask,mask[1:]+mask[:1]):
            outside=half_plane(remaining,a,b,False)
            if len(outside)>=3 and signed_area(outside):out.append(outside)
            remaining=half_plane(remaining,a,b,True)
            if len(remaining)<3 or not signed_area(remaining):break
        return out
    # Drawing polygons may overlap at jogs. Form their exact disjoint union;
    # adding overlapping triangles would double the local sheet conductance.
    footprints=[rectangle(b) for b in boxes]
    for polygon in polygons:
        remaining=[polygon];index=SpatialIndex([(bounds(p),p) for p in footprints])
        for _,mask in index.query(bounds(polygon)):
            remaining=[part for p in remaining for part in subtract(p,mask)]
        footprints.extend(remaining)
    feature_set={tuple(map(Fraction,p)) for p in features}
    for polygon in footprints:
        x0,y0,x1,y1=bounds(polygon)
        for x in range(int(x0)//pitch*pitch,int(x1)+1,pitch):
            strip=clip(polygon,rectangle((x,y0-1,x+pitch,y1+1)))
            if len(strip)<3 or not signed_area(strip):continue
            sy0,sy1=bounds(strip)[1],bounds(strip)[3]
            for y in range(int(sy0)//pitch*pitch,int(sy1)+1,pitch):
                p=clip(strip,rectangle((x,y,x+pitch,y+pitch)))
                # Remove repeated intersection vertices, not collinear seams.
                p=list(dict.fromkeys(tuple(q) for q in p))
                if len(p)>=3 and signed_area(p):
                    if signed_area(p)<0:p.reverse()
                    pieces.append(p)
    # Every polygon edge sees the same vertices, including T junctions and
    # exact contact points. Fan triangulation then gives conforming elements.
    points={q for p in pieces for q in p}|{tuple(map(Fraction,p)) for p in features}
    bins=defaultdict(set)
    for p in points: bins[int(p[0])//pitch,int(p[1])//pitch].add(p)
    triangles=[]
    for polygon in pieces:
        x0,y0,x1,y1=bounds(polygon)
        nearby=set().union(*(bins[x,y] for x in range(int(x0)//pitch-1,int(x1)//pitch+2)
                            for y in range(int(y0)//pitch-1,int(y1)//pitch+2)))
        boundary=[]
        for a,b in zip(polygon,polygon[1:]+polygon[:1]):
            along=[q for q in nearby if cross(a,b,q)==0 and min(a[0],b[0])<=q[0]<=max(a[0],b[0])
                   and min(a[1],b[1])<=q[1]<=max(a[1],b[1])]
            along.sort(key=lambda q:(q[0]-a[0])**2+(q[1]-a[1])**2)
            boundary.extend(along[:-1])
        center=tuple(sum(p[i] for p in polygon)/Fraction(len(polygon)) for i in (0,1))
        local=[[center,a,b] for a,b in zip(boundary,boundary[1:]+boundary[:1]) if cross(center,a,b)>0]
        for feature in feature_set & nearby:
            q=feature
            if q in boundary or q==center or not contains(polygon,*q):continue
            updated=[]
            for tri in local:
                if contains(tri,*q):
                    updated.extend([[q,a,b] for a,b in zip(tri,tri[1:]+tri[:1]) if cross(q,a,b)>0])
                else: updated.append(tri)
            local=updated
        triangles.extend(local)
    vertices=sorted({p for t in triangles for p in t}); ids={p:i for i,p in enumerate(vertices)}
    stiffness=defaultdict(float);elements=[]
    for tri in triangles:
        coords=[(float(x)*float(unit_um),float(y)*float(unit_um)) for x,y in tri]
        area2=float(cross(*tri))*float(unit_um)**2
        grad=[((coords[(i+1)%3][1]-coords[(i+2)%3][1])/area2,
               (coords[(i+2)%3][0]-coords[(i+1)%3][0])/area2) for i in range(3)]
        nodes=[ids[p] for p in tri]
        for i in range(3):
            for j in range(i+1,3):
                g=-area2/(2*sheet_ohm)*sum(a*b for a,b in zip(grad[i],grad[j]))
                stiffness[tuple(sorted((nodes[i],nodes[j])))]+=g
        elements.append({'nodes':nodes,'grad_per_um':grad,'layer':layer,'sheet_ohm':sheet_ohm,'area_um2':area2/2})
    edges=[{'u':a,'v':b,'r_ohm':1/g,'layer':layer,'fem_stiffness':True}
           for (a,b),g in stiffness.items() if abs(g)>1e-16]
    if any(tuple(map(Fraction,p)) not in ids for p in features):raise ValueError('FEM feature outside exact conductor')
    return {'edges':edges,'elements':elements,'vertices':vertices,'feature_nodes':{tuple(p):ids[tuple(p)] for p in features},
            'pitch_um':pitch*float(unit_um)}


def build_gds_resistive_mesh(gds_path, net_name, *, precomputed=None, physical_binding=None, top_cell=None):
    """Hybrid cell-centered finite volume / isotropic polygon FEM on real GDS.

    Each seam uses its exact shared width and the two half-cell lengths normal
    to that seam. Every via cut remains an individual resistor. LI resistance
    is included even though LEF publishes no LI EM limit. Non-Manhattan
    components use a conforming P1 FEM; ambiguous landings are never shorted.
    Contacts are at exact licon centers; no device-center/nearest-net matching.
    """
    from fractions import Fraction
    if physical_binding is not None:
        precomputed=physical_binding['precomputed']
    if precomputed is None:
        geom = read_gds(gds_path, top_cell=top_cell); conn = Connectivity(geom)
    else:
        geom, conn = precomputed
    matches = [n for n, labels in conn.net_labels.items()
               if any(label.casefold() == net_name.casefold() for label in labels)]
    if physical_binding is not None:
        matches=[physical_binding['net_ids'][net_name]]
    if len(matches) != 1:
        raise ValueError('Missing or disconnected labeled GDS net: '+net_name)
    net = matches[0]; unit = float(geom.unit_um)
    components = {n: boxes for n, (layer, boxes) in enumerate(conn.nodes)
                  if conn.net(n) == net and (layer in SKY130_SHEET_OHM or physical_binding is not None)}
    oblique={n for n in components if conn.node_polygons.get(n)}
    features = defaultdict(list); ports = {}; contacts = {}; vias = [];cap_groups={}
    ties=defaultdict(list)
    sheet=dict(SKY130_SHEET_OHM)
    if physical_binding is not None:
        for n in components:
            layer=conn.nodes[n][0]
            if layer in ('diff','tap','poly'):
                material=conn.em_material[n]
                if material is None: raise ValueError('Unclassified diffusion implant')
                sheet[n]=SKY130_FEOL_SHEET_OHM[material]
        contacts={v['contact_id']:v for v in physical_binding['bindings'].values() if v['net']==net_name}
        for contact in contacts.values():
            features[contact['component']].extend(contact.get('distributed_points',[contact['point_dbu']]))
            ambiguity=contact.get('c_ambiguity')
            if ambiguity:
                cap_groups[ambiguity['key']]=ambiguity
                for hit in ambiguity['landings']:features[hit['component']].append(hit['point_dbu'])
            if contact.get('electrode_boxes'):
                ties['electrode:'+contact['contact_id']].append((contact['component'],contact['electrode_boxes']))
        device_points_by_comp=defaultdict(list)
        for cid,contact in contacts.items():
            if not contact.get('is_parasitic_cap'):
                device_points_by_comp[contact['component']].extend(
                    contact.get('distributed_points',[contact['point_dbu']]))
        for record in physical_binding['ports'].get(net_name,[]):
            n=record['component']; x,y=record['point_dbu']
            ports[record['layer'],x,y]=n; features[n].append((x,y))
            # Never collapse a merged routing polygon that also contains bound
            # device terminals (e.g., a port label placed on a merged met3 MiM
            # bottom plate) into an equipotential port tie; preserve its finite
            # sheet resistance and inject at the exact port landing cell.
            if not any(_point_in_box(px,py,b) for px,py in device_points_by_comp.get(n,())
                       for b in record['boxes']):
                ties['port'].append((n,record['boxes']))
        for n in components:
            if conn.nodes[n][0] in ('mim1','mim2'):
                ties['mim:'+str(n)].append((n,components[n]))
        for cut in sorted(set(conn.layers.get('licon',[]))):
            x,y=(cut[0]+cut[2])/2,(cut[1]+cut[3])/2
            lower=[n for n in components if conn.nodes[n][0] in ('diff','tap','poly')
                   and any(_point_in_box(x,y,b) for b in components[n])]
            if not lower: continue
            upper=[n for n in components if conn.nodes[n][0]=='li1' and any(_point_in_box(x,y,b) for b in components[n])]
            if len(lower)!=1 or len(upper)!=1: raise ValueError('Ambiguous licon physical material: '+str((cut,[(n,conn.nodes[n][0]) for n in lower],upper)))
            a,b=lower[0],upper[0]; resistance=SKY130_LICON_OHM[conn.em_material[a]]
            vias.append(('licon',a,b,x,y,resistance));features[a].append((x,y));features[b].append((x,y))
        for layer,a,b,x,y,resistance in conn.em_special_vias:
            if a in components and b in components:
                vias.append((layer,a,b,x,y,resistance));features[a].append((x,y));features[b].append((x,y))
    from analog_env.gds_exact_polygons import contains
    def in_component(n,x,y):
        return (any(_point_in_box(x,y,b) for b in components[n]) or
                any(contains(p,x,y) for p in conn.node_polygons.get(n,[])))
    def component(layer, x, y):
        hits = [n for n, boxes in components.items() if conn.nodes[n][0] == layer
                and in_component(n,x,y)]
        if len(hits) != 1:
            raise ValueError('Missing/ambiguous exact conductor landing')
        return hits[0]
    for layer, x, y, text in (geom.labels if physical_binding is None else []):
        if text.casefold() == net_name.casefold() and layer in SKY130_SHEET_OHM:
            n = component(layer, x, y)
            key = (layer, x, y)
            ports[key] = n; features[n].append((x, y))
    for cb in (sorted(set(conn.layers.get('licon', []))) if physical_binding is None else []):
        x, y = (cb[0]+cb[2])/2, (cb[1]+cb[3])/2
        hits = [n for n, boxes in components.items() if conn.nodes[n][0] == 'li1'
                and in_component(n,x,y)]
        if not hits:
            continue
        if len(hits) != 1:
            raise ValueError('Ambiguous licon landing')
        n = hits[0]; key = 'licon:'+','.join(str(v) for v in cb)
        contacts[key] = {'component': n, 'point_dbu': (x, y),
                         'layer': 'li1', 'point_um': [float(x)*unit, float(y)*unit]}
        features[n].append((x, y))
    for lower, cut_layer, upper in STACK:
        for cb in sorted(set(conn.layers.get(cut_layer, []))):
            x, y = (cb[0]+cb[2])/2, (cb[1]+cb[3])/2
            hits = [n for n, boxes in components.items() if conn.nodes[n][0] in (lower, upper)
                    and in_component(n,x,y)]
            if not hits:
                continue
            a, b = component(lower, x, y), component(upper, x, y)
            vias.append((cut_layer, a, b, x, y, SKY130_VIA_OHM[cut_layer]))
            features[a].append((x, y)); features[b].append((x, y))
    cells = {}; node_id = {}; next_node = 0; fem={}; fem_elements=[]
    for n, boxes in components.items():
        if n in oblique:
            for records in ties.values():
                for comp,bs in records:
                    if comp==n: features[n].extend((x,y) for b in bs for x,y in ((b[0],b[1]),(b[2],b[3])) if in_component(n,x,y))
            fem[n]=polygon_sheet_fem(boxes,conn.node_polygons[n],features[n],unit_um=unit,
                                     sheet_ohm=sheet.get(n,sheet.get(conn.nodes[n][0])),layer=conn.nodes[n][0])
            fem[n]['offset']=next_node; next_node+=len(fem[n]['vertices'])
            continue
        # Feature bisectors keep individual contact/via landings distinct.
        # Rational coordinates preserve exact GDS seams and subdivisions.
        xs, ys = [sorted({Fraction(p[i]) for p in features[n]}) for i in (0, 1)]
        xcuts = [(a+b)/2 for a, b in zip(xs, xs[1:])]
        ycuts = [(a+b)/2 for a, b in zip(ys, ys[1:])]
        for records in ties.values():
            for comp,bs in records:
                if comp==n:
                    xcuts.extend(v for b in bs for v in (b[0],b[2]))
                    ycuts.extend(v for b in bs for v in (b[1],b[3]))
        xcuts=sorted(set(xcuts));ycuts=sorted(set(ycuts))
        pieces = []
        for x0, y0, x1, y1 in boxes:
            xx = [x0, *(x for x in xcuts if x0 < x < x1), x1]
            yy = [y0, *(y for y in ycuts if y0 < y < y1), y1]
            pieces.extend((a, c, b, d) for a, b in zip(xx, xx[1:]) for c, d in zip(yy, yy[1:]))
        cells[n] = sorted(pieces)
        for i in range(len(pieces)):
            node_id[n, i] = next_node; next_node += 1
    cell_indexes={n:SpatialIndex([(box,i) for i,box in enumerate(boxes)]) for n,boxes in cells.items()}
    from functools import lru_cache
    @lru_cache(maxsize=None)
    def landing(n, x, y):
        if n in fem: return fem[n]['offset']+fem[n]['feature_nodes'][x,y]
        # A feature on an existing fracture edge belongs to the first cell;
        # it is a single current injection, never duplicated across cells.
        hits = [i for box,i in cell_indexes[n].query((x,y,x,y)) if _point_in_box(x,y,box)]
        if not hits:
            raise ValueError('Contact not inside a mesh cell')
        return node_id[n, min(hits)]
    edges = []
    for model in fem.values():
        offset=model['offset']
        edges.extend({**e,'u':e['u']+offset,'v':e['v']+offset} for e in model['edges'])
        fem_elements.extend({**e,'nodes':[i+offset for i in e['nodes']]} for e in model['elements'])
    for n, boxes in cells.items():
        layer = conn.nodes[n][0]
        if layer in ('mim1','mim2'): continue
        index = cell_indexes[n]
        for i, a in enumerate(boxes):
            for b, j in index.query(a):
                if j <= i:
                    continue
                seam = _shared_seam_length_dbu(a, b)
                if seam <= 0:
                    continue
                if a[2] == b[0] or b[2] == a[0]:
                    length = ((a[2]-a[0])+(b[2]-b[0]))/2
                    axis = 'x'
                    direction = 1 if a[2] == b[0] else -1
                elif a[3] == b[1] or b[3] == a[1]:
                    length = ((a[3]-a[1])+(b[3]-b[1]))/2
                    axis = 'y'
                    direction = 1 if a[3] == b[1] else -1
                else:
                    raise ValueError('Overlapping mesh cells')
                width_um, length_um = float(seam)*unit, float(length)*unit
                edges.append({'u': node_id[n, i], 'v': node_id[n, j], 'layer': layer,
                              'width_um': width_um, 'length_um': length_um,
                              'axis': axis, 'dir': direction,
                              'u_cell_um': [float(a[2]-a[0])*unit, float(a[3]-a[1])*unit],
                              'v_cell_um': [float(b[2]-b[0])*unit, float(b[3]-b[1])*unit],
                              'r_ohm': sheet.get(n,sheet.get(layer))*length_um/width_um})
    for layer, a, b, x, y, resistance in vias:
        edges.append({'u': landing(a, x, y), 'v': landing(b, x, y),
                      'layer': layer, 'cuts': 1, 'r_ohm': resistance,
                      'point_um': [float(x)*unit, float(y)*unit]})
    # Contract complete port/electrode boundary cells into equipotential nodes.
    from beyonddrc_stage2.gds_connectivity import DisjointSet, intersection
    tie_ds=DisjointSet(next_node)
    contracted_groups=defaultdict(set)
    for records in ties.values():
        tied=[node_id[n,i] for n,bs in records for i,cell in enumerate(cells.get(n,[]))
              if any(intersection(cell,b) for b in bs)]
        tied.extend(fem[n]['offset']+i for n,bs in records if n in fem
                    for i,(x,y) in enumerate(fem[n]['vertices']) if any(_point_in_box(x,y,b) for b in bs))
        for node in tied[1:]: tie_ds.join(tied[0],node)
        if len(set(tied))>1:
            contracted_groups[tie_ds.root(tied[0])].update(tied)
    contracted_roots={tie_ds.root(r) for r in contracted_groups}
    remapped_edges=[]
    for edge in edges:
        ru,rv=tie_ds.root(edge['u']),tie_ds.root(edge['v'])
        if ru==rv:continue
        row={**edge,'u':ru,'v':rv}
        if ru in contracted_roots:
            row['u_tied']=True;row.pop('u_cell_um',None)
        if rv in contracted_roots:
            row['v_tied']=True;row.pop('v_cell_um',None)
        remapped_edges.append(row)
    edges=remapped_edges
    terminals = {key: {k: v for k, v in value.items() if k in ('layer','point_um','original_node')}
                 for key, value in contacts.items()}
    for key, value in contacts.items():
        terminals[key]['node'] = tie_ds.root(landing(value['component'], *value['point_dbu']))
        if value.get('distributed_points'):
            terminals[key]['distributed_nodes']=[tie_ds.root(landing(value['component'],*p)) for p in value['distributed_points']]
    pins = {f'port:{i}': {'node': tie_ds.root(landing(n, x, y)), 'layer': layer,
                         'point_um': [float(x)*unit, float(y)*unit]}
            for i, ((layer, x, y), n) in enumerate(sorted(ports.items()))}
    if physical_binding is not None and pins and len({p['node'] for p in pins.values()}) == 1:
        pin=next(iter(pins.values())); pins={'port:0':pin}
    cap_nodes={key:{**value,'nodes':[tie_ds.root(landing(h['component'],*h['point_dbu']))
                                   for h in value['landings']]} for key,value in cap_groups.items()}
    retained=sorted({edge[key] for edge in edges for key in ('u','v')} |
                    {node for value in cap_nodes.values() for node in value['nodes']} |
                    {node for value in (*terminals.values(),*pins.values()) for node in value.get('distributed_nodes',[value['node']])})
    compact={node:i for i,node in enumerate(retained)}
    edges=[{**edge,'u':compact[edge['u']],'v':compact[edge['v']]} for edge in edges]
    for value in (*terminals.values(),*pins.values()):
        value['node']=compact[value['node']]
        if value.get('distributed_nodes'): value['distributed_nodes']=[compact[n] for n in value['distributed_nodes']]
    fem_elements=[{**e,'nodes':[compact[tie_ds.root(i)] for i in e['nodes']]} for e in fem_elements]
    cap_nodes={key:{'kind':value['kind'],'nodes':[compact[i] for i in value['nodes']]}
               for key,value in cap_nodes.items()}
    return {'edges': edges, 'fem_elements':fem_elements,'fem_pitch_um':max((m['pitch_um'] for m in fem.values()),default=None), 'contacts': terminals, 'ports': pins,
            'automatic_binding':physical_binding is not None,
            'c_ambiguity_nodes':cap_nodes,
            'techfile':SKY130_TECHFILE,
            'node_count': len(retained), 'finite_volume_cell_count':next_node,
            'resistance_source': SKY130_TECHFILE if physical_binding is not None else SKY130_RESISTANCE_SOURCE,
            'discretization': 'Manhattan finite volume; non-Manhattan conforming isotropic P1 FEM with local sheet current density',
            'net': net_name}


def _fem_component_energy_sensitivity(comp_id, component, edges, elements, idx, arrays, valid_masks):
    """Certified L1-residual -> EM-ratio sensitivity for a mixed ordinary/FEM component.

    Uses the same Cauchy-Binet comparison conductance and alpha=1-beta energy
    domination check as _fem_boundary_coefficients to build a comparison MST of
    resistance R_tree, giving:
        sqrt(E_dom(dv)) <= (0.5 * tau_l1) * sqrt(R_tree / alpha),
    which unconditionally bounds both ordinary-edge |dI_e|/I_lim_e and FEM
    triangle ||dJ_T||/J_lim_T errors for any zero-sum nodal residual tau_l1.
    """
    import numpy as np
    members=set(component);nc=len(component)
    if nc<2:return (0.,0.)
    local_idx={n:i for i,n in enumerate(component)}
    weights=defaultdict(float);expected=defaultdict(float);actual=defaultdict(float)
    def pair(a,b):return (a,b) if a<b else (b,a)
    for edge in edges:
        u,v=idx[edge['u']],idx[edge['v']]
        if u not in members or v not in members:continue
        if not math.isfinite(edge['r_ohm']) or edge['r_ohm']==0.:
            raise ValueError('invalid FEM energy edge resistance')
        key=pair(u,v)
        if edge.get('fem_stiffness'):
            actual[key]+=1./edge['r_ohm']
        else:
            if edge['r_ohm']<=0.:raise ValueError('Non-positive ordinary edge in FEM component')
            weights[key]+=1./edge['r_ohm']
    eps=float(np.finfo(float).eps);min_normal=float(np.finfo(float).tiny)
    safe_lo=min_normal/eps;safe_hi=1./safe_lo
    comp_elements=[]
    for ei,element in enumerate(elements):
        enodes=element.get('nodes') or []
        if len(enodes)!=3 or any(n not in idx for n in enodes):
            raise ValueError('invalid FEM energy geometry')
        ids=[idx[n] for n in enodes]
        if ids[0] not in members:continue
        if any(n not in members for n in ids):
            raise ValueError('invalid FEM energy geometry')
        area=element.get('area_um2');sheet=element['sheet_ohm']
        grad=np.asarray(element['grad_per_um'],dtype=float)
        if (area is None or not math.isfinite(area) or area<=0. or
                not math.isfinite(sheet) or sheet<=0. or grad.shape!=(3,2) or
                not np.isfinite(grad).all()):
            raise ValueError('invalid FEM energy geometry')
        gmax=float(np.max(np.abs(grad)))
        if not math.isfinite(gmax) or gmax<=0. or np.max(np.abs(grad.sum(axis=0)))>1e-12*gmax:
            raise ValueError('invalid FEM energy geometry')
        if not (safe_lo<=sheet<=safe_hi and safe_lo<=area<=safe_hi):
            raise ValueError('FEM geometry outside certified normal range')
        with np.errstate(over='ignore',under='ignore'):
            grad_s=grad/gmax
            trace_s=float(np.sum(grad_s*grad_s))
            det_s=sum(float(grad_s[i,0]*grad_s[j,1]-grad_s[i,1]*grad_s[j,0])**2
                      for i in range(3) for j in range(i))
            if not math.isfinite(det_s) or det_s<=0. or not math.isfinite(trace_s) or trace_s<=0.:
                raise ValueError('degenerate FEM energy geometry')
            scale_as=area/sheet
            gamma=scale_as*(det_s/(3.*trace_s))*(gmax*gmax)
            if not math.isfinite(gamma) or gamma<=0.:
                raise ValueError('FEM geometry outside certified normal range')
            for i in range(3):
                for j in range(i):
                    if ids[i]==ids[j]:continue
                    key=pair(ids[i],ids[j]);weights[key]+=gamma
                    ex=-scale_as*(float(grad_s[i]@grad_s[j])*(gmax*gmax))
                    if not math.isfinite(ex):raise ValueError('FEM geometry outside certified normal range')
                    expected[key]+=ex
        comp_elements.append((ei,float(area),float(sheet)))
    beta=0.
    for key,value in expected.items():
        deficit=max(0.,value-actual.get(key,0.))
        if deficit:
            if weights.get(key,0.)<=0.:raise ValueError('uncertified FEM stiffness assembly')
            beta=max(beta,deficit/weights[key])
    for key,value in actual.items():
        if key not in expected and value<0.:
            if weights.get(key,0.)<=0.:raise ValueError('uncertified FEM stiffness assembly')
            beta=max(beta,-value/weights[key])
    alpha=1.-beta
    if not math.isfinite(alpha) or alpha<=0.:
        raise ValueError('uncertified FEM energy domination')
    # Build minimum-resistance spanning tree over positive comparison conductances alpha * weights.
    cand_edges=[]
    for (u,v),w in weights.items():
        if not math.isfinite(w) or w<=0.:continue
        r_cmp=1./(alpha*w)
        if not math.isfinite(r_cmp) or r_cmp<=0.:raise ValueError('Nonfinite FEM comparison resistance')
        cand_edges.append((r_cmp,local_idx[u],local_idx[v]))
    cand_edges.sort(key=lambda item:item[0])
    uf=list(range(nc))
    def _find(x):
        while uf[x]!=x:
            uf[x]=uf[uf[x]];x=uf[x]
        return x
    tree_r=[]
    for r_cmp,a,b in cand_edges:
        ra,rb=_find(a),_find(b)
        if ra!=rb:
            uf[ra]=rb;tree_r.append(r_cmp)
            if len(tree_r)==nc-1:break
    if len(tree_r)!=nc-1:raise ValueError('Disconnected FEM comparison graph')
    ke=(nc+2)*eps
    if ke>=0.5:raise ValueError('FEM component size exceeds certified rounding bound')
    r_tree=float(sum(tree_r))
    if not math.isfinite(r_tree) or r_tree<=0.:raise ValueError('Nonfinite FEM spanning-tree resistance')
    sqrt_factor=math.sqrt(((r_tree+nc*min_normal)*(1.+ke/(1.-ke)))/alpha)*(1.+8.*eps)
    if not math.isfinite(sqrt_factor):raise ValueError('Overflowed FEM energy factor')
    u_idx,r_ohm=arrays['u_idx'],arrays['r_ohm']
    ord_mask=np.isin(u_idx,component)
    man_scale=math.sqrt(2.) if (len(arrays['man_nodes']) and np.any(np.isin(arrays['man_nodes'],component))) else 1.
    limit_pairs=((arrays['dc_limit_ma'],arrays['fem_dc']),
                 (arrays['rms_limit_ma'],arrays['fem_rms']))
    sens=[]
    with np.errstate(over='ignore',under='ignore'):
        for which,(limits,field_limits) in enumerate(limit_pairs):
            valid,fvalid=valid_masks[which][0],valid_masks[which][1]
            checked_ord=ord_mask & valid
            best=0.
            if np.any(checked_ord):
                r_chk=r_ohm[checked_ord];l_chk=limits[checked_ord]*1e-3
                vals=man_scale/(np.sqrt(r_chk)*l_chk)
                if not np.isfinite(vals).all():raise ValueError('Overflowed FEM ordinary-edge energy sensitivity')
                best=max(best,float(np.max(vals)))
            for ei,area,sheet in comp_elements:
                if not fvalid[ei]:continue
                flim=float(field_limits[ei])*1e-3
                denom=math.sqrt(area)*math.sqrt(sheet)*flim
                val=1./denom if denom>0. else float('inf')
                if not math.isfinite(val):raise ValueError('Overflowed FEM field energy sensitivity')
                best=max(best,val)
            out=sqrt_factor*best*(1.+4.*eps)
            if not math.isfinite(out):raise ValueError('Overflowed FEM energy sensitivity')
            sens.append(out)
    return (float(sens[0]),float(sens[1]))


def capacitive_ambiguity_coefficients(mesh, reference, group_keys):
    """Cache worst normalized edge/field response to moving a unit injection.

    Moving a boundary within a stack or between nonlocal overlapping layers can
    affect remote parallel routing too. Multi-RHS unit-dipole solves bound that
    exact Kirchhoff response on EVERY checked edge and FEM field. For any group
    (local_stack or nonlocal) whose candidate landings map to distinct mesh
    nodes, no coarse 1/min(limit) floor is applied; local incident-edge fallback
    is retained only for candidate landings collapsed onto the same mesh node by
    port/electrode tie contraction. Compact certified per-element profiles
    (sparse entries above 1e-3 of group peak plus an exact tail ceiling) are
    cached alongside the two scalar group maxima so guard_capacitive_ambiguity
    can evaluate the certified per-edge/per-field triangle sum without storing
    waveforms or dense (groups x elements) matrices.
    """
    from collections import Counter
    import numpy as np
    cache=mesh['_lu_cache'][reference];arrays=cache['arrays']
    saved=cache.setdefault('c_ambiguity_coefficients',{})
    profiles=cache.setdefault('c_ambiguity_profiles',{})
    if 'c_ambiguity_profile_dims' not in cache:
        missing=list(group_keys)
    else:
        missing=[key for key in group_keys if key not in saved or key not in profiles]
    if not missing:return saved
    nodes=sorted({e[k] for e in mesh['edges'] for k in ('u','v')});idx={n:i for i,n in enumerate(nodes)}
    matrix,keep,components,row_norm,sparse=cache['operator']
    component={node:i for i,group in enumerate(components) for node in group}
    limit_pairs=((arrays['dc_limit_ma'],arrays['fem_dc'],arrays['man_dc']),
                 (arrays['rms_limit_ma'],arrays['fem_rms'],arrays['man_rms']))
    valid_masks=[]
    profile_dims=[]
    for limits,field_limits,man_limits in limit_pairs:
        if np.any(np.isinf(limits)) or np.any(np.isinf(field_limits)) or np.any(np.isinf(man_limits)):
            raise ValueError('Overflowed EM limit')
        valid=np.isfinite(limits);fvalid=np.isfinite(field_limits);mvalid=np.isfinite(man_limits)
        if np.any(limits[valid]<=0.) or np.any(field_limits[fvalid]<=0.) or np.any(man_limits[mvalid]<=0.):
            raise ValueError('Non-positive EM limit')
        valid_masks.append((valid,fvalid,mvalid))
        profile_dims.append(int(np.count_nonzero(valid))+int(np.count_nonzero(fvalid))+int(np.count_nonzero(mvalid)))
    profile_dims=tuple(profile_dims)
    any_fvalid=valid_masks[0][1]|valid_masks[1][1]
    u_idx,v_idx,r_ohm=arrays['u_idx'],arrays['v_idx'],arrays['r_ohm']
    fem_nodes=arrays['fem_nodes']
    man_nodes=arrays['man_nodes']
    comp_has_man=[bool(len(man_nodes) and np.any(np.isin(man_nodes,group))) for group in components]
    comp_has_fem=[False]*len(components)
    for e in mesh.get('edges',[]):
        if e.get('fem_stiffness') or not math.isfinite(e['r_ohm']) or e['r_ohm']<=0.:
            comp_has_fem[component[idx[e['u']]]]=True
    for fe in mesh.get('fem_elements',[]):
        if fe.get('nodes'):
            n0=fe['nodes'][0]
            if n0 in idx:comp_has_fem[component[idx[n0]]]=True
    eps=float(np.finfo(float).eps)
    min_normal=float(np.finfo(float).tiny)
    kept={n:i for i,n in enumerate(keep)}
    all_edges=mesh['edges']
    all_u=np.asarray([idx[e['u']] for e in all_edges],dtype=int)
    all_v=np.asarray([idx[e['v']] for e in all_edges],dtype=int)
    all_r=np.asarray([e['r_ohm'] for e in all_edges],dtype=float)
    deg=np.zeros(len(nodes),dtype=int)
    np.add.at(deg,all_u,1);np.add.at(deg,all_v,1)
    def _gamma(k):
        ke=k*eps
        if ke>=0.5:raise ValueError('Mesh degree exceeds certified rounding bound')
        return ke/(1.-ke)
    gamma_deg=np.asarray([_gamma(int(d)+4) for d in deg],dtype=float)
    _MAX_PROFILE_ENTRIES=64
    def _compress_profile(vec):
        m=len(vec)
        if m==0:return (np.empty(0,dtype=np.uint32),np.empty(0,dtype=float),0.)
        vmax=float(np.max(vec))
        if vmax==0.:return (np.empty(0,dtype=np.uint32),np.empty(0,dtype=float),0.)
        thr=vmax*1e-3
        keep_mask=vec>thr
        kept_n=int(np.count_nonzero(keep_mask))
        if kept_n>_MAX_PROFILE_ENTRIES:
            # Cap stored entries per group at O(1) (_MAX_PROFILE_ENTRIES) so staged/cached
            # profiles never grow as O(groups * elements), folding the rest into `tail`.
            part=np.argpartition(vec,m-_MAX_PROFILE_ENTRIES)
            rest_max=float(np.max(vec[part[:m-_MAX_PROFILE_ENTRIES]]))
            keep_mask=vec>rest_max
            if not np.any(keep_mask):
                return (np.empty(0,dtype=np.uint32),np.empty(0,dtype=float),vmax)
            tail=rest_max
        elif kept_n==m:
            return (np.arange(m,dtype=np.uint32),vec.astype(float,copy=True),0.)
        else:
            tail=float(np.max(vec[~keep_mask]))
        idx_arr=np.flatnonzero(keep_mask).astype(np.uint32)
        kept_v=vec[keep_mask]
        with np.errstate(over='ignore',under='ignore'):
            # Guarantees fl(tail + excess) >= kept_v unconditionally in IEEE-754 float64.
            excess=(kept_v-tail)+4.*eps*kept_v+min_normal
        if not np.isfinite(excess).all():
            raise ValueError('Overflowed capacitive ambiguity bound')
        return (idx_arr,excess,tail)
    # Stage all results locally and commit to saved/profiles only after every solve & check succeeds.
    # Keep at most one active batch of dense vectors in memory (compress each group immediately
    # once its final dipole finishes) so large meshes never hold O(groups * elements) dense arrays.
    staged={}
    staged_profiles={}
    collapsed_init={}
    remaining_dipoles={}
    pending=[]
    for key in missing:
        group=mesh['c_ambiguity_nodes'][key]
        kind=group.get('kind')
        if kind not in ('local_stack','nonlocal'):
            raise ValueError('Unsupported capacitive ambiguity kind')
        raw_nodes=group.get('nodes') or []
        if not raw_nodes or any(n not in idx for n in raw_nodes):
            raise ValueError('Ambiguous C node missing from mesh')
        ends=[idx[n] for n in raw_nodes]
        comps={component[n] for n in ends}
        if len(comps)!=1:
            raise ValueError('Ambiguous C layers are disconnected in mesh')
        comp_id=next(iter(comps))
        counts=Counter(ends)
        collapsed=tuple(n for n,count in counts.items() if count>1)
        if collapsed and len(fem_nodes) and np.any(any_fvalid) and np.any(np.isin(fem_nodes[any_fvalid],collapsed)):
            raise ValueError('Collapsed capacitive ambiguity touches checked FEM element')
        bounds=[]
        key_pairs=[(key,comp_id,ends[0],n) for n in sorted(set(ends[1:])) if n!=ends[0]]
        man_mult=math.sqrt(2.) if comp_has_man[comp_id] else 1.
        if not key_pairs:
            selected=(np.isin(u_idx,collapsed)|np.isin(v_idx,collapsed)) if collapsed else np.zeros(len(u_idx),dtype=bool)
            vecs=[]
            with np.errstate(over='ignore',under='ignore'):
                for which,(limits,_,_) in enumerate(limit_pairs):
                    valid=valid_masks[which][0]
                    vec=np.zeros(profile_dims[which],dtype=float)
                    if np.any(selected & valid):
                        sel_in_valid=selected[valid]
                        vals=(1000.*man_mult)/limits[valid][sel_in_valid]
                        if not np.isfinite(vals).all():raise ValueError('Overflowed capacitive ambiguity bound')
                        vec[np.flatnonzero(sel_in_valid)]=vals
                        bounds.append(float(np.max(vals)))
                    else:
                        bounds.append(0.)
                    vecs.append(vec)
            staged[key]=bounds
            staged_profiles[key]=tuple(_compress_profile(v) for v in vecs)
        else:
            if collapsed:
                selected=np.isin(u_idx,collapsed)|np.isin(v_idx,collapsed)
                has_collapsed_valid=False
                with np.errstate(over='ignore',under='ignore'):
                    for which,(limits,_,_) in enumerate(limit_pairs):
                        valid=valid_masks[which][0]
                        mask=selected & valid
                        if np.any(mask):
                            has_collapsed_valid=True
                            min_lim=float(np.min(limits[mask]))
                            max_val=(1000.*man_mult)/min_lim if min_lim>0. else float('inf')
                            if not math.isfinite(max_val):raise ValueError('Overflowed capacitive ambiguity bound')
                            bounds.append(max_val)
                        else:
                            bounds.append(0.)
                if has_collapsed_valid:
                    collapsed_init[key]=collapsed
            else:
                bounds=[0.,0.]
            staged[key]=bounds
            remaining_dipoles[key]=len(key_pairs)
            pending.extend(key_pairs)
    if not pending:
        cache['c_ambiguity_profile_dims']=profile_dims
        saved.update(staged)
        profiles.update(staged_profiles)
        return saved
    comp_crude={};comp_reff={};comp_fem_sens={};comp_edge_mask={};comp_all_mask={};comp_row_max={}
    def _comp_mask(comp_id):
        if comp_id not in comp_edge_mask:
            comp_edge_mask[comp_id]=np.isin(u_idx,components[comp_id])
        return comp_edge_mask[comp_id]
    def _comp_all_edge_mask(comp_id):
        if comp_id not in comp_all_mask:
            comp_all_mask[comp_id]=np.isin(all_u,components[comp_id])
        return comp_all_mask[comp_id]
    def _comp_crude_sens(comp_id):
        if comp_id not in comp_crude:
            mask=_comp_mask(comp_id);sens=[]
            man_mult=math.sqrt(2.) if comp_has_man[comp_id] else 1.
            with np.errstate(over='ignore',under='ignore'):
                for which,(limits,_,_) in enumerate(limit_pairs):
                    finite=limits[mask & valid_masks[which][0]]
                    if len(finite):
                        val=(1000.*man_mult)/float(np.min(finite))
                        sens.append(val if math.isfinite(val) else float('inf'))
                    else:
                        sens.append(0.)
            comp_crude[comp_id]=tuple(sens)
        return comp_crude[comp_id]
    def _comp_row_norm(comp_id):
        if comp_id not in comp_row_max:
            ck=[n for n in components[comp_id] if n in kept]
            comp_row_max[comp_id]=float(np.max(row_norm[ck])) if ck else 0.
        return comp_row_max[comp_id]
    columns=max(1,min(32,1000000//len(nodes)))
    solve=cache['factor'].solve if sparse else lambda b:cache['inverse']@b
    active_vecs={}
    def _ensure_active_vecs(key):
        vecs=active_vecs.get(key)
        if vecs is None:
            collapsed_nodes=collapsed_init.pop(key,None)
            vecs=[np.zeros(profile_dims[0],dtype=float),np.zeros(profile_dims[1],dtype=float)]
            if collapsed_nodes is not None:
                man_mult=math.sqrt(2.) if comp_has_man[component[collapsed_nodes[0]]] else 1.
                selected=np.isin(u_idx,collapsed_nodes)|np.isin(v_idx,collapsed_nodes)
                with np.errstate(over='ignore',under='ignore'):
                    for w,(limits,_,_) in enumerate(limit_pairs):
                        valid=valid_masks[w][0]
                        if np.any(selected & valid):
                            sel_in_valid=selected[valid]
                            vals=(1000.*man_mult)/limits[valid][sel_in_valid]
                            if not np.isfinite(vals).all():raise ValueError('Overflowed capacitive ambiguity bound')
                            vecs[w][np.flatnonzero(sel_in_valid)]=vals
            active_vecs[key]=vecs
        return vecs
    for offset in range(0,len(pending),columns):
        batch=pending[offset:offset+columns];nb=len(batch)
        rhs=np.zeros((len(nodes),nb))
        for j,(_,_,a,b) in enumerate(batch):rhs[a,j]=-1.;rhs[b,j]=1.
        v=np.zeros_like(rhs)
        v[keep]=solve(rhs[keep])
        for _ in range(3):
            error=rhs-matrix@v
            if float(np.max(np.abs(error)))<1e-12:break
            v[keep]+=solve(error[keep])
        mat_err=rhs-matrix@v
        if not np.isfinite(v).all() or not np.isfinite(mat_err).all():
            raise ValueError('Capacitive ambiguity response residual failed')
        res_inf=np.max(np.abs(mat_err),axis=0)
        col_scales=[1.]*nb
        for j,(_,comp_id,_,_) in enumerate(batch):
            ck=[n for n in components[comp_id] if n in kept]
            col_v=float(np.max(np.abs(v[ck,j]))) if ck else 0.
            col_scale=_comp_row_norm(comp_id)*col_v+1.
            col_scales[j]=col_scale
            col_bwd=float(res_inf[j])/col_scale if col_scale>0. else float('inf')
            col_tol=max(1e-9,1e-12*col_scale)
            if float(res_inf[j])>=col_tol or float(res_inf[j])>=1e-5 or not math.isfinite(col_bwd) or col_bwd>1e-12:
                raise ValueError('Capacitive ambiguity response residual failed')
        with np.errstate(over='ignore',under='ignore'):
            # Direct edge-list currents are immune to Laplacian diagonal absorption on ALL components.
            all_flow=(v[all_u]-v[all_v])/all_r[:,None]
            if not np.isfinite(all_flow).all():
                raise ValueError('Nonfinite capacitive ambiguity edge current')
            signed_flow=(v[u_idx]-v[v_idx])/r_ohm[:,None]
            if not np.isfinite(signed_flow).all():
                raise ValueError('Nonfinite capacitive ambiguity edge current')
            currents=np.abs(signed_flow)*1e3
            if len(man_nodes):
                man_vec=_manhattan_cell_density(signed_flow,arrays)
                man_density=np.hypot(man_vec[:,0,:],man_vec[:,1,:])*1e3
            else:
                man_density=np.zeros((0,nb))
            if len(fem_nodes):
                fem_sheet=arrays['fem_sheet']
                if np.any(~np.isfinite(fem_sheet)) or np.any(fem_sheet<=0.):
                    raise ValueError('Invalid FEM sheet resistance')
                # Separate power-of-2 exponents via frexp/ldexp (bit-exact in IEEE-754) so
                # grad @ v / sheet can neither underflow nor overflow at extreme scales.
                fem_grad=arrays['fem_grad']
                g_max=np.max(np.abs(fem_grad),axis=(1,2))
                if np.any(~np.isfinite(g_max)) or np.any(g_max<=0.):
                    raise ValueError('Invalid FEM gradient scale')
                _,g_exp=np.frexp(g_max)
                grad_s=np.ldexp(fem_grad,-g_exp[:,None,None])
                s_mant,s_exp=np.frexp(fem_sheet)
                v_el=v[fem_nodes]  # (E, 3, nb)
                v_max=np.max(np.abs(v_el),axis=1)  # (E, nb)
                nonzero_v=v_max>0.
                _,v_exp=np.frexp(np.where(nonzero_v,v_max,1.))
                v_exp=np.where(nonzero_v,v_exp,0)
                v_s=np.ldexp(v_el,-v_exp[:,None,:])
                j_vec_m=np.einsum('eic,eit->ect',grad_s,v_s)/s_mant[:,None,None]
                if not np.isfinite(j_vec_m).all():
                    raise ValueError('Nonfinite capacitive ambiguity FEM current density')
                grad_norm_m=np.hypot(grad_s[:,:,0],grad_s[:,:,1])
                j_round_m=8.*eps*np.sum(grad_norm_m[:,:,None]*np.abs(v_s),axis=1)/s_mant[:,None]
                d_mant=np.hypot(j_vec_m[:,0,:],j_vec_m[:,1,:])+j_round_m
                pos_d=d_mant>0.
                d_norm,d_exp=np.frexp(np.where(pos_d,d_mant,1.))
                eff_exp=g_exp[:,None]+v_exp-s_exp[:,None]+np.where(pos_d,d_exp,0)
                active_f=pos_d & any_fvalid[:,None]
                if np.any(active_f & (eff_exp>1010)):
                    raise ValueError('Overflowed capacitive ambiguity FEM density')
                if np.any(active_f & (eff_exp<-1000)):
                    raise ValueError('Underflowed capacitive ambiguity FEM density')
                safe_exp=np.where(pos_d,np.clip(eff_exp,-1000,1010),0)
                density=np.where(pos_d,np.ldexp(d_norm,safe_exp)*1e3,0.)
            else:
                density=np.zeros((0,nb))
            if not np.isfinite(currents).all() or not np.isfinite(density).all() or not np.isfinite(man_density).all():
                raise ValueError('Nonfinite capacitive ambiguity response')
        # Direct edge-list KCL residual + Higham rounding/underflow certification for EVERY component
        # (both pure positive-conductance graphs and mixed ordinary+FEM components).
        abs_flow=np.abs(all_flow)
        out_flow=np.zeros((len(nodes),nb))
        abs_out=np.zeros((len(nodes),nb))
        np.add.at(out_flow,all_u,all_flow);np.add.at(out_flow,all_v,-all_flow)
        np.add.at(abs_out,all_u,abs_flow);np.add.at(abs_out,all_v,abs_flow)
        kcl_diff=out_flow-rhs
        abs_out+=np.abs(rhs)
        if not np.isfinite(kcl_diff).all():
            raise ValueError('Capacitive ambiguity response residual failed')
        err_envelope=np.zeros((2,nb))
        for j,(_,comp_id,_,_) in enumerate(batch):
            comp_nodes=components[comp_id];nc=len(comp_nodes)
            comp_kcl=np.abs(kcl_diff[comp_nodes,j])
            comp_kcl_max=float(np.max(comp_kcl,initial=0.))
            comp_kcl_tol=max(1e-9,1e-12*col_scales[j])
            if comp_kcl_max>=comp_kcl_tol or comp_kcl_max>=1e-5:
                raise ValueError('Capacitive ambiguity response residual failed')
            all_mask=_comp_all_edge_mask(comp_id)
            comp_r=np.abs(all_r[all_mask])
            with np.errstate(over='ignore',under='ignore'):
                flow_underflow=float(np.sum(min_normal/comp_r)) if len(comp_r) else 0.
            tau_sum_factor=1.+_gamma(nc+3)
            tau_underflow=(2*len(comp_r)+nc+2)*min_normal+2.*flow_underflow
            tau_l1=float((np.sum(comp_kcl+gamma_deg[comp_nodes]*abs_out[comp_nodes,j])+tau_underflow)*tau_sum_factor)
            if not math.isfinite(tau_l1):
                raise ValueError('Capacitive ambiguity response residual failed')
            if comp_has_fem[comp_id]:
                if comp_id not in comp_fem_sens:
                    comp_fem_sens[comp_id]=_fem_component_energy_sensitivity(
                        comp_id,comp_nodes,mesh['edges'],mesh.get('fem_elements',[]),idx,arrays,valid_masks)
                for which in (0,1):
                    with np.errstate(over='ignore',under='ignore'):
                        env_val=0.5*tau_l1*comp_fem_sens[comp_id][which]
                    if not math.isfinite(env_val):
                        raise ValueError('Overflowed capacitive ambiguity residual envelope')
                    err_envelope[which,j]=env_val
            else:
                crude=_comp_crude_sens(comp_id)
                for which in (0,1):
                    with np.errstate(over='ignore',under='ignore'):
                        env_val=0.5*tau_l1*crude[which]
                    if not math.isfinite(env_val) or env_val>1e-7:
                        if comp_id not in comp_reff:
                            comp_reff[comp_id]=_graph_reff_boundary_coefficient(
                                comp_nodes,mesh['edges'],idx,keep,cache)
                        with np.errstate(over='ignore',under='ignore'):
                            reff_env=0.5*tau_l1*comp_reff[comp_id][which]
                        env_val=min(env_val,reff_env) if math.isfinite(env_val) else reff_env
                    if not math.isfinite(env_val):
                        raise ValueError('Overflowed capacitive ambiguity residual envelope')
                    err_envelope[which,j]=env_val
        with np.errstate(over='ignore',under='ignore'):
            for which,(limits,field_limits,man_limits) in enumerate(limit_pairs):
                valid,fvalid,mvalid=valid_masks[which]
                edge_ratios=currents[valid]/limits[valid,None] if np.any(valid) else np.zeros((0,nb))
                field_ratios=density[fvalid]/field_limits[fvalid,None] if np.any(fvalid) else np.zeros((0,nb))
                man_ratios=man_density[mvalid]/man_limits[mvalid,None] if np.any(mvalid) else np.zeros((0,nb))
                if not np.isfinite(edge_ratios).all() or not np.isfinite(field_ratios).all() or not np.isfinite(man_ratios).all():
                    raise ValueError('Overflowed capacitive ambiguity ratio')
                blocks=[arr for arr in (edge_ratios,field_ratios,man_ratios) if len(arr)]
                combined_ratios=np.vstack(blocks) if blocks else np.zeros((0,nb))
                for j,(key,_,_,_) in enumerate(batch):
                    col=combined_ratios[:,j]
                    env_j=float(err_envelope[which,j])
                    vecs=_ensure_active_vecs(key)
                    if len(col):
                        cert_col=col*(1.+1e-10)+env_j+np.where(col>0.,min_normal,0.)
                        if not np.isfinite(cert_col).all():
                            raise ValueError('Overflowed capacitive ambiguity bound')
                        vecs[which]=np.maximum(vecs[which],cert_col)
                        staged[key][which]=max(staged[key][which],float(np.max(cert_col)))
                    else:
                        if not math.isfinite(env_j):
                            raise ValueError('Overflowed capacitive ambiguity bound')
                        staged[key][which]=max(staged[key][which],env_j)
        for key,_,_,_ in batch:
            remaining_dipoles[key]-=1
            if remaining_dipoles[key]==0:
                staged_profiles[key]=tuple(_compress_profile(v) for v in active_vecs.pop(key))
    cache['c_ambiguity_profile_dims']=profile_dims
    saved.update(staged)
    profiles.update(staged_profiles)
    return saved


def _validated_profile_channel(entry, m, c_scalar, eps):
    """Validate one compressed profile channel; return (idx_arr, excess_arr, tail) or None for scalar fallback."""
    import numpy as np
    def _is_exact_type(x, allowed):
        tx = type(x)
        return any(tx is cls for cls in allowed)
    if not _is_exact_type(entry, (tuple, list)) or len(entry) != 3:
        return None
    _np_int_types = tuple(dict.fromkeys(
        t for name in (
            'byte', 'short', 'intc', 'int_', 'longlong', 'int8', 'int16', 'int32', 'int64', 'intp',
            'ubyte', 'ushort', 'uintc', 'uint', 'ulonglong', 'uint8', 'uint16', 'uint32', 'uint64', 'uintp',
        )
        if isinstance(t := getattr(np, name, None), type) and issubclass(t, np.integer)
    ))
    _np_float_types = tuple(dict.fromkeys(
        t for name in ('half', 'single', 'double', 'longdouble', 'float16', 'float32', 'float64')
        if isinstance(t := getattr(np, name, None), type) and issubclass(t, np.floating)
    ))
    _int_types = (int,) + _np_int_types
    _num_types = (int, float) + _np_int_types + _np_float_types
    def _is_real_int(x):
        return _is_exact_type(x, _int_types)
    def _is_real_num(x):
        return _is_exact_type(x, _num_types)
    idx_raw, excess_raw, tail_raw = entry
    if not _is_real_num(tail_raw):
        return None
    try:
        tail = float(tail_raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(tail) or tail < 0.:
        return None
    if type(idx_raw) is np.ndarray:
        if idx_raw.ndim != 1 or idx_raw.dtype.kind not in ('i', 'u'):
            return None
        idx_arr = idx_raw
    elif _is_exact_type(idx_raw, (list, tuple)):
        if any(not _is_real_int(x) for x in idx_raw):
            return None
        try:
            idx_arr = np.asarray(idx_raw, dtype=np.int64)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    if type(excess_raw) is np.ndarray:
        if excess_raw.ndim != 1 or excess_raw.dtype.kind not in ('i', 'u', 'f'):
            return None
        try:
            excess_arr = excess_raw.astype(float, copy=False)
        except (TypeError, ValueError, OverflowError):
            return None
    elif _is_exact_type(excess_raw, (list, tuple)):
        if any(not _is_real_num(x) for x in excess_raw):
            return None
        try:
            excess_arr = np.asarray(excess_raw, dtype=float)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    if len(idx_arr) != len(excess_arr):
        return None
    if len(idx_arr):
        if m <= 0:
            return None
        try:
            lo = int(np.min(idx_arr))
            hi = int(np.max(idx_arr))
        except (TypeError, ValueError, OverflowError):
            return None
        if lo < 0 or hi >= m:
            return None
        if len(idx_arr) > 1 and not bool(np.all(idx_arr[1:] > idx_arr[:-1])):
            return None
        if not bool(np.isfinite(excess_arr).all()) or not bool(np.all(excess_arr >= 0.)):
            return None
    elif m == 0 and c_scalar > 0.:
        return None
    prof_max = tail + (float(np.max(excess_arr)) if len(excess_arr) else 0.)
    if not math.isfinite(prof_max) or prof_max < c_scalar * (1. - 8. * eps):
        return None
    return idx_arr, excess_arr, tail


def _per_element_triangle_bound(keys, groups, coeff, profiles, profile_dims):
    """Certified max_e sum_g ||I_g|| * R_{e,g} across checked edges & FEM fields.

    Uses per-sensor norms BEFORE summing (never signed cancellation) and adds
    Higham floating-point summation rounding guard so the bound is unconditionally
    >= the exact worst-case simultaneous perturbation on every edge and FEM element.
    Falls back seamlessly to scalar coeff[key] if a profile is absent or malformed.
    """
    import numpy as np
    if not keys:return 0.
    eps=float(np.finfo(float).eps)
    min_normal=float(np.finfo(float).tiny)
    n_terms=2*len(keys)+6
    ke=n_terms*eps
    if ke>=0.5:raise ValueError('Capacitive ambiguity group count exceeds certified rounding bound')
    gamma=ke/(1.-ke)
    dims_ok=(isinstance(profiles,dict) and isinstance(profile_dims,(tuple,list)) and len(profile_dims)==2
             and all(isinstance(d,(int,np.integer)) and not isinstance(d,bool) and int(d)>=0 for d in profile_dims))
    best=0.
    for which in (0,1):
        m=int(profile_dims[which]) if dims_ok else 0
        elem_sum=np.zeros(m,dtype=float) if m else None
        tail_sum=0.
        any_pos=False
        with np.errstate(over='ignore',under='ignore'):
            for key in keys:
                norm=float(groups[key][which])
                if not math.isfinite(norm) or norm<0.:
                    raise ValueError('Invalid capacitive ambiguity current norm')
                if norm==0.:continue
                c_scalar=float(coeff[key][which])
                if not math.isfinite(c_scalar) or c_scalar<0.:
                    raise ValueError('Invalid capacitive ambiguity coefficient')
                if c_scalar>0.:any_pos=True
                prof=profiles.get(key) if dims_ok else None
                validated=(_validated_profile_channel(prof[which],m,c_scalar,eps)
                           if (isinstance(prof,(tuple,list)) and len(prof)==2) else None)
                if validated is not None:
                    idx_arr,excess_arr,tail=validated
                    tail_sum+=norm*tail
                    if len(idx_arr):
                        elem_sum[idx_arr]+=norm*excess_arr
                else:
                    tail_sum+=norm*c_scalar
            if not math.isfinite(tail_sum) or (elem_sum is not None and not np.isfinite(elem_sum).all()):
                raise ValueError('Overflowed capacitive ambiguity bound')
            raw=tail_sum+(float(np.max(elem_sum)) if elem_sum is not None and len(elem_sum) else 0.)
            if not math.isfinite(raw):
                raise ValueError('Overflowed capacitive ambiguity bound')
            if raw>0.:
                certified=raw*(1.+gamma)+n_terms*min_normal
            elif any_pos:
                certified=n_terms*min_normal
            else:
                certified=0.
            if not math.isfinite(certified):
                raise ValueError('Overflowed capacitive ambiguity bound')
        if certified>best:best=certified
    return best


CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA = 0.15


def guard_capacitive_ambiguity(result, meshes, budgets):
    """Triangle bounds use per-sensor norms BEFORE summing, never signed sums.

    Policy B (symmetric certified conservative lower bound):
      - Certified margin EM_cert = 1 / (u_nom + Delta_u) is ALWAYS used for every measured net,
        where Delta_u = capacitive_uncertainty + boundary_kcl_em_ratio.
      - Any net crossing the u = 1.0 signoff boundary (Delta_u >= |1 - u_nom| or
        Delta_u >= em_ratio_distance_to_one) fails closed.
      - Any net with Delta_u >= 0.15 (15% of I_limit) fails closed.
      - Nominal margin and optimistic upper bound EM_upper are recorded for interval auditing.
    """
    cap = CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA
    diagnostics={};reason=None;max_stack=0.;max_nonlocal=0.;max_cap_total=0.;max_combined=0.

    def _apply_certified_bounds(nominal, raw_nom, delta_u, prior_margin=None):
        if delta_u>0.:
            if raw_nom is not None and raw_nom<=0.:
                u_upper=float('inf')
                cert_margin=0.
                nominal['EM_min_margin']=nominal['kirchhoff_em_margin']=0.
                nominal['EM_upper_margin']=0.
                nominal['em_upper_unbounded']=False
            else:
                u_nom=(1./raw_nom) if (raw_nom is not None and math.isfinite(raw_nom)) else 0.
                u_upper=u_nom+delta_u
                cert_margin=1./u_upper
                nominal['EM_min_margin']=nominal['kirchhoff_em_margin']=cert_margin
                upper=float('inf')
                if u_nom>delta_u:
                    try:
                        upper=1./(u_nom-delta_u)
                    except OverflowError:
                        upper=float('inf')
                if math.isfinite(upper):
                    nominal['EM_upper_margin']=upper
                    nominal['em_upper_unbounded']=False
                else:
                    nominal['EM_upper_margin']=None
                    nominal['em_upper_unbounded']=True
            nominal.update(temperature_audit(nominal['EM_min_margin']))
        else:
            cert_margin=raw_nom
            if raw_nom is None:
                u_upper=0.
            elif raw_nom<=0.:
                u_upper=float('inf')
            elif math.isfinite(raw_nom):
                u_upper=1./float(raw_nom)
            else:
                u_upper=0.
            nominal['EM_min_margin']=nominal['kirchhoff_em_margin']=raw_nom
            if raw_nom is None:
                nominal['EM_upper_margin']=None
                nominal['em_upper_unbounded']=True
            elif raw_nom<=0.:
                nominal['EM_upper_margin']=0.
                nominal['em_upper_unbounded']=False
            elif math.isfinite(raw_nom):
                nominal['EM_upper_margin']=raw_nom
                nominal['em_upper_unbounded']=False
            else:
                nominal['EM_upper_margin']=None
                nominal['em_upper_unbounded']=True
        # Monotonic conservatism guard: downstream ambiguity post-processing may
        # NEVER produce a more optimistic EM_min_margin than a pre-existing bound
        # (such as the MiM HLP rearrangement upper envelope).
        if (
            prior_margin is not None
            and isinstance(prior_margin, (int, float))
            and not isinstance(prior_margin, bool)
            and math.isfinite(prior_margin)
            and prior_margin >= 0.
        ):
            prior_f = float(prior_margin)
            if cert_margin is None or (math.isfinite(cert_margin) and cert_margin > prior_f):
                cert_margin = prior_f
                u_upper = float('inf') if prior_f <= 0. else max(u_upper, 1.0 / prior_f)
                nominal['EM_min_margin'] = nominal['kirchhoff_em_margin'] = cert_margin
                nominal.update(temperature_audit(cert_margin))
        nominal['utilization_upper_bound'] = (float(u_upper) if math.isfinite(u_upper) else None)

    # Uniformly evaluate Policy B on EVERY measured net (both budgeted and unbudgeted)
    # so boundary_kcl_em_ratio AND mim_delta_utilization are ALWAYS preserved in
    # EM_cert = 1 / (u_base + Delta_u), where u_base = u_mean + mim_delta_utilization.
    for net, nominal in result.get('nets', {}).items():
        if not isinstance(nominal, dict) or nominal.get('status') != 'measured':
            continue
        prior_em_margin = nominal.get('EM_min_margin')
        if nominal.get('nominal_EM_min_margin_infinite') is True and 'nominal_EM_min_margin' not in nominal:
            raw_nom = None
        else:
            raw_nom = nominal['nominal_EM_min_margin'] if 'nominal_EM_min_margin' in nominal else nominal.get('EM_min_margin')
        kcl_delta = float(nominal.get('boundary_kcl_em_ratio') or 0.)
        if not math.isfinite(kcl_delta) or kcl_delta < 0.:
            raise ValueError('Invalid boundary_kcl_em_ratio')
        mim_delta = float(nominal.get('mim_delta_utilization') or 0.)
        if not math.isfinite(mim_delta) or mim_delta < 0.:
            raise ValueError('Invalid mim_delta_utilization')
        distance = nominal.get('em_ratio_distance_to_one')
        if mim_delta > 0.:
            if not nominal.get('mim_delta_included_in_nominal'):
                nominal.setdefault('mim_mean_EM_min_margin', raw_nom)
                if raw_nom is None or (isinstance(raw_nom, (int, float)) and math.isinf(raw_nom) and raw_nom > 0.):
                    u_raw = 0.0
                elif raw_nom <= 0.:
                    u_raw = float('inf')
                else:
                    u_raw = 1.0 / float(raw_nom)
                u_folded = u_raw + mim_delta
                raw_nom = 0.0 if not math.isfinite(u_folded) else (1.0 / u_folded if u_folded > 0.0 else None)
                if math.isfinite(u_folded):
                    d_folded = abs(1.0 - u_folded)
                    if u_folded <= 1.0:
                        distance = d_folded
                    elif u_raw > 1.0 and distance is not None and math.isfinite(distance):
                        distance = min(d_folded, float(distance))
                    else:
                        distance = d_folded
                else:
                    distance = None
                nominal['mim_delta_included_in_nominal'] = True
                nominal['em_ratio_distance_to_one'] = distance
            elif 'mim_mean_EM_min_margin' in nominal:
                mean_m = nominal.get('mim_mean_EM_min_margin')
                if mean_m is None or (isinstance(mean_m, (int, float)) and math.isinf(mean_m) and mean_m > 0.):
                    u_mean_chk = 0.0
                elif mean_m <= 0.:
                    u_mean_chk = float('inf')
                else:
                    u_mean_chk = 1.0 / float(mean_m)
                u_min_req = u_mean_chk + mim_delta
                u_cur = (
                    0.0 if (raw_nom is None or (isinstance(raw_nom, (int, float)) and math.isinf(raw_nom) and raw_nom > 0.))
                    else (float('inf') if raw_nom <= 0. else 1.0 / float(raw_nom))
                )
                if u_cur < u_min_req:
                    raw_nom = 0.0 if not math.isfinite(u_min_req) else (1.0 / u_min_req if u_min_req > 0.0 else None)
        nominal['mim_delta_utilization'] = mim_delta
        if raw_nom is None or (isinstance(raw_nom, (int, float)) and math.isinf(raw_nom) and raw_nom > 0.):
            raw_nom = None
            nominal.pop('nominal_EM_min_margin', None)
            nominal['nominal_EM_min_margin_infinite'] = True
            nominal['u_nom'] = 0.0
        else:
            nominal['nominal_EM_min_margin'] = raw_nom
            nominal['nominal_EM_min_margin_infinite'] = False
            if isinstance(raw_nom, (int, float)) and math.isfinite(raw_nom) and raw_nom > 0.:
                nominal['u_nom'] = 1.0 / float(raw_nom)
        nominal['boundary_kcl_em_ratio'] = kcl_delta
        nominal['capacitive_ambiguity_cap'] = cap

        if net in budgets:
            groups = budgets[net]
            mesh = meshes[net]
            ref = nominal['reference_node']
            coeff = capacitive_ambiguity_coefficients(mesh, ref, groups)
            cache = mesh.get('_lu_cache', {}).get(ref, {})
            profiles = cache.get('c_ambiguity_profiles')
            profile_dims = cache.get('c_ambiguity_profile_dims')
            local_keys = []; nonlocal_keys = []
            for key in groups:
                (local_keys if mesh['c_ambiguity_nodes'][key]['kind'] == 'local_stack' else nonlocal_keys).append(key)
            # Certified per-edge/per-FEM-element triangle sums over individual sensor
            # norms: simultaneous unrelated ambiguous endpoints that load the SAME
            # edge/field add with worst-case same sign; spatially disjoint bottlenecks
            # are not artificially summed onto one fictional edge.
            stack = _per_element_triangle_bound(local_keys, groups, coeff, profiles, profile_dims)
            nonlocal_bound = _per_element_triangle_bound(nonlocal_keys, groups, coeff, profiles, profile_dims)
            cap_total = _per_element_triangle_bound(list(groups), groups, coeff, profiles, profile_dims)
            max_stack = max(max_stack, stack); max_nonlocal = max(max_nonlocal, nonlocal_bound)
            max_cap_total = max(max_cap_total, cap_total)
            combined = cap_total + kcl_delta
            max_combined = max(max_combined, combined)
            crosses = _policy_b_crosses_unity(raw_nom, combined, distance)
            diagnostics[net] = {
                'local_stack_count': len(local_keys), 'nonlocal_group_count': len(nonlocal_keys),
                'binding_count': sum(v[2] for v in groups.values()), 'c_stack_uncertainty_max': stack,
                'sum_individual_dc_a': sum(v[0] for v in groups.values()),
                'sum_individual_rms_a': sum(v[1] for v in groups.values()),
                'nonlocal_c_bound_ratio': nonlocal_bound,
                'capacitive_utilization_uncertainty': cap_total,
                'mim_delta_utilization': mim_delta,
                'total_utilization_uncertainty': combined,
                'combined_ratio_uncertainty': combined, 'capacitive_ambiguity_cap': cap,
                'boundary_kcl_em_ratio': kcl_delta,
                **({'kcl_folded_into_policy_b': True} if nominal.get('kcl_folded_into_policy_b') else {}),
                'crosses_signoff_boundary': crosses,
                'method': 'per-edge/FEM/Manhattan certified triangle sum of individual AVG(abs(I)) and RMS norms; cached unit dipole response on all edges/fields',
            }
            if nonlocal_bound >= cap or (nonlocal_bound and crosses):
                reason = 'ambiguous_nonlocal_parasitic_c'
            elif stack >= cap or (stack and crosses):
                reason = reason or 'parasitic_c_stack_ambiguity_material'
            elif crosses:
                reason = reason or ('parasitic_c_stack_ambiguity_material' if cap_total > 0. else 'boundary_kcl_failed')
            elif combined >= cap:
                reason = reason or (
                    'ambiguous_nonlocal_parasitic_c' if (nonlocal_bound >= stack and nonlocal_bound > 0.)
                    else ('parasitic_c_stack_ambiguity_material' if cap_total > 0. else 'boundary_kcl_failed')
                )
            nominal['capacitive_utilization_uncertainty'] = cap_total
            nominal['total_utilization_uncertainty'] = combined
            nominal['combined_ratio_uncertainty'] = combined
            nominal['crosses_signoff_boundary'] = bool(crosses)
            _apply_certified_bounds(nominal, raw_nom, combined, prior_margin=prior_em_margin)
        else:
            combined = kcl_delta
            max_combined = max(max_combined, combined)
            crosses = _policy_b_crosses_unity(raw_nom, combined, distance)
            if combined >= cap or crosses:
                reason = reason or 'boundary_kcl_failed'
            nominal['capacitive_utilization_uncertainty'] = 0.
            nominal['total_utilization_uncertainty'] = combined
            nominal['combined_ratio_uncertainty'] = combined
            nominal['crosses_signoff_boundary'] = bool(crosses)
            _apply_certified_bounds(nominal, raw_nom, combined, prior_margin=prior_em_margin)

    measured_pairs = [
        (net_name, r)
        for net_name, r in sorted(result.get('nets', {}).items())
        if isinstance(r, dict) and r.get('status') == 'measured'
    ]
    measured_nets = [r for _, r in measured_pairs]
    max_mim_delta = max((float(r.get('mim_delta_utilization') or 0.) for r in measured_nets), default=0.)
    result.update(c_stack_uncertainty_max=max_stack, nonlocal_c_bound_ratio=max_nonlocal,
                  capacitive_utilization_uncertainty=max_cap_total,
                  mim_delta_utilization=max_mim_delta,
                  total_utilization_uncertainty=max_combined,
                  combined_ratio_uncertainty=max_combined,
                  capacitive_ambiguity_cap=cap,
                  parasitic_c_uncertainty=diagnostics)
    nom_margins=[r['nominal_EM_min_margin'] for r in measured_nets
                 if r.get('nominal_EM_min_margin') is not None and math.isfinite(r['nominal_EM_min_margin'])]
    top_nominal=min(nom_margins) if nom_margins else None
    top_nom_fields = (
        {'nominal_EM_min_margin': top_nominal, 'nominal_EM_min_margin_infinite': False}
        if top_nominal is not None
        else ({'u_nom': 0.0, 'nominal_EM_min_margin_infinite': True} if measured_nets else {})
    )
    if top_nominal is None:
        result.pop('nominal_EM_min_margin', None)
    if reason:
        result.update(status='blocked',reason=reason,EM_min_margin=None,kirchhoff_em_margin=None,
                      EM_upper_margin=None,em_upper_unbounded=False,
                      utilization_upper_bound=None,EM_worst_net=None,
                      **top_nom_fields,
                      **temperature_audit(None))
    elif result.get('status')=='measured':
        finite_up=[r['EM_upper_margin'] for r in measured_nets if r.get('EM_upper_margin') is not None]
        finite_net_margins=[
            (r['EM_min_margin'], net_name)
            for net_name, r in measured_pairs
            if r.get('EM_min_margin') is not None
        ]
        if finite_net_margins:
            margin, worst_net = min(finite_net_margins, key=lambda item: (item[0], item[1]))
            u_upper_top = (1.0 / float(margin)) if (math.isfinite(margin) and margin > 0.) else None
        else:
            margin = None
            worst_net = None
            u_upper_top = 0.0 if measured_nets else None
        result.update(EM_min_margin=margin,kirchhoff_em_margin=margin,**temperature_audit(margin),
                      utilization_upper_bound=u_upper_top,EM_worst_net=worst_net,
                      **top_nom_fields,
                      EM_upper_margin=(min(finite_up) if finite_up else None),
                      em_upper_unbounded=bool(measured_nets and not finite_up))
    else:
        result.update(EM_upper_margin=None,em_upper_unbounded=False,
                      utilization_upper_bound=None,EM_worst_net=None,**top_nom_fields)
    return result


def _distinct_contact_permutations(node_tuples: list[tuple[int, ...]], limit: int = 24):
    """Return unique contact-index permutations up to `limit`, or None if count exceeds `limit`.

    Two permutations that assign identical traces to every distinct mesh node-tuple
    produce identical RHS vectors and are deduplicated deterministically.
    """
    import itertools
    k = len(node_tuples)
    if k <= 1 or len(set(node_tuples)) <= 1:
        return [tuple(range(k))]
    if k > 6:
        return None
    seen_maps = set()
    unique_perms = []
    for perm in itertools.permutations(range(k)):
        # Map each node_tuple -> sorted multiset of assigned trace indices
        sig_by_node = defaultdict(list)
        for slot_idx, trace_idx in enumerate(perm):
            sig_by_node[node_tuples[slot_idx]].append(trace_idx)
        key = tuple((nt, tuple(sorted(idxs))) for nt, idxs in sorted(sig_by_node.items()))
        if key not in seen_maps:
            seen_maps.add(key)
            unique_perms.append(perm)
            if len(unique_perms) > limit:
                return None
    return unique_perms


def solve_gds_kirchhoff_mim_bound(
    mesh,
    reference,
    base_injections,
    mim_groups,
    *,
    time=None,
    start=None,
    stop=None,
    interval_edges=None,
    capacitive_derivative=False,
    include_branches=True,
    boundary_metadata=None,
    factor_cache=None,
):
    """Strictly conservative EM bound for genuinely indistinguishable parallel MiM groups.

    Guarantees exact net-level KCL conservation (total injected current is invariant across
    every permutation and in the group-mean decomposition) AND guarantees that the returned
    `EM_min_margin` is strictly <= every possible assignment permutation of the group's
    observed currents to its physical MiM rectangles:
    - When total distinct permutations across groups on this net <= 24 (all k <= 4 groups):
      evaluates every distinct permutation reusing the same cached LU factorization and
      returns the exact worst-case (minimum) EM margin.
    - When total distinct permutations > 24 (k >= 5): solves the exact-KCL group-mean RHS
      and bounds every edge, FEM triangle, and 2D Manhattan quadrant via the Hardy-Littlewood-Polya
      rearrangement inequality + Minkowski norm inequality on centered unit contact sensitivities.
    """
    import itertools
    import numpy as np

    contacts = mesh['contacts']
    edges = mesh['edges']
    fem_elements = mesh.get('fem_elements', ())
    cache = mesh.setdefault('_lu_cache', {}).setdefault(reference, {}) if factor_cache is None else factor_cache

    def _add_trace_to_inj(inj_map, contact_key, val):
        c_nodes = contacts[contact_key].get('distributed_nodes', [contacts[contact_key]['node']])
        if time is not None:
            arr = np.asarray(val, dtype=float)
            share = arr / len(c_nodes)
            for nd in c_nodes:
                if nd in inj_map:
                    inj_map[nd] = inj_map[nd] + share
                else:
                    inj_map[nd] = share.copy()
        else:
            share = float(val) / len(c_nodes)
            for nd in c_nodes:
                inj_map[nd] = float(inj_map.get(nd, 0.0)) + share

    def _copy_base():
        if time is not None:
            return {nd: np.array(v, dtype=float, copy=True) for nd, v in base_injections.items()}
        return {nd: float(v) for nd, v in base_injections.items()}

    # Build per-group contact node-tuples and check if exact enumeration <= 24 applies.
    per_group_perms = []
    total_perms = 1
    exact_feasible = True
    for grp in mim_groups:
        node_tuples = [
            tuple(sorted(contacts[c].get('distributed_nodes', [contacts[c]['node']])))
            for c in grp['contacts']
        ]
        perms = _distinct_contact_permutations(node_tuples, limit=24)
        if perms is None or total_perms * len(perms) > 24:
            exact_feasible = False
            break
        per_group_perms.append(perms)
        total_perms *= len(perms)

    if exact_feasible:
        worst_row = None
        worst_margin = math.inf
        min_finite = None
        max_finite = None
        min_dist = None
        max_kcl = 0.0
        max_bkcl = 0.0
        max_bkcl_ratio = 0.0
        max_lin = 0.0
        for combo in itertools.product(*per_group_perms):
            inj = _copy_base()
            for grp, perm in zip(mim_groups, combo):
                for slot_idx, trace_idx in enumerate(perm):
                    _add_trace_to_inj(inj, grp['contacts'][slot_idx], grp['traces'][trace_idx])
            row = solve_gds_kirchhoff(
                edges, inj, reference=reference,
                time=time, start=start, stop=stop, interval_edges=interval_edges,
                fem_elements=fem_elements, capacitive_derivative=capacitive_derivative,
                include_branches=include_branches, _factor_cache=cache,
                boundary_metadata=boundary_metadata,
            )
            if row.get('kcl_residual_a') is not None:
                max_kcl = max(max_kcl, float(row['kcl_residual_a']))
            if row.get('boundary_kcl_residual_a') is not None:
                max_bkcl = max(max_bkcl, float(row['boundary_kcl_residual_a']))
            if row.get('boundary_kcl_em_ratio') is not None:
                max_bkcl_ratio = max(max_bkcl_ratio, float(row['boundary_kcl_em_ratio']))
            if row.get('linear_solve_residual_a') is not None:
                max_lin = max(max_lin, float(row['linear_solve_residual_a']))
            r_dist = row.get('em_ratio_distance_to_one')
            if r_dist is not None and math.isfinite(float(r_dist)):
                min_dist = float(r_dist) if min_dist is None else min(min_dist, float(r_dist))
            if row.get('status') != 'measured':
                return {
                    **row,
                    'mim_binding': 'conservative_worst_case_bound',
                    'mim_bound_method': 'exact_permutation_worst_case',
                    'mim_delta_utilization': 0.0,
                    'mim_permutations_evaluated': total_perms,
                }
            m = row.get('EM_min_margin')
            m_val = float(m) if (m is not None and math.isfinite(float(m))) else math.inf
            if math.isfinite(m_val):
                min_finite = m_val if min_finite is None else min(min_finite, m_val)
                max_finite = m_val if max_finite is None else max(max_finite, m_val)
            if worst_row is None or m_val < worst_margin:
                worst_margin = m_val
                worst_row = row
        worst_row = dict(worst_row)
        worst_em = worst_row.get('EM_min_margin')
        u_worst = (
            0.0 if worst_em is None
            else (float('inf') if worst_em <= 0.0 else 1.0 / float(worst_em))
        )
        worst_row.update(
            kcl_residual_a=max(float(worst_row.get('kcl_residual_a') or 0.0), max_kcl),
            boundary_kcl_residual_a=max(float(worst_row.get('boundary_kcl_residual_a') or 0.0), max_bkcl),
            boundary_kcl_em_ratio=max(float(worst_row.get('boundary_kcl_em_ratio') or 0.0), max_bkcl_ratio),
            linear_solve_residual_a=max(float(worst_row.get('linear_solve_residual_a') or 0.0), max_lin),
            mim_binding='conservative_worst_case_bound',
            mim_bound_method='exact_permutation_worst_case',
            mim_delta_utilization=0.0,
            utilization_upper_bound=(float(u_worst) if math.isfinite(u_worst) else None),
            mim_permutations_evaluated=total_perms,
            mim_permutation_margin_min=min_finite,
            mim_permutation_margin_max=max_finite,
        )
        if min_dist is not None:
            worst_row['em_ratio_distance_to_one'] = min_dist
        return worst_row

    # Rearrangement-inequality upper envelope for large k (P > 24):
    # 1. Exact-KCL group-mean base solve (sum of mean injections == sum of observed currents).
    mean_inj = _copy_base()
    for grp in mim_groups:
        k = len(grp['contacts'])
        if time is not None:
            traces_arr = np.asarray(grp['traces'], dtype=float)
            mean_trace = np.mean(traces_arr, axis=0)
            for c_key in grp['contacts']:
                _add_trace_to_inj(mean_inj, c_key, mean_trace)
        else:
            mean_val = float(np.mean([float(v) for v in grp['traces']]))
            for c_key in grp['contacts']:
                _add_trace_to_inj(mean_inj, c_key, mean_val)

    # Solve with _array_statistics=True (or full solve then extract exact per-element statistics)
    mean_res = solve_gds_kirchhoff(
        edges, mean_inj, reference=reference,
        time=time, start=start, stop=stop, interval_edges=interval_edges,
        fem_elements=fem_elements, capacitive_derivative=capacitive_derivative,
        include_branches=include_branches, _factor_cache=cache,
        boundary_metadata=boundary_metadata,
    )
    if mean_res.get('status') != 'measured':
        return {
            **mean_res,
            'mim_binding': 'conservative_worst_case_bound',
            'mim_bound_method': 'rearrangement_inequality_upper_envelope',
        }

    # Acquire cached operator, arrays, and LU factor to compute exact unit contact sensitivities.
    nodes = sorted({e[k] for e in edges for k in ('u', 'v')})
    index = {n: i for i, n in enumerate(nodes)}
    lock = _cache_lock(cache)
    with lock:
        matrix, keep, _components, _row_norm, sparse = cache['operator']
        arrays = cache['arrays']
        factor = cache.get('factor') if sparse else None
        inverse = cache.get('inverse') if not sparse else None

        n_edges_sel = len(arrays['edge_indices'])
        n_fem = len(fem_elements)
        n_man = len(arrays['man_cells'])
        delta_edge_avg = np.zeros(n_edges_sel, dtype=float)
        delta_edge_rms = np.zeros(n_edges_sel, dtype=float)
        delta_fem_avg = np.zeros(n_fem, dtype=float)
        delta_fem_rms = np.zeros(n_fem, dtype=float)
        delta_man_avg = np.zeros(n_man, dtype=float)
        delta_man_rms = np.zeros(n_man, dtype=float)

        from beyonddrc_stage2.native_raw import window_average
        lo = (float(time[0]) if start is None else float(start)) if time is not None else None
        hi = (float(time[-1]) if stop is None else float(stop)) if time is not None else None

        for grp in mim_groups:
            k = len(grp['contacts'])
            unit_rhs = np.zeros((len(nodes), k), dtype=float)
            for j, c_key in enumerate(grp['contacts']):
                c_nodes = contacts[c_key].get('distributed_nodes', [contacts[c_key]['node']])
                share = 1.0 / len(c_nodes)
                for nd in c_nodes:
                    unit_rhs[index[nd], j] += share
            unit_volts = np.zeros_like(unit_rhs)
            if sparse:
                unit_volts[keep] = factor.solve(unit_rhs[keep])
            else:
                unit_volts[keep] = inverse @ unit_rhs[keep]

            # Exact centered unit sensitivities (gauge-invariant since sum_j delta_j == 0).
            s_edge = (unit_volts[arrays['u_idx']] - unit_volts[arrays['v_idx']]) / arrays['r_ohm'][:, None]
            s_edge_c = s_edge - np.mean(s_edge, axis=1, keepdims=True)
            a_edge_desc = np.sort(np.abs(s_edge_c), axis=1)[:, ::-1]

            s_fem = np.einsum('eic,eik->eck', arrays['fem_grad'], unit_volts[arrays['fem_nodes']]) / arrays['fem_sheet'][:, None, None]
            if n_fem:
                s_fem_c = s_fem - np.mean(s_fem, axis=2, keepdims=True)
                a_fem_desc = np.sort(np.linalg.norm(s_fem_c, axis=1), axis=1)[:, ::-1]
            else:
                a_fem_desc = np.zeros((0, k), dtype=float)

            s_man = _manhattan_cell_density(s_edge, arrays)
            if n_man:
                s_man_c = s_man - np.mean(s_man, axis=2, keepdims=True)
                a_man_desc = np.sort(np.linalg.norm(s_man_c, axis=1), axis=1)[:, ::-1]
            else:
                a_man_desc = np.zeros((0, k), dtype=float)

            # Descending-sorted pointwise deviation norms in mA (* 1000).
            if time is not None:
                traces_arr = np.asarray(grp['traces'], dtype=float)
                dev = np.abs(traces_arr - np.mean(traces_arr, axis=0, keepdims=True))
                dev_sorted = np.sort(dev, axis=0)[::-1, :]  # (k, T), descending per sample
                avg_d = np.array([1000.0 * window_average(time, dev_sorted[r], lo, hi, absolute=True) for r in range(k)], dtype=float)
                rms_d = np.array([1000.0 * window_rms(time, dev_sorted[r], lo, hi) for r in range(k)], dtype=float)
            else:
                vals = np.asarray([float(v) for v in grp['traces']], dtype=float)
                dev_sorted = np.sort(np.abs(vals - np.mean(vals)))[::-1] * 1000.0
                avg_d = dev_sorted
                rms_d = dev_sorted

            delta_edge_avg += a_edge_desc @ avg_d
            delta_edge_rms += a_edge_desc @ rms_d
            if n_fem:
                delta_fem_avg += a_fem_desc @ avg_d
                delta_fem_rms += a_fem_desc @ rms_d
            if n_man:
                delta_man_avg += a_man_desc @ avg_d
                delta_man_rms += a_man_desc @ rms_d

    # Compute conservative upper-bound utilization shift across all edges, FEM elements, and Manhattan cells.
    def _max_ratio(delta_vals, limits):
        valid = np.isfinite(limits) & (limits > 0.0)
        if not np.any(valid):
            return 0.0
        return float(np.max(delta_vals[valid] / limits[valid]))

    delta_u_mim = max(
        _max_ratio(delta_edge_avg, arrays['dc_limit_ma']),
        _max_ratio(delta_edge_rms, arrays['rms_limit_ma']),
        _max_ratio(delta_fem_avg, arrays['fem_dc']),
        _max_ratio(delta_fem_rms, arrays['fem_rms']),
        _max_ratio(delta_man_avg, arrays['man_dc']),
        _max_ratio(delta_man_rms, arrays['man_rms']),
    )
    if not math.isfinite(delta_u_mim) or delta_u_mim < 0.0:
        delta_u_mim = float('inf')
    mean_margin = mean_res.get('nominal_EM_min_margin')
    u_mean = 0.0 if (mean_margin is None or not math.isfinite(mean_margin)) else (float('inf') if mean_margin <= 0.0 else 1.0 / mean_margin)
    u_mim_base = u_mean + delta_u_mim
    if not math.isfinite(u_mim_base):
        mim_base_margin = 0.0
    elif u_mim_base > 0.0:
        mim_base_margin = 1.0 / u_mim_base
    else:
        mim_base_margin = None
    kcl_ratio = float(mean_res.get('boundary_kcl_em_ratio') or 0.0)
    if math.isfinite(u_mim_base):
        d_base = abs(1.0 - u_mim_base)
        orig_dist = mean_res.get('em_ratio_distance_to_one')
        if u_mim_base <= 1.0:
            mim_dist = d_base
        elif u_mean > 1.0 and orig_dist is not None and math.isfinite(orig_dist):
            mim_dist = min(d_base, float(orig_dist))
        else:
            mim_dist = d_base
    else:
        mim_dist = None
    crosses = _policy_b_crosses_unity(mim_base_margin, kcl_ratio, mim_dist)
    out = dict(mean_res)
    if mim_base_margin is None:
        out.pop('nominal_EM_min_margin', None)
        out['nominal_EM_min_margin_infinite'] = True
        out['u_nom'] = 0.0
    else:
        out['nominal_EM_min_margin'] = mim_base_margin
        out['nominal_EM_min_margin_infinite'] = False
        if math.isfinite(u_mim_base):
            out['u_nom'] = float(u_mim_base)
        else:
            out.pop('u_nom', None)
    out['em_ratio_distance_to_one'] = mim_dist
    out['mim_mean_EM_min_margin'] = mean_margin
    out['mim_mean_u'] = (float(u_mean) if math.isfinite(u_mean) else None)
    out['mim_delta_utilization'] = (float(delta_u_mim) if math.isfinite(delta_u_mim) else None)
    out['mim_delta_included_in_nominal'] = True
    if kcl_ratio >= CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA or crosses:
        out.update(
            status='blocked',
            reason='boundary_kcl_failed',
            boundary_kcl_failure=(
                'Boundary KCL EM uncertainty exceeds Policy B cap'
                if kcl_ratio >= CAPACITIVE_AMBIGUITY_MAX_UTILIZATION_DELTA
                else 'EM uncertainty interval crosses unity'
            ),
            EM_min_margin=None,
            kirchhoff_em_margin=None,
            utilization_upper_bound=None,
            crosses_signoff_boundary=bool(crosses),
            mim_binding='conservative_worst_case_bound',
            mim_bound_method='rearrangement_inequality_upper_envelope',
            **temperature_audit(None),
        )
        return out
    u_cert = u_mim_base + kcl_ratio
    if not math.isfinite(u_cert):
        cert_margin = 0.0
    elif u_cert > 0.0:
        cert_margin = 1.0 / u_cert
    else:
        cert_margin = None
    out.update(
        EM_min_margin=cert_margin,
        kirchhoff_em_margin=cert_margin,
        utilization_upper_bound=(float(u_cert) if math.isfinite(u_cert) else None),
        crosses_signoff_boundary=False,
        mim_binding='conservative_worst_case_bound',
        mim_bound_method='rearrangement_inequality_upper_envelope',
        **temperature_audit(cert_margin),
    )
    return out


def analyze_gds_kirchhoff(gds_path, net_currents_a, *, terminal_currents_a=None,
                           time=None, start=None, stop=None, precomputed=None, meshes=None, interval_edges=None,
                           capacitive_derivative_nets=(), include_branches=True, boundary_metadata=None,
                           mim_exchangeable_groups=None, max_workers=1, top_cell=None):
    """Solve simultaneous signed port/contact currents, with complete coverage.

    terminal_currents_a maps net -> exact GDS contact ID -> current INTO mesh.
    Port current is positive into the net. A lone contact can be inferred by
    KCL; two or more contacts require all individual currents (including zero).
    Unknown multi-contact current division is blocked, never replaced by flow.
    """
    if precomputed is None and meshes is None:
        geom = read_gds(gds_path, top_cell=top_cell); precomputed = (geom, Connectivity(geom))
    ordered_nets = sorted(net_currents_a.keys())
    mim_groups_by_net = mim_exchangeable_groups or {}

    def _solve_one_net(net):
        current = net_currents_a[net]
        try:
            mesh = meshes[net] if meshes is not None else build_gds_resistive_mesh(gds_path, net, precomputed=precomputed)
            import numpy as np
            if not mesh['ports'] and mesh.get('automatic_binding'):
                if (bool(np.any(current)) if time is not None else bool(current)):
                    raise ValueError('Nonzero port current on internal net')
                pin=next(iter(mesh['contacts'].values()))['node']
            elif len(mesh['ports']) == 1:
                pin=next(iter(mesh['ports'].values()))['node']
            else: raise ValueError('Multiple/missing port locations require measured port split')
            contacts = mesh['contacts']; supplied = (terminal_currents_a or {}).get(net)
            if supplied is None:
                if len(contacts) != 1:
                    raise ValueError('Missing per-terminal currents on multi-contact net')
                supplied = {next(iter(contacts)): -np.asarray(current, dtype=float) if time is not None else -current}
            if set(supplied) != set(contacts):
                raise ValueError('Incomplete/unknown physical contact current coverage')
            net_mim_groups = mim_groups_by_net.get(net) or ()
            mim_contact_keys = {c for g in net_mim_groups for c in g['contacts']}
            injections = {pin: np.array(current, dtype=float, copy=True) if time is not None else current}
            for key, value in supplied.items():
                if key in mim_contact_keys:
                    continue
                nodes=contacts[key].get('distributed_nodes',[contacts[key]['node']])
                if time is not None:
                    val_arr=np.asarray(value, dtype=float)
                    if len(val_arr) != len(time): raise ValueError('Contact current trace length mismatch')
                    share=val_arr/len(nodes)
                    for node in nodes:
                        if node in injections:
                            injections[node]+=share
                        else:
                            injections[node]=share.copy()
                else:
                    share=value/len(nodes)
                    for node in nodes:
                        injections[node] = injections.get(node, 0.)+share
            metadata=dict((boundary_metadata or {}).get(net,{}))
            metadata['declared_boundary_nodes']=sorted(
                {n for value in (*contacts.values(),*mesh['ports'].values())
                 for n in value.get('distributed_nodes',[value['node']])}|
                {n for value in mesh.get('c_ambiguity_nodes',{}).values() for n in value['nodes']})
            metadata['capacitive_sources']=[
                {'nodes':list({n for key in source['contacts'] if key in contacts
                               for n in contacts[key].get('distributed_nodes',[contacts[key]['node']])}),
                 'current_a':source['current_a']}
                for source in metadata.pop('capacitive_contact_sources',[])]
            with _CACHE_INIT_LOCK:
                pin_cache = mesh.setdefault('_lu_cache', {}).setdefault(pin, {})
            if net_mim_groups:
                result = solve_gds_kirchhoff_mim_bound(
                    mesh, pin, injections, net_mim_groups,
                    time=time, start=start, stop=stop, interval_edges=interval_edges,
                    capacitive_derivative=net in capacitive_derivative_nets,
                    include_branches=include_branches,
                    boundary_metadata=metadata, factor_cache=pin_cache,
                )
            else:
                result = solve_gds_kirchhoff(mesh['edges'], injections, reference=pin,
                                              time=time, start=start, stop=stop, interval_edges=interval_edges, fem_elements=mesh.get('fem_elements',()),
                                              capacitive_derivative=net in capacitive_derivative_nets, include_branches=include_branches,
                                              _factor_cache=pin_cache,boundary_metadata=metadata)
            # This ideal flow relaxation is a necessary-condition diagnostic.
            # It never supplies a branch current or EM_min_margin.
            capacity=None
            if not mesh.get('fem_elements'):
                # This geometry-only auxiliary bound also stays unchanged
                # between current cases. FEM nets have no such diagnostic.
                cache=pin_cache
                capacity_key=(tuple((e['u'],e['v'],e['layer'],e.get('width_um'),e.get('cuts')) for e in mesh['edges']),
                              tuple(c['node'] for c in contacts.values()))
                with _cache_lock(cache):
                    if cache.get('capacity_key')!=capacity_key:
                        flow = _Dinic(mesh['node_count']+1); sink = mesh['node_count']
                        for edge in mesh['edges']:
                            if edge.get('fem_stiffness'): continue
                            layer = edge['layer']
                            cap = (SKY130_LEF_EM_METAL_MA_PER_UM[layer]*edge['width_um']
                                   if layer in SKY130_LEF_EM_METAL_MA_PER_UM else SKY130_LEF_EM_VIA_MA.get(layer, 1e9))
                            flow.add_undirected_edge(edge['u'], edge['v'], cap, {})
                        for contact in contacts.values():
                            flow.add_directed_edge(contact['node'], sink, 1e9, {})
                        capacity, _ = flow.max_flow(pin, sink)
                        cache.update(capacity_key=capacity_key,capacity=capacity)
                    capacity=cache['capacity']
            if time is None:
                demand_ma = abs(current)*1000
            elif interval_edges is not None:
                demand_ma=1000*sum((abs(current[2*i])+abs(current[2*i+1]))/2*(b-a) for i,(a,b) in enumerate(zip(interval_edges,interval_edges[1:])))/(interval_edges[-1]-interval_edges[0])
            else:
                from beyonddrc_stage2.native_raw import window_average
                demand_ma = 1000*window_average(time, current, time[0] if start is None else start,
                                                time[-1] if stop is None else stop, absolute=True)
            result['dinic_capacity_upper_bound_margin'] = capacity/demand_ma if demand_ma and capacity is not None and capacity < 5e8 else None
            result['dinic_metric_role'] = 'necessary-condition upper bound only; never EM signoff'
            result['resistance_source'] = mesh.get('resistance_source', SKY130_RESISTANCE_SOURCE)
            result['discretization'] = mesh.get('discretization')
            result['fem_pitch_um']=mesh.get('fem_pitch_um')
            return net, result
        except (ValueError, KeyError) as exc:
            return net, {'status': 'blocked', 'EM_min_margin': None, 'reason': str(exc),
                         'kcl_residual_a':None,'boundary_kcl_residual_a':None,
                         'boundary_kcl_tolerance_a':None,'linear_solve_residual_a':None,
                         'gmin_bound_a':0.,'kcl_residual_avg_a':None,'kcl_residual_rms_a':None,
                         'kcl_em_impact_dc':None,'kcl_em_impact_rms':None,
                         'avg_abs_ic_net_a':0.,'rms_ic_net_a':0.}

    results = {}; net_margins = []
    eff_workers = max(1, int(max_workers or 1))
    if eff_workers > 1 and len(ordered_nets) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(ordered_nets))) as pool:
            solved_pairs = list(pool.map(_solve_one_net, ordered_nets))
    else:
        solved_pairs = [_solve_one_net(net) for net in ordered_nets]
    for net, result in sorted(solved_pairs, key=lambda pair: pair[0]):
        results[net] = result
        if result.get('EM_min_margin') is not None:
            net_margins.append((result['EM_min_margin'], net))
    complete = bool(results) and all(r['status'] == 'measured' for r in results.values())
    if complete and net_margins:
        margin, worst_net = min(net_margins, key=lambda item: (item[0], item[1]))
        u_upper_top = (1.0 / float(margin)) if (math.isfinite(margin) and margin > 0.) else None
    else:
        margin = None
        worst_net = None
        u_upper_top = 0.0 if complete else None
    upper = [r['dinic_capacity_upper_bound_margin'] for r in results.values()
             if r.get('dinic_capacity_upper_bound_margin') is not None]
    measured_nets = [r for r in results.values() if isinstance(r, dict) and r.get('status') == 'measured']
    max_kcl_ratio = max(
        (float(r.get('boundary_kcl_em_ratio') or 0.) for r in results.values()
         if isinstance(r, dict) and r.get('boundary_kcl_em_ratio') is not None),
        default=0.,
    )
    max_mim_delta = max(
        (float(r.get('mim_delta_utilization') or 0.) for r in results.values()
         if isinstance(r, dict) and r.get('mim_delta_utilization') is not None),
        default=0.,
    )
    nom_margins = [r['nominal_EM_min_margin'] for r in measured_nets
                   if r.get('nominal_EM_min_margin') is not None and math.isfinite(r['nominal_EM_min_margin'])]
    top_nominal = min(nom_margins) if nom_margins else None
    top_nom_fields = (
        {'nominal_EM_min_margin': top_nominal, 'nominal_EM_min_margin_infinite': False}
        if top_nominal is not None
        else ({'u_nom': 0.0, 'nominal_EM_min_margin_infinite': True} if measured_nets else {})
    )
    any_crosses = any(
        r.get('crosses_signoff_boundary') is True for r in results.values() if isinstance(r, dict)
    )
    kcl_floor_nets = sorted(
        net for net, r in results.items()
        if isinstance(r, dict) and r.get('kcl_floor_source') == NGSPICE_GMIN_ABSTOL_KCL_FLOOR_SOURCE
    )
    kcl_floor_fields = (
        {'kcl_floor_source': NGSPICE_GMIN_ABSTOL_KCL_FLOOR_SOURCE, 'kcl_floor_nets': kcl_floor_nets}
        if kcl_floor_nets
        else {}
    )
    kcl_folded_nets = sorted(
        net for net, r in results.items()
        if isinstance(r, dict) and r.get('kcl_folded_into_policy_b')
    )
    kcl_folded_fields = (
        {'kcl_folded_into_policy_b': True, 'kcl_folded_nets': kcl_folded_nets}
        if kcl_folded_nets
        else {}
    )
    return {'status': 'measured' if complete else 'blocked', 'em_branch_mode': 'gds_kirchhoff_mesh',
            'EM_min_margin': margin, 'kirchhoff_em_margin': margin, 'EM_worst_net': worst_net,
            'utilization_upper_bound': u_upper_top, 'nets': results,
            **top_nom_fields,
            **kcl_floor_fields,
            **kcl_folded_fields,
            'boundary_kcl_em_ratio': max_kcl_ratio,
            'capacitive_utilization_uncertainty': 0.,
            'mim_delta_utilization': max_mim_delta,
            'total_utilization_uncertainty': max_kcl_ratio,
            'combined_ratio_uncertainty': max_kcl_ratio,
            'crosses_signoff_boundary': any_crosses,
            **{key:max((r[key] for r in results.values() if r.get(key) is not None),default=None)
               for key in ('kcl_residual_a','boundary_kcl_residual_a','boundary_kcl_tolerance_a','linear_solve_residual_a',
                           'gmin_bound_a','kcl_residual_avg_a','kcl_residual_rms_a','kcl_em_impact_dc',
                           'kcl_em_impact_rms','avg_abs_ic_net_a','rms_ic_net_a')},
            'dinic_capacity_upper_bound_margin': min(upper) if upper else None,
            **temperature_audit(margin)}




def analyze_gds_em_with_real_currents(
    gds_path: str | Path,
    net_currents_ma: dict[str, float],
    *,
    power_labels: list[str] | None = None,
    ground_labels: list[str] | None = None,
    precomputed: tuple[Any, Any] | None = None,
    pex_info: dict[str, Any] | None = None,
    metal_rms: bool = False,
    via_dc_currents_ma: dict[str, float] | None = None,
    top_cell: str | None = None,
) -> dict[str, Any]:
    """Exact GDS conductor-stack Max-Flow / Min-Cut EM audit under real measured DC currents.

    Zero assumptions:
    - Uses exact integer/rational GDS geometry via ``beyonddrc_stage2.gds_connectivity``.
    - Uses official SkyWater LEF ``Tj = 90 C`` DC average limits or, with
      ``metal_rms``, metal RMS limits plus the paired DC-average via envelope.
      ``li1`` is explicitly unassessed (no published LEF limit).
    - Requires caller-supplied physical native current envelopes;
      never fabricates currents or splits them heuristically by ``W/L``.
    """
    if metal_rms and via_dc_currents_ma is None:
        raise ValueError('Metal RMS capacity requires the paired DC-average via envelope')
    metal_limits = SKY130_LEF_EM_RMS_METAL_MA_PER_UM if metal_rms else SKY130_LEF_EM_METAL_MA_PER_UM
    if precomputed is not None:
        geom, conn = precomputed
    else:
        geom = read_gds(gds_path, top_cell=top_cell)
        conn = Connectivity(geom, power_labels=power_labels, ground_labels=ground_labels)
    unit_um = float(geom.unit_um)

    # Resolve requested nets first so cut geometry scans only touch target-net conductors.
    resolved_nets: dict[str, int] = {}
    early_results: dict[str, Any] = {}
    all_target_nodes: set[int] = set()
    exempt = gate_only_ports(pex_info) if pex_info is not None else set()
    for req_name, raw_i_ma in net_currents_ma.items():
        i_real_ma = abs(float(raw_i_ma))
        if not math.isfinite(i_real_ma):
            raise ValueError(f"Non-finite current for net {req_name!r}: {raw_i_ma!r}")
        if req_name.casefold() in exempt and i_real_ma == 0:
            early_results[req_name] = {
                "status": "gate_only_exempt", "measured_current_ma": 0.0,
                "reason": "RC-connected active terminals are exclusively MOS gates; zero DC sink",
            }
            continue
        matching_nets = [
            net_id
            for net_id, labels in conn.net_labels.items()
            if any(lbl.casefold() == req_name.casefold() for lbl in labels)
        ]
        if len(matching_nets) != 1:
            early_results[req_name] = {
                "status": "missing_net" if not matching_nets else "disconnected_net",
                "measured_current_ma": round(i_real_ma, 6),
                "matching_net_count": len(matching_nets),
                "reason": (
                    f"Net label {req_name!r} not found on any conductor"
                    if not matching_nets
                    else f"Net label {req_name!r} lands on {len(matching_nets)} physically disconnected nets"
                ),
            }
            continue
        resolved_nets[req_name] = matching_nets[0]

    target_net_ids = set(resolved_nets.values())
    nodes_by_net: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(conn.nodes)):
        nid = conn.net(idx)
        if nid in target_net_ids:
            nodes_by_net[nid].append(idx)
            all_target_nodes.add(idx)

    # Identify active-device-contacted li1 nodes on target nets:
    # - MOS/BJT active diffusion contacts: diff -> licon -> li1 (excluding bulk tap!)
    # - Poly-resistor terminal contacts: (urpm | rpm | poly_res) -> licon -> li1
    #   (in SKY130 res_high_po/res_xhigh_po PCells, rpm/urpm covers the resistor head so
    #    poly is subtracted away by gds_connectivity; licon lands directly on rpm/urpm + li1).
    # - Plain poly contacts (poly -> licon -> li1) kept as final fallback.
    from beyonddrc_stage2.gds_connectivity import components as _components

    target_li1_nodes = {n for n in all_target_nodes if conn.nodes[n][0] == "li1"}
    target_li1_index = SpatialIndex(
        [(b, n) for n in target_li1_nodes for b in conn.nodes[n][1]]
    )
    res_head_boxes = (
        conn.layers.get("urpm", [])
        + conn.layers.get("rpm", [])
        + conn.layers.get("poly_res", [])
    )
    res_head_index = SpatialIndex([(b, None) for b in res_head_boxes]) if res_head_boxes else None

    diff_contacted_li1: set[int] = set()
    res_contacted_li1: set[int] = set()
    poly_contacted_li1: set[int] = set()
    if target_li1_nodes:
        for cut_box in conn.layers.get("licon", []):
            li1_hits = {n for bx, n in target_li1_index.query(cut_box) if _box_touches_box(bx, cut_box)}
            if not li1_hits:
                continue
            if conn.hits("diff", [cut_box]):
                diff_contacted_li1.update(li1_hits)
            elif res_head_index is not None and any(_box_touches_box(bx, cut_box) for bx, _ in res_head_index.query(cut_box)):
                res_contacted_li1.update(li1_hits)
            elif conn.hits("poly", [cut_box]):
                poly_contacted_li1.update(li1_hits)

    # Pre-index cut locations ONLY for target-net conductor nodes (avoids scanning 100k+ unrelated cuts).
    target_layer_index: dict[str, SpatialIndex] = {}
    for layer_name in ("li1", "met1", "met2", "met3", "met4", "met5"):
        items = [
            (b, n)
            for n in all_target_nodes
            if conn.nodes[n][0] == layer_name
            for b in conn.nodes[n][1]
        ]
        if items:
            target_layer_index[layer_name] = SpatialIndex(items)

    cut_components_by_layer: dict[str, list[tuple[int, int, tuple]]] = defaultdict(list)
    for bot_l, cut_l, top_l in STACK:
        if bot_l not in target_layer_index or top_l not in target_layer_index:
            continue
        bot_idx = target_layer_index[bot_l]
        top_idx = target_layer_index[top_l]
        # Candidate cut rectangles touching target-net conductors on both layers
        cand_cuts: list[tuple] = []
        for cb in conn.layers.get(cut_l, []):
            if any(_box_touches_box(bx, cb) for bx, _ in bot_idx.query(cb)) and any(
                _box_touches_box(bx, cb) for bx, _ in top_idx.query(cb)
            ):
                cand_cuts.append(cb)
        if not cand_cuts:
            continue
        for cut_comp in _components(cand_cuts):
            lo = sorted({n for cb in cut_comp for bx, n in bot_idx.query(cb) if _box_touches_box(bx, cb)})
            hi = sorted({n for cb in cut_comp for bx, n in top_idx.query(cb) if _box_touches_box(bx, cb)})
            if len(lo) == 1 and len(hi) == 1:
                xs0 = min(b[0] for b in cut_comp)
                ys0 = min(b[1] for b in cut_comp)
                xs1 = max(b[2] for b in cut_comp)
                ys1 = max(b[3] for b in cut_comp)
                cut_components_by_layer[cut_l].append((lo[0], hi[0], (xs0, ys0, xs1, ys1)))

    results: dict[str, Any] = dict(early_results)
    for req_name, raw_i_ma in net_currents_ma.items():
        if req_name in early_results:
            continue
        i_real_ma = abs(float(raw_i_ma))
        net_id = resolved_nets[req_name]
        net_nodes = nodes_by_net[net_id]
        net_node_set = set(net_nodes)

        # Pin-labeled conductor nodes on this net
        pin_points: list[tuple[str, Any, Any, int]] = []
        for layer, x, y, text in geom.labels:
            if text.strip().casefold() != req_name.casefold():
                continue
            for node_id in conn.parts.get(layer, []):
                if node_id not in net_node_set:
                    continue
                boxes = conn.nodes[node_id][1]
                if any(_point_in_box(x, y, b) for b in boxes) or conn.node_polygons.get(node_id):
                    pin_points.append((layer, x, y, node_id))

        # Active device sinks on this net (MOS/BJT diffusion and poly-resistor heads both carry DC current)
        active_sinks = sorted(n for n in net_nodes if n in diff_contacted_li1 or n in res_contacted_li1)
        if active_sinks:
            has_diff = any(n in diff_contacted_li1 for n in active_sinks)
            has_res = any(n in res_contacted_li1 for n in active_sinks)
            sink_kind = (
                "diff_and_res_licon_li1"
                if (has_diff and has_res)
                else ("diff_licon_li1" if has_diff else "res_head_licon_li1")
            )
            sink_li1_nodes = active_sinks
        else:
            sink_li1_nodes = sorted(n for n in net_nodes if n in poly_contacted_li1)
            sink_kind = "poly_licon_li1"

        # Aggregate per-via-layer cut inventory on this net
        via_layer_cuts: dict[str, int] = {cut_l: 0 for _, cut_l, _ in STACK}
        via_interfaces: list[tuple[str, int, int, int]] = []
        for cut_l, a, b, n_cuts in conn.interfaces:
            if a in net_node_set and b in net_node_set:
                via_layer_cuts[cut_l] += n_cuts
                via_interfaces.append((cut_l, a, b, n_cuts))

        via_current_ma = i_real_ma
        if metal_rms:
            via_current_ma = via_dc_currents_ma.get(req_name)
            if via_current_ma is None or not math.isfinite(via_current_ma) or via_current_ma <= 0:
                raise ValueError('Positive paired DC-average via current required')
        via_layer_summary = {}
        for cut_l, n_cuts in via_layer_cuts.items():
            lim = SKY130_LEF_EM_VIA_MA[cut_l]
            cap_ma = n_cuts * lim
            via_layer_summary[cut_l] = {
                "cuts": n_cuts,
                "lef_limit_ma_per_cut": lim,
                "aggregate_capacity_ma": round(cap_ma, 6),
                "min_required_cuts": (math.ceil(via_current_ma / lim) if via_current_ma > 0 else 0),
                "aggregate_overstress_ratio": (round(via_current_ma / cap_ma, 6) if n_cuts > 0 and via_current_ma > 0 else None),
            }

        if not pin_points or not sink_li1_nodes:
            results[req_name] = {
                "status": "incomplete_boundary",
                "measured_current_ma": round(i_real_ma, 6),
                "pin_count": len(pin_points),
                "sink_li1_count": len(sink_li1_nodes),
                "via_layer_summary": via_layer_summary,
                "reason": "Need at least one labeled pin and one device-contacted li1 sink on net",
            }
            continue

        # Build exact flow graph:
        # - For each met1..met5 node without oblique shapes: expand canonical union rectangles
        #   so internal bottlenecks (metal neckdowns!) are captured with exact seam widths.
        # - For li1 (no official LEF EM limit) or oblique metal nodes: represent each connected
        #   component as a single node (never fabricating li1 EM limits).
        has_oblique_metal = any(bool(conn.node_polygons.get(n)) for n in net_nodes)
        rect_to_vid: dict[tuple[int, int], int] = {}
        comp_to_vid: dict[int, int] = {}
        next_vid = 2  # 0 = SUPER_SOURCE, 1 = SUPER_SINK
        SUPER_S, SUPER_T = 0, 1

        # Pre-collect pin points and per-interface via-array bounding boxes per metal component
        # (using one bounding box per (cut_layer, a, b) via array avoids slicing across the inside
        # of dense 100k-cut via arrays while still separating distinct pin/via clusters along strips).
        features_by_node: dict[int, list[tuple]] = defaultdict(list)
        for _, x, y, n in pin_points:
            features_by_node[n].append((x, y, x, y))
        iface_bbox: dict[tuple[str, int, int], list[Any]] = {}
        for cut_l, cuts in cut_components_by_layer.items():
            for a, b, cbox in cuts:
                if a in net_node_set and b in net_node_set:
                    key = (cut_l, a, b)
                    cur = iface_bbox.get(key)
                    if cur is None:
                        iface_bbox[key] = [cbox[0], cbox[1], cbox[2], cbox[3]]
                    else:
                        if cbox[0] < cur[0]:
                            cur[0] = cbox[0]
                        if cbox[1] < cur[1]:
                            cur[1] = cbox[1]
                        if cbox[2] > cur[2]:
                            cur[2] = cbox[2]
                        if cbox[3] > cur[3]:
                            cur[3] = cbox[3]
        for (_, a, b), bb in iface_bbox.items():
            tbb = tuple(bb)
            features_by_node[a].append(tbb)
            features_by_node[b].append(tbb)

        metal_rect_nodes: set[int] = set()
        metal_boxes_by_node: dict[int, list[tuple]] = {}
        for n in net_nodes:
            layer, boxes = conn.nodes[n]
            if layer in SKY130_LEF_EM_METAL_MA_PER_UM and boxes and not conn.node_polygons.get(n):
                metal_rect_nodes.add(n)
                sub_boxes = _subdivide_metal_boxes(boxes, features_by_node.get(n, []))
                metal_boxes_by_node[n] = sub_boxes
                for r_idx in range(len(sub_boxes)):
                    rect_to_vid[(n, r_idx)] = next_vid
                    next_vid += 1
            elif layer in ("li1", "met1", "met2", "met3", "met4", "met5"):
                comp_to_vid[n] = next_vid
                next_vid += 1

        dinic = _Dinic(next_vid)
        INF_CAP = 1e9  # Unconstrained (for super-source/sink and unassessed li1)

        # 1) Connect SUPER_SOURCE to exact pin-labeled rectangles/components
        for layer, x, y, n in pin_points:
            if n in metal_rect_nodes:
                boxes = metal_boxes_by_node[n]
                hit_any = False
                for r_idx, b in enumerate(boxes):
                    if _point_in_box(x, y, b):
                        dinic.add_directed_edge(
                            SUPER_S,
                            rect_to_vid[(n, r_idx)],
                            INF_CAP,
                            {"kind": "pin_source", "layer": layer, "net": req_name},
                        )
                        hit_any = True
                if not hit_any:
                    dinic.add_directed_edge(
                        SUPER_S,
                        rect_to_vid[(n, 0)],
                        INF_CAP,
                        {"kind": "pin_source", "layer": layer, "net": req_name},
                    )
            elif n in comp_to_vid:
                dinic.add_directed_edge(
                    SUPER_S,
                    comp_to_vid[n],
                    INF_CAP,
                    {"kind": "pin_source", "layer": layer, "net": req_name},
                )

        # 2) Connect device-contacted li1 components to SUPER_SINK
        for n in sink_li1_nodes:
            if n in comp_to_vid:
                dinic.add_directed_edge(
                    comp_to_vid[n],
                    SUPER_T,
                    INF_CAP,
                    {"kind": "device_sink", "sink_kind": sink_kind, "net": req_name},
                )

        # 3) Add exact in-layer metal rectangle seam edges (met1..met5 only, official LEF J_max)
        for n in metal_rect_nodes:
            layer = conn.nodes[n][0]
            boxes = metal_boxes_by_node[n]
            j_lim = metal_limits[layer]
            m = len(boxes)
            for i in range(m):
                bi = boxes[i]
                # Since boxes are sorted by x0, break early once bx0 > ax1
                for j in range(i + 1, m):
                    bj = boxes[j]
                    if bj[0] > bi[2]:
                        break
                    seam_dbu = _shared_seam_length_dbu(bi, bj)
                    if seam_dbu > 0.0:
                        seam_um = seam_dbu * unit_um
                        cap_ma = seam_um * j_lim
                        dinic.add_undirected_edge(
                            rect_to_vid[(n, i)],
                            rect_to_vid[(n, j)],
                            cap_ma,
                            {
                                "kind": "metal_seam",
                                "layer": layer,
                                "seam_width_um": round(seam_um, 4),
                                "lef_limit_ma_per_um": j_lim,
                            },
                        )

        # 4) Add exact via-cut edges between adjacent metal/li1 layers (official LEF I_max per cut)
        metal_box_index = {
            n: SpatialIndex([(bx, idx) for idx, bx in enumerate(bxs)])
            for n, bxs in metal_boxes_by_node.items()
        }
        via_pair_counts: dict[tuple[str, int, int], int] = defaultdict(int)
        for cut_l, cuts in cut_components_by_layer.items():
            for a, b, cbox in cuts:
                if a not in net_node_set or b not in net_node_set:
                    continue
                if a in metal_rect_nodes:
                    a_r = next(
                        (idx for bx, idx in metal_box_index[a].query(cbox) if _box_touches_box(bx, cbox)),
                        0,
                    )
                    va = rect_to_vid[(a, a_r)]
                elif a in comp_to_vid:
                    va = comp_to_vid[a]
                else:
                    continue
                if b in metal_rect_nodes:
                    b_r = next(
                        (idx for bx, idx in metal_box_index[b].query(cbox) if _box_touches_box(bx, cbox)),
                        0,
                    )
                    vb = rect_to_vid[(b, b_r)]
                elif b in comp_to_vid:
                    vb = comp_to_vid[b]
                else:
                    continue
                via_pair_counts[(cut_l, va, vb)] += 1

        for (cut_l, va, vb), n_cuts in via_pair_counts.items():
            lim = SKY130_LEF_EM_VIA_MA[cut_l]
            # Normalize the DC via constraint to the RMS demand used by this
            # graph; this does not invent a via RMS current-density limit.
            demand_scale = i_real_ma / via_current_ma if metal_rms else 1.
            dinic.add_undirected_edge(
                va,
                vb,
                n_cuts * lim * demand_scale,
                {
                    "kind": "via_interface",
                    "dc_average_to_rms_demand_scale": demand_scale,
                    "cut_layer": cut_l,
                    "cuts": n_cuts,
                    "lef_limit_ma_per_cut": lim,
                },
            )

        max_safe_ma, min_cut = dinic.max_flow(SUPER_S, SUPER_T)
        # Guard against unbounded flow if pin is directly on unassessed li1
        if max_safe_ma >= INF_CAP * 0.5:
            results[req_name] = {
                "status": "unassessed_li1_pin",
                "measured_current_ma": round(i_real_ma, 6),
                "max_em_safe_current_ma": None,
                "em_pass_necessary_condition": None,
                "via_layer_summary": via_layer_summary,
                "reason": "Pin connects to active sink purely through li1 (no published SkyWater LEF EM limit for li1)",
            }
            continue

        em_pass = (i_real_ma <= max_safe_ma + 1e-12)
        overstress = (i_real_ma / max_safe_ma) if max_safe_ma > 0 else (float("inf") if i_real_ma > 0 else 0.0)
        margin = (max_safe_ma / i_real_ma) if i_real_ma > 0 else None

        results[req_name] = {
            "status": "measured",
            "measured_current_ma": round(i_real_ma, 6),
            "max_em_safe_current_ma": round(max_safe_ma, 6),
            "em_pass_necessary_condition": bool(em_pass),
            "min_overstress_ratio": (round(overstress, 6) if math.isfinite(overstress) else None),
            "em_safety_margin": (round(margin, 6) if margin is not None else None),
            "dinic_em_margin": margin,
            "dinic_capacity_upper_bound_margin": margin,
            "metric_role": "auxiliary ideal-load-sharing capacity upper bound",
            "min_cut_bottlenecks": min_cut,
            "via_layer_summary": via_layer_summary,
            "pin_layers": sorted({p[0] for p in pin_points}),
            "sink_kind": sink_kind,
            "sink_li1_components": len(sink_li1_nodes),
            "oblique_metal_in_net": has_oblique_metal,
            "li1_em_assessed": False,
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "gds_path": str(gds_path),
        "metric_role": "auxiliary Dinic capacity upper bound; not a Kirchhoff EM pass",
        "em_limits_source": SKY130_LEF_EM_SOURCE,
        "current_rule": "metal_rms" if metal_rms else "dc_average",
        "via_rms_status": "not_in_pdk_lef",
        "assumptions": {
            "branch_current_heuristic_used": False,
            "li1_em_limit_fabricated": False,
            "rasterization_used": False,
        },
        "nets": results,
    }


def run_probe_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Zero-assumption post-layout RC-PEX IR-drop & official-LEF Max-Flow EM probe."
    )
    parser.add_argument("--gds", type=Path, help="Layout GDSII path for exact conductor-stack EM analysis")
    parser.add_argument("--pex", type=Path, help="Magic extresist RC PEX netlist (pex.spice)")
    parser.add_argument("--top", type=str, default=None, help="Top cell name in PEX netlist")
    parser.add_argument("--branch-geometry", type=Path, help="Exact resistor-name geometry map with layer, width_um/cuts, source")
    parser.add_argument("--op-voltages", type=Path, help="JSON map or ngspice probe log of .op node voltages")
    parser.add_argument("--tb-op", type=Path, help="Nominal .op testbench to execute via ngspice on --pex")
    parser.add_argument("--dut-inst", type=str, help="DUT instance name inside --tb-op (e.g. XLDO)")
    parser.add_argument("--ngspice", type=str, default="ngspice", help="ngspice executable path")
    parser.add_argument("--supply-v", type=float, default=1.8, help="Nominal supply voltage for IR-drop %%")
    parser.add_argument(
        "--net-current",
        action="append",
        default=[],
        help="Explicit measured DC current override NET=mA (e.g. --net-current VIN=30 --net-current VOUT=30)",
    )
    parser.add_argument("--target-nets", nargs="*", default=None, help="Subset of net names to inspect")
    parser.add_argument("--out", type=Path, default=None, help="Write JSON report to this file")
    parser.add_argument("--transient-supply", type=Path, help="JSON list of net, power_avg_w, supply_v, evidence")
    args = parser.parse_args(argv)

    report: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    measured_currents_ma: dict[str, float] = {}

    if args.pex:
        pex_info = parse_pex_subckt(args.pex, top_cell=args.top)
        op_voltages: dict[str, float] | None = None
        if args.op_voltages:
            raw = args.op_voltages.read_text(encoding="utf-8")
            if raw.lstrip().startswith("{"):
                op_voltages = json.loads(raw)
            else:
                op_voltages = parse_ngspice_op_probe_log(raw)
        elif args.tb_op and args.dut_inst:
            with tempfile.TemporaryDirectory(prefix="alb_em_ir_") as td:
                deck_text, pex_info = build_ngspice_op_probe_deck(
                    args.pex,
                    args.tb_op,
                    args.dut_inst,
                    target_nets=args.target_nets,
                    top_cell=args.top,
                )
                deck_path = Path(td) / "probe_op.spi"
                deck_path.write_text(deck_text, encoding="utf-8")
                proc = subprocess.run(
                    [args.ngspice, "-b", str(deck_path)],
                    cwd=td,
                    capture_output=True,
                    text=True,
                    timeout=300,
                    check=False,
                )
                log_file = Path(td) / "op_probe_nodes.txt"
                if proc.returncode != 0 or not log_file.is_file():
                    raise RuntimeError(
                        f"ngspice .op probe failed (rc={proc.returncode}): {proc.stderr[-600:]}"
                    )
                op_voltages = parse_ngspice_op_probe_log(log_file.read_text(encoding="utf-8"))
        if op_voltages is not None:
            ir_report = compute_pex_ir_and_currents(
                pex_info,
                op_voltages,
                supply_v=args.supply_v,
                target_nets=args.target_nets,
            )
            report["pex_ir_and_currents"] = ir_report
            report["kirchhoff_em"] = kirchhoff_branch_em(pex_info, op_voltages,
                geometry=json.loads(args.branch_geometry.read_text()) if args.branch_geometry else None)
            for net_name, rec in ir_report["nets"].items():
                if rec.get("status") in ("measured", "partial") and rec.get("abs_pin_current_ma") is not None:
                    measured_currents_ma[net_name] = float(rec["abs_pin_current_ma"])

    for spec in args.net_current:
        if "=" not in spec:
            raise ValueError(f"Expected NET=mA for --net-current, got {spec!r}")
        net, val = spec.split("=", 1)
        measured_currents_ma[net.strip()] = float(val.strip())

    if args.transient_supply:
        report["transient_supplies"] = []
        for row in json.loads(args.transient_supply.read_text()):
            rec = transient_average_supply_current(row["power_avg_w"], row["supply_v"], evidence=row["evidence"])
            measured_currents_ma[row["net"]] = rec["current_ma"]
            report["transient_supplies"].append({"net": row["net"], **rec})

    if args.gds:
        if not measured_currents_ma:
            raise ValueError("Provide either --pex with .op voltages/testbench or --net-current NET=mA for GDS EM analysis")
        report["gds_em_audit"] = analyze_gds_em_with_real_currents(args.gds, measured_currents_ma, pex_info=pex_info if args.pex else None)

    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_probe_cli())
