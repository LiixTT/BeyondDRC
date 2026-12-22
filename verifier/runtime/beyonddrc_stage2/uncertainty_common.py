"""Strict GDS-to-SPICE helpers for external uncertainty probes (no scoring imports)."""
from __future__ import annotations
import math
import re
from pathlib import Path
import numpy as np


def logical_lines(text):
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith('+'):
            if not out or out[-1].lstrip().startswith('*'):
                raise ValueError('Orphan continuation')
            out[-1] += ' ' + line.lstrip()[1:]
        else:
            out.append(line)
    return out


def mos_cards(text):
    """Only flat, single DUT subcircuit; never silently annotate PDK definitions."""
    scope = None
    found = {}
    subckts = 0
    for i, line in enumerate(logical_lines(text)):
        t = line.split()
        if not t or t[0].startswith('*'):
            continue
        if t[0].lower() == '.subckt':
            scope = t[1]; subckts += 1
        elif t[0].lower() == '.ends':
            scope = None
        elif scope and t[0][0].lower() in ('x', 'm') and len(t) > 5:
            if t[0][0].lower() == 'm' or re.search(r'(nfet|pfet|nmos|pmos)', t[5], re.I):
                if t[0].lower() in found:
                    raise ValueError('Duplicate device identifier')
                found[t[0].lower()] = {'instance': t[0], 'line': i, 'tokens': t,
                                         'model': t[5], 'nodes': t[1:5]}
    if subckts != 1 or not found:
        raise ValueError('Expected one flat DUT subcircuit containing MOS devices')
    return found


def annotate_mos(text, values, mode='gate'):
    """Series sources preserve each original body/gate net, even nonzero supply nets.

    Positive gate mode value implements positive effective threshold shift: V(old,new)>0.
    Positive body mode implements V(new,old)>0. No shared body node is globally replaced.
    dtemp on X is deliberately rejected: wrapper capability must first be verified.
    """
    if mode not in ('gate', 'body', 'dtemp'):
        raise ValueError('Unknown annotation mode')
    cards = mos_cards(text)
    vals = {k.lower(): float(v) for k, v in values.items()}
    if len(vals) != len(values) or not set(vals) <= set(cards):
        raise ValueError('Unknown or duplicate instance in annotation')
    if not all(math.isfinite(v) for v in vals.values()):
        raise ValueError('Nonfinite perturbation')
    if re.search(r'\bl2_'+mode+'_', text, re.I):
        raise ValueError('Already annotated or reserved name collision')
    lines = logical_lines(text)
    for name, value in vals.items():
        card = cards[name]; t = list(card['tokens'])
        if mode == 'dtemp':
            if t[0][0].lower() != 'm':
                raise ValueError('Subcircuit dtemp is not automatically forwarded to BSIM')
            if re.search(r'\b(?:temp|dtemp)\s*=', lines[card['line']], re.I):
                raise ValueError('Existing device temperature')
            t.append(f'dtemp={value:.17g}')
            lines[card['line']] = ' '.join(t)
        else:
            idx = 2 if mode == 'gate' else 4
            old = t[idx]; node = f'l2_{mode}_{name}'; t[idx] = node
            ends = (old, node) if mode == 'gate' else (node, old)
            lines[card['line']] = ' '.join(t) + f'\nV{node} {ends[0]} {ends[1]} {value:.17g}'
    return '\n'.join(lines) + '\n'


def contract_top_cell(task) -> str | None:
    """Return explicit `physical.top_cell` from `task/tests/contract.json` if present."""
    if task is None:
        return None
    import json
    cpath = Path(task) / 'tests' / 'contract.json'
    if not cpath.is_file():
        return None
    try:
        data = json.loads(cpath.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    top = (data.get('physical') or {}).get('top_cell') if isinstance(data, dict) else None
    if isinstance(top, str) and top.strip():
        return top.strip()
    return None


def select_gds_top_cell(layout, top_cell=None, *, error_msg='Select an explicit, valid GDS top cell'):
    """Resolve explicit `top_cell` if provided, else require a unique GDS top cell."""
    tops = list(layout.top_cells())
    cell = layout.cell(top_cell) if top_cell else (tops[0] if len(tops) == 1 else None)
    if cell is None:
        raise ValueError(error_msg)
    return cell


def load_regions(gds, top=None):
    import klayout.db as k
    layout = k.Layout(); layout.read(str(gds))
    cell = select_gds_top_cell(layout, top, error_msg='Select an explicit, valid GDS top cell')
    masks = {'poly': (66, 20), 'diff': (65, 20), 'tap': (65, 44),
             'res_poly': (66, 13), 'nwell': (64, 20), 'dnwell': (64, 18),
             'isosub': (81, 53), 'licon': (66, 44)}
    regions = {
        n: k.Region(list(k.Region(cell.begin_shapes_rec(layout.layer(*ld))).merged().each()))
        for n, ld in masks.items()
    }
    return layout.dbu, regions


def bind_channels(dbu, regions, text, locators):
    """Unique containment of Magic's exact emitted x/y locator in poly∩diff.

    Locators are NOT channel centers. Refuse missing, ambiguous or repeated channels;
    no positional zipping, nearest-neighbor guesses, or claimed complete mapping on failure.
    """
    import klayout.db as k
    cards = mos_cards(text); channels = list((regions['poly'] & regions['diff']).merged().each())
    locators = {n.lower(): xy for n, xy in locators.items()}
    used = set(); out = []
    for name, card in cards.items():
        if name not in locators:
            raise ValueError('Missing exact Magic locator: ' + name)
        x, y = locators[name]
        point = k.Point(round(x / dbu), round(y / dbu))
        matches = [j for j, p in enumerate(channels) if p.inside(point)]
        if len(matches) != 1 or matches[0] in used:
            raise ValueError(f'Channel mapping not bijective for {name}: {matches}')
        j = matches[0]; used.add(j); p = channels[j]; b = p.bbox()
        box = [b.left*dbu, b.bottom*dbu, b.right*dbu, b.top*dbu]
        out.append(dict(card, polygon=p, bbox_um=box, area_um2=p.area()*dbu**2,
                        center_um=[(box[0]+box[2])/2, (box[1]+box[3])/2]))
    if len(used) != len(channels):
        raise ValueError('GDS contains unbound channel polygons')
    return out


def raster(region, dbu, origin, pitch, shape):
    import klayout.db as k
    step = round(pitch/dbu)
    if step <= 0 or abs(step*dbu-pitch) > 1e-9:
        raise ValueError('Pitch must be an integer number of database units')
    x, y = [round(v/dbu) for v in origin]
    ny, nx = shape
    return np.asarray(region.merged().rasterize(k.Point(x,y), k.Vector(step,step), nx,ny), dtype=float)/(step*step)


def instrument_resistor_power(text):
    """Zero-volt ammeters on explicit extracted resistor subcircuits.

    Returns current-source names and original terminal pairs. Their DC I*V is
    two-terminal dissipated power (I²R at that operating point). For three-pin
    PDK resistors this excludes substrate leakage power; no guessed I is used.
    """
    lines=logical_lines(text);records=[]
    if re.search(r'\bl2_res_',text,re.I):raise ValueError('Existing resistor instrumentation')
    for i,line in enumerate(lines):
        t=line.split()
        if not t or not t[0].lower().startswith('x'):continue
        models=[j for j,x in enumerate(t) if '__res_' in x]
        if not models:continue
        if len(models)!=1 or models[0] not in (3,4):raise ValueError('Unsupported resistor card')
        name=t[0];original=t[1];node='l2_res_'+name.lower();source='V'+node
        t[1]=node;lines[i]=' '.join(t)+f'\n{source} {original} {node} 0'
        records.append({'instance':name,'voltage_source':source,'nodes':[original,t[2]],'model':t[models[0]]})
    return '\n'.join(lines)+'\n',records


def bsim_terminal_bias(model, vds, vgs, vbs):
    """ngspice BSIM reports type-normalized voltages; restore PMOS terminal signs."""
    polarity=-1 if re.search(r'pfet|pmos',model,re.I) else 1
    values=[float(vds),float(vgs),float(vbs)]
    if not all(math.isfinite(v) for v in values):raise ValueError('Nonfinite OP bias')
    return dict(zip(('vds','vgs','vbs'),[polarity*v for v in values]))
