#!/usr/bin/env python3
"""7-layer 3D finite-volume DC substrate coupling operator for BeyondDRC Stage-2.

Not TCAD signoff: deep epi thickness, dnwell depth and boundary conditions are
explicit scenarios. PN junctions are insulating for this DC majority-carrier
model; minority diffusion and AC junction capacitance are outside its scope.
"""
from __future__ import annotations
import math
import numpy as np
try:
    from .uncertainty_common import raster
    from .postlayout_em_ir import SKY130_LICON_OHM
except ImportError:
    from uncertainty_common import raster
    from postlayout_em_ir import SKY130_LICON_OHM

# Read-only provenance: SKY130 substrate resistivity and layer geometry constants.
RSH_NWELL=1700.0
RSH_PWELL=3050.0
RSH_DNWELL=2200.0
DNWELL_Z_MIN_UM=1.1
DNWELL_Z_MAX_UM=3.0
DNWELL_THICKNESS_UM=DNWELL_Z_MAX_UM-DNWELL_Z_MIN_UM  # 1.9 um discrete DNW slab
RHO_DNWELL_OHM_UM=RSH_DNWELL*DNWELL_THICKNESS_UM     # 4180.0 Ohm*um -> exact 2200 Ohm/sq
# Polarity-specific licon-on-tap contact resistance from open_pdks sky130-extract.tech
# (single source of truth: beyonddrc_stage2/postlayout_em_ir.py SKY130_LICON_OHM).
LICON_CUT_SIDE_UM=0.17
R_TAP_NWELL_OHM=float(SKY130_LICON_OHM['ndiff'])  # 185.0 Ohm (n+ tap in N-Well)
R_TAP_PSUB_OHM=float(SKY130_LICON_OHM['pdiff'])   # 585.0 Ohm (p+ tap in P-Sub/P-Well)
SIDE_TO_EDGE={'W':'left','E':'right','S':'bottom','N':'top'}
THICKNESS_UM=300.0
RHO_RATIOS=(1.0,10.0,100.0)
SUBSTRATE_DC_MODEL_VERSION='bipolar_dnw2200_tap185_585_mesh0p5_v2'
DEFAULT_SUBSTRATE_PITCH_UM=0.5
PITCH_FALLBACK_LADDER_UM=(0.5,1.0,2.0)
LU_NODE_BUDGET=100000
MAX_MESH_NODES=1000000
ISOLATION_SCOPE=("DC majority-carrier model: reverse-biased PN-isolated well islands have zero DC "
                 "current transfer from psub injector; AC junction-capacitance coupling into "
                 "source-tied/floating wells is outside DC scope")


def _estimate_mesh_nodes(box, dbu, padding_um, pitch_um, n_z=7):
    """Exact 3D FVM node count matching _substrate_sweep origin/ceil discretization."""
    b0,b1,b2,b3=box.left*dbu,box.bottom*dbu,box.right*dbu,box.top*dbu
    ox=math.floor((b0-padding_um)/pitch_um)*pitch_um
    oy=math.floor((b1-padding_um)/pitch_um)*pitch_um
    nx=math.ceil((b2+padding_um-ox)/pitch_um)
    ny=math.ceil((b3+padding_um-oy)/pitch_um)
    return int(n_z*ny*nx)


def tap_contact_conductance(tap_area_um2, is_nwell):
    """Top-plane shunt conductance [S] for licon-on-tap using SKY130 polarity resistances.

    N-Well taps (n+ diffusion) use SKY130_LICON_OHM['ndiff'] = 185 Ohm per 0.17x0.17 um cut;
    P-Sub/P-Well taps (p+ diffusion) use SKY130_LICON_OHM['pdiff'] = 585 Ohm per 0.17x0.17 um cut.
    """
    area=np.asarray(tap_area_um2,float)
    nw=np.asarray(is_nwell,bool)
    if area.shape!=nw.shape or np.any(area<0) or not np.isfinite(area).all():
        raise ValueError('Nonnegative finite tap area and matching N-Well mask required')
    r_cut=np.where(nw,R_TAP_NWELL_OHM,R_TAP_PSUB_OHM)
    return area/(r_cut*LICON_CUT_SIDE_UM**2)


def bipolar_injection_scenarios(per_side, *, current_a=None, key_by='side'):
    """Expand single-polarity per-side DC FVM results into exact bipolar ±I scenarios.

    Because the linear DC finite-volume operator Y satisfies Y(-V) = -Y(V),
    V(-I) == -V(+I) with identical relative KCL residual and zero extra PDE solves.
    Positive keys ('+W'/'+'+edge) always represent +|I|; negative keys represent -|I|.
    """
    if key_by not in ('side', 'edge'):
        raise ValueError("key_by must be 'side' or 'edge'")
    if not per_side:
        raise ValueError('Nonempty per_side mapping required')
    out={}
    for side,row in per_side.items():
        if side not in SIDE_TO_EDGE:
            raise ValueError('Unknown substrate injection side: '+str(side))
        edge=SIDE_TO_EDGE[side]
        label=side if key_by=='side' else edge
        cur=row.get('injector_current_a',current_a)
        if cur is not None:
            cur=float(cur)
            if not math.isfinite(cur) or cur==0:
                raise ValueError('Finite nonzero injector current required')
        try:
            raw_body=[float(v) for v in row['body_v']]
        except (TypeError, ValueError) as exc:
            raise ValueError('Finite body voltages required for bipolar expansion: '+side) from exc
        if not all(math.isfinite(v) for v in raw_body):
            raise ValueError('Finite body voltages required for bipolar expansion: '+side)
        neg_raw_body=[0.0 if v==0.0 else -v for v in raw_body]
        if 'injector_v' in row:
            try:
                raw_inj=float(row['injector_v'])
            except (TypeError, ValueError) as exc:
                raise ValueError('Finite injector voltage required for bipolar expansion: '+side) from exc
        else:
            raw_inj=None
        if raw_inj is not None and not math.isfinite(raw_inj):
            raise ValueError('Finite injector voltage required for bipolar expansion: '+side)
        neg_raw_inj=None if raw_inj is None else (0.0 if raw_inj==0.0 else -raw_inj)
        solved_positive=True if cur is None else (cur>0)
        pos_body=raw_body if solved_positive else neg_raw_body
        neg_body=neg_raw_body if solved_positive else raw_body
        pos_inj=raw_inj if solved_positive else neg_raw_inj
        neg_inj=neg_raw_inj if solved_positive else raw_inj
        base_meta={k:v for k,v in row.items()
                   if k not in ('body_v','injector_v','polarity','injector_current_a',
                                'side','edge','signed_side','signed_edge','derived_by_linearity')}
        pos_entry={**base_meta,'body_v':pos_body,'side':side,'edge':edge,'polarity':'+',
                   'signed_side':'+'+side,'signed_edge':'+'+edge,
                   'derived_by_linearity':not solved_positive}
        neg_entry={**base_meta,'body_v':neg_body,'side':side,'edge':edge,'polarity':'-',
                   'signed_side':'-'+side,'signed_edge':'-'+edge,
                   'derived_by_linearity':solved_positive}
        if pos_inj is not None:
            pos_entry['injector_v']=pos_inj
            neg_entry['injector_v']=neg_inj
        if cur is not None:
            abs_cur=abs(cur)
            pos_entry['injector_current_a']=abs_cur
            neg_entry['injector_current_a']=-abs_cur
        out['+'+label]=pos_entry
        out['-'+label]=neg_entry
    return out


def finite_volume_admittance(rho, dx, dy, z_edges, *, material=None, tap_g=None):
    """Cell-centered FV of div(σ grad V)=−I using harmonic face conductance.

    rho: Ohm um, shape(z,y,x); widths: um. Top/sides no flux; bottom V=0.
    Different material signs have zero DC junction conductance. tap_g is a
    top-plane shunt conductance [S], from actual contacted, rail-connected taps.
    """
    from scipy.sparse import coo_matrix, diags
    rho=np.asarray(rho,float); z=np.asarray(z_edges,float); dz=np.diff(z)
    if rho.ndim!=3 or len(dz)!=rho.shape[0] or np.any(rho<=0) or not np.isfinite(rho).all() or min(dx,dy)<=0 or np.any(dz<=0):
        raise ValueError('Invalid finite-volume grid')
    ids=np.arange(rho.size).reshape(rho.shape); rr=[];cc=[];vv=[];diag=np.zeros(rho.size)
    mat=np.ones_like(rho) if material is None else np.asarray(material)
    if mat.shape!=rho.shape: raise ValueError('Material grid shape mismatch')
    for axis,step in ((2,dx),(1,dy),(0,None)):
        a=[slice(None)]*3;b=a.copy();a[axis]=slice(None,-1);b[axis]=slice(1,None);a=tuple(a);b=tuple(b)
        if axis==2:
            area=dz[:,None,None]*dy; resistance=(rho[a]+rho[b])*dx/2/area
        elif axis==1:
            area=dz[:,None,None]*dx; resistance=(rho[a]+rho[b])*dy/2/area
        else:
            resistance=(rho[a]*dz[:-1,None,None]+rho[b]*dz[1:,None,None])/2/(dx*dy)
        g=np.where(mat[a]==mat[b],1/resistance,0).ravel();u=ids[a].ravel();v=ids[b].ravel()
        np.add.at(diag,u,g);np.add.at(diag,v,g)
        rr.append(u);cc.append(v);vv.append(-g);rr.append(v);cc.append(u);vv.append(-g)
    diag[ids[-1].ravel()] += (dx*dy/(rho[-1]*dz[-1]/2)).ravel()
    if tap_g is not None:
        tg=np.asarray(tap_g,float)
        if tg.shape!=rho.shape[1:] or np.any(tg<0) or not np.isfinite(tg).all():raise ValueError('Invalid tap conductance')
        diag[ids[0].ravel()] += tg.ravel()
    r_arr=np.concatenate(rr) if rr else np.empty(0,dtype=int)
    c_arr=np.concatenate(cc) if cc else np.empty(0,dtype=int)
    v_arr=np.concatenate(vv) if vv else np.empty(0,dtype=float)
    y=coo_matrix((v_arr,(r_arr,c_arr)),shape=(rho.size,rho.size)).tocsc()+diags(diag,format='csc')
    return y


def solve_substrate(y, injector, victims, current_a=1e-6):
    """Solve Y V=I (one inverse column), not an unnecessary dense full inverse."""
    from scipy.sparse import diags
    from scipy.sparse.linalg import splu, cg
    from scipy.sparse.csgraph import connected_components
    if not math.isfinite(current_a): raise ValueError('Invalid injector current')
    rhs=np.zeros(y.shape[0]);rhs[injector]=current_a
    graph=y.copy();graph.setdiag(0);graph.eliminate_zeros()
    _,labels=connected_components(graph,directed=False)
    active=np.flatnonzero(labels==labels[injector])
    sub=y[active][:,active].tocsc()
    # Grounded components have a nonzero row sum. A truly floating current
    # injector is inconsistent and must not receive an arbitrary gauge fix.
    if not np.any(np.asarray(sub.sum(axis=1)).ravel()>1e-12*max(sub.diagonal())):
        raise ValueError('Injector component lacks a DC return')
    if len(active) < 100000:
        solved=splu(sub).solve(rhs[active])
    else:
        solved,info=cg(sub,rhs[active],M=diags(1/sub.diagonal()),rtol=1e-11,atol=0,maxiter=20000)
        if info:raise ValueError('Substrate CG did not converge: '+str(info))
    v=np.zeros(y.shape[0]);v[active]=solved
    residual=np.linalg.norm(y@v-rhs,np.inf)/max(abs(current_a),1e-30)
    if not np.isfinite(v).all() or residual>1e-7:raise ValueError('Substrate solve residual failed')
    return {'body_v':v[np.asarray(victims,int)].tolist(),'injector_v':float(v[injector]),
            'kcl_relative_residual':float(residual),'node_count':len(v),
            'solved_node_count':len(active),'isolated_component_count':len(set(labels))-1,
            'isolated_well_victims':[int(i) for i in victims if labels[i]!=labels[injector]],
            'isolation_scope':ISOLATION_SCOPE}


def _substrate_sweep(dbu,regions,grounded_contacts,channels,*,pitch_um=DEFAULT_SUBSTRATE_PITCH_UM,padding_um=10.0,
                    injector_distance_um=5.0,current_a=1e-6,ratios=RHO_RATIOS,
                    sides=('W', 'E', 'S', 'N'),
                    lu_node_budget=LU_NODE_BUDGET, max_nodes=MAX_MESH_NODES):
    """Four boundary midpoint injectors, one LU factorization per resistivity ratio.

    Area-fraction rasterization resolves small well/tap polygons on a coarse
    electrical mesh. Boundary material uses >50% occupancy; convergence must be
    checked separately, especially narrow wells/guard rings. Contacts are supplied
    as geometrically intersected licon∩tap, proven connected to a supply rail.
    """
    from scipy.sparse.linalg import splu, cg
    from scipy.sparse import diags
    from scipy.sparse.csgraph import connected_components
    sides = tuple(sides)
    if not sides or len(set(sides)) != len(sides) or set(sides) - {'W', 'E', 'S', 'N'}:
        raise ValueError('Require unique W/E/S/N injection sides')
    if not math.isfinite(current_a) or current_a == 0 or not 0 < injector_distance_um < padding_um:
        raise ValueError('Finite nonzero current and injector inside padding required')
    box=(regions['poly']|regions['diff']|regions['nwell']|regions['tap']).bbox()
    b=np.array([box.left,box.bottom,box.right,box.top])*dbu
    origin=[math.floor((b[0]-padding_um)/pitch_um)*pitch_um,math.floor((b[1]-padding_um)/pitch_um)*pitch_um]
    nx=math.ceil((b[2]+padding_um-origin[0])/pitch_um);ny=math.ceil((b[3]+padding_um-origin[1])/pitch_um)
    shape=(ny,nx)
    z=np.array([0,.75,1.1,3.,10.,30.,100.,300.]);dz=np.diff(z);zc=(z[:-1]+z[1:])/2
    dnw_layers=(zc>=DNWELL_Z_MIN_UM)&(zc<DNWELL_Z_MAX_UM)
    dnw_thickness_um=float(dz[dnw_layers].sum())
    rho_dnw_ohm_um=RSH_DNWELL*dnw_thickness_um
    total_nodes=len(zc)*ny*nx
    if max_nodes is not None:
        if isinstance(max_nodes,bool) or not math.isfinite(max_nodes) or max_nodes<=0:
            raise ValueError(f'Positive max_nodes required, got {max_nodes}')
    if max_nodes is not None and total_nodes>max_nodes:
        raise ValueError(f'Substrate mesh node count {total_nodes} exceeds bounded memory budget {max_nodes}')
    nw=raster(regions['nwell'],dbu,origin,pitch_um,shape)>.5
    dnw=raster(regions['dnwell'],dbu,origin,pitch_um,shape)>.5
    # Contact area, not number of polygons, controls shunting; guard rings need no recipe.
    tap_n=raster(grounded_contacts & regions['nwell'],dbu,origin,pitch_um,shape)*pitch_um**2
    tap_p=raster(grounded_contacts - regions['nwell'],dbu,origin,pitch_um,shape)*pitch_um**2
    tap_area=np.where(nw,tap_n,tap_p)
    g=tap_contact_conductance(tap_area,nw)
    def index(xy):
        ix=int((xy[0]-origin[0])/pitch_um);iy=int((xy[1]-origin[1])/pitch_um)
        if not 0<=ix<nx or not 0<=iy<ny:raise ValueError('Point outside substrate mesh')
        return iy*nx+ix
    midx, midy = (b[0]+b[2])/2, (b[1]+b[3])/2
    points = {'W': [b[0]-injector_distance_um, midy], 'E': [b[2]+injector_distance_um, midy],
              'S': [midx, b[1]-injector_distance_um], 'N': [midx, b[3]+injector_distance_um]}
    injectors = {side: index(points[side]) for side in sides}
    victims=[index(c['center_um']) for c in channels]
    for c,cell in zip(channels,victims):
        if bool(nw.ravel()[cell]) != ('pfet' in c['model']):
            raise ValueError('Coarse mesh changes device well identity; refine pitch: '+c['instance'])
    out=[]
    for ratio in ratios:
        if not math.isfinite(ratio) or ratio<=0:raise ValueError('Invalid resistivity ratio')
        rho=np.full((len(zc),ny,nx),RSH_PWELL*.75);material=np.ones_like(rho)
        rho[zc>=10]=RSH_PWELL*.75/ratio
        for iz,depth in enumerate(zc):
            if depth<1.1:rho[iz,nw]=RSH_NWELL*1.1;material[iz,nw]=-1
            if DNWELL_Z_MIN_UM<=depth<DNWELL_Z_MAX_UM:rho[iz,dnw]=rho_dnw_ohm_um;material[iz,dnw]=-1
        y=finite_volume_admittance(rho,pitch_um,pitch_um,z,material=material,tap_g=g)
        graph=y.copy();graph.setdiag(0);graph.eliminate_zeros()
        count,labels=connected_components(graph,directed=False)
        anchors=np.r_[np.flatnonzero(g.ravel()>0),np.arange(y.shape[0]-nx*ny,y.shape[0])]
        grounded=np.isin(labels,np.unique(labels[anchors]))
        if not all(grounded[i] for i in injectors.values()):
            raise ValueError('Current injection into a floating component has no DC solution')
        injector_labels=np.unique(labels[list(injectors.values())])
        coupled=np.isin(labels,injector_labels)
        active=np.flatnonzero(coupled)
        reduced=y[active][:,active].tocsc()
        isolated=np.flatnonzero(~coupled)
        isolated_victims=[c['instance'] for c,i in zip(channels,victims) if not coupled[i]]
        # Solve only externally excited components. Disconnected PN islands have
        # zero *incremental transfer* relative to their own circuit node, not an
        # asserted absolute ground potential. No artificial shunt is inserted.
        lu=splu(reduced) if len(active)<=lu_node_budget else None
        preconditioner=diags(1/reduced.diagonal()) if lu is None else None
        per_side = {}
        for side, injector in injectors.items():
            rhs = np.zeros(y.shape[0]); rhs[injector] = current_a
            if lu is not None:
                solved=lu.solve(rhs[active])
            else:
                solved,info=cg(reduced,rhs[active],M=preconditioner,rtol=1e-11,atol=0,maxiter=20000)
                if info: raise ValueError('Substrate CG did not converge: '+str(info))
            v=np.zeros(y.shape[0]);v[active]=solved
            residual = float(np.linalg.norm(y @ v - rhs, np.inf) / abs(current_a))
            if not np.isfinite(v).all() or residual > 1e-7:
                raise ValueError('Substrate solve residual failed: ' + side)
            per_side[side] = {'body_v': v[np.asarray(victims, int)].tolist(),
                              'injector_v': float(v[injector]), 'kcl_relative_residual': residual,
                              'injector_xy_um': points[side], 'injector_current_a': float(current_a),
                              'polarity': '+' if current_a > 0 else '-',
                              'side': side, 'edge': SIDE_TO_EDGE[side],
                              'node_count': len(v),
                              'solver':'sparse_lu' if lu is not None else 'jacobi_cg',
                              'isolated_component_count':len(set(labels[isolated])),
                              'isolated_node_count':len(isolated),
                              'isolated_well_victims':isolated_victims,
                              'isolation_scope':ISOLATION_SCOPE,
                              'solved_node_count':len(active)}
        per_signed_side = bipolar_injection_scenarios(per_side, current_a=current_a, key_by='side')
        per_signed_edge = bipolar_injection_scenarios(per_side, current_a=current_a, key_by='edge')
        worst = max(sides, key=lambda side: max((abs(v) for v in per_side[side]['body_v'] if v is not None), default=0))
        # Legacy scalar/vector keys describe ONE actual side, never a synthetic field.
        out.append({**per_side[worst], 'rho_epi_over_sub': ratio, 'per_side': per_side,
                    'per_signed_side': per_signed_side, 'per_signed_edge': per_signed_edge,
                    'requested_pitch_um': float(pitch_um), 'actual_pitch_um': float(pitch_um),
                    'mesh_nodes': int(total_nodes),
                    'max_mesh_nodes': int(max_nodes) if max_nodes is not None else None,
                    'pitch_fallback_applied': False,
                    'body_transfer_complete':True,
                    'worst_side': worst, 'worst_abs_body_v': max((abs(v) for v in per_side[worst]['body_v'] if v is not None), default=0)})
    result={'cases':out,'sides':list(sides),'instances':[c['instance'] for c in channels],
        'substrate_dc_model':SUBSTRATE_DC_MODEL_VERSION,
        'pitch_um':float(pitch_um),'requested_pitch_um':float(pitch_um),'actual_pitch_um':float(pitch_um),
        'mesh_nodes':int(total_nodes),'max_mesh_nodes':int(max_nodes) if max_nodes is not None else None,
        'pitch_fallback_applied':False,
        'z_edges_um':z.tolist(),'origin_um':origin,'shape_yx':shape,
        'tap_contact_area_um2':float(tap_area.sum()),
        'tap_licon_ohm':{'nwell':R_TAP_NWELL_OHM,'psub':R_TAP_PSUB_OHM,'cut_side_um':LICON_CUT_SIDE_UM},
        'injector_current_a':current_a,
        'injector_distance_um':injector_distance_um,'epi_depth_um':10.,'dnwell_depth_um':3.,
        'dnwell_thickness_um':dnw_thickness_um,'rho_dnwell_ohm_um':rho_dnw_ohm_um,
        'rho_epi_ohm_um':RSH_PWELL*.75,'boundary':'insulating top/sides; grounded backside; ideal supply tap returns',
        'scope':'DC majority-carrier conduction; PN junction insulating; no RF or minority transport',
        'calibration_status':'shallow_constants_from_PDK_deep_profile_scenario_only',
        'bipolar_injection': True,
        'polarities': ['+', '-'],
        'signed_sides': [f'{sign}{side}' for side in sides for sign in ('+', '-')],
        'signed_edges': [f'{sign}{SIDE_TO_EDGE[side]}' for side in sides for sign in ('+', '-')],
    }
    return result


def substrate_sweep(dbu,regions,grounded_contacts,channels,*,pitch_um=DEFAULT_SUBSTRATE_PITCH_UM,
                    lu_node_budget=LU_NODE_BUDGET,max_nodes=MAX_MESH_NODES,**kwargs):
    """Deterministic mesh selection, exact well identity, bounded-memory solver.

    Defaults to 0.5 um XY pitch with an explicit node-budget auto-fallback cascade
    (PITCH_FALLBACK_LADDER_UM = (0.5, 1.0, 2.0), then +max(0.5, pitch/4) steps) so
    mesh size stays within max_nodes. Identity failures or floating islands trigger
    refinement through finer ladder steps within max_nodes. Large refined meshes use
    bounded-memory iterative solver (Jacobi-CG for DC)
    above lu_node_budget. Every accepted solve verifies the full-system KCL residual.
    """
    sides=tuple(kwargs.get('sides',('W','E','S','N')))
    if not sides or len(set(sides))!=len(sides) or set(sides)-{'W','E','S','N'}:
        raise ValueError('Require unique W/E/S/N injection sides')
    if not math.isfinite(pitch_um) or pitch_um<=0:
        raise ValueError('Positive finite mesh pitch required')
    if max_nodes is not None:
        if isinstance(max_nodes,bool) or not math.isfinite(max_nodes) or max_nodes<=0:
            raise ValueError(f'Positive max_nodes required, got {max_nodes}')
    requested_pitch=float(pitch_um)
    box=(regions['poly']|regions['diff']|regions['nwell']|regions['tap']).bbox()
    pad=kwargs.get('padding_um',10.)
    attempts=[]
    start=requested_pitch
    if max_nodes is not None:
        est_nodes=_estimate_mesh_nodes(box,dbu,pad,start)
        if est_nodes>max_nodes:
            attempts.append({'pitch_um':start,'mesh_nodes':est_nodes,
                             'reason':f'Mesh node count {est_nodes} exceeds max_nodes {max_nodes}'})
            chosen=None
            for step in PITCH_FALLBACK_LADDER_UM:
                if step<=start:
                    continue
                est=_estimate_mesh_nodes(box,dbu,pad,step)
                if est<=max_nodes:
                    chosen=float(step)
                    break
                attempts.append({'pitch_um':float(step),'mesh_nodes':est,
                                 'reason':f'Mesh node count {est} exceeds max_nodes {max_nodes}'})
            if chosen is None:
                x0,x1=box.left*dbu-pad,box.right*dbu+pad
                y0,y1=box.bottom*dbu-pad,box.top*dbu+pad
                nx_min=2 if (x0<0<x1) else 1
                ny_min=2 if (y0<0<y1) else 1
                min_achievable=int(nx_min*ny_min*7)
                if min_achievable>max_nodes:
                    raise ValueError(
                        f'Mesh budget max_nodes={max_nodes} is smaller than minimum achievable mesh ({min_achievable} nodes)'
                    )
                plateau_bound_um=max(x1-x0,y1-y0,abs(x0),abs(x1),abs(y0),abs(y1))
                step=max(start,max(PITCH_FALLBACK_LADDER_UM))
                inc=max(.5,requested_pitch/4)
                prev_nodes=_estimate_mesh_nodes(box,dbu,pad,step)
                while prev_nodes>max_nodes:
                    next_step=round(step+inc,6)
                    next_nodes=_estimate_mesh_nodes(box,dbu,pad,next_step)
                    if next_nodes<=max_nodes:
                        step=next_step
                        prev_nodes=next_nodes
                        break
                    if next_step>plateau_bound_um and next_nodes>=prev_nodes:
                        raise ValueError(
                            f'Mesh budget max_nodes={max_nodes} is smaller than minimum achievable mesh ({next_nodes} nodes)'
                        )
                    step=next_step
                    prev_nodes=next_nodes
                chosen=float(step)
            start=chosen
    finer=[float(v) for v in reversed(PITCH_FALLBACK_LADDER_UM)
           if v<start and (max_nodes is None or _estimate_mesh_nodes(box,dbu,pad,v)<=max_nodes)]
    candidates=list(dict.fromkeys([start,*finer]))
    for pitch in candidates:
        try:
            data=_substrate_sweep(dbu,regions,grounded_contacts,channels,pitch_um=pitch,
                                  lu_node_budget=lu_node_budget,max_nodes=max_nodes,**kwargs)
            actual_pitch=float(data.get('pitch_um',pitch))
            mesh_nodes=int(data.get('mesh_nodes',_estimate_mesh_nodes(box,dbu,pad,actual_pitch)))
            fallback_applied=not math.isclose(actual_pitch,requested_pitch,rel_tol=1e-12,abs_tol=1e-12)
            provenance={
                'substrate_dc_model':SUBSTRATE_DC_MODEL_VERSION,
                'requested_pitch_um':requested_pitch,
                'actual_pitch_um':actual_pitch,
                'mesh_nodes':mesh_nodes,
                'max_mesh_nodes':int(max_nodes) if max_nodes is not None else None,
                'pitch_fallback_applied':fallback_applied,
            }
            data.update(provenance)
            for case in data.get('cases',()):
                if isinstance(case,dict):
                    case.update(provenance)
            data['mesh_selection']={**provenance,
                                    'fallback_ladder_um':list(PITCH_FALLBACK_LADDER_UM),
                                    'attempts':attempts,
                                    'well_identity_verified':True,'lu_node_budget':lu_node_budget,
                                    'max_nodes':max_nodes}
            return data
        except ValueError as exc:
            if not any(token in str(exc) for token in ('well identity','Floating mesh')):
                raise
            attempts.append({'pitch_um':pitch,'reason':str(exc)})
    raise ValueError('No identity-preserving substrate mesh: '+str(attempts))
