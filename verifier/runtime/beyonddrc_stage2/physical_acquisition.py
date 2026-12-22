"""Physical-field and EM branch-geometry acquisition helpers for BeyondDRC Stage-2."""
from __future__ import annotations
import json
from pathlib import Path
import traceback

from beyonddrc_stage2.runtime_helpers import result, write_json, SWITCHING


def _context_top_cell(context):
    from beyonddrc_stage2.uncertainty_common import contract_top_cell
    return context.get("top_cell") or contract_top_cell(context.get("task"))


def geometry(context):
    from beyonddrc_stage2.uncertainty_common import load_regions
    if "geometry" not in context:
        context["geometry"] = load_regions(context["gds"], top=_context_top_cell(context))
    return context["geometry"]


def channels(context):
    """Geometry-only channel IDs explicitly cannot address SPICE instances."""
    if "channels" not in context:
        import klayout.db as k
        dbu, regions = geometry(context)
        records = []
        for index, polygon in enumerate((regions["poly"] & regions["diff"]).merged().each()):
            box = polygon.bbox()
            pm = not (k.Region(polygon) & regions["nwell"]).is_empty()
            if pm and not (k.Region(polygon) - regions["nwell"]).is_empty():
                raise ValueError("MOS channel straddles well boundary")
            records.append({"instance": f"geometry_channel_{index}", "model": "pfet" if pm else "nfet",
                            "polygon": polygon, "bbox_um": [v * dbu for v in (box.left, box.bottom, box.right, box.top)],
                            "center_um": [(box.left + box.right) * dbu / 2, (box.bottom + box.top) * dbu / 2],
                            "area_um2": polygon.area() * dbu ** 2})
        if not records:
            raise ValueError("No MOS channels")
        context["channels"] = records
    return context["channels"]


def connectivity(context):
    from beyonddrc_stage2.postlayout_em_ir import read_gds, Connectivity
    if "connectivity" not in context:
        geom = read_gds(context["gds"], top_cell=_context_top_cell(context))
        context["connectivity"] = (geom, Connectivity(geom))
    return context["connectivity"]


def spatial_mismatch(context):
    from beyonddrc_stage2.wpe_sensitivity_probe import gds_channels
    data = gds_channels(context["gds"], top=_context_top_cell(context))
    write_json(context["out"] / "wpe_geometry.json", data)
    records = channels(context)
    geometry_rows = [{k: v for k, v in r.items() if k != "polygon"} for r in records]
    write_json(context["out"] / "channel_geometry.json", geometry_rows)
    return result("partial", "WPE/channel geometry acquired; exact multi-device RCX binding and full-contract gradient/WPE responses unavailable",
                  geometry_channel_count=len(records), wpe_channels=len(data["channels"]),
                  gradient_first_order=result("fail_closed", "No verified MOS/Res/Cap/BJT instance-coordinate binding"),
                  gradient_second_order=result("fail_closed", "No verified MOS/Res/Cap/BJT instance-coordinate binding"),
                  WPE=result("partial", "Well-edge fields only; no native electrical transfer"),
                  evidence=["wpe_geometry.json", "channel_geometry.json"])


def substrate_contacts(context):
    import klayout.db as k
    dbu, regions = geometry(context)
    geom, conn = connectivity(context)
    contacts = k.Region()
    supply_nets = set(conn.power) | set(conn.ground)
    # A native ideal DC bias source is a small-signal return even when the
    # supply port is called VIN (LDO) rather than VDD. Require both an actual
    # DUT port map and a literal native voltage source; never infer from names.
    import re
    from beyonddrc_stage2.external_probe_common import logical_lines, spice_number
    from beyonddrc_stage2.native_perturbation_adapter import task_schematic
    circuit = logical_lines(task_schematic(context['task']).read_text())
    header = next(line.split() for line in circuit if line.lower().startswith('.subckt '))
    body_ports = {line.split()[4].casefold() for line in circuit
                  if re.search(r'\bsky130_fd_pr__(?:n|p)fet', line) and len(line.split()) > 5}
    bias_returns = set()
    for bench in (context['task'] / 'tests/benches').glob('*.spi'):
        text = bench.read_text()
        params = dict(re.findall(r'(?im)^\s*\.param\s+(\w+)\s*=\s*([-+\d.eE]+)\s*$', text))
        text = re.sub(r'\{(\w+)\}', lambda m: params.get(m[1], m[0]), text)
        lines = logical_lines(text)
        calls = [line.split() for line in lines if line.split()[0].lower().startswith('x')
                 and line.split()[-1].casefold() == header[1].casefold()]
        for call in calls:
            if len(call[1:-1]) != len(header[2:]):
                raise ValueError('Native bias DUT port mismatch')
            portmap = dict(zip((p.casefold() for p in header[2:]), (n.casefold() for n in call[1:-1])))
            for line in lines:
                t = line.split()
                if t[0].lower().startswith('v') and len(t) >= 4:
                    try:
                        spice_number(t[4] if t[3].lower() == 'dc' else t[3])
                    except (ValueError, IndexError):
                        continue
                    bias_returns.update(p for p in body_ports if portmap.get(p) in (t[1].casefold(), t[2].casefold()))
    supply_nets.update(net for net, labels in conn.net_labels.items()
                       if any(label.casefold() in bias_returns for label in labels))
    # Only contacts whose tap AND li1 are electrically proven supply-connected.
    for cut in conn.layers.get("licon", []):
        tap = conn.hits("tap", [cut]); li = conn.hits("li1", [cut])
        if tap and li and any(conn.net(n) in supply_nets for n in tap) and any(conn.net(n) in supply_nets for n in li):
            coords = [round(float(v) * float(geom.unit_um) / dbu) for v in cut]
            contacts.insert(k.Box(*coords))
    contacts = contacts & regions["tap"] & regions["licon"]
    if contacts.is_empty():
        raise ValueError("No geometrically and electrically proven rail-connected tap contacts")
    return dbu, regions, contacts, sorted(bias_returns)


def substrate(context, *, substrate_pitch_um=None):
    from beyonddrc_stage2.substrate_thermal_pde_probe import substrate_sweep
    dbu, regions, contacts, bias_returns = substrate_contacts(context)
    pitch_um = substrate_pitch_um if substrate_pitch_um is not None else context.get("substrate_pitch_um")
    sweep_kwargs = {"sides": ("W", "E", "S", "N")}
    if pitch_um is not None:
        sweep_kwargs["pitch_um"] = float(pitch_um)
    data = substrate_sweep(dbu, regions, contacts, channels(context), **sweep_kwargs)
    data['native_ideal_bias_returns'] = sorted(bias_returns)
    write_json(context["out"] / "substrate_fields.json", data)
    return result("partial", "Four-side x three-ratio physical body fields acquired; full-contract electrical transfer missing",
                  directions=data["sides"], ratios=[r["rho_epi_over_sub"] for r in data["cases"]],
                  actual_pitch_um=data.get("actual_pitch_um", data.get("pitch_um")),
                  requested_pitch_um=data.get("requested_pitch_um", data.get("pitch_um")),
                  pitch_fallback_applied=data.get("pitch_fallback_applied"),
                  evidence=["substrate_fields.json"])


def branch_geometry_context(context, plan, netlist_path):
    """Forward only an exact, hash-bound resistor map; never infer width from R.

    Magic .res.ext resist records carry nodes/R, not a unique segment layer and
    width. Retain extraction evidence but disclose this gap for Kirchhoff EM.
    Explicit alb_layer/alb_width_um annotations in PEX remain supported by the
    Track C parser independently of this optional sidecar.
    """
    from beyonddrc_stage2.runtime_helpers import digest
    source=context.get('source',{})
    candidates=(context,plan,source,source.get('source',{}))
    available=[r for r in candidates if r.get('pex_branch_geometry') is not None]
    supplied=next((r for r in available if r.get('pex_branch_geometry_rcx_sha256')==digest(netlist_path)),
                  available[0] if available else None)
    result={**context}
    result.pop('pex_branch_geometry',None)
    if supplied is None:
        mapping, provenance = default_branch_geometry(netlist_path, candidates)
        if mapping:
            result['pex_branch_geometry'] = mapping
    elif supplied.get('pex_branch_geometry_rcx_sha256')!=digest(netlist_path):
        provenance={'status':'fail_closed','reason':'Branch geometry RCX SHA256 does not match evaluated netlist'}
    else:
        result['pex_branch_geometry']=supplied['pex_branch_geometry']
        provenance={'status':'provided','rcx_sha256':digest(netlist_path),
                    'reason':'Exact resistor-name map; Track C validates each layer/width/source'}
        if supplied.get('branch_geometry_provenance'):
            provenance={**supplied['branch_geometry_provenance'],
                        'source_rcx_sha256':supplied['branch_geometry_provenance'].get('rcx_sha256'),
                        'rcx_sha256':digest(netlist_path)}
    result['em_branch_mode'] = ('gds_kirchhoff_mesh' if provenance.get('status') == 'unavailable'
                                else 'kirchhoff_branch_exact')
    result['branch_geometry_provenance']=provenance
    # Physical terminal bindings must identify this exact GDS and original RCX.
    # Device-center coordinates cannot identify a drain/source contact.
    result.pop('gds_terminal_bindings', None)
    result.pop('em_extraction',None)
    terminal_source = next((r for r in candidates if r.get('gds_terminal_bindings') is not None), None)
    if terminal_source is not None:
        if (terminal_source.get('gds_terminal_bindings_rcx_sha256') != digest(netlist_path)
                or terminal_source.get('gds_terminal_bindings_gds_sha256') != digest(context['gds'])):
            result['terminal_binding_provenance'] = {'status':'fail_closed', 'reason':'Terminal binding SHA256 mismatch'}
        else:
            result['gds_terminal_bindings'] = terminal_source['gds_terminal_bindings']
            result['terminal_binding_provenance'] = {'status':'provided', 'rcx_sha256':digest(netlist_path),
                                                   'gds_sha256':digest(context['gds'])}
    elif any(r.get('em_extraction') or r.get('ext_path') or r.get('res_ext_path') for r in candidates):
        try:
            result['em_extraction']=em_extraction_context(context,plan,netlist_path)
            result['terminal_binding_provenance']={'status':'extraction_verified',
                                                   **result['em_extraction']['hashes']}
        except (ValueError,OSError) as exc:
            result['terminal_binding_provenance']={'status':'fail_closed','reason':str(exc)}
    return result


def em_extraction_context(context, plan, netlist_path):
    '''Retain one hash-bound extraction bundle, never infer identity by basename.'''
    from beyonddrc_stage2.runtime_helpers import digest
    from beyonddrc_stage2.postlayout_em_ir import parse_pex_subckt
    source=context.get('source',{})
    candidates=(context,plan,source,source.get('source',{}))
    bundles=[r['em_extraction'] for r in candidates if r.get('em_extraction')]
    if bundles:
        if any(b!=bundles[0] for b in bundles): raise ValueError('Conflicting EM extraction bundles')
        bundle=bundles[0]
        candidates=({**bundle['hashes'], **{k+'_path':v for k,v in bundle['paths'].items()}},)
    receipts=[r for r in candidates if r.get('ext_path') or r.get('res_ext_path')]
    if len(receipts)!=1: raise ValueError('Exactly one physical extraction receipt required')
    receipt=receipts[0]
    ext=Path(receipt['ext_path']) if receipt.get('ext_path') else None
    res=Path(receipt['res_ext_path']) if receipt.get('res_ext_path') else None
    if ext is None: ext=res.with_name(res.name.replace('.res.ext','.ext'))
    if res is None: res=ext.with_name(ext.stem+'.res.ext')
    rcx=Path(receipt.get('rcx_path',context.get('rcx',netlist_path)))
    paths={'ext':ext,'res_ext':res,'rcx':rcx,'gds':Path(context['gds'])}
    hashes={}
    for key,path in paths.items():
        actual=digest(path)
        if receipt.get(key+'_sha256')!=actual:
            raise ValueError('Physical extraction receipt SHA256 mismatch: '+key)
        hashes[key+'_sha256']=actual
    # Native geometry augmentation can change model parameters, but never
    # instance names, pin order, models, or extracted node identities.
    original,evaluated=map(parse_pex_subckt,(rcx,netlist_path))
    if original['ports']!=evaluated['ports'] or original['devices']!=evaluated['devices']:
        raise ValueError('Evaluated RCX terminal identities differ from extraction')
    result={'paths':{key:str(path) for key,path in paths.items()},'hashes':hashes,
            'evaluated_rcx_sha256':digest(netlist_path)}
    if bundles and bundles[0].get('derivation'):
        derivation=bundles[0]['derivation']
        for key in ('source_rcx','binding_receipt'):
            if digest(Path(derivation[key+'_path']))!=derivation[key+'_sha256']:
                raise ValueError('EM derivation SHA256 mismatch: '+key)
        result['derivation']=derivation
    return result


def default_branch_geometry(netlist_path, sources=()):
    """Discover extraction-produced geometry without a manual adapter plan.

    Accept embedded PEX annotations, or an extraction sidecar (explicit path
    `resistor_geometry_path`, otherwise `<rcx>.geometry.json`). Sidecars bind
    to RCX bytes and contain exact resistor-name maps. Raw Magic resist/rnode
    records do not carry segment cross sections; never derive width from R
    or choose the nearest GDS wire. Absent geometry selects the explicitly
    labeled GDS capacity path; invalid or partial geometry remains fail closed.
    """
    from beyonddrc_stage2.postlayout_em_ir import parse_pex_subckt
    from beyonddrc_stage2.external_probe_common import classify_resistor_provenance
    from beyonddrc_stage2.runtime_helpers import digest
    path = Path(netlist_path)
    # Old manually assembled diagnostic contexts may not have a circuit yet.
    if not any(l.lstrip().lower().startswith('.subckt ') for l in path.read_text().splitlines()):
        return {}, {'status':'unavailable', 'reason':'No flat PEX circuit for automatic provenance'}
    info = parse_pex_subckt(path)
    counts = dict.fromkeys(('substrate','rgate','beol_contact'), 0)
    required = {}; mapping = {}
    for r in info['resistors']:
        kind = classify_resistor_provenance(r['name']); counts[kind] += 1
        if kind != 'beol_contact': continue
        required[r['name'].casefold()] = r['name']
        if r.get('geometry'): mapping[r['name'].casefold()] = r['geometry']
    paths = {Path(s['resistor_geometry_path']) for s in sources if s.get('resistor_geometry_path')}
    adjacent = path.with_suffix(path.suffix+'.geometry.json')
    if adjacent.is_file(): paths.add(adjacent)
    for sidecar in sorted(paths):
        data = json.loads(sidecar.read_text())
        if data.get('rcx_sha256') != digest(path):
            raise ValueError('Automatic resistor geometry sidecar RCX SHA256 mismatch')
        rows = data.get('resistors')
        if not isinstance(rows,dict): raise ValueError('Exact resistor-name geometry map required')
        for name, row in rows.items():
            key = name.casefold()
            if classify_resistor_provenance(name) != 'beol_contact': continue
            if key not in required: raise ValueError('Geometry sidecar contains unknown resistor')
            if not row.get('source') or not row.get('layer'):
                raise ValueError('Geometry sidecar lacks extraction provenance')
            if key in mapping and mapping[key] != row:
                raise ValueError('Conflicting extraction resistor geometry')
            mapping[key] = row
    missing = sorted(required[n] for n in required.keys()-mapping.keys())
    return {required[n]:row for n,row in mapping.items()}, {
        'status':'derived' if not missing else 'partial' if mapping else 'unavailable',
        'rcx_sha256':digest(path), 'provenance_counts':counts,
        'missing_beol_resistors':missing, 'geometry_sidecars':[str(p) for p in sorted(paths)],
        'reason':'Explicit extraction geometry; substrate/rgate excluded; bare R/rnode records cannot establish cross section'}
