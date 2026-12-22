"""Strict, standalone SPICE helpers for Scheme-A external experiments."""
from __future__ import annotations
import hashlib
import math
import re


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def logical_lines(text: str) -> list[str]:
    out = []
    for raw in text.splitlines():
        s = re.split(r'\s[;$]', raw.strip(), maxsplit=1)[0]
        if not s or s.startswith('*'):
            continue
        if s.startswith('+'):
            if not out:
                raise ValueError('Orphan SPICE continuation')
            out[-1] += ' ' + s[1:].strip()
        else:
            out.append(s)
    return out


def spice_number(value: str) -> float:
    m = re.fullmatch(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(meg|[tgkmunpf]?)', value, re.I)
    if not m:
        raise ValueError(f'Nonliteral SPICE number: {value}')
    x = float(m[1]) * {'': 1, 't': 1e12, 'g': 1e9, 'meg': 1e6, 'k': 1e3,
                       'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15}[m[2].lower()]
    if not math.isfinite(x):
        raise ValueError('Nonfinite SPICE number')
    return x


def classify_resistor_provenance(name, line=''):
    """Classify bare DUT R cards; this is NOT a layer/width inference.

    BEOL/contact is the extraction candidate class. Its geometry must still
    have independent provenance before it can contribute to EM signoff.
    """
    folded = name.casefold()
    if folded.startswith(('r_sub_tap_', 'r_sub_mut_')):
        return 'substrate'
    if folded.startswith('r_alb_rg_'):
        return 'rgate'
    if not folded.startswith('r') or (line and line.split()[0].casefold() != folded):
        raise ValueError('Expected a matching bare resistor card')
    return 'beol_contact'


def clean_l1_passives(text):
    """Match extraction.inspect_netlist: remove only -1fF < C < 0 noise.

    L1 comments out these capacitors (it does not take abs or clamp to 1fF).
    All other negative/nonliteral/nonfinite native passives fail closed.
    """
    output = []; removed = []
    for line in logical_lines(text):
        tokens = line.split()
        if tokens[0][0].lower() in ('r', 'c'):
            if len(tokens) < 4:
                raise ValueError('Truncated native passive')
            value = spice_number(tokens[3])
            if value < 0:
                if tokens[0][0].lower() != 'c' or value <= -1e-15:
                    raise ValueError('Negative native passive outside L1 rounding tolerance')
                removed.append(tokens[0])
                line = '* clamped sub-1fF Magic rounding noise cap: ' + line
        output.append(line)
    return '\n'.join(output) + '\n', removed


def classify_ac_excitation(deck):
    """AC analysis is linearization, never operating amplitude by default.

    Even AC .5 differential drives and altered PSRR/CMRR sources are unit
    transfer probes. A physical sinusoid needs an explicit deck declaration
    (`* ALB_PHYSICAL_AC_PEAK: source ...`) covering every active AC source.
    This declaration only enables a separate diagnostic; main EM uses OP/tran.
    """
    active = []
    for line in logical_lines(deck):
        tokens = line.split()
        if tokens[0][0].lower() not in ('v', 'i'):
            continue
        match = re.search(r'\bAC\s+([^\s]+)', line, re.I)
        if match:
            try:
                if spice_number(match[1]) == 0:
                    continue
            except ValueError:
                pass
            active.append(tokens[0].casefold())
    declarations = re.findall(r'(?im)^\s*\*\s*ALB_PHYSICAL_AC_PEAK:\s*(.+)$', deck)
    declared = {n.casefold() for row in declarations for n in row.split()}
    physical = bool(active) and set(active) == declared and not re.search(r'(?im)^\s*alter\b', deck)
    return {'classification': 'physical_amplitude_ac_diagnostic' if physical else 'transfer_function_unit_ac_diagnostic',
            'active_sources': active, 'main_em_eligible': False,
            'reason': 'Main EM uses physical DC and transient operating envelopes only'}


def mos_instances(text: str, top: str | None = None) -> list[dict]:
    lines = logical_lines(text)
    tops = [l.split()[1] for l in lines if l.lower().startswith('.subckt ')]
    if top is None:
        if len(tops) != 1:
            raise ValueError('Specify a unique flat top subcircuit')
        top = tops[0]
    if sum(x.lower() == top.lower() for x in tops) != 1:
        raise ValueError('Unknown or duplicate top')
    current = None
    result = []
    names = set()
    for index, line in enumerate(lines):
        t = line.split()
        if t[0].lower() == '.subckt':
            current = t[1]
        elif t[0].lower() == '.ends':
            current = None
        elif current and current.lower() == top.lower() and t[0][0].lower() in ('x', 'm'):
            if len(t) < 6 or not re.search(r'(?:nfet|pfet|nmos|pmos)', t[5], re.I):
                continue
            if t[0].lower() in names:
                raise ValueError('Duplicate MOS name')
            names.add(t[0].lower())
            params = dict(re.findall(r'(\w+)\s*=\s*([^\s]+)', line))
            values = {k.lower(): spice_number(v) for k, v in params.items() if k.lower() in ('w','l','nf','m','mult')}
            if not {'w','l'} <= values.keys() or any(v <= 0 for v in values.values()):
                raise ValueError('Positive literal W/L and multiplicities required')
            result.append(dict(instance=t[0], model=t[5], terminals=t[1:5], params=values,
                               line_index=index, tokens=t))
    if not result:
        raise ValueError('No supported MOS instances')
    return result


def bind_tagged_coordinates(text: str, records: list[dict]) -> tuple[str, dict]:
    """Match Magic-emitted x/y tags to locator rectangles; never zip instance order."""
    used = set()
    bound = {}
    for device in mos_instances(text):
        t = device['tokens']; line = ' '.join(t)
        xy = dict(re.findall(r'\b(probe_[xy])=([^\s]+)', line))
        if len(xy) != 2:
            raise ValueError('Missing finger-preserving Magic coordinate tags')
        x, y = (spice_number(xy[k]) for k in ('probe_x','probe_y'))
        matches = []
        for i, r in enumerate(records):
            b = r['bbox_um']
            tol = r.get('unit_um', 1e-8) * .1  # Magic prints decimal coordinates with finite precision.
            if r['model'] == device['model'] and b[0]-tol <= x <= b[2]+tol and b[1]-tol <= y <= b[3]+tol:
                matches.append(i)
        if len(matches) != 1 or matches[0] in used:
            raise ValueError('Ambiguous/reused physical finger binding')
        i = matches[0]; used.add(i)
        bound[device['instance']] = dict(records[i], emitted_xy_um=[x,y])
    if len(used) != len(records):
        raise ValueError('Incomplete MOS binding coverage')
    clean = re.sub(r'\s+probe_[xy]=[^\s]+', '', text)
    return clean, bound


def central_difference(evaluate, h: float, *, rtol: float = 0.01, atol: float = 1e-9) -> dict:
    """Numerical first derivative with explicit h/2 convergence, not an exact derivative."""
    if not math.isfinite(h) or h <= 0:
        raise ValueError('Positive finite step required')
    vals = [float(evaluate(x)) for x in (h,-h,h/2,-h/2)]
    if not all(math.isfinite(x) for x in vals):
        raise ValueError('Nonfinite observable')
    coarse = (vals[0]-vals[1])/(2*h)
    fine = (vals[2]-vals[3])/h
    error = abs(fine-coarse)
    passed = error <= atol+rtol*max(abs(fine),abs(coarse))
    return dict(status='measured' if passed else 'unresolved_numerical_derivative', derivative=fine if passed else None,
                coarse=coarse, fine=fine, step=h, values=vals, absolute_change=error,
                relative_change=error/max(abs(fine),abs(coarse),1e-30), rtol=rtol, atol=atol)


def inject_gate_offsets(text: str, offsets: dict[str, float]) -> str:
    devices = mos_instances(text)
    lookup = {d['instance']: d for d in devices}
    if not offsets.keys() <= lookup.keys():
        raise ValueError('Unknown MOS offset target')
    lines = logical_lines(text)
    occupied = set(re.findall(r'\S+', text.lower()))
    for name, voltage in offsets.items():
        if not math.isfinite(voltage):
            raise ValueError('Nonfinite gate offset')
        d = lookup[name]; t = list(d['tokens']); gate = t[2]
        node, source = 'alb_gate_'+name, 'V_ALB_'+name
        if node.lower() in occupied or source.lower() in occupied:
            raise ValueError('Probe identifier collision')
        t[2] = node
        lines[d['line_index']] = ' '.join(t)+f'\n{source} {gate} {node} DC {voltage:.17g}'
    return '\n'.join(lines)+'\n'



class NgspiceOpEvaluator:
    """Callable for measure_wpe/measure_mismatch using an explicit native bias deck.

    The bias deck contains the library, sources, loads and DUT instance, with
    ``{{DUT_INCLUDE}}`` replacing its DUT include. It must not contain .control/.end.
    A new temporary directory is used per call; input files are never overwritten.
    Invoke only inside the authorized CAD runtime, not a local Docker launcher.
    """
    def __init__(self, bias_deck: str, observable: str, *, executable='ngspice', timeout_sec=90):
        if bias_deck.count('{{DUT_INCLUDE}}') != 1 or re.search(r'(?im)^\s*\.(control|end)\b',bias_deck):
            raise ValueError('Bias deck requires one DUT include placeholder and no control/end block')
        if not observable or '\n' in observable or '\r' in observable:
            raise ValueError('One-line ngspice observable expression required')
        self.bias_deck=bias_deck;self.observable=observable;self.executable=executable
        self.timeout_sec=timeout_sec;self.receipts=[]

    def run_control(self, netlist: str, commands: list[str]) -> str:
        """Run native sensitivity commands on a zero-loading observation node.

        The internal node is voltage-valued numerically even when the requested
        observable is a current or ratio; the caller retains its physical units.
        """
        import subprocess
        import tempfile
        from pathlib import Path
        if re.search(r'\balb_observation\b|\bb_alb_observation\b',netlist+'\n'+self.bias_deck,re.I):
            raise ValueError('Observation identifier collision')
        with tempfile.TemporaryDirectory(prefix='alb-native-sensitivity-') as directory:
            root=Path(directory);(root/'dut.spice').write_text(netlist)
            deck='* External native sensitivity\n'+self.bias_deck.replace('{{DUT_INCLUDE}}','.include "dut.spice"')
            deck+='\nB_ALB_OBSERVATION alb_observation 0 V={'+self.observable+'}\n'
            deck+='\n.control\nset numdgt=17\nset num_threads=1\nop\nop\n'+'\n'.join(commands)+'\nquit\n.endc\n.end\n'
            (root/'probe.spice').write_text(deck)
            run=subprocess.run([self.executable,'-b','probe.spice'],cwd=root,text=True,stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,timeout=self.timeout_sec)
            self.receipts.append(dict(deck_sha256=sha256(deck.encode()),netlist_sha256=sha256(netlist.encode()),
                                      returncode=run.returncode,log=run.stdout))
            if run.returncode or re.search(r'(?im)^\s*error\b',run.stdout):
                raise RuntimeError('Native ngspice analysis failed: '+run.stdout[-1200:])
            return run.stdout

    def __call__(self, netlist: str) -> float:
        import subprocess
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory(prefix='alb-external-probe-') as directory:
            root=Path(directory);(root/'dut.spice').write_text(netlist)
            deck='* External probe\n'+self.bias_deck.replace('{{DUT_INCLUDE}}','.include "dut.spice"')
            # A transient fallback can leave the first OP short of the final DC
            # solution. Require two subsequent solves to agree, retaining all
            # values in the receipt instead of accepting the startup value.
            deck+='\n.control\nset numdgt=17\nset num_threads=1\n'
            for name in ('alb_initial','alb_previous','alb_observable'):
                deck+='op\nlet '+name+' = '+self.observable+'\nprint '+name+'\n'
            deck+='quit\n.endc\n.end\n'
            (root/'probe.spice').write_text(deck)
            run=subprocess.run([self.executable,'-b','probe.spice'],cwd=root,text=True,stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT,timeout=self.timeout_sec)
            self.receipts.append(dict(deck_sha256=sha256(deck.encode()),netlist_sha256=sha256(netlist.encode()),
                                      returncode=run.returncode,log=run.stdout))
            match=re.search(r'(?m)^alb_observable\s*=\s*([+\-\d.eE]+)',run.stdout)
            if run.returncode or not match or re.search(r'(?im)^\s*error\b',run.stdout):
                raise RuntimeError('ngspice observable failed: '+run.stdout[-1200:])
            value=float(match[1])
            if not math.isfinite(value):raise RuntimeError('Nonfinite ngspice observable')
            previous=re.search(r'(?m)^alb_previous\s*=\s*([+\-\d.eE]+)',run.stdout)
            if previous is None or not math.isfinite(float(previous[1])) or abs(float(previous[1])-value)>1e-7:
                raise RuntimeError('Repeated operating point did not settle within 1e-7 observable units')
            return value


def emit_bound_magic_pex(ext_text: str, records: list[dict], *, res_ext_text: str | None=None, top_header: str | None=None,
                         magic='magic', magicrc='/foss/pdks/sky130A/libs.tech/magic/sky130A.magicrc', binder=None) -> dict:
    """Re-emit coordinate-tagged, unmerged PEX, preserving optional extresist RC.

    Source .ext and .res.ext must come from the same extraction. Caller binds their
    hashes to the GDS; both are copied only to a private temporary working directory.
    The returned clean netlist and binding can be used directly by Stage-2 stress probes.
    """
    import subprocess
    import tempfile
    from pathlib import Path
    models={r['model'] for r in records}
    def tag(text):
        lines=text.splitlines();params={}
        for line in lines:
            t=line.split()
            if t and t[0]=='parameters' and len(t)>1:params[t[1]]=' '.join(t[2:])
        lines=[l for l in lines if not (l.startswith('parameters ') and l.split()[1] in models)]
        return '\n'.join([f'parameters {m} {params.get(m, "")} x=probe_x y=probe_y' for m in sorted(models)]+lines)+'\n'
    if any(l.startswith('use ') for l in ext_text.splitlines()):raise ValueError('Flat extraction required')
    with tempfile.TemporaryDirectory(prefix='alb-bound-pex-') as folder:
        root=Path(folder);(root/'bound.ext').write_text(tag(ext_text))
        if res_ext_text is not None:(root/'bound.res.ext').write_text(tag(res_ext_text))
        tcl='\n'.join(['ext2spice lvs','ext2spice format ngspice','ext2spice scale off','ext2spice merge none',
                       'ext2spice cthresh 0.01','ext2spice rthresh 0','ext2spice subcircuit on',
                       'ext2spice extresist '+('on' if res_ext_text is not None else 'off'),
                       'ext2spice -o tagged.spice bound.ext','quit -noprompt'])+'\n'
        (root/'emit.tcl').write_text(tcl)
        run=subprocess.run([magic,'-dnull','-noconsole','-rcfile',magicrc,'emit.tcl'],cwd=root,
                           stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=120)
        if run.returncode or not (root/'tagged.spice').exists():raise RuntimeError('Magic emission failed: '+run.stdout[-1500:])
        tagged=(root/'tagged.spice').read_text()
        # ext2spice may omit a subcircuit wrapper when only .ext inputs are loaded.
        if not any(l.lower().startswith('.subckt') for l in logical_lines(tagged)):
            if not top_header or not re.fullmatch(r'\.subckt [A-Za-z0-9_ .!#-]+',top_header,re.I):
                raise ValueError('Magic omitted top ports: explicit source-port wrapper required')
            tagged=top_header+'\n'+tagged+'\n.ends\n'
        tagged, removed = clean_l1_passives(tagged)
        clean,binding=(binder or bind_tagged_coordinates)(tagged,records)
        return dict(netlist=clean,bindings=binding,ext_sha256=sha256(ext_text.encode()),
                    res_ext_sha256=sha256(res_ext_text.encode()) if res_ext_text is not None else None,
                    pex_scope='RC' if res_ext_text is not None else 'C-only',magic_log=run.stdout,
                    tagged_sha256=sha256(tagged.encode()),netlist_sha256=sha256(clean.encode()),
                    cthresh_ff=0.01, clamped_negative_caps=removed)
