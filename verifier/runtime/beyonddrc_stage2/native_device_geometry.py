"""Exact Magic locator to GDS device-body association for native stress runs.

The locator rectangle is retained separately from the physical footprint.
No positional ordering, nearest-neighbor matching or invented thermal area.
"""
from fractions import Fraction
from pathlib import Path
import re


def polygon_centroid(polygon, dbu):
    """Area centroid using integer cross products, including polygon holes."""
    def moment(points):
        cross = [(a.x*b.y-b.x*a.y, a.x+b.x, a.y+b.y)
                 for a,b in zip(points, points[1:]+points[:1])]
        area2 = sum(v[0] for v in cross)
        if area2 == 0:
            raise ValueError('Degenerate device footprint')
        return abs(area2), Fraction(sum(c*x for c,x,y in cross), 3*area2), Fraction(sum(c*y for c,x,y in cross), 3*area2)
    outer = moment(list(polygon.each_point_hull()))
    holes = [moment(list(polygon.each_point_hole(i))) for i in range(polygon.holes())]
    area2 = outer[0]-sum(h[0] for h in holes)
    if area2 <= 0:
        raise ValueError('Nonpositive physical body area')
    unit = Fraction(str(dbu))
    center = [(outer[0]*outer[i]-sum(h[0]*h[i] for h in holes))/area2*unit for i in (1,2)]
    return list(map(float, center)), float(Fraction(area2,2)*unit*unit)


def gds_device_geometries(gds, ext, *, top_cell=None):
    """Resolve every extraction locator in its matching physical recognition mask.

    BJT Magic locations can be well corners, so the recognition island is used
    to find the unique emitter. Thermal area and spatial center use the emitter.
    Model identity is from the same extraction, not inferred from dimensions.
    """
    import klayout.db as k
    from beyonddrc_stage2.physical_stress_probes import parse_magic_ext_device_coords
    from beyonddrc_stage2.runtime_helpers import resistor_bodies
    from beyonddrc_stage2.uncertainty_common import select_gds_top_cell
    layout = k.Layout(); layout.read(str(gds))
    top = select_gds_top_cell(layout, top_cell, error_msg='Unique flattened GDS top required')
    dbu = layout.dbu
    def mask(layer, datatype=20):
        return k.Region(top.begin_shapes_rec(layout.layer(layer,datatype))).merged()
    diff, poly, well = mask(65), mask(66), mask(64)
    masks = {'mos': diff & poly, 'mim1': mask(89,44), 'mim2': mask(97,44),
             'pnp_id': mask(82,44), 'npn_id': mask(82),
             'pnp_emitter': (diff & mask(94) & well & mask(82,44))-poly,
             'npn_emitter': (diff & mask(93,44) & mask(64,18) & mask(82))-poly}
    polygons = {name: list(region.each()) for name,region in masks.items()}
    resistors = resistor_bodies(gds, top_cell=top_cell)
    used = set(); output = []
    for locator in parse_magic_ext_device_coords(ext):
        kind, model = locator['kind'], locator['model']
        point = k.Point(round(locator['x_um']/dbu), round(locator['y_um']/dbu))
        if kind == 'res':
            pool = [(i,r['polygon']) for i,r in enumerate(resistors) if r['model'].casefold()==model.casefold()]
            label = 'res'
        elif kind == 'cap':
            labels = {'sky130_fd_pr__cap_mim_m3_1':'mim1', 'sky130_fd_pr__cap_mim_m3_2':'mim2'}
            if model not in labels:
                raise ValueError('Unsupported physical capacitor: '+model)
            label = labels[model]; pool = list(enumerate(polygons[label]))
        elif kind == 'bjt':
            polarity = 'pnp' if '__pnp_' in model else 'npn'
            label = polarity+'_id'; pool = list(enumerate(polygons[label]))
        else:
            label = 'mos'; pool = list(enumerate(polygons[label]))
        matches = [(i,p) for i,p in pool if p.inside(point)]
        if len(matches)!=1 or (label,matches[0][0]) in used:
            raise ValueError('Missing/ambiguous/reused '+model+' locator '+str([locator['x_um'],locator['y_um']]))
        index, polygon = matches[0]; used.add((label,index))
        recognition = polygon
        if kind == 'bjt':
            emitters = [p for p in polygons[polarity+'_emitter'] if (k.Region(p)-k.Region(recognition)).is_empty()]
            if len(emitters)!=1:
                raise ValueError('BJT recognition island lacks unique emitter')
            polygon = emitters[0]
            dimensions = re.search(r'_W(\d+p\d+)L(\d+p\d+)$', model, re.I)
            if not dimensions:
                raise ValueError('Unreviewed BJT emitter dimensions')
            expected = sorted(float(v.replace('p','.')) for v in dimensions.groups())
            actual = sorted([polygon.bbox().width()*dbu,polygon.bbox().height()*dbu])
            if any(abs(a-b)>dbu for a,b in zip(actual,expected)):
                raise ValueError('BJT model/emitter dimensions disagree')
        bbox = polygon.bbox(); center, area = polygon_centroid(polygon, dbu)
        output.append({**locator, 'polygon': polygon, 'dbu': dbu,
            'locator_bbox_um': locator['bbox_um'],
            'bbox_um': [v*dbu for v in (bbox.left,bbox.bottom,bbox.right,bbox.top)],
            'bbox_semantics': 'GDS physical channel, resistive body, plate or emitter',
            'center_um': center, 'area_um2': area,
            'association': 'exact extraction locator in recognition polygon; unique physical body'})
    expected = {('mos', i) for i in range(len(polygons['mos']))}
    expected |= {('res', i) for i in range(len(resistors))}
    for label in ('mim1', 'mim2', 'pnp_id', 'npn_id'):
        expected |= {(label, i) for i in range(len(polygons[label]))}
    if used != expected:
        raise ValueError('Extraction and GDS physical-body sets disagree')
    if not output:
        raise ValueError('No recognized extracted physical devices')
    return output


def bind_extraction(gds, rcx, ext, res_ext, evidence, *, top_cell=None):
    """Re-emit unmerged RC with exact locators from one proven extraction.

    Inputs must carry hashes from the same extraction receipt. A C-only .ext
    cannot be substituted for the requested RC extraction.
    """
    from beyonddrc_stage2.native_perturbation_adapter import digest, bind_devices
    from beyonddrc_stage2.external_probe_common import logical_lines, emit_bound_magic_pex, sha256
    paths = {'gds': Path(gds), 'rcx': Path(rcx), 'ext': Path(ext), 'res_ext': Path(res_ext)}
    for key, path in paths.items():
        if not path.is_file() or evidence.get(key+'_sha256') != digest(path):
            raise ValueError('Same-extraction source hash missing/mismatched: '+key)
    if paths['ext'].parent != paths['res_ext'].parent or paths['res_ext'].name != paths['ext'].stem+'.res.ext':
        raise ValueError('Native .ext and .res.ext must share their extraction stem')
    headers = [line for line in logical_lines(paths['rcx'].read_text()) if line.lower().startswith('.subckt ')]
    if len(headers)!=1:
        raise ValueError('Single flat RCX top required')
    header = headers[0]
    bodies = gds_device_geometries(gds, ext, top_cell=top_cell)
    def binder(tagged, records):
        emitted_headers = [line for line in logical_lines(tagged) if line.lower().startswith('.subckt ')]
        if len(emitted_headers)!=1 or set(emitted_headers[0].split()[2:]) != set(header.split()[2:]):
            raise ValueError('Coordinate emission changed native DUT ports')
        tagged = tagged.replace(emitted_headers[0], header, 1)
        tagged = re.sub(r'(?im)^\.ends(?:\s+\S+)?\s*$', '.ends '+header.split()[1], tagged)
        return bind_devices(tagged, records)
    emitted = emit_bound_magic_pex(paths['ext'].read_text(), bodies,
        res_ext_text=paths['res_ext'].read_text(), top_header=header, binder=binder)
    emitted['netlist'], emitted['bindings'], parity = preserve_l1_semantics(
        paths['rcx'].read_text(), emitted['netlist'], emitted['bindings'])
    emitted['l1_parity'] = parity
    emitted['netlist_sha256'] = sha256(emitted['netlist'].encode())
    emitted['source_hashes'] = {key+'_sha256': digest(path) for key,path in paths.items()}
    emitted['geometry_binding'] = 'exact Magic locator to GDS physical body; no nearest neighbor'
    return emitted


def _preserve_l1_semantics_core(baseline, emitted, bindings):
    """Migrate L1 annotations onto proven unmerged devices, keeping L1 wiring.

    Match complete electrical signatures, never order or nearest geometry.
    Equivalent parallel fingers may share an L1 body node and annotations;
    ambiguous distinct annotations/body networks are rejected. Non-device
    cards are retained from L1 after independent extracted R/C parity checks.
    """
    from collections import Counter, defaultdict
    from beyonddrc_stage2.external_probe_common import logical_lines, clean_l1_passives, spice_number
    from beyonddrc_stage2.native_perturbation_adapter import device_cards
    import math
    baseline, removed = clean_l1_passives(baseline)
    emitted, _ = clean_l1_passives(emitted)
    old_lines, new_lines = logical_lines(baseline), logical_lines(emitted)
    old, new = device_cards(baseline), device_cards(emitted)
    def header(lines):
        return next(line.lower().split()[2:] for line in lines if line.lower().startswith('.subckt '))
    if header(old_lines) != header(new_lines):
        raise ValueError('L1 parity: reordered or changed ports')
    taps = {}
    for line in old_lines:
        t = line.split()
        if t[0].casefold().startswith('r_sub_tap_'):
            if len(t) < 4 or t[1].casefold() in taps:
                raise ValueError('L1 parity: ambiguous substrate tap')
            taps[t[1].casefold()] = t[2].casefold()
    annotations = {'sa', 'sb', 'sca', 'scb', 'scc'}
    additive = {'ad', 'as', 'pd', 'ps'}
    def parts(card, restore_body=False):
        t = card['tokens']; mi = card['model_index']
        terminals = [v.casefold() for v in t[1:mi]]
        if restore_body and card['kind'] == 'mos' and terminals[3].endswith('__bint'):
            if terminals[3] not in taps:
                raise ValueError('L1 parity: body node lacks substrate tap provenance')
            terminals[3] = taps[terminals[3]]
        params = {k.casefold(): v for k,v in re.findall(r'(\w+)\s*=\s*([^\s]+)', ' '.join(t[mi+1:]))}
        def normalized(value):
            try: return spice_number(value)
            except ValueError: return value.casefold()
        core = tuple(sorted((k,normalized(v)) for k,v in params.items() if k not in annotations|additive|{'m'}))
        return (card['model'].casefold(), tuple(terminals), core), params
    old_groups = defaultdict(list); new_groups = defaultdict(list)
    # An unchanged instance is stronger evidence than a collapsed electrical
    # signature. Do not merge distinct physical bodies merely because their
    # extracted tap returns happen to reach the same rail.
    identities = old.keys() & new.keys()
    for name in identities:
        if parts(old[name], True)[0] != parts(new[name], True)[0]:
            raise ValueError('L1 parity: named device model/terminal/parameter drift')
    shared_bodies = {c['tokens'][4].casefold() for c in old.values() if c['kind']=='mos'} & {
        c['tokens'][4].casefold() for c in new.values() if c['kind']=='mos'}
    def group_key(name, card):
        signature = parts(card, True)[0]
        if name in identities:
            return (signature, 'instance', name)
        body = card['tokens'][4].casefold() if card['kind'] == 'mos' else None
        return (signature, 'body', body) if body in shared_bodies and body.endswith('__bint') else (signature,)
    for name, card in old.items(): old_groups[group_key(name, card)].append(name)
    for name, card in new.items(): new_groups[group_key(name, card)].append(name)
    if old_groups.keys() != new_groups.keys():
        raise ValueError('L1 parity: device model/terminal/parameter drift')
    replacements = {}; migrated = {}; mapping = {}
    for key, names in old_groups.items():
        candidates = new_groups[key]
        def sums(cards, selected):
            total = {k: 0. for k in additive|{'m'}}
            for name in selected:
                _, params = parts(cards[name]); m = spice_number(params.get('m', '1'))
                if m <= 0: raise ValueError('L1 parity: nonpositive multiplicity')
                total['m'] += m
                for p in additive: total[p] += m * spice_number(params.get(p, '0'))
            return total
        a, b = sums(old,names), sums(new,candidates)
        if any(not math.isclose(a[k],b[k],rel_tol=1e-9,abs_tol=1e-18) for k in a):
            raise ValueError('L1 parity: unmerge changed multiplicity or junction geometry')
        physical = {(tuple(sorted((k,v) for k,v in parts(old[n])[1].items() if k in annotations)),
                     old[n]['tokens'][4] if old[n]['kind']=='mos' else None) for n in names}
        if len(physical) != 1:
            raise ValueError('L1 parity: ambiguous physical annotations for equivalent devices')
        attrs, body = next(iter(physical))
        for name in candidates:
            card = new[name]; tokens = list(card['tokens'])
            # Preserve original instance names when the identity is one-to-one.
            target = names[0] if len(names)==len(candidates)==1 else name
            tokens[0] = old[target]['instance'] if target in old and len(names)==len(candidates)==1 else card['instance']
            if body is not None: tokens[4] = body
            line = ' '.join(tokens)
            line = re.sub(r'\s+(?:sa|sb|sca|scb|scc)\s*=\s*[^\s]+', '', line, flags=re.I)
            line += ''.join(' '+k+'='+v for k,v in attrs)
            replacements[name] = line
            if target in migrated: raise ValueError('L1 parity: instance rename collision')
            migrated[target] = {**bindings[name], 'l1_instances': names}
            mapping[target] = names
    def parasitics(lines, cards):
        rows = []
        for line in lines:
            t = line.split(); name = t[0].casefold()
            if name in cards or name.startswith(('r_sub_tap_', 'r_sub_mut_')): continue
            if name[0] in ('r','c'):
                rows.append((name[0],tuple(sorted(v.casefold() for v in t[1:3])),spice_number(t[3]),tuple(v.casefold() for v in t[4:])))
            elif not name.startswith(('.subckt','.ends')):
                rows.append(tuple(line.casefold().split()))
        return Counter(rows)
    if parasitics(old_lines,old) != parasitics(new_lines,new):
        raise ValueError('L1 parity: parasitic or non-device circuit drift')
    output = []
    pending_caps = []

    def _cap_sort_key(cap_line):
        toks = cap_line.split()
        if len(toks) >= 4:
            n1, n2 = toks[1].casefold(), toks[2].casefold()
            return (min(n1, n2), max(n1, n2), toks[3].casefold(), toks[0].casefold())
        return ('', '', '', cap_line.casefold())

    def _flush_caps():
        if pending_caps:
            output.extend(sorted(pending_caps, key=_cap_sort_key))
            pending_caps.clear()

    for line in old_lines:
        toks = line.split()
        name = toks[0].casefold()
        if name in old:
            continue
        if name.startswith('c') and len(toks) >= 4:
            # Canonicalize Magic's non-deterministic hash-table C* emission order without
            # renaming instances or altering any node/value, preserving L1 multiset parity
            # while eliminating run-to-run MNA node-table permutation drift (e.g. adb33 ranges).
            pending_caps.append(line)
            continue
        _flush_caps()
        if name == '.ends':
            output.extend(replacements.values())
        output.append(line)
    _flush_caps()
    return '\n'.join(output)+'\n', migrated, {
        'status':'verified', 'ports':'ordered_equal', 'devices':'electrically_equivalent_unmerge',
        'parasitics':'equal', 'physical_annotations':'migrated', 'device_map':mapping,
        'clamped_negative_caps':removed, 'substrate_tap_count':len(taps)}


def preserve_l1_semantics(baseline, emitted, bindings):
    """Preserve L1 semantics AND original L1 device line order while retaining canonical C* sorting.

    Guarantees identical SPICE card multiset (verified via Counter parity) and
    prevents ngspice matrix-reordering convergence sensitivity on extracted RCX netlists.
    """
    from collections import Counter, defaultdict
    from beyonddrc_stage2.external_probe_common import clean_l1_passives, logical_lines
    from beyonddrc_stage2.native_perturbation_adapter import device_cards

    netlist_orig, migrated, parity = _preserve_l1_semantics_core(baseline, emitted, bindings)

    orig_lines = netlist_orig.splitlines()
    device_map = parity['device_map']
    target_set = set(device_map.keys())
    target_line = {}
    for ln in orig_lines:
        toks = ln.split()
        if toks and toks[0].casefold() in target_set:
            key = toks[0].casefold()
            if key in target_line:
                raise ValueError(f'Duplicate target line in bound netlist: {key}')
            target_line[key] = ln
    if set(target_line.keys()) != target_set:
        raise ValueError('Failed to recover all target device lines from bound netlist')

    anchor_to_lines = defaultdict(list)
    for target, l1_names in device_map.items():
        anchor_to_lines[l1_names[0]].append(target_line[target])

    cleaned_base, _ = clean_l1_passives(baseline)
    old_lines = logical_lines(cleaned_base)
    old_cards = device_cards(cleaned_base)

    def _cap_sort_key(cap_line):
        toks = cap_line.split()
        if len(toks) >= 4:
            n1, n2 = toks[1].casefold(), toks[2].casefold()
            return (min(n1, n2), max(n1, n2), toks[3].casefold(), toks[0].casefold())
        return ('', '', '', cap_line.casefold())

    reordered = []
    pending_caps = []

    def _flush_caps():
        if pending_caps:
            reordered.extend(sorted(pending_caps, key=_cap_sort_key))
            pending_caps.clear()

    for ln in old_lines:
        toks = ln.split()
        name = toks[0].casefold()
        if name in old_cards:
            _flush_caps()
            reordered.extend(anchor_to_lines.get(name, ()))
            continue
        if name.startswith('c') and len(toks) >= 4:
            pending_caps.append(ln)
            continue
        _flush_caps()
        reordered.append(ln)
    _flush_caps()

    if Counter(reordered) != Counter(orig_lines):
        c_orig = Counter(orig_lines)
        c_new = Counter(reordered)
        raise ValueError(
            'Order-preserving reconstruction broke card multiset parity: '
            f'only_in_orig={list((c_orig - c_new).elements())[:5]}, '
            f'only_in_new={list((c_new - c_orig).elements())[:5]}'
        )

    reordered_text = '\n'.join(reordered) + '\n'
    parity_out = {**parity, 'line_order_preserved_from_l1': True, 'canonical_c_order_retained': True}
    return reordered_text, migrated, parity_out
