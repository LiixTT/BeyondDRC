#!/usr/bin/env python3
"""Via redundancy and multi-device SPICE perturbation primitives for BeyondDRC Stage-2.

Provides:
  1. Exact Tarjan bridge detection for BEOL single-via open fault tolerance
     (`analyze_single_via_fault_tolerance`, mcon..via4 scored; FEOL licon1
     reported separately as a diagnostic).
  2. Multi-device spatial-gradient SPICE perturbation helpers and official PDK
     passive model cloning (`_clone_gradient_pdk_model`).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME_ROOT = _REPO_ROOT / "docker" / "analog-env" / "runtime"
if str(_RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(_RUNTIME_ROOT))

from fractions import Fraction
import struct

from beyonddrc_stage2.gds_connectivity import (  # noqa: E402
    Connectivity,
    DisjointSet,
    Geometry,
    STACK,
    SpatialIndex,
    _path as _gds_path,
    _polygon as _gds_polygon,
    _real as _gds_real,
    components as _gds_components,
    intersection as _gds_intersection,
    read_gds,
    union as _gds_union,
)
from beyonddrc_stage2.gds_connectivity import _gds_records  # noqa: E402

SCHEMA_VERSION = "physical_stress_probes.v1"
VIA_MIM_MODEL_VERSION = "mim_top_electrode_v2"
_MIM_ELECTRODE_LAYERS: dict[tuple[int, int], str] = {
    (89, 44): "mim1",   # SKY130 capm (above met3, contacted by via3 -> met4)
    (97, 44): "mim2",   # SKY130 cap2m (above met4, contacted by via4 -> met5)
}
_MIM_CONTACT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("mim1", "via3", "met4"),
    ("mim2", "via4", "met5"),
)


def _read_mim_electrodes_gds(path: str | Path, *, top_cell: str | None = None) -> dict[str, list[tuple]]:
    """Pure-Python exact hierarchical reader for SKY130 MiM top plates (capm 89/44, cap2m 97/44)."""
    data = Path(path).read_bytes()
    cells: dict[str, dict[str, Any]] = {}
    cell: dict[str, Any] | None = None
    element: dict[str, Any] | None = None
    unit = None
    for kind, payload in _gds_records(data):
        if kind == 0x0305:
            if len(payload) != 16 or unit is not None:
                raise ValueError("Malformed/duplicate UNITS")
            unit = _gds_real(payload[8:]) * 1000000
            if unit <= 0:
                raise ValueError("Invalid GDS units")
        elif kind == 0x0502:
            if cell is not None or element is not None:
                raise ValueError("Nested GDS structure")
            cell = {"boxes": defaultdict(list), "refs": [], "paths": [], "name": None}
        elif kind == 0x0606:
            name = payload.rstrip(b"\0").decode("ascii")
            if cell is None or cell["name"] is not None or name in cells:
                raise ValueError("Duplicate/orphan structure name")
            cell["name"] = name
            cells[name] = cell
        elif kind in (0x0800, 0x0900, 0x0A00, 0x0B00, 0x0C00, 0x2D00):
            if cell is None or element is not None:
                raise ValueError("Nested/orphan element")
            element = {"kind": kind, "dt": 0, "xy": [], "mag": 1, "angle": 0, "flags": 0}
        elif kind == 0x0700:
            if cell is None or cell["name"] is None or element is not None:
                raise ValueError("Unclosed or unnamed GDS structure/element")
            cell = None
        elif kind == 0x0400:
            if cell is not None or element is not None:
                raise ValueError("Unclosed GDS structure")
        elif element is not None:
            e = element
            if kind in (0x0D02, 0x0E02, 0x1602, 0x2E02, 0x1A01, 0x2102):
                if len(payload) != 2:
                    raise ValueError("Malformed element integer")
                e[{0x0D02: "layer", 0x0E02: "dt", 0x1602: "dt", 0x2E02: "dt", 0x1A01: "flags", 0x2102: "pathtype"}[kind]] = struct.unpack(">H", payload)[0]
            elif kind in (0x0F03, 0x3003, 0x3103):
                if len(payload) != 4:
                    raise ValueError("Malformed PATH integer")
                e[{0x0F03: "width", 0x3003: "begin", 0x3103: "end"}[kind]] = struct.unpack(">i", payload)[0]
            elif kind == 0x1003:
                if len(payload) % 8:
                    raise ValueError("Malformed XY")
                e["xy"] = list(struct.iter_unpack(">ii", payload))
            elif kind == 0x1206:
                e["ref"] = payload.rstrip(b"\0").decode("ascii")
            elif kind == 0x1302:
                if len(payload) != 4:
                    raise ValueError("Malformed COLROW")
                e["array"] = struct.unpack(">HH", payload)
            elif kind in (0x1B05, 0x1C05):
                e["mag" if kind == 0x1B05 else "angle"] = _gds_real(payload)
            elif kind == 0x1100:
                mim_layer = _MIM_ELECTRODE_LAYERS.get((e.get("layer"), e["dt"]))
                if e["kind"] == 0x0900 and mim_layer:
                    cell["paths"].append((mim_layer, e.copy()))
                elif e["kind"] in (0x0800, 0x2D00) and mim_layer:
                    if any(a[0] != b[0] and a[1] != b[1] for a, b in zip(e["xy"], e["xy"][1:])):
                        raise ValueError("Oblique MiM electrode boundary unsupported: " + mim_layer)
                    cell["boxes"][mim_layer].extend(_gds_polygon(e["xy"]))
                elif e["kind"] in (0x0A00, 0x0B00):
                    if (
                        e["flags"] & 0x7FFF
                        or e["mag"] <= 0
                        or e["angle"] % 90
                        or len(e["xy"]) != (3 if e["kind"] == 0x0B00 else 1)
                        or "ref" not in e
                        or (e["kind"] == 0x0B00 and (not e.get("array") or min(e["array"]) < 1))
                    ):
                        raise ValueError("Unsupported or malformed GDS reference")
                    cell["refs"].append(e)
                element = None
    refs = {e["ref"] for c in cells.values() for e in c["refs"]}
    roots = set(cells) - refs
    if unit is None or refs - set(cells):
        raise ValueError("Missing units or ambiguous/unresolved hierarchy")
    if top_cell is not None:
        if top_cell not in cells:
            raise ValueError("Missing units or ambiguous/unresolved hierarchy")
        selected_root = top_cell
    else:
        if len(roots) != 1:
            raise ValueError("Missing units or ambiguous/unresolved hierarchy")
        selected_root = next(iter(roots))

    memo: dict[tuple[str, Any], dict[str, list[tuple]]] = {}

    def flatten(name: str, ancestry: tuple[str, ...] = (), scale: Any = 1) -> dict[str, list[tuple]]:
        if name in ancestry or len(ancestry) > 16:
            raise ValueError("Cyclic or unsupported deep hierarchy")
        if (name, scale) in memo:
            return memo[name, scale]
        c = cells[name]
        boxes: dict[str, list[tuple]] = {k: list(v) for k, v in c["boxes"].items()}
        for layer, e in c["paths"]:
            boxes.setdefault(layer, []).extend(_gds_path(e, scale))
        for e in c["refs"]:
            sub = flatten(e["ref"], ancestry + (name,), scale * e["mag"])
            ox, oy = e["xy"][0]
            offsets = [(ox, oy)]
            if e["kind"] == 0x0B00:
                cols, rows = e["array"]
                cx, cy = e["xy"][1]
                rx, ry = e["xy"][2]
                offsets = [
                    (
                        ox + Fraction(i * (cx - ox), cols) + Fraction(j * (rx - ox), rows),
                        oy + Fraction(i * (cy - oy), cols) + Fraction(j * (ry - oy), rows),
                    )
                    for i in range(cols)
                    for j in range(rows)
                ]

            def transform(x: Any, y: Any) -> tuple[Any, Any]:
                if e["flags"] & 0x8000:
                    y = -y
                for _ in range(int(e["angle"] // 90) % 4):
                    x, y = -y, x
                return x * e["mag"], y * e["mag"]

            for dx, dy in offsets:
                for k, items in sub.items():
                    dest = boxes.setdefault(k, [])
                    for x0, y0, x1, y1 in items:
                        a, b = transform(x0, y0)
                        d, f = transform(x1, y1)
                        dest.append((min(a, d) + dx, min(b, f) + dy, max(a, d) + dx, max(b, f) + dy))
        memo[name, scale] = boxes
        return boxes

    for name in cells:
        flatten(name)
    flat = flatten(selected_root)

    def compact(v: Any) -> Any:
        return v.numerator if isinstance(v, Fraction) and v.denominator == 1 else v

    return {
        layer: _gds_union(tuple(map(compact, b)) for b in flat.get(layer, []))
        for layer in ("mim1", "mim2")
    }


def _build_mim_aware_connectivity(
    gds_path: str | Path,
    *,
    power_labels: list[str] | frozenset[str] | None = None,
    ground_labels: list[str] | frozenset[str] | None = None,
    base_geom: Geometry | None = None,
    mim_boxes: dict[str, list[tuple]] | None = None,
    top_cell: str | None = None,
) -> tuple[Geometry, Connectivity]:
    """Build GDS connectivity respecting insulating MiM dielectrics (capm/cap2m top plates).

    Mirrors ``postlayout_em_ir.extracted_em_connectivity`` without requiring KLayout:
    - ``via3`` cuts landing on ``capm`` (89/44) connect ``mim1 <-> met4`` (never shorting ``met3``).
    - ``via4`` cuts landing on ``cap2m`` (97/44) connect ``mim2 <-> met5`` (never shorting ``met4``).
    - Each disconnected MiM top electrode is an independent conductor node in ``conn.nodes``,
      and its via cuts form dedicated ``(cut_layer, mim_node, upper_node, n_cuts)`` interfaces.
    """
    geom = base_geom if base_geom is not None else read_gds(gds_path, top_cell=top_cell)
    mim = mim_boxes if mim_boxes is not None else _read_mim_electrodes_gds(gds_path, top_cell=top_cell)
    if not mim.get("mim1") and not mim.get("mim2"):
        conn = Connectivity(geom, power_labels=power_labels, ground_labels=ground_labels)
        conn.mim_aware = True
        conn.mim_top_electrode_aware = True
        return geom, conn

    layers_copy = {k: list(v) for k, v in geom.layers.items()}
    electrodes: list[tuple[str, int, list[tuple]]] = []
    mim_cuts: list[tuple[str, int, str, str, list[tuple]]] = []
    for mim_layer, cut_layer, upper_layer in _MIM_CONTACT_SPECS:
        parts = _gds_components(mim.get(mim_layer, []))
        if not parts:
            continue
        mim_index = SpatialIndex([(b, idx) for idx, bs in enumerate(parts) for b in bs])
        retained_boxes: list[tuple] = []
        for cut_comp in _gds_components(layers_copy.get(cut_layer, [])):
            hits = sorted(
                {
                    idx
                    for cb in cut_comp
                    for mb, idx in mim_index.query(cb)
                    if _gds_intersection(cb, mb)
                }
            )
            if len(hits) > 1:
                raise ValueError(f"Ambiguous MiM electrode contact spanning multiple {mim_layer} plates")
            if hits:
                mim_cuts.append((mim_layer, hits[0], cut_layer, upper_layer, cut_comp))
            else:
                retained_boxes.extend(cut_comp)
        layers_copy[cut_layer] = retained_boxes
        electrodes.extend((mim_layer, idx, bs) for idx, bs in enumerate(parts))

    geom_clean = Geometry(layers_copy, list(geom.labels), geom.unit_um, dict(geom.oblique))
    conn = Connectivity(geom_clean, power_labels=power_labels, ground_labels=ground_labels)
    old_count = len(conn.nodes)
    mim_ids: dict[tuple[str, int], int] = {}
    for mim_layer, part_idx, bs in electrodes:
        node_idx = len(conn.nodes)
        mim_ids[(mim_layer, part_idx)] = node_idx
        conn.nodes.append((mim_layer, bs))
        conn.parts.setdefault(mim_layer, []).append(node_idx)

    old_ds = conn.ds
    conn.ds = DisjointSet(len(conn.nodes))
    for n in range(old_count):
        conn.ds.join(n, old_ds.root(n))
    for mim_layer in ("mim1", "mim2"):
        conn.index[mim_layer] = SpatialIndex(
            [(b, (n, None)) for n in conn.parts.get(mim_layer, []) for b in conn.nodes[n][1]]
        )

    mim_iface_counts: dict[tuple[str, int, int], int] = defaultdict(int)
    for mim_layer, part_idx, cut_layer, upper_layer, cut_comp in mim_cuts:
        upper_hits = conn.hits(upper_layer, cut_comp)
        if not upper_hits:
            continue
        if len(upper_hits) != 1:
            raise ValueError(f"Ambiguous MiM cut spanning disconnected conductors: {cut_layer}")
        a = mim_ids[(mim_layer, part_idx)]
        b = upper_hits[0]
        conn.ds.join(a, b)
        mim_iface_counts[(cut_layer, a, b)] += 1

    conn.interfaces.extend((cut_l, a, b, n) for (cut_l, a, b), n in sorted(mim_iface_counts.items()))

    rekeyed_labels: dict[int, set[str]] = defaultdict(set)
    for old_net, names in conn.net_labels.items():
        rekeyed_labels[conn.net(old_net)].update(names)
    conn.net_labels = rekeyed_labels
    conn.power, conn.ground = set(), set()
    for net_id, names in conn.net_labels.items():
        upper = {n.upper() for n in names}
        if upper & conn.power_label_names:
            conn.power.add(net_id)
        if upper & conn.ground_label_names:
            conn.ground.add(net_id)
    if conn.power & conn.ground:
        raise ValueError("Conflicting power and ground labels on one connected net")
    conn.mim_aware = True
    conn.mim_top_electrode_aware = True
    return geom_clean, conn
DEFAULT_DEFECT_PROBS: tuple[float, ...] = (1e-7, 1e-6, 1e-5, 1e-4, 1e-3)
# Legacy illustrative amplitudes retained for API compatibility, NOT foundry constants.
# The mismatch-observable API never consumes these amplitudes.
DEFAULT_GRADIENT_SWEEP_MV_PER_UM: tuple[float, ...] = (1e-3, 3e-3, 1e-2, 3e-2, 1e-1)
_MOS_MODEL_RE = re.compile(r"(?:nfet|pfet|nmos|pmos)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Stress Test II: Exact k=1 Single-Via Open Fault Tolerance (Tarjan Bridges)
# ---------------------------------------------------------------------------

def _find_multigraph_bridges(
    vertices: list[int],
    edges: list[tuple[int, int, int]],
) -> set[int]:
    """Return exact set of edge_ids that are topological bridges in an undirected multigraph.

    Uses iterative Tarjan DFS so arbitrarily large nets never hit Python's recursion limit.
    Note: an interface with n_cuts >= 2 is a single edge entry with n_cuts cuts; if it is a
    topological bridge, opening all n_cuts simultaneously disconnects the net (prob p^{n_cuts}),
    whereas a single-cut (k=1) open disconnects the net iff the edge is a bridge AND n_cuts == 1.
    """
    adj: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for eid, u, v in edges:
        if u == v:
            continue
        adj[u].append((v, eid))
        adj[v].append((u, eid))

    disc: dict[int, int] = {}
    low: dict[int, int] = {}
    bridges: set[int] = set()
    timer = 0

    for start in vertices:
        if start in disc:
            continue
        # Iterative DFS stack entries: (node, parent_eid, iter_idx)
        disc[start] = low[start] = timer
        timer += 1
        stack: list[list[Any]] = [[start, -1, 0]]
        while stack:
            frame = stack[-1]
            u, peid, idx = frame
            nbrs = adj[u]
            if idx < len(nbrs):
                frame[2] = idx + 1
                v, eid = nbrs[idx]
                if eid == peid:
                    continue
                if v in disc:
                    if disc[v] < low[u]:
                        low[u] = disc[v]
                else:
                    disc[v] = low[v] = timer
                    timer += 1
                    stack.append([v, eid, 0])
            else:
                stack.pop()
                if stack:
                    parent = stack[-1][0]
                    if low[u] < low[parent]:
                        low[parent] = low[u]
                    if low[u] > disc[parent]:
                        bridges.add(peid)
    return bridges


def _bridge_failure_probability(bridge_cut_counts: list[int], p: float) -> float:
    """Bridge-only probability that at least one cut-bridge opens under independent cut defect p.

    Auxiliary lower bound on full net disconnection probability (higher-order
    multi-edge non-bridge cutsets are omitted); its exact first-order p -> 0
    slope equals N_SPOF (the count of single-cut bridges with n_cuts == 1).
    """
    if not bridge_cut_counts or p <= 0.0:
        return 0.0
    # Compute in log-survival space for numerical stability at tiny p (e.g. 1e-7)
    log_surv = 0.0
    for n_cuts in bridge_cut_counts:
        fail_e = p ** n_cuts
        if fail_e >= 1.0:
            return 1.0
        log_surv += math.log1p(-fail_e)
    return -math.expm1(log_surv)


def analyze_single_via_fault_tolerance(
    gds_path: str | Path,
    *,
    defect_probs: tuple[float, ...] = DEFAULT_DEFECT_PROBS,
    power_labels: list[str] | None = None,
    ground_labels: list[str] | None = None,
    precomputed: tuple[Any, Any] | None = None,
    top_cell: str | None = None,
) -> dict[str, Any]:
    """Exact topological k=1 single-via open fault tolerance & multi-decade reliability curve.

    Zero free foundry parameters:
    - Identifies every via interface ``(cut_layer, bot_comp, top_comp, n_cuts)`` across
      ``mcon, via, via2, via3, via4``.
    - Uses exact Tarjan bridge detection per net to separate **true SPOF single cuts**
      (opening 1 cut physically breaks net continuity) from bypassed single cuts in a ring/mesh.
    - Reports exact ``N_SPOF`` (small-p failure slope), ``k=1`` cut/interface survival rates,
      and exact multi-decade ``P_fail(p)`` curve.
    """
    if precomputed is not None:
        geom, conn = precomputed
        has_verified_mim = bool(
            getattr(conn, "mim_top_electrode_aware", False)
            or getattr(conn, "mim_aware", False)
            or getattr(conn, "em_special_vias", None)
        )
        if not has_verified_mim:
            if gds_path is None:
                raise ValueError(
                    "Non-MiM-aware precomputed connectivity requires an existing gds_path "
                    "to verify MiM top-electrode (capm/cap2m) contacts"
                )
            path_obj = Path(gds_path)
            if not path_obj.is_file():
                raise FileNotFoundError(
                    f"Cannot verify MiM top-electrode connectivity for non-MiM-aware precomputed "
                    f"cache: GDS file not found: {path_obj}"
                )
            mim_boxes = _read_mim_electrodes_gds(path_obj, top_cell=top_cell)
            if mim_boxes.get("mim1") or mim_boxes.get("mim2"):
                geom, conn = _build_mim_aware_connectivity(
                    path_obj,
                    power_labels=(
                        power_labels
                        if power_labels is not None
                        else getattr(conn, "power_label_names", None)
                    ),
                    ground_labels=(
                        ground_labels
                        if ground_labels is not None
                        else getattr(conn, "ground_label_names", None)
                    ),
                    base_geom=geom,
                    mim_boxes=mim_boxes,
                    top_cell=top_cell,
                )
    else:
        geom, conn = _build_mim_aware_connectivity(
            gds_path, power_labels=power_labels, ground_labels=ground_labels, top_cell=top_cell
        )

    supply_net_ids = {conn.net(n) for n in conn.power} | {conn.net(n) for n in conn.ground}
    labels_by_net: dict[int, set[str]] = defaultdict(set)
    for raw_nid, names in conn.net_labels.items():
        labels_by_net[conn.net(raw_nid)].update(names)

    # Group nodes and via interfaces by connected electrical net
    nodes_by_net: dict[int, list[int]] = defaultdict(list)
    for i in range(len(conn.nodes)):
        nodes_by_net[conn.net(i)].append(i)

    interfaces = list(conn.interfaces)
    special_vias = getattr(conn, "em_special_vias", None)
    if special_vias:
        existing_pairs = {(cut_l, a, b) for cut_l, a, b, _ in interfaces}
        special_counts: dict[tuple[str, int, int], int] = defaultdict(int)
        for cut_l, a, b, *_ in special_vias:
            if (cut_l, a, b) not in existing_pairs and (cut_l, b, a) not in existing_pairs:
                special_counts[(cut_l, a, b)] += 1
        interfaces.extend((cut_l, a, b, n) for (cut_l, a, b), n in sorted(special_counts.items()))

    ifaces_by_net: dict[int, list[tuple[int, str, int, int, int]]] = defaultdict(list)
    for eid, (cut_l, a, b, n_cuts) in enumerate(interfaces):
        nid = conn.net(a)
        ifaces_by_net[nid].append((eid, cut_l, a, b, n_cuts))

    # Also include diff/tap/poly <-> li1 licon connectivity edges inside each net graph so that
    # two li1 pieces joined through a shared diff/poly island aren't falsely split; however,
    # only metal/via stack interfaces (mcon..via4) are scored as via faults.
    licon_edges_by_net: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    next_aux_eid = len(interfaces)
    from beyonddrc_stage2.gds_connectivity import components as _components

    licon_counts = {}
    for bot_l in ("diff", "tap", "poly"):
        pairs = defaultdict(int)
        for cut_comp in _components(conn.layers.get("licon", [])):
            lo = conn.hits(bot_l, cut_comp)
            hi = conn.hits("li1", cut_comp)
            if len(lo) == 1 and len(hi) == 1:
                pairs[(lo[0], hi[0])] += 1
        for (a,b), count in pairs.items():
            nid = conn.net(a)
            licon_edges_by_net[nid].append((next_aux_eid, a, b))
            licon_counts[next_aux_eid] = {'cuts':count, 'landing_layer':bot_l}
            next_aux_eid += 1

    feol = []
    for nid, edges in licon_edges_by_net.items():
        beol = [(eid,a,b) for eid,_,a,b,_ in ifaces_by_net.get(nid,[])]
        bridges = _find_multigraph_bridges(nodes_by_net[nid], beol + edges)
        for eid,a,b in edges:
            feol.append({'net_id':nid, 'bottom_component':a, 'li1_component':b,
                         **licon_counts[eid], 'is_bridge':eid in bridges,
                         'is_spof':eid in bridges and licon_counts[eid]['cuts']==1})
    n_feol = sum(row['is_spof'] for row in feol)

    cut_layers = [cut_l for _, cut_l, _ in STACK]
    by_layer: dict[str, dict[str, int]] = {
        cl: {
            "interfaces": 0,
            "total_cuts": 0,
            "local_single_via_interfaces": 0,
            "bridge_interfaces": 0,
            "spof_single_via_bridges": 0,
        }
        for cl in cut_layers
    }

    def _empty_bucket() -> dict[str, Any]:
        return {
            "interfaces": 0,
            "total_cuts": 0,
            "local_single_via_interfaces": 0,
            "bridge_interfaces": 0,
            "spof_single_via_bridges": 0,
            "bridge_cut_counts": [],
        }

    buckets = {"all": _empty_bucket(), "power_ground": _empty_bucket(), "signal": _empty_bucket()}
    worst_spof_nets: list[dict[str, Any]] = []

    for nid, net_ifaces in ifaces_by_net.items():
        if not net_ifaces:
            continue
        verts = nodes_by_net[nid]
        graph_edges = [(eid, a, b) for eid, _, a, b, _ in net_ifaces] + licon_edges_by_net.get(nid, [])
        bridge_eids = _find_multigraph_bridges(verts, graph_edges)
        role = "power_ground" if nid in supply_net_ids else "signal"
        net_spof = 0
        net_local_single = 0

        for eid, cut_l, a, b, n_cuts in net_ifaces:
            is_bridge = eid in bridge_eids
            is_single = (n_cuts == 1)
            is_spof = bool(is_bridge and is_single)

            rec_l = by_layer[cut_l]
            rec_l["interfaces"] += 1
            rec_l["total_cuts"] += n_cuts
            rec_l["local_single_via_interfaces"] += int(is_single)
            rec_l["bridge_interfaces"] += int(is_bridge)
            rec_l["spof_single_via_bridges"] += int(is_spof)

            for bname in ("all", role):
                bk = buckets[bname]
                bk["interfaces"] += 1
                bk["total_cuts"] += n_cuts
                bk["local_single_via_interfaces"] += int(is_single)
                bk["bridge_interfaces"] += int(is_bridge)
                bk["spof_single_via_bridges"] += int(is_spof)
                if is_bridge:
                    bk["bridge_cut_counts"].append(n_cuts)

            if is_single:
                net_local_single += 1
            if is_spof:
                net_spof += 1

        if net_spof > 0:
            labels = sorted(labels_by_net.get(nid, set()))
            worst_spof_nets.append({
                "net_id": nid,
                "labels": labels,
                "role": role,
                "spof_cuts": net_spof,
                "local_single_via_interfaces": net_local_single,
                "total_interfaces": len(net_ifaces),
            })

    worst_spof_nets.sort(key=lambda r: (-r["spof_cuts"], -r["local_single_via_interfaces"], r["net_id"]))

    def _finalize(bk: dict[str, Any]) -> dict[str, Any]:
        n_if = bk["interfaces"]
        n_cuts = bk["total_cuts"]
        n_loc1 = bk["local_single_via_interfaces"]
        n_spof = bk["spof_single_via_bridges"]
        b_counts = bk["bridge_cut_counts"]
        # Auxiliary bridge-only failure probability lower bound (exact first-order p->0 slope == N_SPOF)
        curve = {f"{p:.0e}": _bridge_failure_probability(b_counts, p) for p in defect_probs}
        return {
            "total_interfaces": n_if,
            "total_cuts": n_cuts,
            "local_single_via_interfaces": n_loc1,
            "local_redundancy_rate": (round(1.0 - n_loc1 / n_if, 6) if n_if else None),
            "topological_bridge_interfaces": bk["bridge_interfaces"],
            "topological_spof_cuts": n_spof,
            "spof_interface_survival_rate": (round(1.0 - n_spof / n_if, 6) if n_if else None),
            "k1_cut_survival_rate": (round(1.0 - n_spof / n_cuts, 6) if n_cuts else None),
            "small_p_failure_slope_n_spof": n_spof,
            "failure_prob_curve": curve,
            "failure_prob_curve_scope": "bridge_only_lower_bound_exact_first_order_slope_n_spof",
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "probe": "single_via_open_fault_tolerance",
        "gds_path": str(gds_path),
        "assumptions": {
            "foundry_ppm_assumed": False,
            "topological_bridge_exact": True,
            "mim_top_electrode_aware": True,
            "failure_prob_curve_note": "Auxiliary bridge-only failure probability lower bound (excludes multi-edge non-bridge cutsets); exact first-order p->0 slope equals N_SPOF",
            "small_p_ratio_invariance": "lim_{p->0} P_fail_A(p)/P_fail_B(p) = N_SPOF_A / N_SPOF_B",
        },
        "overall": {**_finalize(buckets["all"]), "n_spof_feol_licon": n_feol,
                    "n_spof_beol": buckets["all"]["spof_single_via_bridges"]},
        "n_spof_feol_licon": n_feol,
        "feol_licon_interfaces": feol,
        "power_ground": _finalize(buckets["power_ground"]),
        "signal": _finalize(buckets["signal"]),
        "by_cut_layer": by_layer,
        "top_spof_nets": worst_spof_nets[:12],
    }


def local_max_metal_density(gds_path, *, window_um=None, stride_fraction=.5,
                            maximum_density=.70, wide_plate_um=10., top_cell=None):
    """Exact polygon areas in a disclosed tiled/sliding audit, not foundry DRC.

    SKY130 met1 is 68/20 (67/20 is li1); met5 is 72/20. Default window is
    min(100 um, max(10 um, short layout span)); edge windows remain full size
    with empty exterior. A >10 um inscribed square detects unslotted plates;
    bbox size alone would incorrectly flag rings and slotted shapes.
    """
    import klayout.db as k
    from beyonddrc_stage2.uncertainty_common import select_gds_top_cell
    layout=k.Layout(); layout.read(str(gds_path))
    top=select_gds_top_cell(layout, top_cell, error_msg='Unique GDS top required')
    dbu=layout.dbu; bounds=top.bbox()
    if bounds.empty(): raise ValueError('Empty layout')
    if window_um is None: window_um=min(100.,max(10.,min(bounds.width(),bounds.height())*dbu))
    if not all(math.isfinite(x) and x>0 for x in (window_um,stride_fraction,maximum_density,wide_plate_um)) or stride_fraction>1 or maximum_density>1:
        raise ValueError('Invalid density audit parameters')
    size=max(1,round(window_um/dbu)); stride=max(1,round(size*stride_fraction))
    def origins(lo,hi):
        last=max(lo,hi-size)
        return sorted(set(range(lo,last+1,stride)) | {last})
    xs=origins(bounds.left,bounds.right); ys=origins(bounds.bottom,bounds.top)
    rows={}
    for layer in range(68,73):
        region=k.Region(top.begin_shapes_rec(layout.layer(layer,20))).merged()
        peak=0.; peak_box=None
        for x in xs:
            for y in ys:
                box=k.Box(x,y,x+size,y+size)
                density=(region & k.Region(box)).area()/(size*size)
                if density>peak: peak=density; peak_box=[v*dbu for v in (x,y,x+size,y+size)]
        # Manhattan erosion yields the centers of fully covered squares.
        # Positive-area remainder means width is strictly greater than threshold.
        erosion=math.ceil(wide_plate_um/(2*dbu))
        core=region.sized(-erosion)
        wide=core.area()>0
        rows[f'met{layer-67}']={'maximum_density':peak,'exceeds_70_percent':peak>maximum_density,
                              'worst_window_um':peak_box,'unslotted_wide_plate':wide,
                              'wide_core_area_um2':core.area()*dbu*dbu,
                              'flagged':peak>maximum_density or wide}
    return {'status':'measured','local_max_metal_density':max(r['maximum_density'] for r in rows.values()),
            'flagged':any(r['flagged'] for r in rows.values()), 'layers':rows,
            'maximum_density_limit':maximum_density,'limit_source':'SKY130 hd.tlef MAXIMUMDENSITY 70',
            'window_um':size*dbu,'stride_um':stride*dbu,'window_count_per_layer':len(xs)*len(ys),
            'wide_plate_threshold_um':wide_plate_um,'method':'exact polygon area; sliding windows; square erosion',
            'scope':'layout-scale DFM audit, not full-chip foundry density signoff'}


# ---------------------------------------------------------------------------
# Stress Test III: Parameter-Free SPICE Spatial-Gradient Delta-Vth(x,y) Oracle
# ---------------------------------------------------------------------------

def parse_magic_ext_mos_coords(ext_path: str | Path) -> list[dict[str, Any]]:
    """Legacy MOS locator parser, retained without behavior changes.

    .ext list order is NOT a verified PEX instance mapping. New studies should
    use parse_magic_ext_device_coords plus explicit bindings in the strict API.
    """
    path = Path(ext_path)
    unit_um = 0.005
    mos_list: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        toks = raw.split()
        if not toks:
            continue
        if toks[0] == "scale" and len(toks) >= 4:
            try:
                s_val = float(toks[3])
                if abs(s_val - 200.0) <= 1e-6 or abs(s_val - 5000.0) <= 1e-6:
                    unit_um = 0.005
                elif abs(s_val - 1000.0) <= 1e-6:
                    unit_um = 0.001
                else:
                    unit_um = s_val * (1e-8 if s_val >= 10000.0 else 1e-6)
            except ValueError:
                pass
        elif toks[0] == "device" and len(toks) >= 8 and toks[1] in ("msubckt", "msubcircuit", "mosfet"):
            model = toks[2]
            if not _MOS_MODEL_RE.search(model):
                continue
            try:
                x0, y0, x1, y1 = (int(toks[3]), int(toks[4]), int(toks[5]), int(toks[6]))
            except ValueError:
                continue
            cx = 0.5 * (x0 + x1) * unit_um
            cy = 0.5 * (y0 + y1) * unit_um
            mos_list.append({
                "index": len(mos_list),
                "model": model,
                "bbox_um": [round(x0 * unit_um, 4), round(y0 * unit_um, 4),
                            round(x1 * unit_um, 4), round(y1 * unit_um, 4)],
                "center_um": (cx, cy),
                "raw_tokens": toks[7:],
            })
    return mos_list


def _logical_spice_lines_with_raw(text: str) -> list[str]:
    out: list[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("*"):
            continue
        if s.startswith("+"):
            if not out:
                raise ValueError("Orphan SPICE continuation line")
            out[-1] = out[-1] + " " + s[1:].strip()
        else:
            out.append(s)
    return out


def inject_spatial_gradient_spice(
    pex_spice_text: str,
    mos_coords_um: dict[str, tuple[float, float]] | list[dict[str, Any]],
    *,
    top_cell: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Inject parameterized spatial-gradient ``Delta_Vth(x,y)`` gate voltage sources into ``pex.spice``.

    For each matched MOS finger ``X<k>`` (or ``M<k>``) at physical center ``(x_k, y_k)``, sets
    ``dx = x_k - x_mean``, ``dy = y_k - y_mean``, splits its gate terminal ``g_orig -> g_grad_<name>``,
    and inserts:
        ``V_GRAD_<name> g_orig g_grad_<name> DC {gx*dx + gy*dy + 0.5*qxx*dx^2 + 0.5*qyy*dy^2 + qxy*dx*dy}``
    where ``gx, gy`` (V/um) and ``qxx, qyy, qxy`` (V/um^2) are top-level ``.param`` parameters
    defaulting to ``0``. Thus a single injected netlist supports exact finite-difference linear/
    quadratic sensitivity extraction AND multi-decade gradient sweeps with zero assumed constants.
    """
    lines = _logical_spice_lines_with_raw(pex_spice_text)

    # Identify all MOS lines inside target .subckt
    mos_entries: list[tuple[int, str, str, list[str]]] = []
    in_subckt: str | None = None
    found_subckts: list[str] = []
    for idx, line in enumerate(lines):
        toks = line.split()
        head = toks[0].lower()
        if head == ".subckt" and len(toks) >= 2:
            in_subckt = toks[1]
            found_subckts.append(in_subckt)
            continue
        if head == ".ends":
            in_subckt = None
            continue
        if in_subckt is None:
            continue
        if top_cell is not None and in_subckt.lower() != top_cell.lower():
            continue
        if head[0] in ("x", "m") and len(toks) >= 6:
            end_i = next((i for i, t in enumerate(toks[1:], start=1) if "=" in t), len(toks))
            if end_i < 6:
                continue
            model = toks[end_i - 1]
            if _MOS_MODEL_RE.search(model):
                mos_entries.append((idx, toks[0], model, toks))

    if not mos_entries:
        raise ValueError("No MOS instances found in PEX subcircuit for spatial-gradient injection")

    # Resolve coordinates by instance name dict OR positional list from Magic .ext
    coord_map: dict[str, tuple[float, float]] = {}
    if isinstance(mos_coords_um, dict):
        lower_in = {k.lower(): (float(v[0]), float(v[1])) for k, v in mos_coords_um.items()}
        for _, inst_name, _, _ in mos_entries:
            if inst_name.lower() in lower_in:
                coord_map[inst_name] = lower_in[inst_name.lower()]
    else:
        if len(mos_coords_um) != len(mos_entries):
            raise ValueError(
                f"MOS count mismatch between .ext ({len(mos_coords_um)}) and pex.spice ({len(mos_entries)})"
            )
        for (_, inst_name, _, _), ext_rec in zip(mos_entries, mos_coords_um):
            cx, cy = ext_rec["center_um"]
            coord_map[inst_name] = (float(cx), float(cy))

    if not coord_map:
        raise ValueError("None of the PEX MOS instances matched supplied physical coordinates")

    mean_x = sum(v[0] for v in coord_map.values()) / len(coord_map)
    mean_y = sum(v[1] for v in coord_map.values()) / len(coord_map)

    out_lines: list[str] = [
        "* Parameter-free spatial-gradient Delta-Vth(x,y) injected PEX netlist",
        ".param gx=0 gy=0 qxx=0 qyy=0 qxy=0",
    ]
    mos_by_line = {idx: (inst, model, toks) for idx, inst, model, toks in mos_entries}
    injected_records: list[dict[str, Any]] = []

    for idx, line in enumerate(lines):
        if idx in mos_by_line:
            inst, model, toks = mos_by_line[idx]
            if inst in coord_map:
                cx, cy = coord_map[inst]
                dx = cx - mean_x
                dy = cy - mean_y
                # SPICE MOS terminal order: D G S B (toks[1], toks[2], toks[3], toks[4])
                g_orig = toks[2]
                g_pert = f"{inst}__g_grad"
                new_toks = list(toks)
                new_toks[2] = g_pert
                out_lines.append(" ".join(new_toks))
                expr = (
                    f"{{gx*({dx:.6f}) + gy*({dy:.6f}) "
                    f"+ 0.5*qxx*({dx * dx:.6f}) + 0.5*qyy*({dy * dy:.6f}) + qxy*({dx * dy:.6f})}}"
                )
                out_lines.append(f"V_GRAD_{inst} {g_orig} {g_pert} DC {expr}")
                injected_records.append({
                    "instance": inst,
                    "model": model,
                    "x_um": round(cx, 4),
                    "y_um": round(cy, 4),
                    "dx_um": round(dx, 4),
                    "dy_um": round(dy, 4),
                })
                continue
        out_lines.append(line)

    meta = {
        "schema_version": SCHEMA_VERSION,
        "probe": "spice_spatial_gradient_injection",
        "subcircuits_seen": found_subckts,
        "injected_mos_count": len(injected_records),
        "total_mos_count": len(mos_entries),
        "centroid_um": [round(mean_x, 4), round(mean_y, 4)],
        "devices": injected_records,
    }
    return "\n".join(out_lines) + "\n", meta


def compute_spice_gradient_sensitivity(
    *,
    y_nom: float,
    y_pos_x: float,
    y_neg_x: float,
    y_pos_y: float,
    y_neg_y: float,
    delta_g_v_per_um: float,
    sweep_mv_per_um: tuple[float, ...] = DEFAULT_GRADIENT_SWEEP_MV_PER_UM,
    spec_limit_mv: float | None = None,
) -> dict[str, Any]:
    """Compute exact parameter-free linear gradient transfer sensitivity from central differences.

    Given circuit metric ``y`` (e.g. input-referred offset ``Vos`` in Volts) evaluated at
    ``(gx, gy) = (0,0), (+dg,0), (-dg,0), (0,+dg), (0,-dg)``:
      - ``sx = (y_pos_x - y_neg_x) / (2 * dg)``  (units: um if y is Volts and dg is V/um)
      - ``sy = (y_pos_y - y_neg_y) / (2 * dg)``
      - ``S_grad_max = hypot(sx, sy)``  (worst gradient angle response per unit gradient)
      - ``S_grad_rms = S_grad_max / sqrt(2)`` (exact analytical RMS over uniform angle [0, 2pi))
    Unknown foundry gradient magnitude ``||g||`` cancels identically in ratios ``S_A / S_B``!
    """
    if not math.isfinite(delta_g_v_per_um) or delta_g_v_per_um <= 0:
        raise ValueError("delta_g_v_per_um must be positive and finite")
    sx = (y_pos_x - y_neg_x) / (2.0 * delta_g_v_per_um)
    sy = (y_pos_y - y_neg_y) / (2.0 * delta_g_v_per_um)
    s_max = math.hypot(sx, sy)
    s_rms = s_max / math.sqrt(2.0)
    worst_angle_deg = math.degrees(math.atan2(sy, sx)) if s_max > 0 else 0.0

    # Legacy illustrative linear extrapolation; no claimed published/foundry calibration.
    sweep_curve = []
    for g_mv_um in sweep_mv_per_um:
        worst_delta_mv = s_max * g_mv_um
        rms_delta_mv = s_rms * g_mv_um
        total_worst_mv = abs(y_nom * 1e3) + worst_delta_mv
        rec: dict[str, Any] = {
            "gradient_mv_per_um": g_mv_um,
            "gradient_mv_per_mm": round(g_mv_um * 1000.0, 3),
            "worst_induced_delta_mv": round(worst_delta_mv, 6),
            "rms_induced_delta_mv": round(rms_delta_mv, 6),
            "total_worst_abs_mv": round(total_worst_mv, 6),
        }
        if spec_limit_mv is not None:
            rec["passes_spec_worst_angle"] = bool(total_worst_mv <= spec_limit_mv)
        sweep_curve.append(rec)

    critical_g_mv_um = None
    if spec_limit_mv is not None and s_max > 0:
        headroom_mv = max(0.0, spec_limit_mv - abs(y_nom * 1e3))
        critical_g_mv_um = round(headroom_mv / s_max, 6)

    return {
        "schema_version": SCHEMA_VERSION,
        "probe": "spice_spatial_gradient_sensitivity",
        "assumptions": {
            "foundry_gradient_assumed": False,
            "ratio_invariance": "Induced linear offset scales strictly linearly with ||g||; S_grad cancels ||g||",
        },
        "y_nom_mv": round(y_nom * 1e3, 6),
        "sx_um": round(sx, 6),
        "sy_um": round(sy, 6),
        "s_grad_max_um": round(s_max, 6),
        "s_grad_rms_um": round(s_rms, 6),
        "worst_gradient_angle_deg": round(worst_angle_deg, 3),
        "critical_gradient_mv_per_um": critical_g_mv_um,
        "sweep_curve": sweep_curve,
    }


def analyze_gradient_moment_levers(
    group_members: dict[str, list[tuple[float, float, float]]],
) -> dict[str, Any]:
    """Compute exact parameter-free 1st-order & 2nd-order spatial-gradient lever arms for a matched pair.

    ``group_members`` maps member name (e.g. ``{"M1": [(x, y, weight), ...], "M2": [...]}``) to
    weighted physical finger centers in microns.
    - ``lever_1st_um``: ``||c_A - c_B||_2`` (exact linear-gradient differential Vth lever arm).
    - ``lever_2nd_um``: ``sqrt(||Sigma_A - Sigma_B||_F)`` (exact quadratic-curvature lever arm;
      nonzero even when ``lever_1st_um == 0``, exposing cargo-cult centroid matching with unequal spread!).
    """
    names = sorted(group_members)
    if len(names) < 2:
        raise ValueError("Need at least two matched members")

    centroids: dict[str, tuple[float, float]] = {}
    covs: dict[str, tuple[float, float, float]] = {}  # (cxx, cyy, cxy) about shared group centroid
    all_pts = [(x, y, w) for pts in group_members.values() for x, y, w in pts if w > 0]
    w_tot = sum(w for _, _, w in all_pts)
    if w_tot <= 0:
        raise ValueError("Positive total member weight required")
    gx0 = sum(x * w for x, _, w in all_pts) / w_tot
    gy0 = sum(y * w for _, y, w in all_pts) / w_tot

    for name in names:
        pts = [(x, y, w) for x, y, w in group_members[name] if w > 0]
        wt = sum(w for _, _, w in pts)
        if wt <= 0:
            raise ValueError(f"Member {name!r} has non-positive total weight")
        cx = sum(x * w for x, _, w in pts) / wt
        cy = sum(y * w for _, y, w in pts) / wt
        centroids[name] = (cx, cy)
        cxx = sum(((x - gx0) ** 2) * w for x, _, w in pts) / wt
        cyy = sum(((y - gy0) ** 2) * w for _, y, w in pts) / wt
        cxy = sum((x - gx0) * (y - gy0) * w for x, y, w in pts) / wt
        covs[name] = (cxx, cyy, cxy)

    max_d1 = 0.0
    max_d2 = 0.0
    pairs_out = []
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = names[i], names[j]
            d1 = math.hypot(centroids[a][0] - centroids[b][0], centroids[a][1] - centroids[b][1])
            sxx = covs[a][0] - covs[b][0]
            syy = covs[a][1] - covs[b][1]
            sxy = covs[a][2] - covs[b][2]
            frob = math.sqrt(sxx * sxx + syy * syy + 2.0 * sxy * sxy)
            d2 = math.sqrt(frob)
            max_d1 = max(max_d1, d1)
            max_d2 = max(max_d2, d2)
            pairs_out.append({
                "pair": [a, b],
                "lever_1st_um": round(d1, 6),
                "lever_2nd_um": round(d2, 6),
                "second_moment_diff_um2": round(frob, 6),
            })

    return {
        "schema_version": SCHEMA_VERSION,
        "probe": "spatial_gradient_moment_levers",
        "members": names,
        "group_centroid_um": [round(gx0, 4), round(gy0, 4)],
        "max_lever_1st_um": round(max_d1, 6),
        "max_lever_2nd_um": round(max_d2, 6),
        "pairs": pairs_out,
    }


# Multi-device API deliberately requires explicit instance bindings: Magic's hash-table
# traversal does NOT preserve .ext device order in ext2spice output.
def _device_kind(model: str, ext_class: str = '') -> str | None:
    m = model.lower()
    if _MOS_MODEL_RE.search(m):
        return 'mos'
    if re.search(r'(?:__|_)(?:pnp|npn)', m):
        return 'bjt'
    if '__res_' in m or ext_class in ('rsubckt', 'rsubcircuit', 'resistor'):
        return 'res'
    if '__cap_' in m or ext_class in ('csubckt', 'csubcircuit', 'capacitor', 'cap'):
        return 'cap'
    return None


def parse_magic_ext_device_coords(ext_path: str | Path) -> list[dict[str, Any]]:
    """Read all device locator rectangles, not inferred full physical footprints.

    Modern Magic writes lscale in 1e-8 um; legacy scale=200/5000/1000
    conventions match parse_magic_ext_mos_coords. A flattened .ext is required.
    These rectangles are often ONE database unit wide, so their centers are
    extraction locators, not channel/plate centroids. No footprint is invented.
    """
    import shlex
    unit = None
    records = []
    for number, line in enumerate(Path(ext_path).read_text().splitlines(), 1):
        t = shlex.split(line)
        if not t:
            continue
        if t[0] == 'scale':
            v = float(t[3])
            unit = {200.: .005, 5000.: .005, 1000.: .001}.get(v, v * (1e-8 if v >= 10000 else 1e-6))
            if not math.isfinite(unit) or unit <= 0:
                raise ValueError('Invalid Magic length scale')
        if t[0] == 'use':
            raise ValueError('Hierarchical .ext requires flattening and coordinate transforms')
        if t[0] != 'device' or len(t) < 7:
            continue
        kind = _device_kind(t[2], t[1])
        if kind is None:
            continue
        if unit is None:
            raise ValueError('Explicit Magic scale required for physical coordinates')
        box = [float(v) * unit for v in t[3:7]]
        if not all(math.isfinite(v) for v in box):
            raise ValueError('Non-finite device coordinates')
        cx, cy = (box[0]+box[2])/2, (box[1]+box[3])/2
        records.append(dict(index=len(records), kind=kind, model=t[2], ext_class=t[1],
                            x_um=cx, y_um=cy, center_um=(cx, cy), bbox_um=box,
                            bbox_semantics='Magic extraction locator; not full device footprint',
                            unit_um=unit, line_number=number, raw_tokens=t[7:]))
    return records


def _selected_spice_lines(text: str, top_cell: str | None) -> tuple[str, list[str]]:
    sections = {}
    current = None
    for line in _logical_spice_lines_with_raw(text):
        # Magic emits $ inline comments. Semicolon comments are also accepted.
        line = re.split(r'\s[;$]', line, maxsplit=1)[0]
        t = line.split()
        if t[0].lower() == '.subckt':
            current = t[1].lower()
            if current in sections:
                raise ValueError('Duplicate subcircuit')
            sections[current] = []
        elif t[0].lower() == '.ends':
            current = None
        elif current is not None:
            sections[current].append(line)
    if not sections:
        raise ValueError('No subcircuit found')
    if top_cell is None and len(sections) != 1:
        raise ValueError('Multiple subcircuits: specify top_cell (hierarchical instances are not flattened)')
    key = top_cell.lower() if top_cell else next(iter(sections))
    if key not in sections:
        raise ValueError(f'Unknown top_cell {key}')
    return key, sections[key]


def _clone_gradient_pdk_model(model: str, kind: str, sources: dict[str, str]) -> tuple[str, dict[str, str]]:
    """Clone supplied official model blocks, altering ONLY rsheet or MiM czero.

    No l/w/m scaling: that would also alter contact resistance and substrate C.
    rsheet*(1+delta) is a sheet-resistance perturbation, not total-R scaling.
    czero*(1+delta) is total intrinsic MiM C density (area + edge) scaling.
    Caller must supply verbatim official model files, including resistor base.
    """
    import hashlib
    sources = {k.lower(): v for k, v in sources.items()}
    clones, hashes = {}, {}
    def clone(name: str) -> str:
        key = name.lower()
        new = name + '__physical_gradient'
        if key in clones:
            return new
        if key not in sources:
            raise ValueError(f'Official PDK source required for {name}')
        source = sources[key]
        hashes[key] = hashlib.sha256(source.encode()).hexdigest()
        lines = _logical_spice_lines_with_raw(source)
        start = next((i for i, l in enumerate(lines) if l.lower().startswith('.subckt '+key+' ')), None)
        # Whitespace-normalize header (PDK uses two spaces after .subckt).
        if start is None:
            start = next((i for i,l in enumerate(lines) if l.split()[:2] and len(l.split())>1 and l.split()[0].lower()=='.subckt' and l.split()[1].lower()==key), None)
        if start is None:
            raise ValueError(f'Missing PDK subckt {name}')
        stop = next(i for i in range(start+1, len(lines)) if lines[i].lower().startswith('.ends'))
        block = lines[start:stop+1]
        block[0] = re.sub(r'(?i)(\.subckt\s+)'+re.escape(name)+r'\b', r'\g<1>'+new, block[0]) + ' physical_grad_scale=1'
        block[-1] = '.ends '+new
        text = '\n'.join(block)
        if kind == 'res':
            pattern = r'(?i)(\brsheet\s*=\s*)(\{[^}]*\}|\x27[^\x27]*\x27|[^\s]+)'
            if re.search(pattern, text):
                text = re.sub(pattern, lambda m: m[1]+'{('+m[2].strip("{}'")+')*physical_grad_scale}', text, count=1)
            else:
                deps = [l for l in block if l.lower().startswith('x')]
                if len(deps) != 1:
                    raise ValueError(f'Unsupported resistor model structure {name}')
                # The first occurrence may be the instance name; find the subckt token
                tokens = deps[0].split()
                depname = next((t for t in tokens[1:] if t.lower().startswith('sky130_fd_pr__res_')), None)
                if depname is None:
                    raise ValueError(f'Missing resistor base in {name}')
                replacement = re.sub(r'(?i)\b'+re.escape(depname)+r'\b', clone(depname), deps[0]) + ' physical_grad_scale={physical_grad_scale}'
                text = text.replace(deps[0], replacement)
        elif kind == 'cap':
            if not re.search(r'(?im)^\.param\s+czero\s*=', text):
                raise ValueError(f'Unsupported capacitance model (requires official MiM czero): {name}')
            # Change the intrinsic capacitor value, leaving all local model formulas intact.
            text, n = re.subn(r"(?im)^(c\w+\s+\S+\s+\S+\s+)(?:'czero'|\{czero\})(?=\s|$)", r'\g<1>{czero*physical_grad_scale}', text)
            if n != 1:
                raise ValueError(f'Expected exactly one intrinsic MiM capacitor in {name}')
        clones[key] = text
        return new
    clone(model)
    return '\n'.join(clones.values())+'\n', hashes


def inject_multi_device_spatial_gradient_spice(
    pex_spice_text: str,
    device_coords_um: dict[str, tuple[float, float]],
    *, top_cell: str | None = None,
    pdk_model_sources: dict[str, str] | None = None,
    origin_um: tuple[float, float] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Strict multi-device mode with explicit instance-coordinate binding.

    All recognized DUT devices must have coordinates. Legacy MOS API is unchanged.
    Positive MOS/BJT series voltage lowers internal gate/base voltage. Resistor
    sheet and MiM intrinsic C scale by 1+delta; use perturbations keeping this
    positive. Finite differences approximate the zero-gradient derivative, NOT
    exact finite-amplitude circuit linearity. Unknown gradient cancels in that
    derivative's transfer ratio only.
    """
    top, selected = _selected_spice_lines(pex_spice_text, top_cell)
    entries = {}
    for line in selected:
        t = line.split()
        if t[0].lower().startswith('v_grad_') or '__physical_gradient' in line:
            raise ValueError('Netlist already contains gradient instrumentation')
        if t[0][0].lower() not in ('x', 'm', 'q'):
            continue
        mi = next((i for i,x in enumerate(t[1:],1) if x.lower().startswith('sky130_fd_pr__')), None)
        if mi is None:
            continue
        kind = _device_kind(t[mi])
        if kind:
            if t[0].lower() in entries:
                raise ValueError(f'Duplicate DUT instance {t[0]}')
            entries[t[0].lower()] = (t, mi, kind)
    if not entries:
        raise ValueError('No supported devices')
    coords = {k.lower(): tuple(map(float,v)) for k,v in device_coords_um.items()}
    missing = sorted(set(entries)-set(coords))
    if missing:
        raise ValueError(f'Missing exact instance coordinates: {missing[:8]}')
    if not all(len(coords[k])==2 and all(math.isfinite(v) for v in coords[k]) for k in entries):
        raise ValueError('Invalid device coordinates')
    origin = origin_um or tuple(sum(coords[k][a] for k in entries)/len(entries) for a in (0,1))
    if len(origin) != 2 or not all(math.isfinite(v) for v in origin):
        raise ValueError('Finite two-dimensional gradient origin required')
    params = dict(mos=('gx','gy','qxx','qyy','qxy'), res=('g_r_x','g_r_y','q_r_xx','q_r_yy','q_r_xy'),
                  cap=('g_c_x','g_c_y','q_c_xx','q_c_yy','q_c_xy'), bjt=('g_bjt_x','g_bjt_y','q_bjt_xx','q_bjt_yy','q_bjt_xy'))
    replacements, models, hashes, records = {}, {}, {}, []
    for name, (t, mi, kind) in entries.items():
        x,y = coords[name]; dx,dy = x-origin[0],y-origin[1]
        ps=params[kind]
        terms=(dx,dy,dx*dx/2,dy*dy/2,dx*dy)
        expr=' + '.join(f'{p}*({v:.17g})' for p,v in zip(ps,terms))
        t=list(t); extra=[]
        if kind in ('mos','bjt'):
            pin=t[2]; internal=t[0]+('__g_grad' if kind=='mos' else '__b_grad')
            t[2]=internal
            extra=[f"V_GRAD_{'BJT_' if kind=='bjt' else ''}{t[0]} {pin} {internal} DC {{{expr}}}"]
        else:
            model=t[mi]
            if model not in models:
                models[model], h = _clone_gradient_pdk_model(model,kind,pdk_model_sources or {})
                hashes.update(h)
            t[mi]=model+'__physical_gradient'
            t.append('physical_grad_scale={1 + '+expr+'}')
        replacements[name]='\n'.join([' '.join(t),*extra])
        records.append(dict(instance=t[0], kind=kind, model=entries[name][0][mi], x_um=x,y_um=y,dx_um=dx,dy_um=dy))
    out=['* Parameter-free multi-device gradient; official-model clones; explicit bindings',
         '.param '+' '.join(p+'=0' for ps in params.values() for p in ps)]
    current=None
    for line in _logical_spice_lines_with_raw(pex_spice_text):
        t=line.split()
        if t[0].lower()=='.subckt':current=t[1].lower()
        out.append(replacements.get(t[0].lower(),line) if current==top else line)
        if t[0].lower()=='.ends':current=None
    # Shared resistor base clones appear in multiple model closures: emit once.
    emitted = set()
    for closure in models.values():
        for block in re.findall(r'(?ims)^\.subckt\b.*?^\.ends[^\n]*', closure):
            name = block.split()[1].lower()
            if name not in emitted:
                out.append(block)
                emitted.add(name)
    counts={k:sum(r['kind']==k for r in records) for k in params}
    return '\n'.join(out)+'\n', dict(schema_version=SCHEMA_VERSION, probe='multi_device_spatial_gradient',
        origin_um=list(origin), devices=records, counts=counts, pdk_source_sha256=hashes,
        applicability={k:('applicable' if counts[k] else 'N/A: device kind absent') for k in params},
        coordinate_binding='caller-supplied exact instance map; never positional .ext order',
        perturbations={'res':'official rsheet only','cap':'official intrinsic MiM czero; area + edge',
                       'mos':'series gate delta voltage','bjt':'series base delta voltage'})


def mismatch_gradient_norms(derivatives: dict[str, float]) -> dict[str, float]:
    """Rotation-invariant norms for the injector's gx,gy,qxx,qyy,qxy convention.

    dy = a*qxx + b*qyy + c*qxy = A:Q, with Axy=c/2. Thus the
    Frobenius dual norm is sqrt(a*a+b*b+c*c/2), NOT sqrt(a*a+b*b+2*c*c).
    RMS means a uniformly random unit vector in 2D (linear) or the 3D
    Frobenius-orthonormal symmetric-tensor space (quadratic); it does not
    claim a foundry distribution or an RMS over rotated uniaxial curvature.
    """
    x, y, a, b, c = (float(derivatives[k]) for k in ('gx','gy','qxx','qyy','qxy'))
    if not all(math.isfinite(v) for v in (x,y,a,b,c)):
        raise ValueError('Finite derivatives required')
    lin = math.hypot(x,y)
    quad = math.hypot(a,b,c/math.sqrt(2))
    return dict(S_lin_max=lin, S_lin_rms=lin/math.sqrt(2),
                S_quad_frob=quad, S_quad_rms=quad/math.sqrt(3),
                tensor_xx=a, tensor_yy=b, tensor_xy=c/2)


def checked_central_difference(plus: float, minus: float, plus_half: float,
                               minus_half: float, step: float) -> dict[str, Any]:
    """Local derivative with mandatory h/2 agreement; no imputation on failure."""
    vals = (plus,minus,plus_half,minus_half,step)
    if not all(math.isfinite(v) for v in vals) or step <= 0:
        return dict(status='N/A', reason='Nonfinite samples or invalid step', derivative=None)
    coarse = (plus-minus)/(2*step)
    fine = (plus_half-minus_half)/step
    if not all(math.isfinite(v) for v in (coarse,fine)):
        return dict(status='N/A', reason='Nonfinite derivative', derivative=None)
    error = abs(coarse-fine)/max(abs(coarse),abs(fine),1e-300)
    return dict(status='measured' if error <= .05 else 'N/A',
                reason=None if error <= .05 else 'Step-halving change exceeds 5%',
                derivative=fine if error <= .05 else None,
                coarse=coarse, fine=fine, relative_change=error, step=step)


def zero_gradient_check(original: float, instrumented: float, *,
                        observable_scale: float) -> dict[str, Any]:
    """Compare zero-gradient circuits against an explicit physical observable scale.

    Offsets may nominally be zero: require a declared scale (e.g. supply voltage),
    never normalize by a near-zero offset or silently replace missing evidence.
    """
    if (not all(math.isfinite(v) for v in (original,instrumented,observable_scale))
            or observable_scale <= 0):
        return dict(status='N/A', relative_error=None, reason='Invalid zero-control data')
    error = abs(original-instrumented)/observable_scale
    return dict(status='measured' if error <= 1e-5 else 'N/A',
                relative_error=error, observable_scale=observable_scale,
                reason=None if error <= 1e-5 else 'Zero-gradient invariance exceeds 1e-5')


def input_referred_offset_sensitivity(output_derivative: float, gain: dict[str, Any]) -> float | None:
    """Return |dVout/dg|/|Adm| only for a finite, nonzero, h/2-verified gain."""
    a = gain.get('derivative')
    if (gain.get('status') != 'measured' or a is None or not math.isfinite(a)
            or a == 0 or not math.isfinite(output_derivative)):
        return None
    return abs(output_derivative/a)


def relative_reference_sensitivity(derivative: float, nominal: float) -> float | None:
    """Relative current/voltage drift; zero or nonfinite denominator is N/A."""
    if not math.isfinite(derivative) or not math.isfinite(nominal) or nominal == 0:
        return None
    return abs(derivative/nominal)


def mismatch_observable_sensitivity(samples: dict[str, dict[str, float]], *,
        original: float, instrumented: float, observable_scale: float,
        kind: str, observable: str, gain: dict[str, Any] | None = None,
        nominal_reference: float | None = None) -> dict[str, Any]:
    """Evaluate DC Vos/Vref/Vout or relative ratio sensitivities, with strict gates.

    Input gradient coordinates are V/um (MOS/BJT) or fraction/um (R/C),
    and the corresponding squared-distance units for curvature. Report microV
    or ppm per mV/mm (MOS/BJT) or percent/mm (R/C), also per mm^2.
    Caps in a DC circuit cannot establish dynamic mismatch sensitivity: callers
    must report DC structural zeros separately from transient/charge observables.
    """
    if kind not in ('mos','bjt','res','cap'):
        raise ValueError('Unsupported device kind')
    if observable not in ('Vos','Vref','Vout','Iratio','Vratio'):
        raise ValueError('Unsupported mismatch observable')
    zero = zero_gradient_check(original,instrumented,observable_scale=observable_scale)
    checks = {k: checked_central_difference(**samples[k])
              for k in ('gx','gy','qxx','qyy','qxy')}
    result = dict(status='N/A', observable=observable, device_kind=kind,
                  zero_gradient=zero, differences=checks, linear=None, quadratic=None)
    if zero['status'] != 'measured':
        result['reason']='Zero-gradient invariance failed'
        return result
    divisor = 1.
    if observable == 'Vos':
        if gain is None or input_referred_offset_sensitivity(1.,gain) is None:
            result['reason']='Missing or unstable differential DC gain'
            return result
        divisor = abs(gain['derivative'])
        result['gain']=gain
    if observable in ('Iratio','Vratio'):
        if nominal_reference is None or relative_reference_sensitivity(1.,nominal_reference) is None:
            result['reason']='Invalid nominal ratio reference'
            return result
        divisor = abs(nominal_reference)
    unit = 'mV' if kind in ('mos','bjt') else '%'
    outunit = 'ppm' if observable in ('Iratio','Vratio') else 'uV'
    factors = (1.,.001) if kind in ('mos','bjt') else (10.,.01)
    for order,keys,factor,dim in (
            ('linear',('gx','gy'),factors[0],'mm'),
            ('quadratic',('qxx','qyy','qxy'),factors[1],'mm^2')):
        if any('fine' not in checks[k] for k in keys):
            result[order]=dict(status='N/A',reason='Nonfinite or missing component samples')
            continue
        # Gate the full covector, not relative errors of individual near-zero
        # components: a componentwise gate is not invariant under rotation.
        weights = (1.,1.) if order == 'linear' else (1.,1.,.5)
        coarse = [checks[k]['coarse'] for k in keys]
        fine = [checks[k]['fine'] for k in keys]
        norm = lambda v: math.hypot(*(math.sqrt(w)*x for w,x in zip(weights,v)))
        convergence = norm([a-b for a,b in zip(coarse,fine)])/max(norm(coarse),norm(fine),1e-300)
        if convergence > .05:
            result[order]=dict(status='N/A',reason='Vector h/2 change exceeds 5%',
                               step_halving_relative_change=convergence)
            continue
        ds={k:0. for k in checks}
        ds.update({k:checks[k]['fine']/divisor*factor for k in keys})
        norms=mismatch_gradient_norms(ds)
        result[order]=dict(status='measured',unit=f'{outunit}/({unit}/{dim})',
            step_halving_relative_change=convergence,
            derivatives={k:ds[k] for k in keys},
            **{k:v for k,v in norms.items() if (k.startswith('S_lin') if order=='linear'
                                               else k.startswith('S_quad') or k.startswith('tensor_'))})
    result['status']='measured' if all(result[k]['status']=='measured' for k in ('linear','quadratic')) else 'partial'
    return result


def analyze_multi_device_gradient_moment_levers(groups_by_kind: dict[str, dict]) -> dict[str, Any]:
    """Separate matched-member moments by kind; missing kinds are N/A, never zero."""
    result = {}
    for kind in ('mos','res','cap','bjt'):
        groups=groups_by_kind.get(kind,{})
        result[kind] = ({'status':'measured','groups':{n:analyze_gradient_moment_levers(g) for n,g in groups.items()}}
                        if groups else {'status':'not_applicable','reason':'No supplied matched groups','groups':None})
    return dict(schema_version=SCHEMA_VERSION, probe='multi_device_gradient_moments', by_kind=result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parameter-free physical stress-test oracles (k=1 via-SPOF & SPICE spatial-gradient)."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_via = sub.add_parser("via-spof", help="Run exact k=1 single-via SPOF fault tolerance audit on a GDS")
    p_via.add_argument("--gds", type=Path, required=True)
    p_via.add_argument("--out", type=Path, default=None)

    p_inj = sub.add_parser("inject-gradient", help="Inject parameterized Delta-Vth(x,y) sources into pex.spice")
    p_inj.add_argument("--pex", type=Path, required=True)
    p_inj.add_argument("--ext", type=Path, required=True, help="Magic .ext file with physical MOS coordinates")
    p_inj.add_argument("--top", type=str, default=None)
    p_inj.add_argument("--out-spice", type=Path, required=True)
    p_inj.add_argument("--out-meta", type=Path, default=None)

    args = parser.parse_args(argv)
    if args.cmd == "via-spof":
        res = analyze_single_via_fault_tolerance(args.gds)
        text = json.dumps(res, indent=2, ensure_ascii=False) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
        return 0

    if args.cmd == "inject-gradient":
        coords = parse_magic_ext_mos_coords(args.ext)
        spice_out, meta = inject_spatial_gradient_spice(
            args.pex.read_text(encoding="utf-8"), coords, top_cell=args.top
        )
        args.out_spice.parent.mkdir(parents=True, exist_ok=True)
        args.out_spice.write_text(spice_out, encoding="utf-8")
        if args.out_meta:
            args.out_meta.parent.mkdir(parents=True, exist_ok=True)
            args.out_meta.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            print(json.dumps(meta, indent=2, ensure_ascii=False))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
