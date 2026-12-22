"""Source-bound conditional adb33 OP recovery for private native benches."""
from functools import partial
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from beyonddrc_stage2.native_raw import read_raw
from beyonddrc_stage2.native_adb33_final_bias import final_readout
from beyonddrc_stage2.sim_runtime import (
    check_epoch_cancelled,
    current_epoch_cancel_event,
    epoch_cancel_scope,
    load_pinned_solver_map,
    run_bounded_subtasks,
    run_isolated_subprocess,
)

BENCHES = ('loop', 'cmfb_recovery', 'cmrr_psrr', 'reset')
FIXED = {'v(vdd)', 'v(vss)', 'v(vocm)', 'v(vinp)', 'v(vinn)', 'v(cm)', 'v(dm)'}
NODE = re.compile(r'v\([a-z0-9_$.:-]+\)', re.ASCII)


def _template_name(bench):
    return 'tb_' + ('settling' if bench == 'reset' else bench) + '.spi'


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dump(path, obj):
    path.write_text(json.dumps(obj, indent=2, allow_nan=False) + '\n')


def voltages(raw):
    plots = read_raw(raw)
    if len(plots) != 1 or plots[0]['name'].lower() != 'operating point' or plots[0]['point_count'] != 1:
        raise ValueError('Expected one native operating point')
    return {k:v[0] for k,v in plots[0]['vectors'].items()}


def state(bench, values, supply, vntol, abstol):
    pins = ('voutp','voutn','routp','routn') if bench == 'cmfb_recovery' else ('voutp','voutn')
    lo, hi, ivdd = (values[k] for k in ('v(vss)','v(vdd)','i(vdd)'))
    outputs = [values['v(' + n + ')'] for n in pins]
    if not all(math.isfinite(x) for x in (supply,vntol,abstol,lo,hi,ivdd,*outputs)) or min(supply,vntol,abstol) <= 0:
        raise ValueError('Missing or invalid physical inputs')
    if abs(lo) > vntol or abs(hi - lo - supply) > vntol:
        raise ValueError('Native bias supply does not match the configured stimulus')
    return {'voltages':dict(zip(pins,outputs)), 'ivdd':ivdd, 'vss':lo,'vdd':hi,
            'outside_rails':any(v < lo-vntol or v > hi+vntol for v in outputs),
            'reverse_supply':ivdd > abstol, 'powered':ivdd < -abstol}


def legal(values):
    return {k:v for k,v in values.items() if NODE.fullmatch(k) and k not in FIXED}


def add_nodes(source, values):
    if source.count('.control\n') != 1 or re.search(r'(?im)^\s*\.(?:ic|nodeset)\b',source):
        raise ValueError('Unreviewed private source boundary')
    if not values or not all(math.isfinite(v) for v in values.values()):
        raise ValueError('Incomplete native OP')
    lines = ''.join(f'.nodeset {key}={value:.17g}\n' for key,value in values.items())
    return source.replace('.control\n', lines+'.control\n',1)


def solve_op(path, source, init, expected_solver, epoch, timeout, env):
    path.mkdir()
    if expected_solver not in ('klu','sparse'):
        raise ValueError('Unfrozen solver')
    prefix, _ = source.split('.control\n',1)
    if re.search(r'(?im)^\s*\.options?\s+[^\n]*\bgmin\s*=',prefix):
        raise ValueError('Expected native default gmin')
    prefix = re.sub(r'(?im)^\.save\s+[^\n]*\n','',prefix)
    prefix, n = re.subn(r'(?im)^(\.options\s+)(?:klu|sparse)\b',lambda m:m[1]+expected_solver,prefix)
    if n != 1:
        raise ValueError('Unbound solver options')
    deck = path / 'deck.spi'
    deck.write_text(prefix+'.control\nset numdgt=17\nset noaskquit\nop\nset filetype=ascii\nwrite bias.raw all\nquit\n.endc\n.end\n')
    shutil.copyfile(init,path/'.spiceinit')
    start=time.monotonic()
    log=path/'run.log'
    try:
        proc=run_isolated_subprocess(['ngspice','-b','deck.spi'],cwd=path,timeout=timeout,
                                     env={**env,'SPICE_USERINIT_DIR':str(path)},text=True)
    except subprocess.TimeoutExpired as exc:
        output=exc.output or ''
        log.write_text(output.decode(errors='replace') if isinstance(output,bytes) else output)
        dump(path/'receipt.json',dict(status='timeout',epoch=epoch,seconds=time.monotonic()-start,
                                     deck_sha256=digest(deck),log_sha256=digest(log)))
        raise
    log.write_text(proc.stdout or '')
    txt=log.read_text()
    solvers=re.findall(r'(?im)^Using\s+(sparse|klu)\b[^\n]*as Direct Linear Solver\s*$',txt)
    row=dict(status='completed',rc=proc.returncode,seconds=time.monotonic()-start,solvers=solvers,epoch=epoch,
             deck_sha256=digest(deck),init_sha256=digest(path/'.spiceinit'),log_sha256=digest(log))
    raw=path/'bias.raw'
    if raw.is_file(): row['raw_sha256']=digest(raw)
    dump(path/'receipt.json',row)
    if (proc.returncode != 0 or not solvers or {s.lower() for s in solvers} != {expected_solver}
            or not re.search(r'(?m)^ngspice-\d+ done\s*$',txt)
            or re.search(r'(?im)unknown node|timestep too small|simulation interrupted|^fatal error',txt)
            or not raw.is_file()):
        raise RuntimeError('Incomplete, unbound or invalid native operating point: '+str(path))
    return voltages(raw)


def _with_cmrr_rs(deck, rs_value):
    updated, np = re.subn(r'(?im)^([ \t]*RP[ \t]+srcp[ \t]+vinp[ \t]+)1m\b', r'\g<1>' + str(rs_value), deck)
    updated, nn = re.subn(r'(?im)^([ \t]*RN[ \t]+srcn[ \t]+vinn[ \t]+)1m\b', r'\g<1>' + str(rs_value), updated)
    return updated, (np == 1 and nn == 1)


def prepare_bench(name, template, target, zero, initial_dir, bench_out, *, pin, epoch, supply, corner, temperature, op_timeout, env, deadline=None):
    if name not in BENCHES: raise ValueError('Unsupported bench')
    bench_out.mkdir()
    source = template.read_text()
    cold=source.replace('.include "/app/circuit.spi"',f'.include "{target}"').replace('spice" tt','spice" '+corner).replace('.param supply=1.8',f'.param supply={supply}').replace('.param temperature=27',f'.param temperature={temperature}')
    if cold.count(f'.include "{target}"') != 1:
        raise ValueError('Target identity not bound')
    solver=pin[corner.upper()+':deck@'+name]
    def probe(stage, deck, solv=solver):
        remaining = op_timeout if deadline is None else min(op_timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise TimeoutError('Native group deadline reached before conditional bias OP')
        return solve_op(bench_out / stage, deck, initial_dir / '.spiceinit', solv, epoch, remaining, env)

    values=probe('original', cold)
    vntol=float(re.search(r'\bvntol=([0-9.eE+-]+)',cold).group(1))
    abstol=float(re.search(r'\babstol=([0-9.eE+-]+)',cold).group(1))
    original=state(name,values,supply,vntol,abstol)
    # On `reset` (strictly gated to `sparse` pin in prepare_conditional_group) and `cmrr_psrr`,
    # any single-supply out-of-rail DC root (e.g. voutp = -0.25 V < VSS even with i(vdd) < 0)
    # is physically impossible and triggers conditional `.nodeset` recovery + `verify_final` audit.
    if name in ('reset', 'cmrr_psrr'):
        triggered = original['outside_rails']
    else:
        triggered = original['outside_rails'] and original['reverse_supply']
    row=dict(bench=name,solver=solver,epoch=epoch,source_sha256=digest(template),target_sha256=digest(target),original=original,
             triggered=triggered)
    cold_5k = None
    triggered_5k = False
    if name == 'cmrr_psrr' and not triggered:
        cand_5k, has_rs = _with_cmrr_rs(cold, '5000')
        if has_rs:
            cold_5k = cand_5k
            values_5k = probe('original-5000', cold_5k)
            original_5k = state(name, values_5k, supply, vntol, abstol)
            row['original_5000'] = original_5k
            if original_5k['outside_rails']:
                triggered = True
                triggered_5k = True
                row['triggered'] = True
    dump(bench_out/'decision.json',row)
    if not row['triggered']: return row
    # Solve the zero bias on this bench, corner, actual model and prepared init.
    neutral=cold.replace(f'.include "{target}"',f'.include "{zero}"',1)
    zero_values=probe('zero', neutral)
    z=state(name,zero_values,supply,vntol,abstol)
    # On `reset` (e.g. Sparse re-eval where target == zero), if the neutral cold OP
    # itself lands on the reverse-supply out-of-rail root, obtain a physical seed
    # from the alternate solver and then independently verify target under `solver`.
    if name == 'reset' and (z['outside_rails'] or not z['powered']):
        alt = 'klu' if solver == 'sparse' else 'sparse'
        zero_values = probe('zero-alt', neutral, solv=alt)
        z = state(name, zero_values, supply, vntol, abstol)
    row['zero']=z
    if z['outside_rails'] or not z['powered']:
        raise ValueError('No unique usable neutral anchor')
    zero_nodes=legal(zero_values)
    target_nodes=legal(values)
    if not set(zero_nodes).issubset(target_nodes) or not any(k.startswith('v(xota.') for k in zero_nodes):
        raise ValueError('Zero-bias nodes do not bind to this target')
    target_values=probe('target', add_nodes(cold, zero_nodes))
    recovered=state(name,target_values,supply,vntol,abstol); row['target']=recovered
    complete=legal(target_values)
    if recovered['outside_rails'] or not recovered['powered'] or set(complete)!=set(target_nodes):
        raise ValueError('Recovered target did not verify')
    if name == 'cmrr_psrr' and triggered_5k and cold_5k is not None:
        target_5k_values = probe('target-5000', add_nodes(cold_5k, complete))
        recovered_5k = state(name, target_5k_values, supply, vntol, abstol)
        row['target_5000'] = recovered_5k
        if (recovered_5k['outside_rails'] or not recovered_5k['powered']
                or set(legal(target_5k_values)) != set(target_nodes)):
            raise ValueError('Recovered cmrr_psrr rs=5000 target did not verify')
    if name=='cmfb_recovery' and not any(k.startswith('v(xref.') for k in complete):
        raise ValueError('Missing reference DUT')
    new=final_readout(add_nodes(source, complete), name)
    template.write_text(new)
    row.update(zero_sha256=digest(zero),zero_nodes=len(zero_nodes),target_nodes=len(complete),
               patched_sha256=digest(template))
    dump(bench_out/'decision.json',row)
    return row


def bind_zero(directory, source):
    """Bind the actual family zero or shared nominal design with a content address."""
    data = source.encode()
    sha = hashlib.sha256(data).hexdigest()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (sha + '.spi')
    # Publish only completed data, even when several corners first see the same zero.
    with tempfile.NamedTemporaryFile(dir=directory) as temp:
        temp.write(data)
        temp.flush()
        try:
            os.link(temp.name, path)
        except FileExistsError:
            pass
    if digest(path) != sha:
        raise ValueError('Inconsistent content-addressed family zero reference')
    return {'ALB_ADB33_ZERO_FILE': str(path.resolve()), 'ALB_ADB33_ZERO_SHA256': sha}


def prepare_conditional_group(driver, target, output, corner, env, timeout, deadline=None):
    """Run only under explicit caller-bound zero and frozen per-bench solver identity."""
    zero_path = env.get('ALB_ADB33_ZERO_FILE')
    if not zero_path:
        return
    pin = load_pinned_solver_map(env=env)
    epoch = env.get('ALB_SOLVER_EPOCH')
    if not pin or not epoch:
        return
    zero = Path(zero_path)
    if digest(zero) != env.get('ALB_ADB33_ZERO_SHA256'):
        raise ValueError('Changed zero-reference content')
    skip_pure_tran = False
    alter_cfg_path = env.get('ALB_ALTER_CONFIG')
    if alter_cfg_path and not env.get('ALB_NATIVE_CAPTURE_DIRECTORY'):
        try:
            alter_cfg = json.loads(Path(alter_cfg_path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            alter_cfg = {}
        if alter_cfg.get('skip_tran_benches'):
            try:
                alter_idx = int(env.get('ALB_ALTER_INDEX', '0'))
            except ValueError:
                alter_idx = 0
            if alter_cfg.get('shared_baseline_cache') or alter_idx > 0:
                skip_pure_tran = True
    # `reset` (`tb_settling.spi`) standalone `.op` under KLU hits SKY130 `brbody` `^2`
    # overflow on perturbed layouts, so conditional OP bias for `reset` is enabled only
    # when `reset` is explicitly pinned to `sparse` (e.g. Sparse re-evaluation).
    # When pure-`.tran` benches (`cmfb_recovery`, `reset`) are replayed from verified
    # baseline cache under `skip_tran_benches`, skip conditional OP probing for them
    # so `verify_final` does not expect fresh solver receipts for replayed benches.
    selected = [name for name in BENCHES
                if (name != 'cmrr_psrr' or corner.name in ('TT','FF','SS'))
                and not (skip_pure_tran and name in ('cmfb_recovery', 'reset'))
                and pin.get(corner.name + ':deck@' + name) in (('sparse',) if name == 'reset' else ('klu','sparse'))]
    if not selected:
        return
    target_sha = digest(target)
    with tempfile.TemporaryDirectory(prefix='adb33-native-bias-') as temp:
        controls = Path(temp)
        event = current_epoch_cancel_event()

        def process(*args, **kwargs):
            with epoch_cancel_scope(event):
                check_epoch_cancelled()
                return prepare_bench(*args, **kwargs)

        tasks = [partial(process, name, driver.parent / _template_name(name),
                         target, zero, driver.parent, controls / name,
                         pin=pin, epoch=epoch, supply=corner.voltage_v, corner=corner.name.lower(),
                         temperature=corner.temperature_c, op_timeout=timeout,env=env,deadline=deadline)
                 for name in selected]
        try:
            decisions = run_bounded_subtasks(tasks,env=env)
            if (digest(zero) != env['ALB_ADB33_ZERO_SHA256'] or digest(target) != target_sha
                    or load_pinned_solver_map(env=env) != pin):
                raise ValueError('Bias inputs changed during native OP confirmation')
            dump(controls/'decisions.json', {'epoch': epoch, 'pins': pin, 'target_sha256': target_sha,
                'zero_sha256': env['ALB_ADB33_ZERO_SHA256'], 'decisions': decisions})
        finally:
            # Bind preflight OPs separately from scored analyses and their collapse ledger.
            with tarfile.open(output/'adb33-conditional-bias.tar.gz','x:gz') as archive:
                archive.add(controls, arcname='proof')
        return decisions
