"""Complete original native schedule, observed port currents and physical EM."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
import math
from pathlib import Path
import re
import threading
import zlib

_LOCK_INIT = threading.Lock()


def _obj_lock(mapping: dict) -> threading.RLock:
    lock = mapping.get('_lock')
    if lock is None:
        with _LOCK_INIT:
            lock = mapping.get('_lock')
            if lock is None:
                lock = threading.RLock()
                mapping['_lock'] = lock
    return lock


def _resolve_slot_pool(slot_pool=None):
    """Return explicit slot_pool or the active sim_slot_scope() pool, if any."""
    if slot_pool is not None:
        return slot_pool
    try:
        from beyonddrc_stage2.sim_runtime import current_sim_slot_pool
        pool = current_sim_slot_pool()
        if pool is not None:
            return pool
    except ImportError:
        pass
    try:
        from beyonddrc_stage2.native_perturbation_adapter import current_sim_slot_pool
        return current_sim_slot_pool()
    except ImportError:
        return None


def _declared_tran_starts(source):
    """Extract an unambiguous `(tstart, step_bound)` only when the deck declares a single `tran` card.

    Handles SPICE `+` continuation lines and strips `*`, `;`, `//`, and inline `$`
    comments before tokenizing so commented or trailing-comment `.tran` text never
    authorizes window clamping, and continuation-line `tmax` is preserved. If a deck
    contains more than one `tran` card, return `()` (fail closed) because the
    capture cannot be unambiguously bound to one `step_bound`.
    """
    from beyonddrc_stage2.external_probe_common import spice_number
    # Strip full-line and inline SPICE comments before merging `+` continuations
    # so a comment on line 1 cannot swallow a `+ tmax` continuation on line 2.
    logical = []
    for raw_line in source.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith(('*', '$', ';', '//')):
            continue
        code = re.split(r';|//|(?:\s\$)', stripped, maxsplit=1)[0].strip()
        if not code:
            continue
        if code.startswith('+') and logical:
            rest = code[1:].strip()
            if rest:
                logical[-1] = logical[-1] + ' ' + rest
        else:
            logical.append(code)
    tran_cards = []
    for line in logical:
        toks = line.split()
        if toks and toks[0].lower() in ('tran', '.tran'):
            tran_cards.append(toks)
    if len(tran_cards) != 1:
        return ()
    toks = tran_cards[0]
    if len(toks) < 4:
        return ()
    nums = []
    idx = 1
    while idx < len(toks):
        tok = toks[idx]
        if tok.lower() == 'uic':
            if idx != len(toks) - 1:
                return ()
            break
        if len(nums) >= 4:
            return ()
        try:
            val = float(spice_number(tok))
        except (ValueError, TypeError):
            return ()
        if not math.isfinite(val):
            return ()
        nums.append(val)
        idx += 1
    if len(nums) >= 3 and nums[0] > 0.0 and nums[2] > 0.0:
        tstep = nums[0]
        tstart = nums[2]
        if len(nums) >= 4:
            if nums[3] <= 0.0:
                return ()
            step_bound = nums[3]
        else:
            step_bound = tstep
        return ((tstart, step_bound),)
    return ()


def native_windows(source, time, *, sampler_window=None):
    """Use native AVG/INTEG bounds, otherwise the actual native trace extent."""
    from beyonddrc_stage2.external_probe_common import spice_number
    if len(time) == 0:
        raise ValueError('Empty transient time vector')
    windows=set()
    tran_starts = _declared_tran_starts(source)
    for line in source.splitlines():
        if not re.search(r'(?i)^\s*\.?meas(?:ure)?\s+tran\s+\S+\s+(?:AVG|INTEG)\b',line):continue
        bounds={key.lower():spice_number(value) for key,value in re.findall(r'(?i)\b(from|to)\s*=\s*([^\s]+)',line)}
        if set(bounds)!={'from','to'}:raise ValueError('Native average/integral lacks explicit endpoints')
        start_v, stop_v = float(bounds['from']), float(bounds['to'])
        if not (math.isfinite(start_v) and math.isfinite(stop_v) and start_v < stop_v):
            raise ValueError('Native average/integral outside captured transient')
        # ngspice `tran tstep tstop tstart tmax` begins writing at the first
        # adaptive step >= tstart (up to one declared step past tstart). Allow
        # clamping `from == tstart` to `time[0]` only when within one declared
        # `max(tstep, tmax)` of an explicit `tran` `tstart` and the remaining
        # window `[time[0], to]` is strictly positive and inside the trace.
        eff_start = start_v
        if start_v < time[0]:
            matched_step = any(
                math.isclose(ts, start_v, rel_tol=1e-9, abs_tol=1e-18)
                and (time[0] - start_v) <= sb * (1.0 + 1e-6)
                for ts, sb in tran_starts
            )
            if not matched_step:
                raise ValueError('Native average/integral outside captured transient')
            eff_start = float(time[0])
        if not (time[0] <= eff_start < stop_v <= time[-1]):
            raise ValueError('Native average/integral outside captured transient')
        windows.add((eff_start, stop_v, 'native_avg_or_integ'))
    if sampler_window and time[0]<=sampler_window[0]<sampler_window[1]<=time[-1]:
        windows.add((*sampler_window,'native_python_power_window'))
    # Always include the entire actual native switching trace. Output-settling
    # measurement windows alone can omit the charge-transfer intervals.
    return sorted(windows | {(float(time[0]),float(time[-1]),'native_transient_extent')})


def instrument_em_terminals(netlist, *, kcl_complement=True):
    """Zero-volt physical device sensors; zero-MNA native `@c[i]` for C and zero Vsrcs for ideal R.

    Exact KCL (<1e-12 A) justification for sensor selection:
    - Parasitic capacitors (`C*`) add ZERO MNA rows and are captured natively via
      `@c.<inst>.<cap>[i]` during `.tran` (exact ngspice companion-model displacement
      current, avoiding 63-1060% Python Lagrange `C*dV/dt` error on ps switching edges).
    - Linear resistors (`R*`) add ZERO 0V Vsrcs (ideal resistor currents are exact via
      `@r.<inst>.<res>[i]` or `(V(n1)-V(n2))/R`).
    - Active BSIM4v5 MOS / SKY130 PDK `X` subcircuits, `M`, `Q`, `D` retain minimal 0V
      Vsrcs (`Valb_em_*`) on `.op`/`.dc`/`.tran` because in ngspice-47 BSIM4v5 `@m[id]`
      is only the intrinsic channel current magnitude (omitting drain-bulk junction `ibd`
      and transient `cgd`/`cdb`/`cgs` displacement currents, which would break <1e-12 A
      terminal KCL).
    - When `kcl_complement=True` (default), every charge-conserving k-terminal active
      device (`k >= 2`, with no `.global` or local-subckt ground `0` leakage) omits the
      redundant k-th terminal 0V Vsrc (bulk `b` on 4-term MOS, substrate on 3-term poly
      resistors, 2nd terminal on 2-term MiM caps/diodes) and reconstructs its exact
      current as `I_k = -(I_1 + ... + I_{k-1})` (zero approximation, exact to <1e-15 A).
      This removes 25-50% of 0V Vsrcs (= 2 MNA equations each) and eliminates closed
      zero-diagonal 0V-Vsrc cutsets around isolated devices.
    - On pure AC-only decks where no OP/DC/TRAN EM mesh solve is needed, call
      `strip_em_terminal_vsrcs(netlist)` for zero MNA rows.
    """
    from beyonddrc_stage2.external_probe_common import logical_lines
    if 'alb_em_' in netlist.lower():
        raise ValueError('EM sensor namespace collision')
    lines = logical_lines(netlist)
    # Fail closed on `.global` or any locally defined `.subckt` referencing node `0`.
    has_global = any(l.split() and l.split()[0].lower() == '.global' for l in lines)
    unsafe_local_subckts: set[str] = set()
    cur_sub_name: str | None = None
    sub_count = 0
    for l in lines:
        toks = l.split()
        if not toks:
            continue
        hd = toks[0].lower()
        if hd == '.subckt' and len(toks) >= 2:
            sub_count += 1
            cur_sub_name = toks[1].casefold()
            continue
        if hd == '.ends':
            cur_sub_name = None
            continue
        if cur_sub_name is not None and sub_count > 1 and not hd.startswith('.'):
            pidx = next((i for i, t in enumerate(toks) if '=' in t), len(toks))
            node_end = max(1, pidx - 1) if hd[0] in ('x', 'm', 'q') else min(3, pidx)
            if any(t == '0' for t in toks[1:node_end]):
                unsafe_local_subckts.add(cur_sub_name)
    sensors = []; output = []; scope = False
    for line in lines:
        tokens = line.split(); head = tokens[0].lower()
        if head == '.subckt':
            scope = True
        elif head == '.ends':
            scope = False
        if not scope or head[0] not in ('x', 'm', 'q', 'd', 'c'):
            output.append(line); continue
        if head[0] == 'c':
            from beyonddrc_stage2.postlayout_em_ir import parse_spice_number
            capacitance=parse_spice_number(tokens[3])
            for terminal,original in enumerate(tokens[1:3],1):
                sensors.append({'id':head+':'+str(terminal),'original_node':original,
                    'kind':'parasitic_capacitance','capacitance_f':capacitance,
                    'nodes':tokens[1:3], 'sign':1 if terminal==1 else -1})
            output.append(line);continue
        else:
            params = next((i for i, t in enumerate(tokens) if '=' in t), len(tokens))
            end = params-1
        n_terms = end - 1
        model_cf = tokens[end].casefold() if end < len(tokens) else ''
        use_kcl = (
            bool(kcl_complement)
            and not has_global
            and n_terms >= 2
            and model_cf not in unsafe_local_subckts
        )
        vsrc_end = (end - 1) if use_kcl else end
        added = []
        dev_sources = []
        for terminal in range(1, vsrc_end):
            node = f'alb_em_{len(sensors)}'; original = tokens[terminal]
            tokens[terminal] = node
            src_name = 'v' + node
            dev_sources.append(src_name)
            sensors.append({'id': head+':'+str(terminal), 'original_node': original,
                            'source': src_name, 'node': node})
            added.append(f'V{node} {original} {node} DC 0')
        if use_kcl:
            last_term = end - 1
            original = tokens[last_term]
            sensors.append({
                'id': head + ':' + str(last_term),
                'original_node': original,
                'kind': 'kcl_complement',
                'complement_sources': dev_sources,
                'node': original,
            })
        output.extend([' '.join(tokens), *added])
    return '\n'.join(output)+'\n', sensors


def strip_em_terminal_vsrcs(netlist: str) -> str:
    """Remove injected `Valb_em_*` 0V Vsrcs and restore original device terminal nodes.

    Intended for pure AC-only decks where no OP/DC/TRAN EM mesh solve is needed on that
    deck, yielding 0 added MNA rows while preserving exact AC small-signal physics.
    """
    from beyonddrc_stage2.external_probe_common import logical_lines
    lines = logical_lines(netlist)
    alias_to_orig: dict[str, str] = {}
    kept_lines: list[str] = []
    for line in lines:
        toks = line.split()
        if len(toks) >= 4 and toks[0].lower().startswith('valb_em_') and toks[2].lower().startswith('alb_em_'):
            alias_to_orig[toks[2].casefold()] = toks[1]
            continue
        kept_lines.append(line)
    if not alias_to_orig:
        return netlist
    restored: list[str] = []
    for line in kept_lines:
        toks = line.split()
        if toks and toks[0][0].lower() in ('x', 'm', 'q', 'd'):
            params = next((i for i, t in enumerate(toks) if '=' in t), len(toks))
            end = max(1, params - 1)
            for idx in range(1, end):
                orig = alias_to_orig.get(toks[idx].casefold())
                if orig is not None:
                    toks[idx] = orig
            restored.append(' '.join(toks))
        else:
            restored.append(line)
    return '\n'.join(restored) + '\n'


def node_voltage(vectors, instance, node, port_nodes=None):
    node=node.casefold()
    if node=='0': return [0.]*len(next(iter(vectors.values())))
    ref=(port_nodes or {}).get(node,instance.casefold()+'.'+node)
    matches=[vectors[k] for k in (ref,'v('+ref+')') if k in vectors]
    if len(matches)!=1: raise ValueError('Missing saved physical node voltage: '+ref)
    return matches[0]


def substrate_currents(network, body_currents, vectors, instance, port_nodes=None, *, as_numpy=False, return_residual=False):
    """Solve the extracted substrate network with sensed body injections.

    Rail voltages are native simultaneous observations. Grounding them to an
    artificial common zero would erase real inter-tap substrate currents.
    Thread-safe: matrix construction, LU factorization, and SuperLU back-solve
    are serialized per-network via `_obj_lock(cache)`.
    """
    import numpy as np
    resistors=network['resistors']; internal=sorted(set(network.get('internal_nodes',network['body_sensors'].values())))
    rails=sorted({r[k].lower() for r in resistors for k in ('n1','n2')}-set(internal))
    count=len(next(iter(body_currents.values())))
    if network.get('unbound') or not rails or not resistors or set(rails)-set(network['rail_destinations']):
        raise ValueError('Unbound extracted substrate rail endpoint')
    idx={n:i for i,n in enumerate(internal+rails)}
    with _LOCK_INIT:
        cache=network.setdefault('_lu_cache',{})
    lock=_obj_lock(cache)
    signature=(tuple(internal+rails),tuple((r['n1'].lower(),r['n2'].lower(),r['r_ohm']) for r in resistors))
    rhs=np.zeros((len(internal),count))
    for key,node in network['body_sensors'].items(): rhs[idx[node]]+=body_currents[key]
    v=np.zeros((len(idx),count));reference=np.asarray(node_voltage(vectors,instance,rails[0],port_nodes))
    for n in rails: v[idx[n]]=np.asarray(node_voltage(vectors,instance,n,port_nodes))-reference
    cut=len(internal)
    with lock:
        if cache.get('signature')!=signature:
            cache.clear();cache['_lock']=lock;cache['signature']=signature
        if 'matrix' not in cache:
            matrix=np.zeros((len(idx),len(idx)))
            for r in resistors:
                a,b=(idx[r[k].lower()] for k in ('n1','n2'));g=1/r['r_ohm']
                matrix[a,a]+=g;matrix[b,b]+=g;matrix[a,b]-=g;matrix[b,a]-=g
            try:
                from scipy.sparse import csc_matrix
            except ImportError:cache['sparse']=False
            else:matrix=csc_matrix(matrix);cache['sparse']=True
            cache['matrix']=matrix
        matrix=cache['matrix']
        try:
            if cache['sparse']:
                from scipy.sparse.linalg import splu
                if 'factor' not in cache:cache['factor']=splu(matrix[:cut,:cut])
                v[:cut]=cache['factor'].solve(rhs-matrix[:cut,cut:]@v[cut:])
            else:
                if 'inverse' not in cache:cache['inverse']=np.linalg.inv(matrix[:cut,:cut])
                v[:cut]=cache['inverse']@(rhs-matrix[:cut,cut:]@v[cut:])
        except (RuntimeError,np.linalg.LinAlgError) as exc:
            raise ValueError('Extracted substrate network solve failed: '+str(exc)) from exc
    outflow=matrix@v
    residual=float(np.max(np.abs(outflow[:cut]-rhs)))
    if not np.isfinite(v).all() or not np.isfinite(outflow).all() or not np.isfinite(residual) or residual>=1e-9:
        raise ValueError('Extracted substrate KCL residual exceeded 1e-9 A')
    result={}
    for n in rails:
        current=-outflow[idx[n]]
        destinations=network['rail_destinations'][n]
        if len(destinations)!=1: raise ValueError('Substrate rail endpoint requires one local physical boundary')
        key=destinations[0]
        result[key]=np.asarray(result.get(key,np.zeros(count)))+current
    total_residual=max(residual,float(np.max(np.abs(sum(result.values())-np.sum(rhs,axis=0)))))
    if total_residual>=1e-9:
        raise ValueError('Substrate-to-tap current conservation failed')
    with lock:
        network['last_kcl_residual_a']=total_residual
    formatted={k:(v if as_numpy else v.tolist()) for k,v in result.items()}
    return (formatted, total_residual) if return_residual else formatted


def nonuniform_voltage_derivative(time, voltage):
    """Three-point Lagrange derivative, vectorized along the last axis.

    Secant differences give the same nonuniform coefficients without
    subtracting large common-mode voltages in each weighted sum. Two samples
    support only the first-order secant, subject to the same KCL checks.
    """
    import numpy as np
    t=np.asarray(time,dtype=float);v=np.asarray(voltage,dtype=float)
    if t.ndim!=1 or len(t)<2 or v.ndim<1 or v.shape[-1]!=len(t):
        raise ValueError('Invalid capacitive voltage/time shape')
    h=np.diff(t)
    if not np.isfinite(t).all() or not np.isfinite(v).all() or np.any(h<=0):
        raise ValueError('Finite increasing capacitive time grid required')
    slopes=np.diff(v,axis=-1)/h
    derivative=np.empty_like(v)
    if len(t)==2:
        derivative[...,0]=derivative[...,1]=slopes[...,0]
    else:
        h1,h2=h[:-1],h[1:]
        derivative[...,1:-1]=(h2*slopes[...,:-1]+h1*slopes[...,1:])/(h1+h2)
        derivative[...,0]=((2*h[0]+h[1])*slopes[...,0]-h[0]*slopes[...,1])/(h[0]+h[1])
        derivative[...,-1]=((h[-2]+2*h[-1])*slopes[...,-1]-h[-1]*slopes[...,-2])/(h[-2]+h[-1])
    return derivative


def _parse_netlist_reltol(source: str | None) -> float:
    """Parse effective SPICE `.options reltol=...` from a native bench deck (ngspice default 1e-3)."""
    from beyonddrc_stage2.postlayout_em_ir import parse_spice_number
    if not source:
        return 1e-3
    found = []
    for raw in str(source).splitlines()[1:]:
        st = raw.strip()
        if not st or st.startswith(('*', ';', '$')):
            continue
        if re.match(r'(?i)^\.?options?\b', st):
            for m in re.finditer(r'(?i)\breltol\s*=\s*([^\s,;]+)', st):
                try:
                    val = float(parse_spice_number(m.group(1)))
                except (ValueError, TypeError):
                    continue
                if math.isfinite(val) and val > 0.0:
                    found.append(val)
    return found[-1] if found else 1e-3


def mesh_current_case(vectors, instance, port_traces, sensors, mesh_context, *,
                      time=None, start=None, stop=None, point=None, port_nodes=None, include_branches=True,
                      max_workers=1, netlist_reltol=None):
    """Bind native terminal sensors to exact, hash-checked GDS contact IDs."""
    from beyonddrc_stage2.postlayout_em_ir import analyze_gds_kirchhoff, build_gds_resistive_mesh
    blocked = {'status': 'blocked', 'em_branch_mode': 'gds_kirchhoff_mesh',
               'EM_min_margin': None, 'kirchhoff_em_margin': None}
    if not mesh_context.get('bindings'):
        return {**blocked, 'reason': mesh_context.get('binding_error','missing_hash_bound_physical_terminal_locations')}
    import numpy as np
    def _any_nonzero(seq):
        if hasattr(seq, 'any'):
            return bool(np.any(seq))
        return any(seq)
    boundary = {}; bindings = dict(mesh_context['bindings']); observed = {}
    physical=mesh_context.get('physical_binding',{})
    network=physical.get('substrate',{}); body={}; capacitive_nets=set()
    exchangeable_ids={k for b in (*bindings.values(), *network.get('bindings',{}).values())
                      for k in b.get('exchangeable_sensors',())}
    uncertainty={};capacitive_body_norms={};capacitive_sources={};cap_methods={};cap_net_methods={}
    folded_vectors={k.casefold():v for k,v in vectors.items()}
    def cap_source(net,contacts,trace,method):
        if method:cap_net_methods.setdefault(net,set()).add(method)
        if _any_nonzero(trace):
            capacitive_sources.setdefault(net,[]).append({'contacts':contacts,'current_a':trace})
            if method=='lagrange_dvdt_fallback':capacitive_nets.add(net)
    def current_norms(values):
        if time is None:return abs(float(values[0])),abs(float(values[0]))
        from beyonddrc_stage2.native_raw import window_average
        from beyonddrc_stage2.postlayout_em_ir import window_rms
        lo=float(time[0]) if start is None else start;hi=float(time[-1]) if stop is None else stop
        return window_average(time,values,lo,hi,absolute=True),window_rms(time,values,lo,hi)
    def uncertain(binding,values,extra=(0.,0.)):
        ambiguity=binding.get('c_ambiguity')
        if not ambiguity:return
        average,rms=current_norms(values)
        if not (average or rms or any(extra)):return
        group=uncertainty.setdefault(binding['net'],{}).setdefault(ambiguity['key'],[0.,0.,0])
        group[0]+=average+extra[0];group[1]+=rms+extra[1];group[2]+=1
    last_cap_nodes=None;last_cap_derivative=None
    if time is not None:
        t_arr=np.asarray(time,dtype=float)
        if t_arr.ndim!=1 or len(t_arr)<2 or not np.isfinite(t_arr).all() or np.any(np.diff(t_arr)<=0):
            return {**blocked,'reason':'invalid_native_transient_time_grid'}
    for sensor in sensors:
        try:
            if sensor.get('kind')=='parasitic_capacitance':
                if time is None:
                    values=np.zeros(len(next(iter(vectors.values()))),dtype=float)
                else:
                    name='@c.'+instance.casefold()+'.'+sensor['id'].rsplit(':',1)[0].casefold()+'[i]'
                    matches=[folded_vectors[k] for k in (name,'i('+name+')') if k in folded_vectors]
                    if matches:
                        current=np.asarray(matches[0],dtype=float)
                        if any(not np.array_equal(current,np.asarray(v)) for v in matches[1:]):
                            raise ValueError('conflicting_native_capacitor_current: '+sensor['id'])
                        if current.shape!=(len(time),) or not np.isfinite(current).all():
                            raise ValueError('invalid_native_capacitor_current: '+sensor['id'])
                        # SPICE positive current flows from C n1 to n2. The
                        # common terminal-to-conductor negation below makes
                        # its n1 injection -i and its n2 injection +i.
                        values=sensor['sign']*current
                        cap_methods[sensor['id']]='native_ngspice_cap_i'
                    else:
                        nodes=tuple(sensor['nodes'])
                        if nodes!=last_cap_nodes:
                            a,b=[np.asarray(node_voltage(vectors,instance,n,port_nodes)) for n in nodes]
                            last_cap_derivative=nonuniform_voltage_derivative(time,a-b)
                            last_cap_nodes=nodes
                        values=sensor['sign']*sensor['capacitance_f']*last_cap_derivative
                        cap_methods[sensor['id']]='lagrange_dvdt_fallback'
                raw_values=values
            elif sensor.get('kind')=='native_resistor_current':
                # Ideal linear resistor current via zero-MNA `@r.<inst>.<dev>[i]`
                # (exact KCL to <1e-12 A for 2-terminal ideal linear resistors).
                name='@r.'+instance.casefold()+'.'+sensor['id'].rsplit(':',1)[0].casefold()+'[i]'
                matches=[folded_vectors[k] for k in (name,'i('+name+')') if k in folded_vectors]
                if len(matches)!=1: raise ValueError('missing_native_resistor_current: '+sensor['id'])
                current=np.asarray(matches[0],dtype=float)
                if not np.isfinite(current).all():
                    raise ValueError('invalid_native_resistor_current: '+sensor['id'])
                values=sensor.get('sign',1)*current
                raw_values=values
            elif sensor.get('kind')=='kcl_complement':
                comp_sources = sensor.get('complement_sources') or ()
                if not comp_sources:
                    raise ValueError('missing_kcl_complement_sources: '+sensor['id'])
                comp_traces = []
                for comp_src in comp_sources:
                    source = f"v.{instance.casefold()}.{comp_src}"
                    matches = [vectors[key] for key in (source+'#branch', 'i('+source+')') if key in vectors]
                    if len(matches)!=1: raise ValueError('missing_native_terminal_current: '+sensor['id'])
                    comp_traces.append(matches[0])
                if point is None:
                    raw_values = -np.sum([np.asarray(tr, dtype=float) for tr in comp_traces], axis=0)
                    values = raw_values
                else:
                    pt_val = -math.fsum(float(tr[point]) for tr in comp_traces)
                    raw_values = None
                    values = pt_val
            else:
                source = f"v.{instance.casefold()}.{sensor['source']}"
                matches = [vectors[key] for key in (source+'#branch', 'i('+source+')') if key in vectors]
                if len(matches)!=1: raise ValueError('missing_native_terminal_current: '+sensor['id'])
                raw_values=matches[0]
                values=raw_values
        except ValueError as exc: return {**blocked,'reason':str(exc)}
        # Binding completeness and indistinguishable-device identity use the
        # original samples; opposite signs must not hide an unbound terminal.
        if point is None:
            raw_obs=raw_values
            if sensor['id'] in exchangeable_ids:
                observed[sensor['id']]=raw_obs
            val_arr=np.asarray(values,dtype=float)
            values=-val_arr
        else:
            raw_pt=float(values) if raw_values is None else float(raw_values[point])
            raw_obs=[raw_pt]
            if sensor['id'] in exchangeable_ids:
                observed[sensor['id']]=raw_obs
            values=-raw_pt
        if sensor['id'] in network.get('body_sensors',{}):
            body[sensor['id']]=values if point is None else [values]
            if sensor.get('kind')=='parasitic_capacitance':
                capacitive_body_norms[sensor['id']]=current_norms(body[sensor['id']])
            continue
        if sensor['id'] not in bindings:
            # A measured exact zero can be absent from the active boundary;
            # small nonzero currents are never thresholded into exemption.
            if _any_nonzero(raw_obs):
                return {**blocked, 'reason': 'unbound_active_terminal: '+sensor['id'],
                        'binding_reason':mesh_context.get('physical_binding',{}).get('unbound',{}).get(sensor['id']),
                        'provenance':mesh_context.get('physical_binding',{}).get('provenance')}
            continue
        binding = bindings[sensor['id']]; net, contact = binding['net'], binding['contact_id']
        if sensor.get('kind')=='parasitic_capacitance':
            uncertain(binding,raw_obs)
            cap_source(net,[contact],raw_obs,cap_methods.get(sensor['id']))
        if 'original_node' in binding and binding['original_node'].casefold()!=sensor.get('original_node','').casefold():
            return {**blocked,'reason':'sensor_extraction_node_mismatch: '+sensor['id']}
        target=boundary.setdefault(net,{})
        if point is None:
            if contact in target:
                target[contact]+=values
            else:
                target[contact]=np.array(values,dtype=float,copy=True)
        else:
            target[contact]=target.get(contact,0.)+values
    local_sub_residual=0.
    rail_observed=any(instance.casefold()+'.'+n in vectors or 'v('+instance.casefold()+'.'+n+')' in vectors
                      for n in network.get('rail_destinations',{}))
    if body and (any(_any_nonzero(v) for v in body.values()) or rail_observed):
        try:
            native_vectors={k:([float(v[point])] if point is not None else v)
                            for k,v in vectors.items()}
            tap_currents,sub_res=substrate_currents(network,body,native_vectors,instance,port_nodes,as_numpy=(point is None),return_residual=True)
            local_sub_residual=max(local_sub_residual,sub_res)
            cap_rail_norms={}
            if any(any(v) for v in capacitive_body_norms.values()):
                # Positive DC/RMS norms propagate through the actual passive
                # RCX network with zero rail voltages. This bounds each local
                # frontier separately, without signed cancellation or spreading
                # a global budget equally across unrelated rails/taps.
                zeros={(port_nodes or {}).get(n,instance.casefold()+'.'+n):[0.,0.]
                       for n in network['rail_destinations']}
                cap_rail_norms,norm_res=substrate_currents(network,
                    {k:capacitive_body_norms.get(k,(0.,0.)) for k in network['body_sensors']},zeros,instance,port_nodes,return_residual=True)
                local_sub_residual=max(local_sub_residual,norm_res)
            # Route each capacitive source through the SAME RCX operator.
            # Cache unit-source transfer weights, not per-case waveform copies.
            # Summing weights by destination net gives that source's actual
            # contribution to the net; signs remain intact for norm integration.
            sub_cache=network.get('_lu_cache',{})
            sub_lock=_obj_lock(sub_cache)
            with sub_lock:
                transfer_cache=sub_cache.setdefault('capacitive_transfer',{})
            for sensor_id in capacitive_body_norms:
                if not _any_nonzero(body[sensor_id]):continue
                internal=network['body_sensors'][sensor_id]
                with sub_lock:
                    weights=transfer_cache.get(internal)
                if weights is None:
                    zeros={(port_nodes or {}).get(n,instance.casefold()+'.'+n):[0.]
                           for n in network['rail_destinations']}
                    forcing={k:[1e-6 if k==sensor_id else 0.] for k in network['body_sensors']}
                    response,t_res=substrate_currents(network,forcing,zeros,instance,port_nodes,return_residual=True)
                    weights={k:v[0]/1e-6 for k,v in response.items() if v[0]!=0.}
                    with sub_lock:
                        transfer_cache[internal]=weights
                    local_sub_residual=max(local_sub_residual,t_res)
                by_net={}
                for key,weight in weights.items():
                    net=network['bindings'][key]['net']
                    entry=by_net.setdefault(net,[[],0.]);entry[0].append(key);entry[1]+=weight
                for net,(contacts,weight) in by_net.items():
                    body_arr=np.asarray(body[sensor_id],dtype=float)
                    cap_source(net,contacts,weight*body_arr,cap_methods.get(sensor_id))
            bindings.update(network['bindings'])
            physical={**physical,'bindings':{**physical['bindings'],**network['bindings']}}
            for key,trace in tap_currents.items():
                binding=network['bindings'][key]
                boundary.setdefault(binding['net'],{})[key]=trace if point is None else float(trace[0])
                extra=tuple(abs(v) for v in cap_rail_norms.get(key,(0.,0.)))
                uncertain(binding,trace,extra)
        except (ValueError,KeyError) as exc: return {**blocked,'reason':str(exc)}
    if set(bindings)-{s['id'] for s in sensors}-set(network.get('bindings',{})):
        return {**blocked, 'reason': 'unknown_terminal_sensor_binding'}
    mim_spread=0.
    mim_exchangeable_groups=[]
    unequal_mim_groups_by_net={}
    groups={tuple(binding.get('exchangeable_sensors',())) for binding in bindings.values()}
    for group in sorted(groups-{()}):
        if len(group) < 2:
            continue
        if any(k not in observed for k in group):
            return {**blocked,'reason':'indistinguishable_MiM_instances_have_unequal_currents',
                    'sensors':list(group),'mim_group_max_spread_a':mim_spread}
        traces=np.asarray([observed[k] for k in group],dtype=float)
        if not np.isfinite(traces).all():
            return {**blocked,'reason':'nonfinite_MiM_group_current',
                    'sensors':list(group),'mim_group_max_spread_a':mim_spread}
        # Check the extreme signed currents at EACH sample, never averaged
        # envelopes. This also bounds every pair in an exchangeable group.
        low=np.min(traces,axis=0);high=np.max(traces,axis=0)
        spread=high-low
        group_max_spread=float(np.max(spread))
        mim_spread=max(mim_spread,group_max_spread)
        tolerance=np.maximum(1e-12,1e-6*np.maximum(np.abs(low),np.abs(high)))
        group_nets={bindings[k]['net'] for k in group if k in bindings}
        group_net=next(iter(group_nets)) if len(group_nets)==1 else ''
        if np.any(spread>tolerance):
            # Pillar 7: genuinely indistinguishable parallel MiM group with finite unequal
            # currents -> strictly conservative worst-case bound preserving exact net KCL!
            if len(group_nets)!=1 or any(k not in bindings for k in group):
                return {**blocked,'reason':'indistinguishable_MiM_instances_have_unequal_currents',
                        'sensors':list(group),'mim_group_max_spread_a':mim_spread}
            group_contacts=[bindings[k]['contact_id'] for k in group]
            # Mesh-injection traces have negated sign (same convention as boundary[net][contact]).
            if point is None:
                mesh_traces=[-np.asarray(observed[k],dtype=float) for k in group]
            else:
                mesh_traces=[-float(observed[k][0]) for k in group]
            if len(set(group_contacts))==len(group_contacts):
                unequal_mim_groups_by_net.setdefault(group_net,[]).append({
                    'sensors':list(group),
                    'contacts':group_contacts,
                    'traces':mesh_traces,
                    'max_spread_a':group_max_spread,
                })
                method='conservative_worst_case_bound'
            else:
                # Multiple sensors mapped to the exact same contact_id already sum
                # identically under every permutation (RHS invariant).
                method='exact_permutation_worst_case'
            mim_exchangeable_groups.append({
                'group_size':len(group),
                'sensors':list(group),
                'mim_group_max_spread_a':group_max_spread,
                'method':method,
                'net':group_net,
            })
        else:
            mim_exchangeable_groups.append({
                'group_size':len(group),
                'sensors':list(group),
                'mim_group_max_spread_a':group_max_spread,
                'method':'within_tolerance',
                'net':group_net,
            })
    ports = {p.casefold(): (v if point is None else float(v[point])) for p, v in port_traces.items()}
    active = {p for p, v in ports.items() if (_any_nonzero(v) if point is None else v != 0)}
    active.update(n for n,contacts in boundary.items() if any(
        (_any_nonzero(v) if point is None else v!=0) for v in contacts.values()))
    active.update(uncertainty)
    ports = {p: ports.get(p, np.zeros(len(time),dtype=float) if time is not None else 0.) for p in active}
    physical=physical or None
    if physical is not None:
        # Declare every legitimate physical landing, including zero-current
        # contacts, so the sensitivity domain and LU stay fixed across cases.
        selected={key:value for key,value in {**physical['bindings'],**network.get('bindings',{})}.items()
                  if value['net'] in active}
        for value in selected.values():
            boundary.setdefault(value['net'],{}).setdefault(value['contact_id'],
                np.zeros(len(time),dtype=float) if time is not None else 0.)
        physical={**physical,'bindings':selected}
    # Count extracted electrical nodes once (shared terminals are one node),
    # and use saved simultaneous voltages. This is a disclosed GMIN budget;
    # it neither fabricates a shunt nor changes a boundary current.
    from beyonddrc_stage2.postlayout_em_ir import base_net_name
    extracted={n.casefold() for n in (physical or {}).get('parsed',{}).get('rnodes',{})}
    if physical:
        extracted.update(s['original_node'].casefold() for s in sensors if 'original_node' in s)
    metadata={net:{'node_count':0,'max_voltage_v':1.,
                   **({'netlist_reltol': float(netlist_reltol)} if netlist_reltol is not None else {}),
                   'capacitive_contact_sources':capacitive_sources.get(net,[])} for net in active}
    for node in extracted:
        net=base_net_name(node).casefold()
        if net not in metadata:continue
        metadata[net]['node_count']+=1
        try:voltage=node_voltage(vectors,instance,node,port_nodes)
        except ValueError:continue
        import numpy as np
        metadata[net]['max_voltage_v']=max(metadata[net]['max_voltage_v'],float(np.max(np.abs(voltage))))
    try:
        ctx_lock=_obj_lock(mesh_context)
        local_meshes={}
        with ctx_lock:
            variants=mesh_context.setdefault('_mesh_variants',{})
            meshes_map=mesh_context.setdefault('meshes',{})
            for net in sorted(active):
                current=meshes_map.get(net)
                if current is not None:
                    variants.setdefault((net,frozenset(current['contacts'])),current)
                signature=(net,frozenset(boundary.get(net,{})))
                if current is None or (physical is not None and signature[1]!=frozenset(current['contacts'])):
                    if signature in variants:
                        meshes_map[net]=variants[signature]
                    else:
                        if 'gds' not in mesh_context:
                            raise ValueError('missing_mesh_for_net: '+net)
                        top_kw={'top_cell':mesh_context['top_cell']} if mesh_context.get('top_cell') else {}
                        meshes_map[net]=build_gds_resistive_mesh(mesh_context['gds'],net,physical_binding=physical,**top_kw)
                used=(net,frozenset(meshes_map[net]['contacts']))
                variants[used]=variants.pop(used,meshes_map[net])  # most recently used last
                # Retain OP/transient LU reuse, bounding other contact signatures.
                stale=[key for key in variants if key[0]==net][:-2]
                for key in stale:del variants[key]
                local_meshes[net]=meshes_map[net]
        top_kw={'top_cell':mesh_context['top_cell']} if mesh_context.get('top_cell') else {}
        result=analyze_gds_kirchhoff(mesh_context.get('gds'), ports, terminal_currents_a=boundary,
                                    time=time, start=start, stop=stop, meshes=local_meshes,
                                    capacitive_derivative_nets=capacitive_nets, include_branches=include_branches,
                                    boundary_metadata=metadata,
                                    mim_exchangeable_groups=unequal_mim_groups_by_net or None,
                                    max_workers=max_workers, **top_kw)
        pre_guard_margin = result.get('EM_min_margin')
        pre_guard_worst_net = result.get('EM_worst_net')
        if uncertainty:
            from beyonddrc_stage2.postlayout_em_ir import guard_capacitive_ambiguity, temperature_audit
            result=guard_capacitive_ambiguity(result,local_meshes,uncertainty)
            if (
                result.get('status') == 'measured'
                and pre_guard_margin is not None
                and isinstance(pre_guard_margin, (int, float))
                and not isinstance(pre_guard_margin, bool)
                and math.isfinite(pre_guard_margin)
                and pre_guard_margin >= 0.0
            ):
                post_margin = result.get('EM_min_margin')
                if post_margin is None or (math.isfinite(post_margin) and post_margin > float(pre_guard_margin)):
                    clamped = float(pre_guard_margin)
                    result['EM_min_margin'] = result['kirchhoff_em_margin'] = clamped
                    result['utilization_upper_bound'] = (1.0 / clamped if clamped > 0.0 else None)
                    if pre_guard_worst_net is not None:
                        result['EM_worst_net'] = pre_guard_worst_net
                    result.update(temperature_audit(clamped))
        result.setdefault('mim_delta_utilization', max(
            (float(r.get('mim_delta_utilization') or 0.0)
             for r in result.get('nets', {}).values()
             if isinstance(r, dict)),
            default=0.0,
        ))
        result.setdefault('utilization_upper_bound', (
            (1.0 / float(result['EM_min_margin']))
            if (result.get('status') == 'measured'
                and result.get('EM_min_margin') is not None
                and math.isfinite(result['EM_min_margin'])
                and result['EM_min_margin'] > 0.0)
            else None
        ))
        result.setdefault('EM_worst_net', pre_guard_worst_net if result.get('status') == 'measured' else None)
        method=('lagrange_dvdt_fallback' if capacitive_nets or
                'native_ngspice_cap_i' not in cap_methods.values() else 'native_ngspice_cap_i')
        result['parasitic_c_current_method']=method
        for net,row in result.get('nets',{}).items():
            row['parasitic_c_current_method']=('lagrange_dvdt_fallback' if net in capacitive_nets or
                'native_ngspice_cap_i' not in cap_net_methods.get(net,()) else 'native_ngspice_cap_i')
        # Finalize Pillar 7 MiM binding provenance deterministically.
        for grp_rec in mim_exchangeable_groups:
            net_row=result.get('nets',{}).get(grp_rec['net'],{})
            if grp_rec['method']=='conservative_worst_case_bound' and net_row.get('mim_bound_method'):
                grp_rec['method']=net_row['mim_bound_method']
        mim_exchangeable_groups.sort(key=lambda g:(g.get('net',''),tuple(g.get('sensors',()))))
        if unequal_mim_groups_by_net or any(g['method'] in ('conservative_worst_case_bound','exact_permutation_worst_case','rearrangement_inequality_upper_envelope') for g in mim_exchangeable_groups):
            mim_binding_mode='conservative_worst_case_bound'
        elif any(b.get('mim_binding')=='ext_coord' for b in bindings.values()):
            mim_binding_mode='ext_coord'
        else:
            mim_binding_mode='exact_single'
        result['mim_binding']=mim_binding_mode
        result['mim_exchangeable_groups']=mim_exchangeable_groups
        result['mim_group_max_spread_a']=mim_spread
        result.setdefault('c_stack_uncertainty_max',0.)
        result.setdefault('nonlocal_c_bound_ratio',0.)
        result['parasitic_c_binding_counts']=mesh_context.get('physical_binding',{}).get('parasitic_c_binding_counts',{})
        if time is not None:
            result['transient_current_reconstruction']={
                'method':'pointwise '+method,
                'native_capacitor_endpoint_count':sum(v=='native_ngspice_cap_i' for v in cap_methods.values()),
                'fallback_capacitor_endpoint_count':sum(v=='lagrange_dvdt_fallback' for v in cap_methods.values()),
                'derivative_order':(2 if len(time)>=3 else 1) if method=='lagrange_dvdt_fallback' else None,
                'rms':'exact piecewise-linear branch integration, preserving signed zero crossings',
                'kcl_accuracy':('derivative truncation checked per component; no current correction'
                    if method=='lagrange_dvdt_fallback' else 'native capacitor current; strict DC/GMIN boundary check'),
                'sample_times_s':time.tolist() if hasattr(time,'tolist') else time}
        result['substrate_kcl_residual_a']=local_sub_residual
        result['kcl_residual_a']=max(result.get('kcl_residual_a') or 0.,local_sub_residual)
        return result
    except ValueError as exc:
        return {**blocked, 'reason': str(exc)}


def _aggregate_mim_provenance(mesh_cases: dict) -> tuple[str, list[dict]]:
    """Deterministically reduce per-case MiM binding provenance into summary fields."""
    all_groups: list[dict] = []
    seen_keys: set[tuple] = set()
    modes: set[str] = set()
    for case_key in sorted(mesh_cases):
        row = mesh_cases[case_key]
        if not isinstance(row, dict):
            continue
        mode = row.get('mim_binding')
        if mode:
            modes.add(mode)
        for grp in row.get('mim_exchangeable_groups') or ():
            dedup_key = (
                grp.get('net', ''),
                tuple(grp.get('sensors', ())),
                grp.get('method', ''),
            )
            spread = float(grp.get('mim_group_max_spread_a', 0.0))
            if dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                all_groups.append({
                    'group_size': int(grp.get('group_size', len(grp.get('sensors', ())))),
                    'sensors': list(grp.get('sensors', ())),
                    'mim_group_max_spread_a': spread,
                    'method': grp.get('method', 'within_tolerance'),
                    'net': grp.get('net', ''),
                })
            else:
                for existing in all_groups:
                    if (existing['net'], tuple(existing['sensors']), existing['method']) == dedup_key:
                        existing['mim_group_max_spread_a'] = max(existing['mim_group_max_spread_a'], spread)
                        break
    all_groups.sort(key=lambda g: (g['net'], tuple(g['sensors']), g['method']))
    if 'conservative_worst_case_bound' in modes:
        overall = 'conservative_worst_case_bound'
    elif 'ext_coord' in modes:
        overall = 'ext_coord'
    else:
        overall = 'exact_single'
    return overall, all_groups


def _static_deck_temperature_c(source: str) -> float:
    """Parse unambiguous static `.temp` / `.option temp=` from a native SPICE deck (default 27 C).

    Resolves top-level static `.param` definitions (e.g. `.param temperature=27` -> `.temp {temperature}`)
    while failing closed on undefined, conflicting, or non-static parameter expressions.
    """
    from beyonddrc_stage2.external_probe_common import spice_number
    # First pass: collect top-level static `.param` key=value definitions (outside .control/.subckt).
    logical_top: list[str] = []
    in_ctrl = False
    in_sub = False
    for raw in source.splitlines()[1:]:
        st = raw.strip()
        if not st or st.startswith(('*', ';', '$')):
            continue
        low = st.lower()
        if low == '.control':
            in_ctrl = True
            continue
        if low == '.endc':
            in_ctrl = False
            continue
        if in_ctrl:
            continue
        if low.startswith('.subckt'):
            in_sub = True
            continue
        if low.startswith('.ends'):
            in_sub = False
            continue
        if in_sub:
            continue
        code = re.split(r'(?:;|//|(?:^|\s)\$)', st, maxsplit=1)[0].strip()
        if not code:
            continue
        if code.startswith('+') and logical_top:
            rest = code[1:].strip()
            if rest:
                logical_top[-1] = logical_top[-1] + ' ' + rest
        else:
            logical_top.append(code)

    raw_params: dict[str, str] = {}
    conflicting_params: set[str] = set()
    for line in logical_top:
        if re.match(r'^\.param\b', line, re.I):
            body = line[6:].strip()
            for pname, pval in re.findall(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\{[^}]*\}|\'[^\']*\'|"[^"]*"|[^\s]+)', body):
                pk = pname.casefold()
                pv = pval.strip().strip('{}\'"').strip()
                if pk in raw_params and raw_params[pk].casefold() != pv.casefold():
                    conflicting_params.add(pk)
                raw_params[pk] = pv

    def _resolve_temp_token(tok: str, _depth: int = 0) -> float:
        if _depth > 8:
            raise ValueError('Cyclic .param reference in .temp: ' + tok)
        cleaned = tok.strip().strip('{}\'"').strip()
        if not cleaned:
            raise ValueError('Empty temperature token')
        try:
            return float(spice_number(cleaned))
        except (ValueError, TypeError):
            pk = cleaned.casefold()
            if pk in conflicting_params:
                raise ValueError('Conflicting .param definitions for temperature: ' + cleaned)
            ref = raw_params.get(pk)
            if ref is not None:
                return _resolve_temp_token(ref, _depth + 1)
            raise

    temps: list[float] = []
    in_ctrl = False
    for raw in source.splitlines()[1:]:
        st = raw.strip()
        if not st or st.startswith(('*', ';', '$')):
            continue
        low = st.lower()
        if low == '.control':
            in_ctrl = True
            continue
        if low == '.endc':
            in_ctrl = False
            continue
        if in_ctrl:
            if re.search(r'(?i)(?:^|;)\s*(?:set|option|alterparam)\s+temp\s*=', st):
                for val in re.findall(r'(?i)\btemp\s*=\s*([^\s;]+)', st):
                    temps.append(_resolve_temp_token(val))
        else:
            code = re.split(r'(?:;|//|(?:^|\s)\$)', st, maxsplit=1)[0].strip()
            if not code:
                continue
            m_temp = re.match(r'^\.temp\s+(.+)$', code, re.I)
            if m_temp:
                toks = m_temp.group(1).split()
                if len(toks) != 1:
                    raise ValueError('Multi-temperature .temp card requires explicit temperature vector')
                temps.append(_resolve_temp_token(toks[0]))
                continue
            if re.match(r'^\.options?\b', code, re.I):
                for val in re.findall(r'(?i)\btemp\s*=\s*([^\s]+)', code):
                    temps.append(_resolve_temp_token(val))
    if not temps:
        return 27.0
    unique = {round(t, 9) for t in temps}
    if len(unique) != 1:
        raise ValueError('Conflicting static temperatures in EM deck without temperature vector')
    return temps[-1]


def _em_sensors_from_dut_text(dut_text: str) -> dict[str, dict]:
    """Recover `{device:terminal -> {source, node, original_node}}` from an EM-instrumented DUT."""
    from beyonddrc_stage2.external_probe_common import logical_lines
    lines = logical_lines(dut_text)
    vsrc_by_node: dict[str, dict] = {}
    for line in lines:
        toks = line.split()
        if len(toks) >= 4 and toks[0].lower().startswith('valb_em_') and toks[2].lower().startswith('alb_em_'):
            vsrc_by_node[toks[2].casefold()] = {
                'source': toks[0].lower(),
                'node': toks[2].lower(),
                'original_node': toks[1],
            }
    sensors_by_id: dict[str, dict] = {}
    in_sub = False
    for line in lines:
        toks = line.split()
        if not toks:
            continue
        head = toks[0].lower()
        if head == '.subckt':
            in_sub = True
            continue
        if head == '.ends':
            in_sub = False
            continue
        if not in_sub or head[0] not in ('x', 'm', 'q', 'd'):
            continue
        params = next((i for i, t in enumerate(toks) if '=' in t), len(toks))
        end = params - 1
        dev_sources = []
        for terminal in range(1, end):
            info = vsrc_by_node.get(toks[terminal].casefold())
            if info is not None:
                dev_sources.append(info['source'])
                sensors_by_id[f'{head}:{terminal}'] = {
                    'id': f'{head}:{terminal}',
                    **info,
                }
        if end >= 3 and len(dev_sources) == (end - 2) and f'{head}:{end - 1}' not in sensors_by_id:
            orig_last = toks[end - 1]
            sensors_by_id[f'{head}:{end - 1}'] = {
                'id': f'{head}:{end - 1}',
                'original_node': orig_last,
                'kind': 'kcl_complement',
                'complement_sources': dev_sources,
                'node': orig_last,
            }
    return sensors_by_id


class PackedACDiagnostic:
    """Losslessly retain one report-only frequency record until evidence export."""

    __slots__ = ("payload",)

    def __init__(self, record):
        # Records contain only JSON data. Validate non-finite values before packing.
        self.payload = zlib.compress(json.dumps(record, allow_nan=False, separators=(",", ":")).encode("ascii"), 1)

    @staticmethod
    def decode(value):
        if not isinstance(value, PackedACDiagnostic):
            raise TypeError(f"Unsupported EM evidence type: {type(value).__name__}")
        return json.loads(zlib.decompress(value.payload))


def collect(capture, *, sampler_window=None, pex_info=None, branch_geometry=None,
            terminal_sensors=(), mesh_context=None, max_workers=None, slot_pool=None, pack_ac=False):
    from beyonddrc_stage2.native_raw import window_average, validate_auxiliary_op
    from beyonddrc_stage2.native_current_capture import iter_current_plots, read_current_plots
    from beyonddrc_stage2.postlayout_em_ir import window_rms, kirchhoff_branch_em, kirchhoff_branch_em_ac_batch
    from beyonddrc_stage2.external_probe_common import classify_ac_excitation

    if max_workers is None:
        eff_workers = 1
    else:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError('max_workers must be a positive integer')
        eff_workers = max_workers

    active_pool = _resolve_slot_pool(slot_pool)
    if active_pool is not None and hasattr(active_pool, 'capacity'):
        eff_workers = max(1, min(eff_workers, int(active_pool.capacity)))

    def _slot_ctx():
        return active_pool.acquire(1) if active_pool is not None else nullcontext()

    receipts={}; rms_receipts={}; branch_cases={}; ports=None
    ac_diagnostics={}; physical_ac_diagnostics={}; sp_diagnostics={}; mesh_cases={}
    nodes={n for r in pex_info['resistors'] for n in (r['n1'],r['n2'])} if pex_info is not None else set()

    # Phase 1: Validate all decks & SP captures deterministically and collect file work units.
    file_work_units = []
    for deck_index,deck in enumerate(capture['decks']):
        instrument=deck.get('current_instrumentation')
        if not instrument:raise ValueError('Native deck lacks port-current instrumentation')
        if instrument.get('skipped'):
            continue
        sensors=instrument['sensors'];source=(Path(deck['directory'])/'original-deck.spi').read_text()
        observed_ports={s['port'] for s in sensors}
        if ports is None:ports=observed_ports
        if ports!=observed_ports:raise ValueError('Native DUT port coverage changes across operating cases')
        # Cross-check declared SP analyses in source and analysis_coverage against sp_captures.
        source_sp_count = 0
        in_ctrl = False
        for sline in source.splitlines()[1:]:
            st = sline.strip()
            if not st or st.startswith(('*', ';', '$')):
                continue
            for cmd in st.split(';'):
                tok = cmd.strip().lower()
                if not tok or tok.startswith(('*', ';', '$')):
                    continue
                verb = tok.split()[0]
                if verb == '.control':
                    in_ctrl = True
                elif verb == '.endc':
                    in_ctrl = False
                elif (not in_ctrl and verb == '.sp') or (in_ctrl and verb == 'sp'):
                    source_sp_count += 1
        coverage_sp_entries = [
            row for row in instrument.get('analysis_coverage', [])
            if isinstance(row, dict) and row.get('command') == 'sp'
        ]
        sp_captures = list(instrument.get('sp_captures', []))
        required_sp_count = max(source_sp_count, len(coverage_sp_entries))
        if len(sp_captures) < required_sp_count:
            raise ValueError(f'Missing required native SP capture: expected >= {required_sp_count}, found {len(sp_captures)}')
        sp_expected_by_path = {}
        for row in coverage_sp_entries:
            snap = row.get('snapshot')
            if snap:
                if snap not in sp_captures:
                    raise ValueError('Required SP capture from analysis_coverage missing in sp_captures: ' + str(snap))
                sp_expected_by_path[snap] = [v.casefold() for v in row.get('expected_vectors', [])]
        source_s_vectors = sorted({
            tok.casefold()
            for match in re.findall(r'(?im)^\s*(?:wrdata|write|save|\.save)\s+\S+([^\n;]*)', source)
            for tok in match.split()
            if re.fullmatch(r's_\d+_\d+', tok, re.I)
        })
        for sp_index,sp_name in enumerate(sp_captures):
            if not Path(sp_name).is_file():
                raise ValueError('Missing native SP capture file: ' + str(sp_name))
            with _slot_ctx():
                # Ideal voltage-source SP ports can yield undefined admittances.
                # Retain and validate every other column, including all currents,
                # voltages, S parameters and frequency; no raw data is rewritten.
                sp_plots=read_current_plots(sp_name, skip_sp_admittance=True)
                if not sp_plots:raise ValueError('Empty native SP current capture')
                bias_path=instrument.get('sp_bias_captures',{}).get(sp_name)
                if bias_path is None:raise ValueError('SP capture lacks paired OP bias capture')
                bias_plots=read_current_plots(bias_path)
                if not bias_plots or any(b.get('complex') or b['point_count']!=1 or 'operating point' not in b['name'].lower() for b in bias_plots):
                    raise ValueError('SP bias must be same-case native OP')
                expected_vecs = set(sp_expected_by_path.get(sp_name, source_s_vectors))
                observed_s_vecs = set()
                for sp_plot in sp_plots:
                    pname = sp_plot.get('name', '').lower()
                    if (not sp_plot.get('complex') or sp_plot.get('scale') != 'frequency'
                            or any(bad in pname for bad in ('operating point', 'dc transfer', 'dc sweep', 'transient'))):
                        raise ValueError('Captured SP plot is not a valid complex frequency-domain S-parameter plot: ' + sp_plot.get('name', ''))
                    freqs = sp_plot['vectors'].get('frequency', [])
                    if not freqs or any(not math.isfinite(f) or f <= 0 for f in freqs):
                        raise ValueError('SP plot lacks valid positive frequency points')
                    plot_s = {k.casefold() for k in sp_plot['vectors'] if re.fullmatch(r's_\d+_\d+', k, re.I)}
                    if not plot_s:
                        raise ValueError('SP plot lacks S-parameter vectors (s_i_j)')
                    observed_s_vecs.update(plot_s)
                if expected_vecs and not expected_vecs <= observed_s_vecs:
                    raise ValueError('SP plot missing required S-parameter vectors: ' + str(sorted(expected_vecs - observed_s_vecs)))
                sp_diagnostics[f'deck{deck_index}:sp{sp_index}']={
                    'source':sp_name,'bias_source':bias_path,'method':'native_sp_multiport_analysis',
                    'plot_count':len(sp_plots),'point_counts':[p['point_count'] for p in sp_plots],
                    's_parameter_vectors':sorted(observed_s_vecs),
                }
        for file_index,name in enumerate(instrument['captures'] + instrument.get('ac_captures',[])):
            file_work_units.append((deck_index, file_index, name, instrument, sensors, source))

    ordered_ports = sorted(ports) if ports else []

    def _process_file(unit, *, inner_pool=None):
        deck_index, file_index, name, instrument, sensors, source = unit
        local_receipts = []
        local_rms = []
        local_branch = []
        local_mesh = []
        local_ac = []
        local_phys_ac = []
        # Large AC decks append many plots to a single raw file. Read them in
        # order, releasing the simulation slot before processing each plot.
        auxiliary = instrument.get('auxiliary_op_logs', {})
        streaming = pack_ac and name in instrument.get('ac_captures', ()) and name not in auxiliary
        bias_plots = None
        if streaming:
            plots = iter_current_plots(name, as_numpy=True)
        else:
            with _slot_ctx():
                try:
                    plots = read_current_plots(name, as_numpy=True)
                except TypeError:
                    plots = read_current_plots(name)
                if name in auxiliary:
                    validate_auxiliary_op(auxiliary[name], plots)
        plot_iter = iter(plots)
        plot_count = 0
        while True:
            with _slot_ctx():
                plot = next(plot_iter, None)
            if plot is None:
                break
            plot_index = plot_count
            plot_count += 1
            vectors=plot['vectors'];traces={};bias_vectors=None
            bias_path=None
            with _slot_ctx():
                if plot.get('complex'):
                    bias_path=instrument.get('ac_bias_captures',{}).get(name)
                    if bias_path is not None:
                        if bias_plots is None:
                            bias_plots = read_current_plots(bias_path)
                        if plot_index >= len(bias_plots):
                            raise ValueError('AC/bias plot count mismatch')
                        bias=bias_plots[plot_index]
                        if bias.get('complex') or bias['point_count']!=1 or 'operating point' not in bias['name'].lower():
                            raise ValueError('AC bias must be same-case native OP')
                        bias_vectors=bias['vectors']
                for sensor in sensors:
                    keys=[key for key in (sensor['source']+'#branch','i('+sensor['source']+')') if key in vectors]
                    if len(keys)!=1:raise ValueError('Missing/ambiguous actual native port current: '+sensor['port'])
                    traces[(sensor['dut_instance'],sensor['port'])]=vectors[keys[0]]
                instances=sorted({key[0] for key in traces})
                case=f'deck{deck_index}:file{file_index}:plot{plot_index}'
                # Resolve exact node aliases once per plot/instance, not once
                # per frequency/window and never by scanning all raw vectors.
                resolved={};resolved_bias={};branch_setup={}
                port_nodes_map={}
                for instance in instances:
                    voltages={};dc_voltages={}
                    port_nodes={r['port'].casefold():r.get('port_node', r['source'][1:]).casefold() for r in sensors if r['dut_instance']==instance}
                    port_nodes_map[instance]=port_nodes
                    for node in nodes:
                        local=node.casefold();ref=port_nodes.get(local,instance.casefold()+'.'+local)
                        aliases=(ref,'v('+ref+')')
                        matches=[vectors[k] for k in aliases if k in vectors]
                        if local=='0':voltages[node]=[0.]*plot['point_count']
                        elif len(matches)==1:voltages[node]=matches[0]
                        if bias_vectors is not None:
                            bias_matches=[bias_vectors[k] for k in aliases if k in bias_vectors]
                            if local=='0':dc_voltages[node]=0.
                            elif len(bias_matches)==1:dc_voltages[node]=bias_matches[0][0]
                    resolved[instance]=voltages;resolved_bias[instance]=dc_voltages

            deck_reltol = _parse_netlist_reltol(source)

            def eval_branch(instance, *, start=None, stop=None, point=None, setup_cache=None):
                m_res = None
                b_res = None
                if mesh_context is not None and not plot.get('complex'):
                    m_res = mesh_current_case(
                        vectors, instance,
                        {p: traces[instance, p] for p in ordered_ports},
                        terminal_sensors, mesh_context,
                        time=vectors['time'] if plot['scale'] == 'time' else None,
                        start=start, stop=stop, point=point,
                        include_branches=False,
                        port_nodes=port_nodes_map[instance],
                        netlist_reltol=deck_reltol,
                    )
                if pex_info is not None:
                    voltages = resolved[instance] if point is None else {n: v[point] for n, v in resolved[instance].items()}
                    dc_voltages = resolved_bias[instance]
                    b_res = kirchhoff_branch_em(
                        pex_info, voltages, geometry=branch_geometry,
                        time=vectors['time'] if plot['scale'] == 'time' else None,
                        start=start, stop=stop, ac_phasors=plot.get('complex', False),
                        dc_node_voltages=dc_voltages if bias_vectors is not None else None,
                        _prepared=branch_setup if setup_cache is None else setup_cache,
                        include_rows=False,
                    )
                return m_res, b_res

            if plot.get('complex'):
                if plot['scale']!='frequency': raise ValueError('Unsupported complex current analysis')
                with _slot_ctx():
                    classification=classify_ac_excitation(source)
                    is_phys = classification['classification']=='physical_amplitude_ac_diagnostic'
                    freqs_seq = vectors['frequency']
                    n_freqs = len(freqs_seq)
                    # Pre-resolve DC bias port currents once per (instance, port) instead of scanning sensors per freq.
                    port_dc_by_inst = {}
                    for instance in instances:
                        p_dc = {}
                        for p in ordered_ports:
                            if bias_vectors is None:
                                p_dc[p] = 0.0
                            else:
                                p_dc[p] = float(next(
                                    bias_vectors[s['source']+'#branch'][0] if s['source']+'#branch' in bias_vectors
                                    else bias_vectors['i('+s['source']+')'][0]
                                    for s in sensors
                                    if s['dut_instance']==instance and s['port']==p
                                ))
                        port_dc_by_inst[instance] = p_dc
                    batch_b_res_by_inst = {}
                    if pex_info is not None and n_freqs > 0:
                        for instance in instances:
                            batch_b_res_by_inst[instance] = kirchhoff_branch_em_ac_batch(
                                pex_info, resolved[instance], n_freqs,
                                geometry=branch_geometry,
                                dc_node_voltages=resolved_bias[instance] if bias_vectors is not None else None,
                                _prepared=branch_setup,
                            )
                    inv_sqrt2 = 1.0 / math.sqrt(2.0)
                    for index, frequency in enumerate(freqs_seq):
                        freq_f = float(frequency)
                        for instance in instances:
                            key=f'{case}:{instance}:frequency{freq_f:.17g}'
                            p_dc = port_dc_by_inst[instance]
                            diagnostic={'source':name,'method':'native_ac_peak_phasor',
                                **classification,
                                'frequency_hz':freq_f, 'bias_source':bias_path,
                                'currents_rms_a':{p:math.hypot(abs(traces[instance,p][index])*inv_sqrt2, p_dc[p]) for p in ordered_ports}}
                            if pex_info is not None:
                                diagnostic['kirchhoff'] = batch_b_res_by_inst[instance][index]
                            if pack_ac:
                                diagnostic = PackedACDiagnostic(diagnostic)
                            order = (deck_index, file_index, plot_index, key)
                            if is_phys:
                                local_phys_ac.append((order, key, diagnostic))
                            else:
                                local_ac.append((order, key, diagnostic))
                    del batch_b_res_by_inst
                continue

            if plot['scale']=='time':
                time=vectors['time']
                with _slot_ctx():
                    win_jobs = [
                        (start, stop, scope, instance)
                        for start, stop, scope in native_windows(source, time, sampler_window=sampler_window)
                        for instance in instances
                    ]
                def _run_tran_job(job, _pre_setup=None):
                    start, stop, scope, instance = job
                    with _slot_ctx():
                        currents={port:window_average(time,traces[instance,port],start,stop,absolute=True) for port in ordered_ports}
                        signed={port:window_average(time,traces[instance,port],start,stop) for port in ordered_ports}
                        key=f'{case}:{instance}:{start:.17g}:{stop:.17g}:{scope}'
                        rms_rec={'source':name,'method':'native_transient_rms',
                            'window_s':[start,stop], 'currents_rms_a':{p:window_rms(time,traces[instance,p],start,stop) for p in ordered_ports}}
                        m_res, b_res = eval_branch(instance, start=start, stop=stop, setup_cache=_pre_setup)
                        rec={
                            'method':'native_transient_average','source':name,'currents_a':currents,
                            'signed_mean_current_a':signed,'window_s':[start,stop],'window_scope':scope,
                            'averaging':'mean_absolute_current; exact piecewise-linear zero-crossing integration'}
                        return (deck_index, file_index, plot_index, key), key, rec, rms_rec, m_res, b_res

                if inner_pool is not None and len(win_jobs) > 1:
                    # Pre-populate immutable branch_setup once before parallel worker dispatch.
                    if pex_info is not None and not branch_setup:
                        with _slot_ctx():
                            _ = kirchhoff_branch_em(pex_info, {}, geometry=branch_geometry, _prepared=branch_setup, include_rows=False)
                    job_rows = list(inner_pool.map(lambda j: _run_tran_job(j, branch_setup), win_jobs))
                else:
                    job_rows = [_run_tran_job(j) for j in win_jobs]
                with _slot_ctx():
                    for order, key, rec, rms_rec, m_res, b_res in job_rows:
                        local_receipts.append((order, key, rec))
                        local_rms.append((order, key, rms_rec))
                        if m_res is not None:
                            local_mesh.append((order, key, m_res))
                        if b_res is not None:
                            local_branch.append((order, key, b_res))
            else:
                if not any(token in plot['name'].lower() for token in ('operating point','dc transfer','dc sweep')):
                    raise ValueError('Non-operating real analysis cannot establish current envelope')
                with _slot_ctx():
                    pt_jobs = [
                        (index, instance)
                        for index in range(plot['point_count'])
                        for instance in instances
                    ]
                def _run_op_job(job, _pre_setup=None):
                    index, instance = job
                    with _slot_ctx():
                        key=f'{case}:{instance}:point{index}'
                        m_res, b_res = eval_branch(instance, point=index, setup_cache=_pre_setup)
                        rms_rec={'source':name,'method':'native_dc_rms',
                            'currents_rms_a':{p:abs(float(traces[instance,p][index])) for p in ordered_ports}}
                        rec={'method':'native_op','source':name,
                            'currents_a':{port:float(traces[instance,port][index]) for port in ordered_ports},
                            'native_dc_scale':float(vectors[plot['scale']][index])}
                        return (deck_index, file_index, plot_index, key), key, rec, rms_rec, m_res, b_res

                if inner_pool is not None and len(pt_jobs) > 1:
                    if pex_info is not None and not branch_setup:
                        with _slot_ctx():
                            _ = kirchhoff_branch_em(pex_info, {}, geometry=branch_geometry, _prepared=branch_setup, include_rows=False)
                    job_rows = list(inner_pool.map(lambda j: _run_op_job(j, branch_setup), pt_jobs))
                else:
                    job_rows = [_run_op_job(j) for j in pt_jobs]
                with _slot_ctx():
                    for order, key, rec, rms_rec, m_res, b_res in job_rows:
                        local_receipts.append((order, key, rec))
                        local_rms.append((order, key, rms_rec))
                        if m_res is not None:
                            local_mesh.append((order, key, m_res))
                        if b_res is not None:
                            local_branch.append((order, key, b_res))
        if not plot_count:
            raise ValueError('No real OP/DC/transient current observation')
        if bias_plots is not None and len(bias_plots) != plot_count:
            raise ValueError('AC/bias plot count mismatch')
        return local_receipts, local_rms, local_branch, local_mesh, local_ac, local_phys_ac

    # Phase 2: Bounded parallel execution (across files when multiple files exist,
    # or across independent windows/points within a file when a single file exists).
    all_rec = []; all_rms = []; all_branch = []; all_mesh = []; all_ac = []; all_phys_ac = []
    if eff_workers > 1 and len(file_work_units) > 1:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(file_work_units))) as pool:
            chunks = list(pool.map(_process_file, file_work_units))
    elif eff_workers > 1 and len(file_work_units) == 1:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            chunks = [_process_file(file_work_units[0], inner_pool=pool)]
    else:
        chunks = [_process_file(u) for u in file_work_units]

    # Phase 3: Deterministic sorted reduction (bit-identical for workers=1 and
    # workers=N), MiM provenance aggregation, and current_envelope() calculation.
    # Strictly leaf-level after all worker threads have finished, inside
    # `_slot_ctx()` so no CPU phase oversubscribes the active SimSlotPool budget.
    from beyonddrc_stage2.native_perturbation_adapter import current_envelope
    with _slot_ctx():
        for l_rec, l_rms, l_branch, l_mesh, l_ac, l_phys_ac in chunks:
            all_rec.extend(l_rec)
            all_rms.extend(l_rms)
            all_branch.extend(l_branch)
            all_mesh.extend(l_mesh)
            all_ac.extend(l_ac)
            all_phys_ac.extend(l_phys_ac)

        for _, key, val in sorted(all_rec, key=lambda item: item[0]):
            receipts[key] = val
        for _, key, val in sorted(all_rms, key=lambda item: item[0]):
            rms_receipts[key] = val
        for _, key, val in sorted(all_branch, key=lambda item: item[0]):
            branch_cases[key] = val
        for _, key, val in sorted(all_mesh, key=lambda item: item[0]):
            mesh_cases[key] = val
        for _, key, val in sorted(all_ac, key=lambda item: item[0]):
            ac_diagnostics[key] = val
        for _, key, val in sorted(all_phys_ac, key=lambda item: item[0]):
            physical_ac_diagnostics[key] = val
        sp_diagnostics = {k: sp_diagnostics[k] for k in sorted(sp_diagnostics)}

        if not receipts or not ports:
            raise ValueError('Empty native current operating envelope')
        mim_binding, mim_groups = _aggregate_mim_provenance(mesh_cases)
        envelope_summary = current_envelope(receipts, set(receipts), ordered_ports)
        max_rms_current_a = {
            p: max(r['currents_rms_a'][p] for r in rms_receipts.values())
            for p in ordered_ports
        }
    return {**envelope_summary,'receipts':receipts,
            'rms_receipts':rms_receipts,
            'max_rms_current_a':max_rms_current_a,
            'kirchhoff_cases':branch_cases, 'gds_mesh_cases':mesh_cases,
            'mim_binding':mim_binding, 'mim_exchangeable_groups':mim_groups,
            'transfer_function_unit_ac_diagnostic':ac_diagnostics,
            'physical_amplitude_ac_diagnostic':physical_ac_diagnostics,
            'sp_multiport_diagnostic':sp_diagnostics,
            'original_full_schedule_passed':capture['full_native_schedule_passed']}


def acquire(context, netlist, plan):
    from beyonddrc_stage2.native_operating_capture import acquire_full_schedule
    from beyonddrc_stage2.postlayout_em_ir import analyze_gds_em_with_real_currents, parse_pex_subckt
    from beyonddrc_stage2.physical_stress_probes import analyze_single_via_fault_tolerance, local_max_metal_density
    from beyonddrc_stage2.runtime_helpers import write_json, timed_probe
    from beyonddrc_stage2.native_adapter_plans import sampler_window
    folder=context['out']/'native-current-envelope'
    instrumented, terminal_sensors = instrument_em_terminals(netlist)
    if context.get('pex_branch_geometry'):
        instrumented+='* ALB_EM_CAPTURE_RESISTORS: explicit branch geometry requires resistor endpoint voltages\n'
    terminal_bindings=context.get('gds_terminal_bindings')
    if terminal_bindings:
        from hashlib import sha256
        binding_provenance=context.get('terminal_binding_provenance',{})
        if (binding_provenance.get('status')!='provided'
                or binding_provenance.get('rcx_sha256')!=sha256(netlist.encode()).hexdigest()
                or binding_provenance.get('gds_sha256')!=sha256(context['gds'].read_bytes()).hexdigest()):
            terminal_bindings=None
    from beyonddrc_stage2.uncertainty_common import contract_top_cell
    top_cell = context.get('top_cell') or contract_top_cell(context.get('task'))
    mesh_context={'gds':context['gds'], 'bindings':terminal_bindings, 'meshes':{}, 'top_cell':top_cell}
    extraction=context.get('em_extraction')
    if not terminal_bindings and extraction:
        from beyonddrc_stage2.postlayout_em_ir import automatic_em_bindings
        from hashlib import sha256
        try:
            if extraction['evaluated_rcx_sha256']!=sha256(netlist.encode()).hexdigest():
                raise ValueError('Evaluated EM netlist hash mismatch')
            physical=automatic_em_bindings(**{k+'_path':v for k,v in extraction['paths'].items()},
                                           hashes=extraction['hashes'], top_cell=top_cell)
            mesh_context.update(bindings=physical['bindings'],physical_binding=physical)
        except (ValueError,OSError) as exc:
            mesh_context['binding_error']=str(exc)
    network=mesh_context.get('physical_binding',{}).get('substrate',{})
    if network.get('rail_destinations'):
        instrumented+='* ALB_EM_SUBSTRATE_BOUNDARY_NODES: '+' '.join(sorted(network['rail_destinations']))+'\n'
    capture=acquire_full_schedule(
        context['task'], instrumented, folder, plan, capture_currents=True,
        workers=context.get('workers', 1),
        sim_timeout_sec=context.get('sim_timeout_sec'),
    )
    (folder/'source-dut.spice').write_text(netlist)
    sampler = sampler_window(context['task'])
    info=parse_pex_subckt(folder/'source-dut.spice')
    currents=collect(capture,sampler_window=sampler,pex_info=info,
                     branch_geometry=context.get('pex_branch_geometry'), terminal_sensors=terminal_sensors,
                     mesh_context=mesh_context, max_workers=context.get('workers', 1))
    currents['terminal_sensor_definitions']=terminal_sensors
    currents['parasitic_capacitance_capture']={
        'method':'native_ngspice_cap_i',
        'native_vector':'@c.<instance>.<capacitor>[i]',
        'fallback_method':'lagrange_dvdt_fallback',
        'dc_current_a':0.,
        'transient_kcl':'complete native C currents: strict tol_dc/GMIN and <1e-4 EM impact; '
                        'missing native vectors: pointwise Lagrange derivative with C-provenance-gated '
                        'Minkowski AVG/RMS bounds; both paths reject signoff crossings',
        'voltage_source_instrumented':False}
    currents['terminal_binding_provenance']=mesh_context.get('physical_binding',{}).get(
        'provenance',context.get('terminal_binding_provenance',{}))
    network=mesh_context.get('physical_binding',{}).get('substrate',{})
    from beyonddrc_stage2.postlayout_em_ir import public_em_data
    # Export only the binding receipt. Runtime meshes/operators never enter
    # results; avoid copying millions of branch records just to strip caches.
    currents['substrate_terminal_binding']=public_em_data({key:network[key] for key in
        ('method','resistors','body_sensors','rail_destinations','internal_nodes','extended_resistors','unbound') if key in network})
    currents['terminal_binding_unresolved']=mesh_context.get('physical_binding',{}).get('unbound',{})
    if mesh_context.get('binding_error'): currents['terminal_binding_error']=mesh_context['binding_error']
    write_json(folder/'alb_native_currents.json',currents)
    from beyonddrc_stage2.native_adapter_runtime import _cleanup_raw_files
    import os
    if os.environ.get('ALB_RETAIN_NATIVE_RAWS', '').strip().lower() not in ('1', 'true', 'yes'):
        cleaned, freed = _cleanup_raw_files(folder / 'executed-decks')
        if cleaned:
            write_json(folder / 'alb_raw_cleanup_manifest.json', {
                'retained': False, 'cleaned_count': len(cleaned), 'freed_bytes': freed, 'files': cleaned,
            })
    measured={port:value*1000 for port,value in currents['max_abs_current_a'].items() if value>0}
    capacities=analyze_gds_em_with_real_currents(context['gds'],measured,pex_info=info,top_cell=top_cell)
    rms_measured={p:v*1000 for p,v in currents.get('max_rms_current_a',{}).items() if v>0}
    rms_capacities=analyze_gds_em_with_real_currents(context['gds'],rms_measured,pex_info=info,metal_rms=True,via_dc_currents_ma=measured,top_cell=top_cell) if rms_measured else {'nets':{}}
    margins={}
    for port,current in measured.items():
        matches=[row for name,row in capacities['nets'].items() if name.casefold()==port.casefold()]
        if len(matches)!=1 or matches[0].get('status')!='measured':
            continue  # Dinic boundary failures cannot replace or invalidate exact branch evidence.
        margins[port]=matches[0]['max_em_safe_current_ma']/current
    spof=timed_probe('n_spof', analyze_single_via_fault_tolerance, context['gds'], top_cell=top_cell)
    density=local_max_metal_density(context['gds'], top_cell=top_cell)
    from beyonddrc_stage2.postlayout_em_ir import temperature_audit
    cases=currents.get('kirchhoff_cases',{})
    complete=bool(cases) and all(r['status']=='measured' for r in cases.values())
    exact=[r['kirchhoff_em_margin'] for r in cases.values() if r.get('kirchhoff_em_margin') is not None]
    branch_margin=min(exact) if complete and exact else None
    provenance=context.get('branch_geometry_provenance',{})
    has_geometry=bool(context.get('pex_branch_geometry')) or any(r.get('geometry') for r in info.get('resistors',[]))
    fallback=not has_geometry and provenance.get('status') not in ('fail_closed','partial','provided','derived')
    mode='gds_kirchhoff_mesh' if fallback else 'kirchhoff_branch_exact'
    rms_margins={}
    for port,current in rms_measured.items():
        matches=[r for n,r in rms_capacities['nets'].items() if n.casefold()==port.casefold()]
        if len(matches)==1 and matches[0].get('status')=='measured':
            rms_margins[port]=matches[0]['max_em_safe_current_ma']/current
    mesh_cases=currents.get('gds_mesh_cases',{})
    mesh_complete=bool(mesh_cases) and set(mesh_cases)==set(currents['covered_cases']) and all(r.get('status')=='measured' and r.get('EM_min_margin') is not None
                                         for r in mesh_cases.values())
    mesh_margin=min(r['EM_min_margin'] for r in mesh_cases.values()) if mesh_complete else None
    mim_binding, mim_groups = _aggregate_mim_provenance(mesh_cases)
    primary=mesh_margin if fallback else branch_margin
    result={'status':'measured' if primary is not None else 'blocked',
            'reason':('Simultaneous native terminal currents solved on the GDS resistive mesh' if fallback else 'All native branch currents and geometry assessed') if primary is not None else 'Incomplete current/geometry/official-limit coverage',
            'em_branch_mode':mode,
            'lumped_resistor_provenance':'missing_layer_geometry_provenance' if fallback else 'extraction_geometry',
            'EM_min_margin':primary, 'kirchhoff_em_margin':primary,
            'gds_mesh_cases':mesh_cases,
            'mim_binding':currents.get('mim_binding', mim_binding),
            'mim_exchangeable_groups':currents.get('mim_exchangeable_groups', mim_groups),
            'terminal_binding_provenance':currents.get('terminal_binding_provenance'),
            'terminal_binding_unresolved':currents.get('terminal_binding_unresolved'),
            'substrate_terminal_binding':currents.get('substrate_terminal_binding'),
            'kcl_residual_a':max((r.get('kcl_residual_a',0.) for r in mesh_cases.values()), default=0.),
            'dinic_capacity_upper_bound_margin':min(margins.values(),default=None),
            **temperature_audit(primary), 'dinic_em_margin':min(margins.values(),default=None),
            'per_port_EM_margin':margins, 'per_port_RMS_margin':rms_margins,
            'via_rms_status':'not_in_pdk_lef', 'rms_capacities':rms_capacities, 'per_port_EM_margin_role':'auxiliary Dinic capacity upper bound',
            'N_SPOF':spof['overall']['small_p_failure_slope_n_spof'],
            'n_spof_feol_licon':spof.get('n_spof_feol_licon'),
            'local_max_metal_density':density['local_max_metal_density'],
            'metal_density_audit':density,
            'current_metric':'Physical native DC/mean-absolute transient currents and metal RMS; unit AC diagnostics excluded',
            'dc_envelope_port_currents_a':currents.get('max_abs_current_a',{}),
            'rms_port_currents_a':currents.get('max_rms_current_a',{}),
            'kirchhoff_cases':cases,
            'transfer_function_unit_ac_diagnostic':currents.get('transfer_function_unit_ac_diagnostic',{}),
            'physical_amplitude_ac_diagnostic':currents.get('physical_amplitude_ac_diagnostic',{}),
            'element_provenance_counts':next(iter(cases.values()),{}).get('provenance_counts',{}),
            'evidence':['native-current-envelope/alb_native_currents.json'],
            'capacities':capacities,'current_case_count':len(currents['covered_cases'])}
    write_json(folder/'em-native.json',result)
    return result
