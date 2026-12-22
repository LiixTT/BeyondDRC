"""External inverse-square WPE geometry and circuit sensitivity.

BSIM4's documented single straight edge is Phi=1/[SC*(SC+W)].
The four-direction integral below is an explicit Manhattan-polygon definition,
NOT a foundry-validated general 2D BSIM4 extraction rule. Units: um^-2.
Each direction integrates 1/d^2 across the channel area against the nearest true
boundary along that axis ray (projected-edge area average), so straight uniform
well edges match exact BSIM4 SCA while localized concave notches or partial
external edges scale proportionally with their projected span rather than
amplifying across the full channel. The worst-case nearest-edge proxy is kept as
diagnostic metadata (`phi_nearest_edge_um_minus2`).
Corner terms in PSP Appendix B.2 are not included.
Source: https://www.cea.fr/cea-tech/leti/pspsupport/Documents/Level%20103_8_1/psp103p8_summary.pdf
No SKY130 WPE coefficient is assumed. TSMC scaling is conditional/user supplied.
"""
from __future__ import annotations
from bisect import bisect_left, bisect_right
import math
from pathlib import Path
try:
    from .external_probe_common import central_difference, inject_gate_offsets, sha256
except ImportError:
    from external_probe_common import central_difference, inject_gate_offsets, sha256

SCHEMA = 'external_wpe.v1'
GEOMETRY_MODEL = 'four_direction_projected_edge_area_average_v2'
GEOMETRY_DEFINITION = '4-direction projected-edge area-averaged true-polygon well-edge BSIM4 SCA integral (not full commercial 2D concave-corner integral)'


def single_edge_phi(distance_um: float, width_um: float) -> float:
    if not all(math.isfinite(v) and v > 0 for v in (distance_um,width_um)):
        raise ValueError('Positive edge clearance and channel width required')
    return 1/(distance_um*(distance_um+width_um))


def polygon_phi(channel_bbox: list[float], loops: list[list[tuple[float,float]]]) -> dict:
    """Compute 4-direction projected-edge area-averaged BSIM4 SCA integral.

    Partition at every polygon vertex crossing the rectangular channel. In each
    strip each ray's first true boundary is fixed. Integrate 1/d^2 over the
    channel area (equivalent to the area-weighted strip average of
    1/[d_k*(d_k+span_k)]) without clipping, and also retain the worst-case
    nearest-edge clearance sum as diagnostic `phi_nearest_edge_um_minus2`.
    Supports concavities and holes, rejects non-Manhattan or non-enclosed channels.
    Translation, rotation, scaling and collinear edge splitting are invariant.
    """
    x0,y0,x1,y1 = channel_bbox
    if not all(math.isfinite(v) for v in channel_bbox) or x0 >= x1 or y0 >= y1:
        raise ValueError('Invalid channel rectangle')
    v_edges = []
    h_edges = []
    xs, ys = {x0,x1}, {y0,y1}
    for loop in loops:
        if len(loop) < 4:
            raise ValueError('Invalid polygon ring')
        for a,b in zip(loop,loop[1:]+loop[:1]):
            if not all(math.isfinite(v) for v in (*a,*b)) or (a[0] != b[0] and a[1] != b[1]):
                raise ValueError('Manhattan polygon required')
            if a == b:
                continue
            if a[0] == b[0]:
                ylo, yhi = (a[1], b[1]) if a[1] < b[1] else (b[1], a[1])
                v_edges.append((a[0], ylo, yhi))
            else:
                xlo, xhi = (a[0], b[0]) if a[0] < b[0] else (b[0], a[0])
                h_edges.append((a[1], xlo, xhi))
            if x0 < a[0] < x1: xs.add(a[0])
            if y0 < a[1] < y1: ys.add(a[1])
    sorted_xs = sorted(xs)
    sorted_ys = sorted(ys)
    x_strips = list(zip(sorted_xs, sorted_xs[1:]))
    y_strips = list(zip(sorted_ys, sorted_ys[1:]))
    # Precompute per-strip edge crossings once outside the X x Y Cartesian loop.
    vert_by_y = [sorted(ex for ex, ylo, yhi in v_edges if ylo < (c + d) / 2 < yhi) for c, d in y_strips]
    horiz_by_x = [sorted(ey for ey, xlo, xhi in h_edges if xlo < (a + b) / 2 < xhi) for a, b in x_strips]
    distances = [math.inf]*4
    for (a, b), horizontal in zip(x_strips, horiz_by_x):
        x = (a + b) / 2
        for (c, d), vertical in zip(y_strips, vert_by_y):
            y = (c + d) / 2
            ix_l = bisect_left(vertical, x)
            iy_l = bisect_left(horizontal, y)
            if ix_l % 2 != 1 or iy_l % 2 != 1:
                raise ValueError('Channel outside well or inside hole')
            ix_r = bisect_right(vertical, x)
            iy_r = bisect_right(horizontal, y)
            if ix_r >= len(vertical) or iy_r >= len(horizontal):
                raise ValueError('Channel touches/crosses well boundary')
            left = vertical[ix_l - 1]; right = vertical[ix_r]
            low = horizontal[iy_l - 1]; high = horizontal[iy_r]
            clearances=[a-left,right-b,c-low,high-d]
            if min(clearances) <= 0:
                raise ValueError('Channel touches/crosses well boundary')
            distances=[min(old,new) for old,new in zip(distances,clearances)]
    wx_span = x1 - x0
    wy_span = y1 - y0
    x_mid = (x0 + x1) / 2
    y_mid = (y0 + y1) / 2
    dir_parts = [[], [], [], []]
    for (c, d), vertical in zip(y_strips, vert_by_y):
        ix_l = bisect_left(vertical, x_mid)
        ix_r = bisect_right(vertical, x_mid)
        left = vertical[ix_l - 1]; right = vertical[ix_r]
        weight = (d - c) / wy_span
        dir_parts[0].append(weight * single_edge_phi(x0 - left, wx_span))
        dir_parts[1].append(weight * single_edge_phi(right - x1, wx_span))
    for (a, b), horizontal in zip(x_strips, horiz_by_x):
        iy_l = bisect_left(horizontal, y_mid)
        iy_r = bisect_right(horizontal, y_mid)
        low = horizontal[iy_l - 1]; high = horizontal[iy_r]
        weight = (b - a) / wx_span
        dir_parts[2].append(weight * single_edge_phi(y0 - low, wy_span))
        dir_parts[3].append(weight * single_edge_phi(high - y1, wy_span))
    spans=[wx_span,wx_span,wy_span,wy_span];directions=['-x','+x','-y','+y']
    area_avg_terms=[math.fsum(parts) for parts in dir_parts]
    phi_area_avg=math.fsum(area_avg_terms)
    nearest_terms=[single_edge_phi(d,span) for d,span in zip(distances,spans)]
    phi_nearest_edge=math.fsum(nearest_terms)
    nearest=min(range(4),key=lambda i:distances[i])
    return dict(phi_um_minus2=phi_area_avg,
                phi_projected_edge_area_average_um_minus2=phi_area_avg,
                phi_nearest_edge_um_minus2=phi_nearest_edge,
                minimum_axis_clearance_um=distances[nearest],
                sc_min=distances[nearest],Phi_nearest=nearest_terms[nearest],nearest_direction=directions[nearest],
                nearest_tie_break='-x,+x,-y,+y',distance_unit='um',phi_unit='um^-2',
                directions={n:dict(distance_um=d,span_um=span,phi_um_minus2=phi_avg,
                                   phi_nearest_edge_um_minus2=phi_near)
                            for n,d,span,phi_avg,phi_near in zip(directions,distances,spans,area_avg_terms,nearest_terms)},
                geometry_model=GEOMETRY_MODEL,definition=GEOMETRY_DEFINITION,exact_bsim4_general_2d=False,
                corner_terms_included=False)


def external_polygon_phi(channel_bbox, nwell_loops):
    """NMOS outside N-Well: projected-edge area-averaged exterior well-edge integral.

    Partition the channel at polygon vertices so partial side coverage scales
    proportionally with projected span. Open rays contribute zero. Also retains
    the worst-case nearest-edge clearance sum as `phi_nearest_edge_um_minus2`.
    Not active SKY130 SCB/SCC/ku0we physics. Holes are supported.
    """
    x0,y0,x1,y1 = channel_bbox
    if not all(math.isfinite(v) for v in channel_bbox) or x0 >= x1 or y0 >= y1:
        raise ValueError('Invalid channel rectangle')
    v_edges=[]; h_edges=[]; xs={x0,x1}; ys={y0,y1}
    for loop in nwell_loops:
        if len(loop)<4: raise ValueError('Invalid polygon ring')
        for a,b in zip(loop,loop[1:]+loop[:1]):
            if not all(math.isfinite(v) for v in (*a,*b)) or (a[0]!=b[0] and a[1]!=b[1]):
                raise ValueError('Manhattan polygon required')
            if a==b: continue
            if (max(a[0],b[0])>=x0 and min(a[0],b[0])<=x1 and
                max(a[1],b[1])>=y0 and min(a[1],b[1])<=y1):
                raise ValueError('Channel touches/crosses N-Well boundary')
            if a[0]==b[0]:
                ylo,yhi=(a[1],b[1]) if a[1]<b[1] else (b[1],a[1])
                v_edges.append((a[0],ylo,yhi))
            else:
                xlo,xhi=(a[0],b[0]) if a[0]<b[0] else (b[0],a[0])
                h_edges.append((a[1],xlo,xhi))
            if x0<a[0]<x1: xs.add(a[0])
            if y0<a[1]<y1: ys.add(a[1])
    sorted_xs=sorted(xs)
    sorted_ys=sorted(ys)
    x_strips=list(zip(sorted_xs,sorted_xs[1:]))
    y_strips=list(zip(sorted_ys,sorted_ys[1:]))
    vert_by_y=[sorted(ex for ex,ylo,yhi in v_edges if ylo<(c+d)/2<yhi) for c,d in y_strips]
    horiz_by_x=[sorted(ey for ey,xlo,xhi in h_edges if xlo<(a+b)/2<xhi) for a,b in x_strips]
    # Precompute exterior ray clearances per strip once.
    x_clear_by_y=[]
    for vertical in vert_by_y:
        il=bisect_left(vertical,x0)
        ir=bisect_right(vertical,x1)
        x_clear_by_y.append((x0-vertical[il-1] if il>0 else math.inf,
                             vertical[ir]-x1 if ir<len(vertical) else math.inf))
    y_clear_by_x=[]
    for horizontal in horiz_by_x:
        il=bisect_left(horizontal,y0)
        ir=bisect_right(horizontal,y1)
        y_clear_by_x.append((y0-horizontal[il-1] if il>0 else math.inf,
                             horizontal[ir]-y1 if ir<len(horizontal) else math.inf))
    distances=[math.inf]*4
    for (a,b),horizontal,(d_my,d_py) in zip(x_strips,horiz_by_x,y_clear_by_x):
        x=(a+b)/2
        if d_my<distances[2]: distances[2]=d_my
        if d_py<distances[3]: distances[3]=d_py
        for (c,d),vertical,(d_mx,d_px) in zip(y_strips,vert_by_y,x_clear_by_y):
            y=(c+d)/2
            if bisect_left(vertical,x)%2 or bisect_left(horizontal,y)%2:
                raise ValueError('NMOS channel inside N-Well')
            if d_mx<distances[0]: distances[0]=d_mx
            if d_px<distances[1]: distances[1]=d_px
    wx_span=x1-x0; wy_span=y1-y0
    dir_parts=[[],[],[],[]]
    for (c,d),(d_mx,d_px) in zip(y_strips,x_clear_by_y):
        weight=(d-c)/wy_span
        if math.isfinite(d_mx): dir_parts[0].append(weight*single_edge_phi(d_mx,wx_span))
        if math.isfinite(d_px): dir_parts[1].append(weight*single_edge_phi(d_px,wx_span))
    for (a,b),(d_my,d_py) in zip(x_strips,y_clear_by_x):
        weight=(b-a)/wx_span
        if math.isfinite(d_my): dir_parts[2].append(weight*single_edge_phi(d_my,wy_span))
        if math.isfinite(d_py): dir_parts[3].append(weight*single_edge_phi(d_py,wy_span))
    spans=[wx_span,wx_span,wy_span,wy_span]; names=['-x','+x','-y','+y']
    area_avg_terms=[math.fsum(parts) for parts in dir_parts]
    phi_area_avg=math.fsum(area_avg_terms)
    nearest_terms=[single_edge_phi(d,w) if math.isfinite(d) else 0. for d,w in zip(distances,spans)]
    phi_nearest_edge=math.fsum(nearest_terms)
    nearest=min(range(4),key=lambda i:distances[i]); clearance=distances[nearest]
    return {'phi_um_minus2':phi_area_avg,
            'phi_projected_edge_area_average_um_minus2':phi_area_avg,
            'phi_nearest_edge_um_minus2':phi_nearest_edge,
            'minimum_axis_clearance_um':clearance if math.isfinite(clearance) else None,
            'sc_min':clearance if math.isfinite(clearance) else None, 'Phi_nearest':nearest_terms[nearest],
            'nearest_direction':names[nearest] if math.isfinite(clearance) else None,
            'directions':{n:{'distance_um':d if math.isfinite(d) else None,'span_um':w,
                             'phi_um_minus2':v_avg,'phi_nearest_edge_um_minus2':v_near}
                          for n,d,w,v_avg,v_near in zip(names,distances,spans,area_avg_terms,nearest_terms)},
            'geometry_model':GEOMETRY_MODEL, 'well_relation':'outside',
            'definition':GEOMETRY_DEFINITION, 'exact_bsim4_general_2d':False,
            'corner_terms_included':False,'distance_unit':'um','phi_unit':'um^-2'}


def gds_channels(gds_path: str | Path, *, top: str | None = None) -> dict:
    import klayout.db as kdb
    layout=kdb.Layout(); layout.read(str(gds_path))
    tops=list(layout.top_cells())
    cell=layout.cell(top) if top else (tops[0] if len(tops)==1 else None)
    if cell is None: raise ValueError('Specify unique GDS top')
    dbu=layout.dbu
    def region(layer):return kdb.Region(cell.begin_shapes_rec(layout.layer(*layer))).merged()
    well=region((64,20)); channels=region((65,20)) & region((66,20))
    # Reject partially enclosed channels instead of clipping them into apparent PMOS.
    pm=channels & well
    if not ((channels.interacting(well))-well).is_empty():
        raise ValueError('Channel straddles well boundary')
    records=[]
    all_loops=[]
    well_entries=[]
    for w in well.each_merged():
        loops=[[(p.x*dbu,p.y*dbu) for p in w.each_point_hull()]]
        loops.extend([[(p.x*dbu,p.y*dbu) for p in w.each_point_hole(i)] for i in range(w.holes())])
        all_loops.extend(loops)
        well_entries.append((w.bbox(),kdb.Region(w),loops))
    for polygon in channels.each_merged():
        box=polygon.bbox()
        if polygon.area()!=box.area():raise ValueError('Nonrectangular channel requires explicit integration')
        poly_reg=kdb.Region(polygon)
        owners=[loops for wb,wreg,loops in well_entries
                if wb.left<=box.left and wb.right>=box.right and wb.bottom<=box.bottom and wb.top>=box.top
                and (poly_reg-wreg).is_empty()]
        bbox=[box.left*dbu,box.bottom*dbu,box.right*dbu,box.top*dbu]
        if not owners:
            records.append(dict(bbox_um=bbox,polarity='nmos',**external_polygon_phi(bbox,all_loops)))
            continue
        if len(owners)!=1:raise ValueError('Ambiguous owning well')
        records.append(dict(bbox_um=bbox,polarity='pmos',well_relation='inside',**polygon_phi(bbox,owners[0])))
    return dict(schema=SCHEMA,top=cell.name,gds_sha256=sha256(Path(gds_path).read_bytes()),channels=records)


def bind_channels(channels: list[dict], bindings: dict) -> dict[str,float]:
    out={}; used=set()
    for name,r in bindings.items():
        model=r['model'].lower()
        if not any(token in model for token in ('pfet','nfet','pmos','nmos')):continue
        polarity='pmos' if 'pfet' in model or 'pmos' in model else 'nmos'
        x,y=r['emitted_xy_um']; matches=[]
        tol=r.get('unit_um',1e-7)*.1
        for i,c in enumerate(channels):
            if c.get('polarity',polarity)!=polarity:continue
            b=c['bbox_um']
            if b[0]-tol<=x<=b[2]+tol and b[1]-tol<=y<=b[3]+tol:matches.append(i)
        if len(matches)!=1 or matches[0] in used:raise ValueError('Ambiguous or reused MOS channel')
        i=matches[0];used.add(i)
        row=channels[i]
        phi_avg=row.get('phi_projected_edge_area_average_um_minus2')
        out[name]=row['phi_um_minus2'] if phi_avg is None else phi_avg
    if len(used)!=len(channels):raise ValueError('Incomplete MOS channel coverage')
    return out


def measure_wpe(text: str, phi: dict[str,float], evaluate, *, max_gate_step_v=1e-4,
                conditional_theta_mv_um2: float | None=None) -> dict:
    if not phi or not all(math.isfinite(v) and v>=0 for v in phi.values()):raise ValueError('Nonnegative MOS factors required')
    if not math.isfinite(max_gate_step_v) or max_gate_step_v<=0:raise ValueError('Positive numerical step required')
    baseline=float(evaluate(text));zero=float(evaluate(inject_gate_offsets(text,{n:0. for n in phi})))
    if not all(math.isfinite(v) for v in (baseline,zero)) or abs(baseline-zero)>1e-7:
        return dict(status='failed_zero_identity',S_WPE=None,baseline=baseline,instrumented_zero=zero)
    if max(phi.values()) == 0:
        return dict(status='measured', S_WPE=0., derivative=0., reason='All external N-Well rays open',
                    baseline=baseline, instrumented_zero=zero)
    h=max_gate_step_v/max(phi.values())
    result=central_difference(lambda eps:evaluate(inject_gate_offsets(text,{n:eps*v for n,v in phi.items()})),h)
    result.update(schema=SCHEMA,geometry_model=GEOMETRY_MODEL,definition=GEOMETRY_DEFINITION, S_WPE=abs(result['derivative']) if result['derivative'] is not None else None,
                  coefficient_unit='V*um^2',sensitivity_unit='observable/(V*um^2)',
                  interpretation='Gate-offset surrogate; first-order numerical derivative; not SKY130 WPE signoff')
    if conditional_theta_mv_um2 is not None:
        if not math.isfinite(conditional_theta_mv_um2) or conditional_theta_mv_um2<0:raise ValueError('Invalid theta')
        result['cross_foundry_reference']=dict(foundry='TSMC 180nm (user-supplied conditional coefficient)',
            theta_mv_um2=conditional_theta_mv_um2, independently_validated_here=False,
            observable_shift=abs(result['derivative'])*conditional_theta_mv_um2/1000 if result['derivative'] is not None else None,
            transfers_to_sky130=False)
    return result


def main(argv=None):
    """Geometry CLI; optional SPICE sensitivity uses an explicit bias/observable."""
    import argparse,json
    try:
        from .external_probe_common import NgspiceOpEvaluator
    except ImportError:
        from external_probe_common import NgspiceOpEvaluator
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--gds',required=True);ap.add_argument('--top');ap.add_argument('--bindings')
    ap.add_argument('--pex');ap.add_argument('--bias-deck');ap.add_argument('--observable')
    ap.add_argument('--conditional-theta-mv-um2',type=float)
    args=ap.parse_args(argv);out=gds_channels(args.gds,top=args.top)
    if any((args.pex,args.bias_deck,args.observable,args.bindings)):
        if not all((args.pex,args.bias_deck,args.observable,args.bindings)):ap.error('Sensitivity requires --pex, --bias-deck, --observable and --bindings')
        phi=bind_channels(out['channels'],json.loads(Path(args.bindings).read_text()))
        if not phi:out['sensitivity']=dict(status='not_applicable',reason='No MOS channels')
        else:
            evaluator=NgspiceOpEvaluator(Path(args.bias_deck).read_text(),args.observable)
            out['sensitivity']=measure_wpe(Path(args.pex).read_text(),phi,evaluator,conditional_theta_mv_um2=args.conditional_theta_mv_um2)
            out['simulation_receipts']=evaluator.receipts
    print(json.dumps(out,indent=2,allow_nan=False))

if __name__=='__main__':main()
