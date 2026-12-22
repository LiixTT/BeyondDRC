"""Zero-volt DUT-port sensors and per-analysis raw snapshots in private decks.

Raw write/append semantics follow the ngspice manual, section Write:
https://ngspice.sourceforge.io/docs/ngspice-44-manual.pdf
"""
from __future__ import annotations
import json
import math
import os
from pathlib import Path
import re
import shlex
import struct
import sys
import uuid

_DEFAULT_CHUNK_BYTES = 16 * 1024 * 1024
_SUPPORTED_ANALYSES = frozenset({'op', 'dc', 'tran', 'ac', 'noise', 'sp'})
_UNSUPPORTED_ANALYSES = frozenset({'tf', 'pz', 'sens', 'disto'})
_ALL_ANALYSES = _SUPPORTED_ANALYSES | _UNSUPPORTED_ANALYSES

_RCX_MESH_SUBNODE_RE = re.compile(r'\.[nt]\d+$', re.IGNORECASE)
_BSIM4_BINT_NODE_RE = re.compile(r'__bint$', re.IGNORECASE)
_EM_TERMINAL_BRANCH_RE = re.compile(r'^(?:i\()?v\.(?:[a-z0-9_]+\.)*valb_em_\d+(?:#branch|\))$', re.IGNORECASE)
_HEAT_TERMINAL_BRANCH_RE = re.compile(r'^(?:i\()?v\.(?:[a-z0-9_]+\.)*valb_heat_\d+(?:_\d+)?(?:#branch|\))$', re.IGNORECASE)
_EM_TERMINAL_VOLTAGE_RE = re.compile(r'^v\((?:[a-z0-9_]+\.)*alb_em_\d+\)$', re.IGNORECASE)


def _is_rcx_mesh_subnode(node: str) -> bool:
    """True for Magic extresist internal mesh sub-nodes (`<net>.n<digits>` or `<net>.t<digits>`)."""
    return bool(_RCX_MESH_SUBNODE_RE.search(node.strip()))


def _is_bsim4_bint_node(node: str) -> bool:
    """True for BSIM4 internal substrate body nodes (`*__bint`)."""
    return bool(_BSIM4_BINT_NODE_RE.search(node.strip()))


def _is_em_terminal_branch_vector(vector: str) -> bool:
    """True for injected EM device-terminal 0V Vsrc branch currents (`v.<inst>.valb_em_*#branch`)."""
    return bool(_EM_TERMINAL_BRANCH_RE.fullmatch(vector.strip()))


def _is_heat_terminal_branch_vector(vector: str) -> bool:
    """True for injected thermal device-terminal 0V Vsrc branch currents (`v.<inst>.valb_heat_*#branch`)."""
    return bool(_HEAT_TERMINAL_BRANCH_RE.fullmatch(vector.strip()))


def _is_em_terminal_voltage_vector(vector: str) -> bool:
    """True for injected EM device-terminal OP bias node voltages (`v(<inst>.alb_em_*)`)."""
    return bool(_EM_TERMINAL_VOLTAGE_RE.fullmatch(vector.strip()))


def is_ac_only_deck(source: str) -> bool:
    """True when the deck runs `.ac`/`ac` with no `.op`/`.dc`/`.tran`/`.sp`/`.noise` analyses."""
    has_ac = False
    control = False
    for line in source.splitlines()[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith(('*', ';', '$')):
            continue
        low = stripped.lower()
        if low.startswith('.control'):
            control = True
            continue
        if low.startswith('.endc'):
            control = False
            continue
        if control:
            for cmd in _split_control_commands(line):
                toks = cmd.split()
                if not toks:
                    continue
                verb = toks[0].lower()
                if verb == 'ac':
                    has_ac = True
                elif verb in ('op', 'dc', 'tran', 'sp', 'noise') or verb in _UNSUPPORTED_ANALYSES:
                    return False
        else:
            code = re.split(r'(?:;|//|(?:^|\s)\$)', stripped, maxsplit=1)[0].strip()
            if not code:
                continue
            verb = code.split()[0].lower()
            if verb == '.ac':
                has_ac = True
            elif verb.startswith('.') and verb[1:] in (_ALL_ANALYSES - {'ac'}):
                return False
    return has_ac


def _try_numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


def is_listing_only_deck(source: str) -> bool:
    """Detect preprocessing decks (e.g. adb36 `listing r`) with no simulation analyses."""
    has_listing = False
    control = False
    for line in source.splitlines()[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith(('*', ';', '$')):
            continue
        for command in stripped.split(';'):
            token = command.strip().lower()
            if not token or token.startswith(('*', ';', '$')):
                continue
            verb = token.split()[0]
            if verb.startswith('.control'):
                control = True
                continue
            if verb.startswith('.endc'):
                control = False
                continue
            if not control and verb.startswith('.') and verb[1:] in _ALL_ANALYSES:
                return False
            if control:
                if verb in _ALL_ANALYSES or verb == 'run':
                    return False
                if verb == 'listing':
                    has_listing = True
    return has_listing


def _expanded_terminal_slice(tokens: list[str]) -> tuple[int, int]:
    """Return [start, end) token indices of terminal nodes on an expanded primitive card."""
    if len(tokens) < 3:
        return (1, 1)
    elem = tokens[0][0].lower()
    if elem in ('r', 'c', 'l', 'd', 'v', 'i', 'b', 'f', 'h'):
        return (1, min(3, len(tokens)))
    if elem == 'm':
        return (1, min(5, len(tokens)))
    if elem in ('e', 'g'):
        if any(t.lower().startswith(('vol=', 'cur=', 'value=', 'laplace=', 'table=')) for t in tokens[3:]):
            return (1, min(3, len(tokens)))
        return (1, min(5, len(tokens)))
    param_idx = next((i for i, t in enumerate(tokens[1:], 1) if '=' in t), len(tokens))
    if elem == 'q':
        # q.<inst>.<name> c b e [s] model [params...]
        return (1, max(1, min(5, param_idx - 1)))
    if elem == 'x':
        return (1, max(1, param_idx - 1))
    return (1, min(3, len(tokens)))


def _discover_expanded_dut(lines: list[str], top: str, ports: list[str], source: str) -> tuple[str | None, dict[str, str]]:
    """Locate an expanded primitive DUT instance (e.g. adb36 `m.xota.*`) and its port map."""
    inst_counts: dict[str, int] = {}
    inst_nodes: dict[str, set[str]] = {}
    control = False
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith(('*', ';', '$')):
            continue
        low = stripped.lower()
        if low.startswith('.control'):
            control = True
            continue
        if low.startswith('.endc'):
            control = False
            continue
        if control or stripped.startswith('.'):
            continue
        tokens = stripped.split()
        match = re.match(r'^([a-z])\.(x[a-z0-9_]+)\.', tokens[0], re.I)
        if not match:
            continue
        inst = match.group(2).lower()
        inst_counts[inst] = inst_counts.get(inst, 0) + 1
        start, end = _expanded_terminal_slice(tokens)
        prefix = inst + '.'
        nodes = inst_nodes.setdefault(inst, set())
        for tok in tokens[start:end]:
            if not tok.lower().startswith(prefix):
                nodes.add(tok)
    if not inst_counts:
        return None, {}
    if len(inst_counts) != 1:
        # Prefer an instance whose external nodes cover all non-floating ports.
        port_set = {p.casefold() for p in ports}
        ranked = [
            inst for inst, nodes in inst_nodes.items()
            if {n.casefold() for n in nodes} & port_set
        ]
        if len(ranked) != 1:
            return None, {}
        inst = ranked[0]
    else:
        inst = next(iter(inst_counts))
    external_by_cf = {n.casefold(): n for n in inst_nodes.get(inst, set())}
    port_map: dict[str, str] = {}
    # Try exact correspondence against dut.spice if present in parent capture dir.
    root = os.environ.get('ALB_NATIVE_CAPTURE_DIRECTORY')
    dut = Path(root).parent / 'dut.spice' if root else None
    if dut and not dut.is_file():
        dut = dut.with_name('perturbed.spice')
    if dut and dut.is_file():
        dut_text = dut.read_text()
        dut_devices: dict[str, list[str]] = {}
        in_top = False
        for dline in dut_text.splitlines():
            dt = dline.split()
            if not dt:
                continue
            if dt[0].lower() == '.subckt':
                in_top = len(dt) > 1 and dt[1].casefold() == top.casefold()
                continue
            if dt[0].lower() == '.ends':
                in_top = False
                continue
            if in_top and not dt[0].startswith(('*', '.', '+')):
                s, e = _expanded_terminal_slice(dt)
                dut_devices[dt[0].casefold()] = dt[s:e]
        prefix = inst + '.'
        port_cf = {p.casefold(): p for p in ports}
        for line in lines[1:]:
            tokens = line.split()
            if not tokens:
                continue
            head = tokens[0].casefold()
            if '.' not in head:
                continue
            parts = head.split('.')
            if len(parts) < 3 or parts[1] != inst:
                continue
            dev_name = parts[2]
            if dev_name in dut_devices:
                s, e = _expanded_terminal_slice(tokens)
                exp_nodes = tokens[s:e]
                orig_nodes = dut_devices[dev_name]
                if len(exp_nodes) == len(orig_nodes):
                    for orig_n, exp_n in zip(orig_nodes, exp_nodes):
                        key = orig_n.casefold()
                        if key in port_cf and not exp_n.lower().startswith(prefix):
                            port_map.setdefault(port_cf[key], exp_n)
    for port in ports:
        if port not in port_map and port.casefold() in external_by_cf:
            port_map[port] = external_by_cf[port.casefold()]
    if not port_map:
        return None, {}
    for port in ports:
        port_map.setdefault(port, port)
    return inst, port_map


def _sensor_port_node(sensor):
    return sensor.get('port_node', sensor['source'][1:])


def op_em_terminal_voltage_vectors(source, sensors, top):
    """Return active device terminal voltage vectors for unified OP bias export.

    Includes both `v(<inst>.alb_em_<k>)` (wrapped 0V sensor terminals) and the
    uninstrumented KCL-complement terminal node `v(<port_node or inst.node>)` of
    any `X`/`M`/`Q`/`D` device whose earlier terminals are `alb_em_*`.
    Saving these active device terminal nodes ONLY on real `.op` plots (point_count == 1,
    typically 40-800 nodes = ~3 KB) allows downstream thermal bias extraction to reuse EM
    OP captures with zero extra ngspice runs while never dumping 40,000+ RCX internal mesh
    sub-nodes into AC or TRAN `.raw` files.
    """
    root = os.environ.get('ALB_NATIVE_CAPTURE_DIRECTORY')
    dut = Path(root).parent / 'dut.spice' if root else None
    if dut and not dut.is_file():
        dut = dut.with_name('perturbed.spice')
    text = dut.read_text() if dut and dut.is_file() else source
    voltages = set()
    for instance in {s['dut_instance'].lower() for s in sensors}:
        port_nodes = {
            s['port'].lower(): _sensor_port_node(s).lower()
            for s in sensors
            if s['dut_instance'].lower() == instance
        }
        scope = False
        for line in text.splitlines():
            t = line.split()
            if not t:
                continue
            head = t[0].lower()
            if head == '.subckt':
                scope = len(t) > 1 and t[1].lower() == top.lower()
                continue
            if head == '.ends':
                scope = False
                continue
            if not scope:
                continue
            if head.startswith('valb_em_') and len(t) >= 3:
                node = t[2].lower()
                if node != '0':
                    voltages.add(f'v({instance}.{node})')
            elif head[0] in ('x', 'm', 'q', 'd'):
                pidx = next((i for i, tok in enumerate(t) if '=' in tok), len(t))
                end = pidx - 1
                if end >= 3 and all(tok.lower().startswith('alb_em_') for tok in t[1:end - 1]):
                    last_node = t[end - 1].lower()
                    if last_node != '0' and not last_node.startswith('alb_em_'):
                        ref = port_nodes.get(last_node, f'{instance}.{last_node}')
                        voltages.add(f'v({ref})')
        if any(s.get('expanded_dut') for s in sensors if s['dut_instance'].lower() == instance):
            exp_prefix = 'v.' + instance + '.valb_em_'
            inst_mid = '.' + instance + '.'
            for line in source.splitlines():
                t = line.split()
                if not t:
                    continue
                head = t[0].lower()
                if len(t) >= 3 and head.startswith(exp_prefix):
                    node = t[2].lower()
                    if node != '0':
                        voltages.add(f'v({node})')
                elif head[0] in ('x', 'm', 'q', 'd') and inst_mid in head:
                    s_idx, e_idx = _expanded_terminal_slice(t)
                    if (e_idx - s_idx) >= 2 and all('.alb_em_' in tok.lower() for tok in t[s_idx:e_idx - 1]):
                        last_node = t[e_idx - 1].lower()
                        if last_node != '0' and '.alb_em_' not in last_node:
                            voltages.add(f'v({last_node})')
    return sorted(voltages)


_VOLTAGE_VECTOR_FUNCS = frozenset({'v', 'vdb', 'vm', 'vp', 'vph', 'vr', 'vi'})
_CURRENT_VECTOR_FUNCS = frozenset({'i', 'idb', 'im', 'ip', 'iph', 'ir', 'ii'})
_COMPLEX_MATH_VECTOR_FUNCS = frozenset({'db', 'mag', 'ph', 'real', 'imag', 'cph', 'group_delay'})
_ALL_VECTOR_FUNCS = _VOLTAGE_VECTOR_FUNCS | _CURRENT_VECTOR_FUNCS | _COMPLEX_MATH_VECTOR_FUNCS
_DYNAMIC_CONTROL_FLOW_VERBS = frozenset({'foreach', 'while', 'dowhile', 'repeat', 'goto'})
_DYNAMIC_CONTROL_CMD_VERBS = frozenset({'source', 'compose', 'settype', 'eval'})
_NON_VECTOR_DECK_DIRECTIVES = frozenset({
    '.include', '.inc', '.lib', '.title', '.option', '.options', '.temp',
    '.model', '.subckt', '.ends', '.end', '.global', '.param', '.func',
    '.csparam', '.control', '.endc',
})
_DYNAMIC_VAR_SUBST_RE = re.compile(
    r'(?<![\\])\$(?:[&#?]?[A-Za-z_]\w*|\{[^}]*\}|[&#?][A-Za-z0-9_]*|[0-9*#@?!<])'
)
_BACKTICK_RE = re.compile(r'(?<![\\])`')
_PLOT_PREFIX_RE = re.compile(r'^(?:op|dc|ac|tran|sp|noise)\d+\.(.+)$', re.I)
_SPICE_NUMBER_TOKEN_RE = re.compile(
    r'(?i)^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?(?:meg|mil|t|g|k|m|u|n|p|f|a)?$'
)
_VALID_VOLTAGE_NODE_RE = re.compile(r'^[A-Za-z0-9_.:#/\\]+(?:[+-])?$')
_VALID_CURRENT_SRC_RE = re.compile(r'^[A-Za-z0-9_.:#/\\@\[\]]+(?:[+-])?$')
_SPICE_NON_NODE_IDENTS = frozenset({
    'ac', 'dc', 'tran', 'op', 'sp', 'noise', 'find', 'when', 'trig', 'targ',
    'avg', 'rms', 'min', 'max', 'pp', 'integ', 'deriv', 'param', 'at', 'from',
    'to', 'td', 'cross', 'rise', 'fall', 'val', 'last', 'goal', 'minval',
    'weight', 'pi', 'e', 'c', 'boltz', 'echarge', 'kelvin', 'i', 'j', 'true',
    'false', 'time', 'frequency', 'freq', 'temp', 'temper', 'hertz', 'omega',
    'v-sweep', 'i-sweep', 'abs', 'sqrt', 'sin', 'cos', 'tan', 'asin', 'acos',
    'atan', 'atan2', 'sinh', 'cosh', 'tanh', 'asinh', 'acosh', 'atanh', 'exp',
    'ln', 'log', 'log10', 'pwr', 'pow', 'mean', 'vecmin', 'vecmax', 'length',
    'norm', 'conj', 'floor', 'ceil', 'round', 'sgn', 'unwr', 'unwrap',
    'unitvec', 'vector', 're', 'phase', 'all', 'allv', 'alli', 'none',
    'nosub', 'nointernals', 'dec', 'oct', 'lin', 'vs', 'xlimit', 'ylimit',
    'xlabel', 'ylabel', 'title', 'linear', 'loglog', 'xlog', 'ylog', 'polar',
    'smith', 'smithgrid', 'col', 'line', 'not',
} | _ALL_VECTOR_FUNCS)


def _strip_plot_prefix(token: str) -> str:
    m = _PLOT_PREFIX_RE.match(token)
    if m and m.group(1):
        return m.group(1)
    return token


def _strip_quoted_strings(text: str, *, keep_single_quoted: bool = False) -> str:
    """Replace quoted literals with spaces so string text never triggers vector/wildcard hits."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"' or (ch == "'" and not keep_single_quoted):
            q = ch
            out.append(' ')
            i += 1
            while i < n and text[i] != q:
                i += 1
            if i < n:
                i += 1
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def _extract_quoted_literals(text: str) -> tuple[list[tuple[str, str, int, int]], bool]:
    """Return `([(quote_char, content, start, end), ...], has_unclosed_quote)`."""
    literals: list[tuple[str, str, int, int]] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'"):
            start = i
            q = ch
            i += 1
            content_start = i
            while i < n and text[i] != q:
                i += 1
            if i >= n:
                return literals, True
            literals.append((q, text[content_start:i], start, i + 1))
            i += 1
        else:
            i += 1
    return literals, False


def _has_unbalanced_parens(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
            if depth < 0:
                return True
    return depth != 0


def _iter_func_calls(text: str, func_names: frozenset[str]):
    """Yield `(func_name_lower, inner_or_None, start, end, unbalanced)` for matching calls."""
    n = len(text)
    i = 0
    while i < n:
        m = re.search(r'(?<![A-Za-z0-9_.$@])([A-Za-z_][A-Za-z0-9_]*)\s*\(', text[i:])
        if not m:
            break
        start = i + m.start()
        fname = m.group(1).lower()
        open_idx = i + m.end() - 1
        if fname in func_names:
            depth = 1
            j = open_idx + 1
            while j < n and depth > 0:
                if text[j] == '(':
                    depth += 1
                elif text[j] == ')':
                    depth -= 1
                j += 1
            if depth != 0:
                yield (fname, None, start, n, True)
                i = open_idx + 1
            else:
                yield (fname, text[open_idx + 1:j - 1], start, j, False)
                # Continue inside inner expression so nested calls like db(v(n1)) are also visited.
                i = open_idx + 1
        else:
            i = open_idx + 1


def _split_top_level_commas(expr: str) -> list[str]:
    parts = []
    buf = []
    depth = 0
    for ch in expr:
        if ch == '(':
            depth += 1
            buf.append(ch)
        elif ch == ')':
            depth -= 1
            buf.append(ch)
        elif ch == ',' and depth == 0:
            parts.append(''.join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append(''.join(buf))
    return parts


def _strip_deck_eol_comment(text: str) -> str:
    return re.split(r'(?:;|//|(?:^|\s)\$)', text, maxsplit=1)[0].rstrip()


def _has_wildcard_in_expr(text: str, *, allow_standalone_star: bool = True) -> bool:
    """Detect glob wildcards (`xdut.*`, `n?`, `v(*)`) without false-positives on multiplication `2 * v(a)`."""
    if re.search(r'[A-Za-z0-9_.#]\.\*|\.\*|[A-Za-z0-9_.#]\?|\?[A-Za-z0-9_.#]', text):
        return True
    if not allow_standalone_star and re.search(r'(?:^|\s)\*(?:\s|$)', text):
        return True
    return False


_IMPLICIT_CONTROL_LINE_RE = re.compile(r'^[ \t]*\*#[ \t]*(.*)$')


def scan_spice_vector_dependencies(source: str) -> dict:
    """Conservatively scan SPICE deck & .control/`*#` expressions for vector dependencies.

    Recognizes all ngspice voltage/current/complex-math vector functions (`v`, `i`,
    `vdb`, `vm`, `vp`, `vph`, `vr`, `vi`, `idb`, `im`, `ip`, `iph`, `ir`, `ii`,
    `db`, `mag`, `ph`, `real`, `imag`, `cph`, `group_delay`), `@dev[param]`,
    `#branch`, and bare node arguments in `.meas`/`meas`/`let`/`print`/`plot`/
    `wrdata`/`write`/`echo`. Sets `disable_pruning=True` whenever dynamic,
    wildcard, `allv`/`alli`, `print/plot/wrdata/meas/let all`, or unparseable
    vector references are encountered so pruning never drops a live dependency.
    """
    vectors: set[str] = set()
    reasons: list[str] = []

    def _flag_disable(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    # Split source into logical non-comment deck cards (outside .control) and
    # individual control commands (inside .control or `*#` implicit control lines).
    deck_cards: list[str] = []
    ctrl_cmds: list[str] = []
    in_ctrl = False
    for raw_line in source.splitlines():
        m_imp = _IMPLICIT_CONTROL_LINE_RE.match(raw_line)
        if m_imp is not None:
            for cmd in _split_control_commands(m_imp.group(1)):
                if cmd:
                    ctrl_cmds.append(cmd)
            continue
        st = raw_line.strip()
        low = st.lower()
        if low.startswith('.control'):
            in_ctrl = True
            continue
        if low.startswith('.endc'):
            in_ctrl = False
            continue
        if in_ctrl:
            for cmd in _split_control_commands(raw_line):
                if cmd:
                    ctrl_cmds.append(cmd)
        else:
            if not st or st.startswith(('*', ';', '//', '$')):
                continue
            clean = _strip_deck_eol_comment(raw_line).strip()
            if not clean:
                continue
            if clean.startswith('+') and deck_cards:
                rest = clean[1:].strip()
                if rest:
                    deck_cards[-1] = deck_cards[-1] + ' ' + rest
            else:
                deck_cards.append(clean)

    # Collect derived `let` variables, `.meas`/`meas` result names, `.param`, and
    # `.csparam` names across the whole deck so bare-identifier scanning never treats
    # them as circuit nodes and standalone numeric `$&<scalar>` substitutions can be
    # recognized without false-positive `save all` fallback.
    derived: set[str] = set()
    meas_names: set[str] = set()
    param_names: set[str] = set()
    csparam_names: set[str] = set()
    for cmd in ctrl_cmds:
        m_let = re.match(r'(?i)^let\s+([A-Za-z_][\w.]*)\s*=', cmd)
        if m_let:
            derived.add(m_let.group(1).lower())
        m_meas = re.match(r'(?i)^meas(?:ure)?\s+\S+\s+([A-Za-z_][\w.]*)\b', cmd)
        if m_meas:
            meas_names.add(m_meas.group(1).lower())
    for card in deck_cards:
        m_dmeas = re.match(r'(?i)^\.meas(?:ure)?\s+\S+\s+([A-Za-z_][\w.]*)\b', card)
        if m_dmeas:
            meas_names.add(m_dmeas.group(1).lower())
        if re.match(r'(?i)^\.param\b', card):
            for pname in re.findall(r'(?i)\b([A-Za-z_]\w*)\s*=', card[6:]):
                param_names.add(pname.lower())
        if re.match(r'(?i)^\.csparam\b', card):
            for cname in re.findall(r'(?i)\b([A-Za-z_]\w*)\s*=', card[8:]):
                csparam_names.add(cname.lower())

    known_scalars = derived | meas_names | csparam_names
    non_node_set = _SPICE_NON_NODE_IDENTS | derived | meas_names | param_names | csparam_names
    _SAFE_SCALAR_NEIGHBOR_RE = re.compile(r'[A-Za-z0-9_.#@{}$]')

    def _has_unsafe_dynamic_var_subst(text: str, *, allow_known_scalars: bool = True) -> bool:
        """True if `text` contains any `$` substitution other than a standalone `$&<known_scalar>`.

        In ngspice, `$&name` expands to the numeric value of an already-defined scalar
        (`let`, `meas`/`.meas`, or `.csparam`) whose own vector dependencies were already
        statically scanned. Reject any `$&name` adjacent to identifier/node/brace chars
        (e.g. `v(n$&i)`), any unknown `$&name`, or any shell `$var`/`${var}`/`$?`/`$#`.
        """
        for m in _DYNAMIC_VAR_SUBST_RE.finditer(text):
            if not allow_known_scalars:
                return True
            tok = m.group(0)
            m_sc = re.fullmatch(r'\$&([A-Za-z_]\w*)', tok)
            if not m_sc or m_sc.group(1).lower() not in known_scalars:
                return True
            if m.start() > 0 and _SAFE_SCALAR_NEIGHBOR_RE.fullmatch(text[m.start() - 1]):
                return True
            if m.end() < len(text) and _SAFE_SCALAR_NEIGHBOR_RE.fullmatch(text[m.end()]):
                return True
        return False

    def _scan_vector_funcs_and_at(expr: str, *, keep_single_quoted: bool = False) -> None:
        cleaned = _strip_quoted_strings(expr, keep_single_quoted=keep_single_quoted)
        # Dynamic/wildcard @dev[param] references -> disable pruning
        if re.search(r'@[^\s()\[\],;]*[$*?]|@[\w.:#]+\[[^\]]*[$*?]', cleaned):
            _flag_disable('dynamic_device_param_ref')
        for at_ref in re.findall(r'@[\w.:#]+\[[^]\s$*?]+\]', cleaned):
            vectors.add(at_ref)
        for fname, inner, _s, _e, unbal in _iter_func_calls(cleaned, _ALL_VECTOR_FUNCS):
            if unbal or inner is None:
                _flag_disable('unbalanced_vector_function')
                continue
            if fname in _VOLTAGE_VECTOR_FUNCS:
                parts = _split_top_level_commas(inner)
                if not inner.strip() or len(parts) > 2:
                    _flag_disable('unparseable_voltage_vector_arg')
                    continue
                for raw_arg in parts:
                    arg = raw_arg.strip()
                    if not arg or arg.lower() in ('all', 'allv', 'alli') or not _VALID_VOLTAGE_NODE_RE.fullmatch(arg):
                        _flag_disable('dynamic_or_unparseable_voltage_vector')
                        continue
                    node = _strip_plot_prefix(arg)
                    if node != '0':
                        vectors.add('v(' + node + ')')
            elif fname in _CURRENT_VECTOR_FUNCS:
                parts = _split_top_level_commas(inner)
                if not inner.strip() or len(parts) != 1:
                    _flag_disable('unparseable_current_vector_arg')
                    continue
                arg = parts[0].strip()
                if not arg or arg.lower() in ('all', 'allv', 'alli') or not _VALID_CURRENT_SRC_RE.fullmatch(arg):
                    _flag_disable('dynamic_or_unparseable_current_vector')
                    continue
                src = _strip_plot_prefix(arg)
                if src.lower().endswith('#branch') or src.startswith('@'):
                    vectors.add(src)
                else:
                    vectors.add('i(' + src + ')')
            elif fname in _COMPLEX_MATH_VECTOR_FUNCS:
                if not inner.strip():
                    _flag_disable('unparseable_math_vector_arg')
                    continue
                # Mask already-handled nested function calls and @dev[param] before scanning bare nodes
                residual = re.sub(r'@[\w.:#]+\[[^]\s]+\]', ' ', inner)
                masked = list(residual)
                for _nf, _ni, ns, ne, _nu in _iter_func_calls(residual, _ALL_VECTOR_FUNCS):
                    for idx in range(ns, ne):
                        masked[idx] = ' '
                residual = ''.join(masked)
                if _has_wildcard_in_expr(residual) or _DYNAMIC_VAR_SUBST_RE.search(residual) or _BACKTICK_RE.search(residual):
                    _flag_disable('dynamic_or_wildcard_math_vector_arg')
                for tok_m in re.finditer(r'(?<![A-Za-z0-9_.@$])([A-Za-z_][A-Za-z0-9_.#]*)(?!\s*\()', residual):
                    tok = tok_m.group(1)
                    tok_low = tok.lower()
                    if tok_low in ('all', 'allv', 'alli'):
                        _flag_disable('indeterminate_all_in_math_vector')
                        continue
                    if tok_low in non_node_set or _SPICE_NUMBER_TOKEN_RE.fullmatch(tok):
                        continue
                    stripped = _strip_plot_prefix(tok)
                    if stripped.lower().endswith('#branch'):
                        vectors.add(stripped.lower())
                    elif stripped != '0':
                        vectors.add('v(' + stripped + ')')

    def _scan_bare_dotted_nodes(expr: str) -> None:
        # Remove vector function calls and @dev[param] so only bare node/branch tokens remain.
        residual = re.sub(r'@[\w.:#]+\[[^]\s]+\]', ' ', expr)
        masked = list(residual)
        for _nf, _ni, ns, ne, _nu in _iter_func_calls(residual, _ALL_VECTOR_FUNCS):
            for idx in range(ns, ne):
                masked[idx] = ' '
        residual = ''.join(masked)
        for tok_m in re.finditer(r'(?<![A-Za-z0-9_.@$])([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+(?:#branch)?)(?!\s*\()', residual):
            tok = tok_m.group(1)
            tok_low = tok.lower()
            if tok_low in non_node_set or _SPICE_NUMBER_TOKEN_RE.fullmatch(tok):
                continue
            stripped = _strip_plot_prefix(tok)
            if stripped.lower().endswith('#branch'):
                vectors.add(stripped.lower())
            elif '.' in stripped or stripped.lower() not in non_node_set:
                if stripped != '0':
                    vectors.add('v(' + stripped + ')')

    _IF_COND_KEYWORDS = frozenset({
        'and', 'or', 'not', 'eq', 'ne', 'gt', 'lt', 'ge', 'le', 'then',
    })

    def _scan_bare_cond_identifiers(expr: str) -> None:
        residual = re.sub(r'@[\w.:#]+\[[^]\s]+\]', ' ', expr)
        masked = list(residual)
        for _nf, _ni, ns, ne, _nu in _iter_func_calls(residual, _ALL_VECTOR_FUNCS):
            for idx in range(ns, ne):
                masked[idx] = ' '
        residual = ''.join(masked)
        for tok_m in re.finditer(r'(?<![A-Za-z0-9_.@$])([A-Za-z_][A-Za-z0-9_.#]*)(?!\s*\()', residual):
            tok = tok_m.group(1)
            tok_low = tok.lower()
            if tok_low in _IF_COND_KEYWORDS or tok_low in non_node_set or _SPICE_NUMBER_TOKEN_RE.fullmatch(tok):
                continue
            stripped = _strip_plot_prefix(tok)
            if stripped.lower().endswith('#branch'):
                vectors.add(stripped.lower())
            elif stripped != '0':
                vectors.add('v(' + stripped + ')')

    def _scan_quoted_vector_literals(
        text: str,
        *,
        allow_single_quoted_spice_expr: bool = False,
        allow_plot_labels: bool = False,
        echo_mode: bool = False,
    ) -> None:
        literals, unclosed = _extract_quoted_literals(text)
        if unclosed:
            _flag_disable('unclosed_quote_in_expression')
            return
        for q, content, start_idx, _end_idx in literals:
            has_dyn = bool(
                _has_unsafe_dynamic_var_subst(content, allow_known_scalars=echo_mode)
                or _BACKTICK_RE.search(content)
            )
            if has_dyn:
                _flag_disable('dynamic_quoted_expression')
            if allow_plot_labels and not has_dyn:
                prefix = text[:start_idx].rstrip()
                if re.search(r'(?i)(?:^|\s)(?:xlabel|ylabel|title)\s*=?\s*$', prefix):
                    continue
            if allow_single_quoted_spice_expr and q == "'":
                # Single-quoted SPICE expressions in `.meas`/`meas` are scanned directly
                # in the main body with `keep_single_quoted=True`.
                continue
            if echo_mode:
                has_vec_syntax = bool(
                    re.search(
                        r'(?i)(?<![A-Za-z0-9_.$@])(?:v|i|vdb|vm|vp|vph|vr|vi|idb|im|ip|iph|ir|ii|db|mag|ph|real|imag|cph|group_delay)\s*\(',
                        content,
                    )
                    or re.search(r'@[\w.:#]+\[', content)
                    or re.search(r'(?i)#branch\b', content)
                    or re.search(r'(?<![A-Za-z0-9_.@$])[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+', content)
                )
                if has_vec_syntax:
                    if _has_unbalanced_parens(content) or _has_wildcard_in_expr(content):
                        _flag_disable('unparseable_quoted_echo_vector')
                    _scan_vector_funcs_and_at(content)
                    _scan_bare_dotted_nodes(content)
                continue
            # Quoted expression inside vector-consuming statement (`let`, `save`,
            # `.save`, `print`, `.print`, `plot`, `.plot`, `write`/`wrdata` tail,
            # or double-quoted `.meas`/`meas`): extract static vector refs AND
            # conservatively disable pruning so quoted expressions never hide nodes.
            _flag_disable('quoted_vector_expression')
            if _has_unbalanced_parens(content):
                _flag_disable('unbalanced_quoted_expression')
            if _has_wildcard_in_expr(content):
                _flag_disable('wildcard_in_quoted_expression')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', content):
                _flag_disable('indeterminate_all_in_quoted_expression')
            _scan_vector_funcs_and_at(content)
            _scan_bare_dotted_nodes(content)

    # Scan non-control deck cards (skipping title line if first non-empty? Title line rarely matches).
    for card in deck_cards:
        toks = card.split()
        if not toks:
            continue
        verb = toks[0].lower()
        if verb == '.save':
            body = card[len(toks[0]):]
            if _DYNAMIC_VAR_SUBST_RE.search(body) or _BACKTICK_RE.search(body):
                _flag_disable('dynamic_or_wildcard_save')
            _scan_quoted_vector_literals(body)
            _scan_vector_funcs_and_at(body)
            for vec in _strip_quoted_strings(body).split():
                vl = vec.lower()
                if vl in ('allv', 'alli') or '*' in vec or '?' in vec or '$' in vec:
                    _flag_disable('dynamic_or_wildcard_save')
                    continue
                if vl not in derived | {'all', 'none', 'nosub', 'nointernals'} and re.fullmatch(
                    r'(?:[vi]\([^()\s]+\)|@[\w.:#]+\[[^]\s]+\]|[\w.:#+-]+)', vec, re.I
                ):
                    vectors.add(vec)
        elif verb in ('.meas', '.measure'):
            body = card[len(toks[0]):]
            if _has_unsafe_dynamic_var_subst(body, allow_known_scalars=True) or _BACKTICK_RE.search(body):
                _flag_disable('dynamic_variable_in_meas')
            _scan_quoted_vector_literals(body, allow_single_quoted_spice_expr=True)
            body_scan = _strip_quoted_strings(body, keep_single_quoted=True).replace("'", ' ')
            if _has_unbalanced_parens(body_scan):
                _flag_disable('unbalanced_meas_expression')
            if _has_wildcard_in_expr(body_scan):
                _flag_disable('wildcard_in_meas_expression')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', body_scan):
                _flag_disable('indeterminate_all_in_meas')
            _scan_vector_funcs_and_at(body_scan, keep_single_quoted=True)
            _scan_bare_dotted_nodes(body_scan)
        elif verb in ('.print', '.plot'):
            raw_rest = card[len(toks[0]):].lstrip()
            m_kind = re.match(r'(?i)^(?:ac|dc|tran|noise|sp|op|disto)(?:\s+|$)', raw_rest)
            if m_kind:
                raw_rest = raw_rest[m_kind.end():]
            if _DYNAMIC_VAR_SUBST_RE.search(raw_rest) or _BACKTICK_RE.search(raw_rest):
                _flag_disable('dynamic_var_in_print_plot')
            _scan_quoted_vector_literals(raw_rest, allow_plot_labels=(verb == '.plot'))
            body = _strip_quoted_strings(raw_rest)
            if _has_unbalanced_parens(body):
                _flag_disable('unbalanced_print_plot_expression')
            if _has_wildcard_in_expr(body, allow_standalone_star=False):
                _flag_disable('wildcard_in_print_plot')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', body):
                _flag_disable('indeterminate_all_in_print_plot')
            _scan_vector_funcs_and_at(body)
            _scan_bare_dotted_nodes(body)
        elif verb in _NON_VECTOR_DECK_DIRECTIVES:
            continue
        else:
            # Behavioral sources (B/E/G), .ic/.nodeset, etc.: scan explicit vector functions & @dev[param]
            _scan_vector_funcs_and_at(card)

    # Scan .control commands
    for cmd in ctrl_cmds:
        toks = cmd.split()
        if not toks:
            continue
        verb = toks[0].lower()
        if verb.startswith('pre_'):
            _flag_disable('dynamic_pre_command')
        if verb in _DYNAMIC_CONTROL_FLOW_VERBS:
            _flag_disable(f'dynamic_control_flow_{verb}')
        if verb in _DYNAMIC_CONTROL_CMD_VERBS:
            _flag_disable('dynamic_eval_command' if verb == 'eval' else f'dynamic_command_{verb}')
        if verb in ('alter', 'altermod'):
            # Static/known-scalar `alter`/`altermod` (e.g. `alter VUP = 0`, `alter VDN = $&vhigh`,
            # `alter vin ac = 1`) only updates circuit element/model parameters and never introduces
            # undeclared save-list vector dependencies. Fail closed on dynamic `$var`, backticks,
            # wildcards, or quoted expressions.
            alter_body = cmd[len(toks[0]):]
            if (
                _has_unsafe_dynamic_var_subst(alter_body, allow_known_scalars=True)
                or _BACKTICK_RE.search(alter_body)
                or '"' in alter_body
                or "'" in alter_body
                or _has_wildcard_in_expr(alter_body)
            ):
                _flag_disable(f'dynamic_command_{verb}')
            continue
        if verb == 'setplot' and ('$' in cmd or '`' in cmd):
            _flag_disable('dynamic_setplot')
        if _has_unsafe_dynamic_var_subst(cmd, allow_known_scalars=(verb not in ('save', 'setplot'))):
            _flag_disable('dynamic_variable_substitution')
        if _BACKTICK_RE.search(cmd):
            _flag_disable('dynamic_backtick_substitution')
        if verb == 'eval':
            continue
        if verb == 'save':
            body = cmd[len(toks[0]):]
            _scan_quoted_vector_literals(body)
            _scan_vector_funcs_and_at(body)
            for vec in _strip_quoted_strings(body).split():
                vl = vec.lower()
                if vl in ('allv', 'alli') or '*' in vec or '?' in vec or '$' in vec:
                    _flag_disable('dynamic_or_wildcard_save')
                    continue
                if vl not in derived | {'all', 'none', 'nosub', 'nointernals'} and re.fullmatch(
                    r'(?:[vi]\([^()\s]+\)|@[\w.:#]+\[[^]\s]+\]|[\w.:#+-]+)', vec, re.I
                ):
                    vectors.add(vec)
        elif verb in ('write', 'wrdata'):
            # Strip verb + literal filename token cleanly (preserving quoted filenames
            # like `write "out.raw" v(a)` unless they contain dynamic/vector syntax).
            m_tail = re.match(r'''^\s*\S+\s+("[^"]*"|'[^']*'|\S+)([\s\S]*)$''', cmd)
            fname_tok = m_tail.group(1) if m_tail else ''
            tail = m_tail.group(2).strip() if m_tail else ''
            fname_inner = (
                fname_tok[1:-1]
                if len(fname_tok) >= 2 and fname_tok[0] in ('"', "'") and fname_tok[-1] == fname_tok[0]
                else fname_tok
            )
            if (
                _DYNAMIC_VAR_SUBST_RE.search(fname_inner)
                or _BACKTICK_RE.search(fname_inner)
                or re.search(
                    r'(?i)(?<![A-Za-z0-9_.$@])(?:v|i|vdb|vm|vp|vph|vr|vi|idb|im|ip|iph|ir|ii)\s*\(',
                    fname_inner,
                )
                or re.search(r'@[\w.:#]+\[', fname_inner)
            ):
                _flag_disable('dynamic_or_vector_in_write_filename')
                _scan_vector_funcs_and_at(fname_inner)
            _scan_quoted_vector_literals(tail)
            tail_clean = _strip_quoted_strings(tail)
            if _has_unbalanced_parens(tail_clean):
                _flag_disable('unbalanced_write_expression')
            _scan_vector_funcs_and_at(tail_clean)
            for vec in tail_clean.split():
                vl = vec.lower()
                if vl in ('allv', 'alli') or (verb == 'wrdata' and vl == 'all'):
                    _flag_disable('indeterminate_all_in_write_wrdata')
                    continue
                if '*' in vec or '?' in vec or '$' in vec:
                    _flag_disable('dynamic_or_wildcard_in_write_wrdata')
                    continue
                if vl not in derived | {'all', 'none', 'nosub', 'nointernals'} and re.fullmatch(
                    r'(?:[vi]\([^()\s]+\)|@[\w.:#]+\[[^]\s]+\]|[\w.:#+-]+)', vec, re.I
                ):
                    vectors.add(vec)
            _scan_bare_dotted_nodes(tail_clean)
        elif verb in ('meas', 'measure'):
            body = cmd[len(toks[0]):]
            _scan_quoted_vector_literals(body, allow_single_quoted_spice_expr=True)
            body_scan = _strip_quoted_strings(body, keep_single_quoted=True).replace("'", ' ')
            if _has_unbalanced_parens(body_scan):
                _flag_disable('unbalanced_meas_expression')
            if _has_wildcard_in_expr(body_scan):
                _flag_disable('wildcard_in_meas_expression')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', body_scan):
                _flag_disable('indeterminate_all_in_meas')
            _scan_vector_funcs_and_at(body_scan, keep_single_quoted=True)
            _scan_bare_dotted_nodes(body_scan)
        elif verb == 'let':
            if '=' in cmd:
                raw_rhs = cmd.split('=', 1)[1]
                _scan_quoted_vector_literals(raw_rhs)
                rhs = _strip_quoted_strings(raw_rhs)
                if _has_unbalanced_parens(rhs):
                    _flag_disable('unbalanced_let_expression')
                if _has_wildcard_in_expr(rhs):
                    _flag_disable('wildcard_in_let_expression')
                if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', rhs):
                    _flag_disable('indeterminate_all_in_let')
                _scan_vector_funcs_and_at(rhs)
                _scan_bare_dotted_nodes(rhs)
        elif verb in ('print', 'plot'):
            raw_body = cmd[len(toks[0]):]
            _scan_quoted_vector_literals(raw_body, allow_plot_labels=(verb == 'plot'))
            body = _strip_quoted_strings(raw_body)
            if _has_unbalanced_parens(body):
                _flag_disable('unbalanced_print_plot_expression')
            if _has_wildcard_in_expr(body, allow_standalone_star=False):
                _flag_disable('wildcard_in_print_plot')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', body):
                _flag_disable('indeterminate_all_in_print_plot')
            if _DYNAMIC_VAR_SUBST_RE.search(body):
                _flag_disable('dynamic_var_in_print_plot')
            _scan_vector_funcs_and_at(body)
            _scan_bare_dotted_nodes(body)
            for vec in body.split():
                vl = vec.lower()
                if re.fullmatch(r's_\d+_\d+', vl):
                    vectors.add(vl)
        elif verb in ('if', 'elseif', 'elif'):
            raw_body = cmd[len(toks[0]):]
            _scan_quoted_vector_literals(raw_body)
            body = _strip_quoted_strings(raw_body)
            if _has_unbalanced_parens(body):
                _flag_disable('unbalanced_if_expression')
            if _has_wildcard_in_expr(body):
                _flag_disable('wildcard_in_if_expression')
            if re.search(r'(?i)(?<![A-Za-z0-9_.])(?:all|allv|alli)(?![A-Za-z0-9_.])', body):
                _flag_disable('indeterminate_all_in_if')
            _scan_vector_funcs_and_at(body)
            _scan_bare_dotted_nodes(body)
            _scan_bare_cond_identifiers(body)
        elif verb == 'echo':
            raw_body = cmd[len(toks[0]):]
            _scan_quoted_vector_literals(raw_body, echo_mode=True)
            body = _strip_quoted_strings(raw_body)
            _scan_vector_funcs_and_at(body)
        elif verb not in _NO_PLOT_DOT_REWRITE_VERBS:
            _scan_vector_funcs_and_at(cmd)
            _scan_bare_dotted_nodes(_strip_quoted_strings(cmd))

    return {
        'vectors': vectors,
        'disable_pruning': bool(reasons),
        'disable_pruning_reasons': reasons,
    }


def required_capture_vectors(source, sensors, top, *, thermal=False, include_capacitors=False,
                             thermal_nodes=None, return_pruning_state=False):
    """Explicit physical-current and capacitive-voltage saves; no extra MNA rows.

    The private capture directory owns the instrumented DUT. Reading that exact
    file also works when the native runner includes it via a temporary wrapper.

    Lossless pruning:
    - Never drops any vector referenced by `.meas`, `meas`, `let`, `print`,
      `plot`, `wrdata`, `write`, `echo`, `.save`/`save` (including all ngspice
      voltage/current/complex-math vector functions `v`, `i`, `vdb`, `vm`, `vp`,
      `vph`, `vr`, `vi`, `idb`, `im`, `ip`, `iph`, `ir`, `ii`, `db`, `mag`, `ph`,
      `real`, `imag`, `cph`, `group_delay`, and `@dev[param]`), top-level elements,
      DUT port sensors (`valb_port_*`), active EM sensors (`valb_em_*#branch`),
      `ALB_EM_SUBSTRATE_BOUNDARY_NODES`, explicit `thermal_nodes`, `.noise`/`.sp`
      outputs, or native parasitic capacitor currents `@c.<inst>.<cap>[i]`.
    - Conservatively disables pruning whenever dynamic, wildcard, `allv`/`alli`,
      or unparseable vector references appear in `.meas`/`.control` expressions.
    - Prunes unreferenced Magic extresist RCX internal mesh sub-nodes
      (`*.n<digits>`, `*.t<digits>`) and BSIM4 internal substrate body nodes
      (`*__bint`) from parasitic `C*` / `r_sub_*` / `needs_native_op_nodes`
      saves (because transient parasitic C currents use exact native `@c[i]`,
      not `C*dV/dt`, and `substrate_currents` solves for `*__bint` from
      declared rail boundary voltages).
    """
    root = os.environ.get('ALB_NATIVE_CAPTURE_DIRECTORY')
    dut = Path(root).parent / 'dut.spice' if root else None
    if dut and not dut.is_file():
        dut = dut.with_name('perturbed.spice')
    text = dut.read_text() if dut and dut.is_file() else source
    capacitors = []
    physical = {s['source'] + '#branch' for s in sensors}
    native = {"v(" + s["original_node"] + ")" for s in sensors if s["original_node"] != "0"}
    dep_scan = scan_spice_vector_dependencies(source)
    native.update(dep_scan['vectors'])
    disable_pruning = bool(dep_scan['disable_pruning'])
    disable_pruning_reasons = list(dep_scan['disable_pruning_reasons'])
    # Explicit saves must include noise outputs or ngspice skips that analysis.
    if re.search(r'(?im)(?:^|;|\*#)\s*\.?noise\b', source):
        native.update(('inoise_spectrum', 'onoise_spectrum', 'inoise_total', 'onoise_total'))

    needs_native_op_nodes = bool(re.search(r'(?im)^\s*(?:\*#\s*)?write\s+\S+\s+all\s*$', source))
    _in_ctrl_br = False
    for _raw_line in source.splitlines():
        _m_imp_br = _IMPLICIT_CONTROL_LINE_RE.match(_raw_line)
        if _m_imp_br is not None:
            _br_scan_line = _m_imp_br.group(1)
        else:
            _s = _raw_line.strip()
            _sl = _s.lower()
            if _sl.startswith('.control'):
                _in_ctrl_br = True
                continue
            if _sl.startswith('.endc'):
                _in_ctrl_br = False
                continue
            if not _in_ctrl_br or not _s or _s.startswith('*'):
                continue
            _br_scan_line = _raw_line
        for _cmd in _split_control_commands(_br_scan_line):
            _head = _cmd.split()[0].lower() if _cmd.split() else ''
            if _head in _NO_PLOT_DOT_REWRITE_VERBS:
                continue
            for _m in re.finditer(r'(?i)(?<![A-Za-z0-9_.@])((?:[a-z][a-z0-9_]*\.)*[a-z][a-z0-9_]*#branch)\b', _cmd):
                _tok = _m.group(1).lower()
                if '.' in _tok:
                    _pfx, _rest = _tok.split('.', 1)
                    if re.fullmatch(r'(?:op|dc|ac|tran|sp|noise)\d+', _pfx) and '.' not in _rest:
                        native.add(_rest)
                    else:
                        native.add(_tok)
                else:
                    native.add(_tok)
    control = False
    scope = False
    for line in source.splitlines():
        if line.strip().lower().startswith(".control"):
            control = True
        if line.strip().lower().startswith(".endc"):
            control = False
        if line.strip().lower().startswith(".subckt "):
            scope = True
        if line.strip().lower().startswith(".ends"):
            scope = False
        if control or scope:
            continue
        t = line.split()
        if not t or t[0][0].lower() not in 'vrclidqm':
            continue
        if len(t) > 2:
            native.update('v(' + n + ')' for n in t[1:3] if n != '0')
    seen_caps = set()
    has_em_capture_resistors = ('ALB_EM_CAPTURE_RESISTORS' in text or 'alb_layer=' in text)
    has_substrate_boundary_decl = bool(re.search(r'(?m)^\* ALB_EM_SUBSTRATE_BOUNDARY_NODES:', text))
    for instance in {s['dut_instance'].lower() for s in sensors}:
        port_nodes = {s['port'].lower(): _sensor_port_node(s).lower() for s in sensors if s['dut_instance'].lower() == instance}
        def voltage(node):
            node = node.lower()
            return 'v(' + port_nodes.get(node, instance + '.' + node) + ')'
        for nodes in re.findall(r'(?m)^\* ALB_EM_SUBSTRATE_BOUNDARY_NODES: (.+)$', text):
            physical.update(voltage(n) for n in nodes.split() if n != '0')
        if thermal and thermal_nodes is not None:
            for s in sensors:
                if s['dut_instance'].lower() == instance:
                    physical.add('v(' + _sensor_port_node(s).lower() + ')')
            for node_name in thermal_nodes:
                if node_name and str(node_name) != '0':
                    physical.add(voltage(str(node_name)))
        scope = False
        for line in text.splitlines():
            t = line.split()
            if not t:
                continue
            if t[0].lower() == '.subckt':
                scope = t[1].lower() == top.lower()
            if t[0].lower() == '.ends':
                scope = False
            if not scope:
                continue
            if include_capacitors and t[0][0].lower() == 'c' and len(t) >= 4:
                vec = '@c.' + instance + '.' + t[0].lower() + '[i]'
                if vec not in seen_caps:
                    seen_caps.add(vec)
                    capacitors.append({
                        'dut_instance': instance, 'device': t[0].lower(),
                        'positive_node': t[1].lower(), 'negative_node': t[2].lower(),
                        'vector': vec,
                    })
            if needs_native_op_nodes and t[0][0].lower() in ('x', 'm', 'q', 'd'):
                end = next((i for i, v in enumerate(t) if '=' in v), len(t)) - 1
                native.update(voltage(n) for n in t[1:end] if n != '0' and (disable_pruning or not _is_bsim4_bint_node(n)))
            if thermal and thermal_nodes is not None and not disable_pruning:
                if t[0].lower().startswith('valb_heat_'):
                    physical.add('v.' + instance + '.' + t[0].lower() + '#branch')
                if t[0].lower().startswith('valb_em_'):
                    physical.add('v.' + instance + '.' + t[0].lower() + '#branch')
                continue
            if thermal and t[0][0].lower() in ('x', 'm', 'q', 'd', 'r', 'c', 'v', 'b', 'i', 'l'):
                if t[0][0].lower() in ('x', 'm', 'q', 'd'):
                    end = next((i for i, v in enumerate(t) if '=' in v), len(t)) - 1
                else:
                    end = 3
                physical.update(voltage(n) for n in t[1:end] if n != '0')
                if t[0].lower().startswith('valb_heat_'):
                    physical.add('v.' + instance + '.' + t[0].lower() + '#branch')
            if t[0].lower().startswith('valb_em_'):
                physical.add('v.' + instance + '.' + t[0].lower() + '#branch')
            elif t[0][0].lower() == 'c':
                # Native `@c.<inst>.<cap>[i]` captures exact transient parasitic C current;
                # never dump tens of thousands of unreferenced RCX `.n#`/`.t#` sub-nodes
                # or BSIM4 `*__bint` body nodes into `.raw` files unless pruning is disabled.
                physical.update(
                    voltage(n) for n in t[1:3]
                    if n != '0' and (disable_pruning or (not _is_rcx_mesh_subnode(n) and not _is_bsim4_bint_node(n)))
                )
            elif t[0].lower().startswith('r_sub_'):
                # `substrate_currents` solves for `*__bint` internally and reads only rail
                # boundary voltages (already declared via ALB_EM_SUBSTRATE_BOUNDARY_NODES).
                for n in t[1:3]:
                    if n == '0' or (not disable_pruning and _is_bsim4_bint_node(n)):
                        continue
                    if not disable_pruning and has_substrate_boundary_decl and _is_rcx_mesh_subnode(n):
                        continue
                    physical.add(voltage(n))
            elif t[0][0].lower() == 'r' and (has_em_capture_resistors or disable_pruning):
                physical.update(voltage(n) for n in t[1:3] if n != '0')
        # Also inspect expanded primitive cards in source when dut.spice is absent or already flattened.
        if any(s.get('expanded_dut') for s in sensors if s['dut_instance'].lower() == instance):
            exp_prefix = '.' + instance + '.'
            for line in source.splitlines():
                t = line.split()
                if not t or exp_prefix not in t[0].lower():
                    continue
                head = t[0].lower()
                if head.startswith('v.' + instance + '.valb_em_'):
                    physical.add(head + '#branch')
                elif head.startswith('v.' + instance + '.valb_heat_') and thermal:
                    physical.add(head + '#branch')
                elif head.startswith('c.' + instance + '.') and len(t) >= 4:
                    vec = '@' + head + '[i]'
                    if vec not in seen_caps:
                        seen_caps.add(vec)
                        dev = head.split('.', 2)[2]
                        capacitors.append({
                            'dut_instance': instance, 'device': dev,
                            'positive_node': t[1].lower(), 'negative_node': t[2].lower(),
                            'vector': vec,
                        })
                    for n in t[1:3]:
                        if n != '0' and (disable_pruning or (not _is_rcx_mesh_subnode(n) and not _is_bsim4_bint_node(n))):
                            physical.add('v(' + n.lower() + ')')
    result = (sorted(physical), sorted(native))
    if include_capacitors:
        result = result + (capacitors,)
    if return_pruning_state:
        result = result + ({'disable_pruning': disable_pruning, 'reasons': disable_pruning_reasons},)
    return result


def _split_control_commands(line):
    """Split a .control line on unquoted `;`, ignoring full-line `*` comments and inline comments."""
    stripped = line.lstrip()
    if not stripped or stripped.startswith('*'):
        return []
    parts = []
    buf = []
    quote = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
            buf.append(ch)
        elif ch == ';':
            part = ''.join(buf).strip()
            if part and not part.startswith('*'):
                parts.append(part)
            buf = []
        elif ch == '/' and i + 1 < n and line[i + 1] == '/':
            break
        elif ch == '$' and (i == 0 or line[i - 1].isspace()) and (i + 1 == n or line[i + 1].isspace()):
            break
        else:
            buf.append(ch)
        i += 1
    tail = ''.join(buf).strip()
    if tail and not tail.startswith('*'):
        parts.append(tail)
    return parts


_SAFE_NGSPICE_REDIRECT_RE = re.compile(r'^[a-z0-9._/@+-]+$')
_CROSS_PLOT_REF_RE = re.compile(r'(?i)(?<![A-Za-z0-9_$.\\/@])([a-z]+\d+)(?=\.[A-Za-z_])')
_NO_PLOT_DOT_REWRITE_VERBS = frozenset({'echo', 'shell', 'source', 'load', 'cd', 'set', 'unset', 'title', 'option', 'options'})


def _rewrite_dot_refs_outside_quotes(text, recorded_plots):
    out = []
    buf = []
    quote = None
    vi_paren_depth = 0

    def flush():
        if not buf:
            return
        chunk = ''.join(buf)
        buf.clear()
        out.append(_CROSS_PLOT_REF_RE.sub(
            lambda m: f'{{$alb_plot_{m.group(1).lower()}}}' if m.group(1).lower() in recorded_plots else m.group(0),
            chunk,
        ))

    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if quote is not None:
            out.append(ch)
            if ch == quote:
                quote = None
        elif vi_paren_depth > 0:
            out.append(ch)
            if ch == '(':
                vi_paren_depth += 1
            elif ch == ')':
                vi_paren_depth -= 1
        elif ch in ('"', "'"):
            flush()
            quote = ch
            out.append(ch)
        elif ch == '(' and i > 0 and text[i - 1].lower() in ('v', 'i') and (
            i == 1 or not (text[i - 2].isalnum() or text[i - 2] == '_')
        ):
            flush()
            vi_paren_depth = 1
            out.append(ch)
        else:
            buf.append(ch)
        i += 1
    flush()
    return ''.join(out)


def _rewrite_native_plot_refs(command, recorded_plots):
    """Map explicit native plot names (setplot/destroy/cross-plot dot refs) to runtime aliases."""
    if not recorded_plots:
        return command
    stripped = command.strip()
    if not stripped:
        return command
    parts = stripped.split()
    verb = parts[0].lower()
    if verb == 'setplot':
        if len(parts) == 2 and parts[1].lower() in recorded_plots:
            return f'setplot $alb_plot_{parts[1].lower()}'
        return command
    if verb == 'destroy':
        rewritten = [parts[0]]
        for tok in parts[1:]:
            if tok.lower() in recorded_plots:
                rewritten.append(f'$alb_plot_{tok.lower()}')
            else:
                rewritten.append(tok)
        return ' '.join(rewritten)
    if verb in _NO_PLOT_DOT_REWRITE_VERBS:
        return command
    if verb in ('write', 'wrdata'):
        m = re.match(r'''^(\s*\S+\s+(?:"[^"]*"|'[^']*'|\S+))([\s\S]*)$''', command)
        if not m or not m.group(2):
            return command
        return m.group(1) + _rewrite_dot_refs_outside_quotes(m.group(2), recorded_plots)
    return _rewrite_dot_refs_outside_quotes(command, recorded_plots)


def _safe_aux_op_root(explicit_root=None):
    """Return an existing strictly lowercase absolute base dir safe for ngspice redirects."""
    if explicit_root is not None:
        candidate = str(explicit_root).rstrip('/') or '/'
        if not Path(candidate).is_absolute() or not _SAFE_NGSPICE_REDIRECT_RE.fullmatch(candidate):
            raise ValueError(f'aux_op_root must be a lowercase safe absolute path: {explicit_root!r}')
        return Path(candidate)
    tmpdir = os.environ.get('TMPDIR', '').rstrip('/')
    if tmpdir and Path(tmpdir).is_absolute() and Path(tmpdir).is_dir() and _SAFE_NGSPICE_REDIRECT_RE.fullmatch(tmpdir):
        return Path(tmpdir)
    return Path('/tmp')


def materialize_op_log_wrappers(instrumentation):
    """Create 0700 per-call auxiliary OP wrapper directories and scripts."""
    wrappers = (instrumentation or {}).get('op_log_wrappers') or {}
    created = []
    for wrapper_path_str, meta in wrappers.items():
        aux_dir = Path(meta['aux_dir'])
        aux_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(aux_dir, 0o700)
        wrapper_path = Path(wrapper_path_str)
        wrapper_path.write_text(meta['script'], encoding='utf-8')
        os.chmod(wrapper_path, 0o700)
        created.append(aux_dir)
    return created


def cleanup_op_log_wrappers(instrumentation):
    """Remove all per-call auxiliary OP wrapper directories unconditionally."""
    import shutil
    wrappers = (instrumentation or {}).get('op_log_wrappers') or {}
    for meta in wrappers.values():
        aux_dir = meta.get('aux_dir') if isinstance(meta, dict) else None
        if aux_dir:
            shutil.rmtree(aux_dir, ignore_errors=True)


def extract_auxiliary_op_blocks(stdout, markers):
    """Remove only complete, unnested, known marker pairs; preserve all else."""
    if not isinstance(stdout, (str, bytes)) or not markers:
        return stdout, []
    text = stdout.decode('latin1') if isinstance(stdout, bytes) else stdout
    marker_re = re.compile(r'ALB_AUX_OP_(BEGIN|END)_([A-Za-z0-9_]+)')
    pending = None
    tainted = False
    offset = kept = 0
    pieces, blocks = [], []
    for line in text.splitlines(keepends=True):
        match = marker_re.fullmatch(line.rstrip('\r\n'))
        if match:
            kind, token = match.groups()
            if kind == 'BEGIN':
                if pending is None:
                    pending = (offset, offset + len(line), token)
                    tainted = False
                else:
                    tainted = True
            elif pending is not None:
                start, inner, begin_token = pending
                if token == begin_token:
                    if not tainted and token in markers:
                        pieces.append(text[kept:start])
                        content = text[inner:offset]
                        blocks.append((token, content.encode('latin1') if isinstance(stdout, bytes) else content))
                        kept = offset + len(line)
                    pending = None
                else:
                    tainted = True
        offset += len(line)
    pieces.append(text[kept:])
    cleaned = ''.join(pieces)
    return (cleaned.encode('latin1') if isinstance(stdout, bytes) else cleaned), blocks


def instrument_deck(source, top, ports, output, *, raw_output=None, aux_op_root=None,
                    include_capacitors=True,
                    prune_ac_em_vectors=True, include_op_em_voltages=True):
    """Keep the native circuit, stimuli, solver and analysis ordering intact."""
    if is_listing_only_deck(source):
        return source, {
            'sensors': [], 'captures': [], 'ac_captures': [], 'ac_bias_captures': {},
            'sp_captures': [], 'sp_bias_captures': {},
            'auxiliary_op_logs': {}, 'op_log_wrappers': {}, 'analysis_coverage': [],
            'method': 'skipped_listing_only_preprocessing', 'skipped': True,
            'reason': 'Preprocessing listing-only deck contains no simulation analysis',
            'native_capacitor_currents': [],
            'pruned_ac_em_vectors_count': 0,
            'op_em_voltage_count': 0,
        }
    if re.search(r'\balb_port_|\balb_current_|\balb_capture_filetype|\balb_prev_plot\b|\balb_aux_before\b|\balb_aux_op_|\balb_plot_|\balb_batch_|\balb_cap_|\balb_run_combined_|\balb_ac_pruned\b|\balb_op_v_saved\b', source, re.I):
        raise ValueError('Reserved current instrumentation collision')
    output = Path(output).resolve()
    lines = []
    rewritten = []
    sensors = []
    def _strip_eol_comment(text: str) -> str:
        # Per ngspice §2.4.4, ';' and '//' start end-of-line comments anywhere,
        # while '$' starts an end-of-line comment only at line start or after whitespace.
        return re.split(r'(?:;|//|(?:^|\s)\$)', text, maxsplit=1)[0].rstrip()

    last_noncomment_idx = None
    in_ctrl_join = False
    for line in source.splitlines():
        st = line.strip()
        low = st.lower()
        if low.startswith('.control'):
            in_ctrl_join = True
        elif low.startswith('.endc'):
            in_ctrl_join = False
        if (
            not in_ctrl_join
            and st.startswith('+')
            and last_noncomment_idx is not None
            and (
                re.match(r'^\s*\.(save|nodeset|ic|subckt|global)\b', lines[last_noncomment_idx], re.I)
                or re.match(r'^\s*x\S*(?:\s|$)', lines[last_noncomment_idx], re.I)
            )
        ):
            cont = _strip_eol_comment(st[1:]).strip()
            if cont:
                lines[last_noncomment_idx] = _strip_eol_comment(lines[last_noncomment_idx]) + ' ' + cont
            continue
        if not in_ctrl_join and re.match(r'^\s*\.(save|nodeset|ic|global)\b', line, re.I):
            lines.append(_strip_eol_comment(line))
            last_noncomment_idx = len(lines) - 1
        else:
            lines.append(line)
            if not in_ctrl_join and st and not st.startswith(('*', ';', '//', '$')):
                last_noncomment_idx = len(lines) - 1

    def _param_start_index(tokens, start_idx):
        for i in range(start_idx, len(tokens)):
            tok = tokens[i]
            if tok.lower() == 'params:':
                return i
            if '=' in tok:
                if tok.startswith('='):
                    if i <= start_idx:
                        raise ValueError('Malformed parameter assignment in SPICE card')
                    return i - 1
                return i
        return len(tokens)

    def _strip_port_list_parens(port_tokens):
        if not port_tokens:
            return []
        joined = ' '.join(port_tokens).strip()
        if joined.startswith('(') and joined.endswith(')'):
            depth = 0
            encloses_all = True
            for idx, ch in enumerate(joined):
                if ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                    if depth == 0 and idx != len(joined) - 1:
                        encloses_all = False
                        break
            if encloses_all and depth == 0:
                return joined[1:-1].strip().split()
        return list(port_tokens)

    def _split_x_call(tokens):
        call_end = _param_start_index(tokens, 1)
        if call_end < 2:
            return None, [], []
        return tokens[call_end - 1], _strip_port_list_parens(tokens[1:call_end - 1]), tokens[call_end:]

    def _parse_subckt_header(tokens):
        if len(tokens) < 2:
            raise ValueError('Malformed .subckt header in native deck')
        name_key = tokens[1].casefold()
        port_end = _param_start_index(tokens, 2)
        return name_key, _strip_port_list_parens(tokens[2:port_end])

    # Pass 1: build exact lexical .subckt scope tree, .global set, X calls, and ordered init cards.
    _init_entry_re = re.compile(
        r'''(?i)(?:v\s*\(\s*([^()\s]+)\s*\)(?:\s*=\s*|\s+)|(?<![A-Za-z0-9_.)])(all)(?:\s*=\s*|\s+)|(?<![A-Za-z0-9_.)])([A-Za-z0-9_.#:+-]+)\s*=\s*)(\{[^}]*\}|'[^']*'|"[^"]*"|[^\s,$;]+)'''
    )

    def _parse_init_assignments(line):
        body = re.sub(r'^\s*\.(?:ic|nodeset)\b', '', _strip_eol_comment(line), count=1, flags=re.I)
        entries = []
        for v_node, all_kw, bare_node, value in _init_entry_re.findall(body):
            if all_kw:
                # ngspice inppas3.c sets all non-ground nodes to `value` (overwriting
                # every earlier entry on this card) and stops parsing the card.
                return [('all', None, value)]
            node = v_node or bare_node
            if node:
                entries.append(('node', node, value))
        return entries

    root_scope = 0
    scopes = {
        root_scope: {
            'parent': None,
            'depth': 0,
            'key': None,
            'ports': [],
            'direct_locals': {},
            'duplicate_locals': set(),
            'calls': [],
            'items': [],
        }
    }
    scope_stack = [root_scope]
    global_nodes = set()
    parsed_x_by_line = {}
    in_ctrl_scan = False
    for line_idx, line in enumerate(lines):
        st = line.strip()
        low = st.lower()
        if low.startswith('.control'):
            in_ctrl_scan = True
            continue
        if low.startswith('.endc'):
            in_ctrl_scan = False
            continue
        if in_ctrl_scan or not st or st.startswith(('*', ';', '//', '$')):
            continue
        tokens = _strip_eol_comment(line).split()
        if not tokens:
            continue
        head = tokens[0].lower()
        if head == '.global':
            for gnode in tokens[1:]:
                global_nodes.add(gnode.casefold())
            continue
        if head in ('.ic', '.nodeset'):
            entries = _parse_init_assignments(line)
            if entries:
                scopes[scope_stack[-1]]['items'].append(('init', head[1:], entries))
            continue
        if head == '.subckt':
            skey, formal_ports = _parse_subckt_header(tokens)
            parent_id = scope_stack[-1]
            parent_info = scopes[parent_id]
            new_id = len(scopes)
            scopes[new_id] = {
                'parent': parent_id,
                'depth': parent_info['depth'] + 1,
                'key': skey,
                'ports': formal_ports,
                'direct_locals': {},
                'duplicate_locals': set(),
                'calls': [],
                'items': [],
            }
            if skey in parent_info['direct_locals']:
                parent_info['duplicate_locals'].add(skey)
            else:
                parent_info['direct_locals'][skey] = new_id
            scope_stack.append(new_id)
            continue
        if head == '.ends':
            if len(scope_stack) > 1:
                scope_stack.pop()
            continue
        if head.startswith('x'):
            subckt_ref, actual_nodes, tail_params = _split_x_call(tokens)
            if subckt_ref is not None:
                enclosing_id = scope_stack[-1]
                call_info = {
                    'line_idx': line_idx,
                    'enclosing_id': enclosing_id,
                    'call': tokens[0],
                    'subckt_ref': subckt_ref,
                    'target_key': subckt_ref.casefold(),
                    'actual_nodes': actual_nodes,
                    'tail_params': tail_params,
                }
                scopes[enclosing_id]['calls'].append(call_info)
                scopes[enclosing_id]['items'].append(('call', call_info))
                parsed_x_by_line[line_idx] = call_info

    unclosed_subckt = len(scope_stack) > 1
    top_key = top.casefold()

    def _lookup_subckt(enclosing_id, name_key):
        cur = enclosing_id
        while cur is not None:
            info = scopes[cur]
            if name_key in info['direct_locals']:
                return info['direct_locals'][name_key], (name_key in info['duplicate_locals'])
            cur = info['parent']
        return None, False

    def _is_global_dut_call(call_info):
        if call_info['target_key'] != top_key:
            return False
        resolved_id, _ = _lookup_subckt(call_info['enclosing_id'], top_key)
        # Global DUT is either external (.include) or defined directly at root scope.
        return resolved_id is None or scopes[resolved_id]['parent'] == root_scope

    # Pass 2: rewrite verified global DUT calls and collect wrapper templates.
    direct_dut_line_ids = set()
    wrapper_dut_templates = {}
    rewritten_src_idx = []
    port_sensor_idx = 0
    for line_idx, line in enumerate(lines):
        call_info = parsed_x_by_line.get(line_idx)
        if call_info is not None and _is_global_dut_call(call_info):
            actual_nodes = call_info['actual_nodes']
            if len(actual_nodes) != len(ports):
                raise ValueError('Native DUT port arity mismatch')
            enclosing_id = call_info['enclosing_id']
            if scopes[enclosing_id]['depth'] > 1:
                raise ValueError('Unsupported lexically nested .subckt around native DUT call')
            call = call_info['call']
            rewritten_nodes = list(actual_nodes)
            port_entries = []
            for i, port in enumerate(ports):
                name = f'alb_port_{port_sensor_idx}'
                port_sensor_idx += 1
                original = rewritten_nodes[i]
                rewritten_nodes[i] = name
                port_entries.append((name, port, original))
                rewritten.append(f'V{name} {original} {name} DC 0')
                rewritten_src_idx.append(None)
            rewritten.append(' '.join([call, *rewritten_nodes, call_info['subckt_ref'], *call_info['tail_params']]))
            rewritten_src_idx.append(line_idx)
            direct_dut_line_ids.add(line_idx)
            if enclosing_id == root_scope:
                for name, port, original in port_entries:
                    sensors.append({
                        'source': 'v' + name,
                        'port': port,
                        'dut_instance': call,
                        'original_node': original,
                    })
            else:
                wrapper_dut_templates.setdefault(enclosing_id, []).append({
                    'call': call,
                    'port_sensors': port_entries,
                })
            continue
        rewritten.append(line)
        rewritten_src_idx.append(line_idx)

    if unclosed_subckt and wrapper_dut_templates:
        raise ValueError('Unclosed .subckt block around native DUT call')

    if wrapper_dut_templates:
        # Compute exact scope IDs that directly or transitively instantiate global `top`
        # using strict lexical scoping (inner locals never shadow outer scopes).
        reaches_dut = set(wrapper_dut_templates)
        changed = True
        while changed:
            changed = False
            for sid, info in scopes.items():
                if sid == root_scope or sid in reaches_dut:
                    continue
                for c in info['calls']:
                    if c['line_idx'] in direct_dut_line_ids:
                        continue
                    target_id, is_dup = _lookup_subckt(sid, c['target_key'])
                    if target_id is not None and (
                        target_id in reaches_dut
                        or (is_dup and any(
                            scopes[r]['parent'] == scopes[target_id]['parent']
                            and scopes[r]['key'] == c['target_key']
                            for r in reaches_dut
                        ))
                    ):
                        reaches_dut.add(sid)
                        changed = True
                        break

        for sid in reaches_dut:
            if scopes[sid]['depth'] > 1:
                raise ValueError('Unsupported lexically nested .subckt calling native DUT wrapper: ' + str(scopes[sid]['key']))

        def _resolve_node(node, prefix, node_env):
            if node == '0':
                return '0'
            # ngspice gettrans() resolves .global nodes before subcircuit formal parameters.
            if node.casefold() in global_nodes:
                return node
            if not prefix:
                return node
            mapped = node_env.get(node.casefold())
            if mapped is not None:
                return mapped
            return f'{prefix.lower()}.{node}'

        def _expand_wrapper(enclosing_id, prefix, node_env, visiting):
            for c in scopes[enclosing_id]['calls']:
                if c['line_idx'] in direct_dut_line_ids:
                    continue
                target_id, is_dup = _lookup_subckt(enclosing_id, c['target_key'])
                if target_id is None:
                    continue
                if is_dup and any(
                    scopes[sid]['parent'] == scopes[target_id]['parent']
                    and scopes[sid]['key'] == c['target_key']
                    for sid in reaches_dut
                ):
                    raise ValueError('Duplicate wrapper subcircuit definition: ' + c['target_key'])
                if target_id not in reaches_dut:
                    continue
                if target_id in visiting:
                    raise ValueError('Recursive wrapper subcircuit instantiation: ' + c['target_key'])
                formal_ports = scopes[target_id]['ports']
                if len(c['actual_nodes']) != len(formal_ports):
                    raise ValueError('Wrapper subcircuit port arity mismatch: ' + c['target_key'])
                next_prefix = f"{prefix}.{c['call']}" if prefix else c['call']
                child_env = {
                    fp.casefold(): _resolve_node(act, prefix, node_env)
                    for fp, act in zip(formal_ports, c['actual_nodes'])
                }
                for tmpl in wrapper_dut_templates.get(target_id, ()):
                    inst_path = f"{next_prefix}.{tmpl['call']}"
                    for name, port, original in tmpl['port_sensors']:
                        sensors.append({
                            'source': f'v.{next_prefix.lower()}.v{name}',
                            'port': port,
                            'dut_instance': inst_path,
                            'port_node': f'{next_prefix.lower()}.{name}',
                            'original_node': _resolve_node(original, next_prefix, child_env),
                        })
                _expand_wrapper(target_id, next_prefix, child_env, visiting | {target_id})

        _expand_wrapper(root_scope, '', {}, set())

    wrapper_local_mirrors = {}
    if wrapper_dut_templates:
        def _collect_local_mirrors(sid, prefix, node_env, visiting):
            pairs = []
            for tmpl in wrapper_dut_templates.get(sid, ()):
                for name, _port, orig in tmpl['port_sensors']:
                    local_port = f'{prefix.lower()}.{name}' if prefix else name
                    if orig == '0':
                        resolved_orig = '0'
                    elif orig.casefold() in global_nodes:
                        resolved_orig = orig
                    elif not prefix:
                        resolved_orig = orig
                    else:
                        mapped = node_env.get(orig.casefold())
                        resolved_orig = mapped if mapped is not None else f'{prefix.lower()}.{orig}'
                    pairs.append((local_port, resolved_orig))
            for c in scopes[sid]['calls']:
                if c['line_idx'] in direct_dut_line_ids:
                    continue
                target_id, is_dup = _lookup_subckt(sid, c['target_key'])
                if target_id is None or is_dup or target_id not in reaches_dut or target_id in visiting:
                    continue
                formal_ports = scopes[target_id]['ports']
                if len(c['actual_nodes']) != len(formal_ports):
                    continue
                next_prefix = f"{prefix}.{c['call']}" if prefix else c['call']
                child_env = {}
                for fp, act in zip(formal_ports, c['actual_nodes']):
                    if act == '0':
                        child_env[fp.casefold()] = '0'
                    elif act.casefold() in global_nodes:
                        child_env[fp.casefold()] = act
                    elif not prefix:
                        child_env[fp.casefold()] = act
                    else:
                        mapped = node_env.get(act.casefold())
                        child_env[fp.casefold()] = mapped if mapped is not None else f'{prefix.lower()}.{act}'
                pairs.extend(_collect_local_mirrors(target_id, next_prefix, child_env, visiting | {target_id}))
            return pairs

        for sid in reaches_dut:
            wrapper_local_mirrors[sid] = _collect_local_mirrors(sid, '', {}, {sid})

    # Walk top-level subcircuit instantiations in exact ngspice expansion order
    # (subckt.c + inppas3.c) to collect call-site alias mirrors for any wrapper-local
    # .ic/.nodeset whose resolved node aliases multiple ports or another instance.
    extra_inits_after_line = {}
    deferred_pnodes = set()
    _spice_num_re = re.compile(r'(?i)^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[ed][+-]?\d+)?[a-z]*$')

    def _resolve_scope_node(node, prefix, node_env):
        if node == '0':
            return '0'
        if node.casefold() in global_nodes:
            return node
        if not prefix:
            return node
        mapped = node_env.get(node.casefold())
        if mapped is not None:
            return mapped
        return f'{prefix.lower()}.{node}'

    def _collect_alias_inits(enclosing_id, prefix, node_env, visiting, top_call_line=None):
        for item in scopes[enclosing_id]['items']:
            if item[0] == 'call':
                c = item[1]
                if c['line_idx'] in direct_dut_line_ids:
                    continue
                target_id, is_dup = _lookup_subckt(enclosing_id, c['target_key'])
                if target_id is None or is_dup or target_id in visiting:
                    continue
                formal_ports = scopes[target_id]['ports']
                if len(c['actual_nodes']) != len(formal_ports):
                    continue
                next_prefix = f"{prefix}.{c['call']}" if prefix else c['call']
                call_anchor = c['line_idx'] if enclosing_id == root_scope else top_call_line
                child_env = {
                    fp.casefold(): _resolve_scope_node(act, prefix, node_env)
                    for fp, act in zip(formal_ports, c['actual_nodes'])
                }
                _collect_alias_inits(target_id, next_prefix, child_env, visiting | {target_id}, call_anchor)
            elif item[0] == 'init' and enclosing_id != root_scope and top_call_line is not None:
                kind, entries = item[1], item[2]
                inst_pfx_low = prefix.lower()
                local_pairs = wrapper_local_mirrors.get(enclosing_id, ())
                for entry_kind, node, value in entries:
                    if entry_kind == 'all':
                        replay_terms = []
                        seen_replay = set()
                        for s in sensors:
                            pnode = _sensor_port_node(s)
                            p_low = pnode.casefold()
                            if (top_call_line, kind, p_low) in deferred_pnodes and p_low not in seen_replay:
                                seen_replay.add(p_low)
                                replay_terms.append(f'v({pnode})={value}')
                        if replay_terms:
                            if not _spice_num_re.fullmatch(value):
                                raise ValueError('Unsupported parameterized wrapper-local .' + kind + ' all= after aliased ports')
                            extra_inits_after_line.setdefault(top_call_line, []).append(
                                '.' + kind + ' ' + ' '.join(replay_terms)
                            )
                        continue
                    resolved = _resolve_scope_node(node, prefix, node_env)
                    if resolved == '0':
                        continue
                    covered_full = {
                        f'{inst_pfx_low}.{lp.lower()}'
                        for lp, orig in local_pairs
                        if orig.casefold() == node.casefold()
                    }
                    all_terms = []
                    seen_pnodes = set()
                    has_external_alias = False
                    for s in sensors:
                        if s['original_node'].casefold() != resolved.casefold():
                            continue
                        pnode = _sensor_port_node(s)
                        p_low = pnode.casefold()
                        if p_low in seen_pnodes:
                            continue
                        seen_pnodes.add(p_low)
                        if p_low not in covered_full:
                            has_external_alias = True
                        all_terms.append(f'v({pnode})={value}')
                    needs_replay = has_external_alias or any(
                        (top_call_line, kind, p_low) in deferred_pnodes for p_low in seen_pnodes
                    )
                    if needs_replay and all_terms:
                        if not _spice_num_re.fullmatch(value):
                            raise ValueError('Unsupported parameterized wrapper-local .' + kind + ' on aliased ports')
                        extra_inits_after_line.setdefault(top_call_line, []).append(
                            '.' + kind + ' ' + ' '.join(all_terms)
                        )
                        for p_low in seen_pnodes:
                            deferred_pnodes.add((top_call_line, kind, p_low))

    if sensors:
        _collect_alias_inits(root_scope, '', {}, set())

    seen_inst_ports = set()
    for s in sensors:
        key = (s['dut_instance'].casefold(), s['port'].casefold())
        if key in seen_inst_ports:
            raise ValueError('Duplicate native DUT instance path: ' + s['dut_instance'])
        seen_inst_ports.add(key)

    if not sensors:
        # Support expanded primitive netlists (e.g. adb36 after `listing r`).
        exp_inst, exp_port_map = _discover_expanded_dut(lines, top, ports, source)
        if exp_inst is not None:
            node_to_sensor: dict[str, str] = {}
            sensor_cards: list[str] = []
            for port in ports:
                name = f'alb_port_{len(sensors)}'
                original = exp_port_map[port]
                sensors.append({
                    'source': 'v' + name, 'port': port, 'dut_instance': exp_inst,
                    'original_node': original, 'expanded_dut': True,
                })
                node_to_sensor[original.casefold()] = name
                sensor_cards.append(f'V{name} {original} {name} DC 0')
            rewritten = []
            inserted = False
            exp_pattern = re.compile(r'^[a-z]\.' + re.escape(exp_inst) + r'\.', re.I)
            control_scan = False
            for idx, line in enumerate(lines):
                stripped = line.strip()
                low = stripped.lower()
                if low.startswith('.control'):
                    control_scan = True
                elif low.startswith('.endc'):
                    control_scan = False
                if idx > 0 and not control_scan and stripped and not stripped.startswith(('*', '.', ';', '$')):
                    tokens = line.split()
                    if tokens and exp_pattern.match(tokens[0]):
                        if not inserted:
                            rewritten.extend(sensor_cards)
                            inserted = True
                        start, end = _expanded_terminal_slice(tokens)
                        for ti in range(start, end):
                            replacement = node_to_sensor.get(tokens[ti].casefold())
                            if replacement is not None:
                                tokens[ti] = replacement
                        rewritten.append(' '.join(tokens))
                        continue
                rewritten.append(line)
            if not inserted:
                raise ValueError('No expanded DUT primitives found for current acquisition')
    if not sensors:
        raise ValueError('No exact native DUT call for current acquisition')

    if include_capacitors:
        physical_vectors, native_vectors, capacitors, pruning_state = required_capture_vectors(
            '\n'.join(lines), sensors, top, include_capacitors=True,
            return_pruning_state=True,
        )
    else:
        physical_vectors, native_vectors, pruning_state = required_capture_vectors(
            '\n'.join(lines), sensors, top, include_capacitors=False,
            return_pruning_state=True,
        )
        capacitors = []
    disable_pruning = bool(pruning_state['disable_pruning'])
    disable_pruning_reasons = list(pruning_state['reasons'])
    emit_save_all_for_pruning = disable_pruning
    save_vectors = sorted(set(physical_vectors + native_vectors))
    native_vector_cf = {v.casefold() for v in native_vectors}
    # Normalize i(src) <-> src#branch so AC pruning never drops an explicitly referenced branch.
    for v in list(native_vector_cf):
        if v.startswith('i(') and v.endswith(')'):
            native_vector_cf.add(v[2:-1] + '#branch')
        elif v.endswith('#branch'):
            native_vector_cf.add('i(' + v[:-7] + ')')
    op_em_voltages = (
        op_em_terminal_voltage_vectors('\n'.join(lines), sensors, top)
        if include_op_em_voltages
        else []
    )
    op_em_voltages = [v for v in op_em_voltages if v.casefold() not in native_vector_cf]
    ac_dead_vectors = sorted({
        v for v in (save_vectors + op_em_voltages)
        if v.casefold() not in native_vector_cf and (
            _is_em_terminal_branch_vector(v)
            or _is_heat_terminal_branch_vector(v)
            or _is_em_terminal_voltage_vector(v)
        )
    }) if (prune_ac_em_vectors and not disable_pruning) else []
    ac_dead_cf = {v.casefold() for v in ac_dead_vectors}
    ac_save_vectors = [v for v in save_vectors if v.casefold() not in ac_dead_cf]
    op_save_vectors = sorted(set(save_vectors) | set(op_em_voltages))

    explicit_batch_saves = []
    explicit_batch_save_all = False
    _seen_batch_saves = set()
    _logical_lines = []
    _in_ctrl_s = _in_subckt_s = False
    for _raw_s in source.splitlines():
        _st = _raw_s.strip()
        _sl = _st.lower()
        if _sl.startswith('.control'):
            _in_ctrl_s = True
            continue
        if _sl.startswith('.endc'):
            _in_ctrl_s = False
            continue
        if _sl.startswith('.subckt '):
            _in_subckt_s = True
            continue
        if _sl.startswith('.ends'):
            _in_subckt_s = False
            continue
        if _in_ctrl_s or _in_subckt_s or not _st or _st.startswith('*'):
            continue
        _clean = _strip_eol_comment(_st).strip()
        if not _clean:
            continue
        if _clean.startswith('+') and _logical_lines:
            _logical_lines[-1] += ' ' + _clean[1:].strip()
        else:
            _logical_lines.append(_clean)
    for _card in _logical_lines:
        _toks = _card.split()
        if _toks and _toks[0].lower() == '.save':
            for _v in _toks[1:]:
                _vl = _v.lower()
                if _vl == 'all':
                    explicit_batch_save_all = True
                elif _vl not in ('none', 'nosub', 'nointernals') and '$' not in _v and _vl not in _seen_batch_saves:
                    _seen_batch_saves.add(_vl)
                    explicit_batch_saves.append(_v)
    if explicit_batch_save_all:
        explicit_batch_saves = []
    raw_output_vectors = ' '.join(explicit_batch_saves) if explicit_batch_saves else (' '.join(native_vectors) or 'all')

    def save_commands(prefix='save', vectors=None, chunk=128):
        # ngspice's command parser has an argument limit. Repeated saves
        # append; never restore the unrestricted 'save all' default.
        vectors = save_vectors if vectors is None else vectors
        return [prefix + ' ' + ' '.join(vectors[i:i + chunk]) for i in range(0, len(vectors), chunk)]

    def binary_write(path, vectors):
        # 'all' writes the explicitly saved plot only, with constant command
        # arity. Preserve a native short vector list exactly as requested.
        if len(vectors.split()) > 128 or any(v.lower() == 'all' for v in vectors.split()):
            vectors = 'all'
        # Read the live setting, including .spiceinit and enclosing loops.
        return ['if $?filetype', 'set alb_capture_filetype = $filetype', 'else',
                'set alb_capture_filetype = binary', 'end', 'set filetype=binary',
                f'write {path} {vectors}', 'set filetype=$alb_capture_filetype', 'unset alb_capture_filetype']

    cards = []
    cards_src_idx = []
    mirror_scope_stack = [root_scope]
    mirror_next_scope_id = 1
    in_ctrl_mirror = False
    if len(rewritten_src_idx) != len(rewritten):
        rewritten_src_idx = [None] * len(rewritten)
    for line, src_idx in zip(rewritten, rewritten_src_idx):
        st = line.strip()
        low = st.lower()
        if low.startswith('.control'):
            in_ctrl_mirror = True
        elif low.startswith('.endc'):
            in_ctrl_mirror = False
        elif not in_ctrl_mirror and st and not st.startswith(('*', ';', '//', '$')):
            toks_m = _strip_eol_comment(line).split()
            head_m = toks_m[0].lower() if toks_m else ''
            if head_m == '.subckt':
                mirror_scope_stack.append(mirror_next_scope_id)
                mirror_next_scope_id += 1
            elif head_m == '.ends' and len(mirror_scope_stack) > 1:
                mirror_scope_stack.pop()
        cur_mirror_scope = mirror_scope_stack[-1]
        initial = re.match(r'^\s*\.(nodeset|ic)\b', line, re.I) if not in_ctrl_mirror else None
        if initial:
            # A zero-volt sensor need not propagate initialization during
            # gmin stepping or UIC. Preserve both sides of every wrapped port
            # in both top-level and wrapper-local scopes; cross-port alias
            # mirrors are appended in exact expansion order at each top-level X call.
            mirrors = []
            for entry_kind, node, value in _parse_init_assignments(line):
                if entry_kind == 'all':
                    # `all=<val>` overwrites every non-ground node (including sensor ports)
                    # and stops parsing the remainder of this card in ngspice inppas3.c.
                    mirrors.clear()
                    break
                if cur_mirror_scope == root_scope:
                    mirrors.extend('v(' + _sensor_port_node(s) + ')=' + value for s in sensors
                                   if s['original_node'].casefold() == node.casefold())
                elif cur_mirror_scope in wrapper_local_mirrors:
                    for local_port, orig in wrapper_local_mirrors[cur_mirror_scope]:
                        if orig.casefold() == node.casefold():
                            mirrors.append(f'v({local_port})={value}')
            cards.append(line)
            cards_src_idx.append(src_idx)
            if mirrors:
                cards.append('.' + initial.group(1) + ' ' + ' '.join(mirrors))
                cards_src_idx.append(None)
            continue
        if re.match(r'^\s*\.save\b', line, re.I):
            vectors = line.split()[1:]
            if any(v.lower() == 'all' for v in vectors):
                vectors = sorted(set(save_vectors + [v for v in vectors if v.lower() != 'all']))
            save_lines = save_commands('.save', vectors)
            cards.extend(save_lines)
            cards_src_idx.extend([None] * len(save_lines))
        else:
            cards.append(line)
            cards_src_idx.append(src_idx)
    if extra_inits_after_line:
        ordered_cards = []
        for card, src_idx in zip(cards, cards_src_idx):
            ordered_cards.append(card)
            if src_idx is not None and src_idx in extra_inits_after_line:
                ordered_cards.extend(extra_inits_after_line[src_idx])
        cards = ordered_cards
    rewritten = cards

    def native_ascii(path):
        # Frozen native readers (including adb07 and adb21 OP warm starts)
        # consume ASCII. Convert only their selected-vector product; private
        # EM snapshots remain binary. Every ngspice write is still binary.
        return 'shell ' + shlex.join([sys.executable, str(Path(__file__).resolve()), '--native-ascii', str(path)])

    def split_run_plots_cmd(combined_path, op_path, ac_path, *, append_mode=False):
        cmd = [sys.executable, str(Path(__file__).resolve()), '--split-run-plots']
        if append_mode:
            cmd.append('--append')
        cmd.extend([str(combined_path), str(op_path), str(ac_path)])
        return 'shell ' + shlex.join(cmd)

    cap_capture_count = 0

    def capacitor_capture():
        # Saves persist across alter/tran/destroy. A runtime flag also handles
        # loops and conditional analyses without repeating thousands of saves.
        nonlocal cap_capture_count
        if not capacitors:
            return []
        cap_capture_count += 1
        return (['if $?alb_cap_saved', 'else'] +
                save_commands(vectors=sorted({c['vector'] for c in capacitors}), chunk=64) +
                ['set alb_cap_saved', 'set alb_cap_dirty', 'end'])

    def circuit_saves(*, include_op_em_v=False, prune_ac=False):
        # Native save targets (including wildcard forms) must survive delete.
        native_saves = {v for line in rewritten for command in line.split(';')
                        if re.match(r'^\s*\.?save\b', command, re.I)
                        for v in command.split()[1:]
                        if v.lower() not in ('all', 'allv', 'alli') and '$' not in v}
        if prune_ac:
            base = set(ac_save_vectors) | {
                v for v in native_saves if v.casefold() not in ac_dead_cf
            }
        elif include_op_em_v and op_em_voltages:
            base = set(op_save_vectors) | native_saves
        else:
            base = set(save_vectors) | native_saves
        return save_commands(vectors=sorted(base))

    def clear_capacitor_saves(*, preserve_all=False):
        if not capacitors or not has_transient:
            return []
        # Keep this entirely within the current .control context: sourcing a
        # script can replace the circuit's save list on ngspice-47.
        saves = (['save all'] if (preserve_all or emit_save_all_for_pruning) else []) + circuit_saves()
        return ['if $?alb_cap_dirty', 'delete all'] + saves + ['unset alb_cap_saved alb_cap_dirty alb_ac_pruned alb_op_v_saved', 'end']

    def clear_sp_all_saves():
        if not has_sp or not has_transient:
            return []
        # Never let `save all` from an earlier `sp` leak into a subsequent `tran`
        # unless dynamic/indeterminate vector references disabled pruning.
        return (
            ['if $?alb_sp_all_dirty', 'delete all']
            + (['save all'] if emit_save_all_for_pruning else [])
            + circuit_saves()
            + ['unset alb_sp_all_dirty alb_cap_saved alb_cap_dirty alb_ac_pruned alb_op_v_saved', 'end']
        )

    def prune_saves_for_ac():
        """Drop dead EM/thermal vectors before complex AC (never read by mesh_current_case)."""
        if not ac_dead_vectors:
            return []
        return (
            ['if $?alb_ac_pruned', 'else', 'delete all']
            + circuit_saves(prune_ac=True)
            + ['set alb_ac_pruned', 'unset alb_cap_saved alb_cap_dirty alb_op_v_saved', 'end']
        )

    def restore_full_saves_before_real(*, need_op_em_v=False):
        """Restore full EM saves after AC pruning and toggle OP-only device terminal voltages."""
        seq = []
        if ac_dead_vectors:
            seq += (
                ['if $?alb_ac_pruned', 'delete all']
                + circuit_saves(include_op_em_v=need_op_em_v)
                + ['unset alb_ac_pruned alb_cap_saved alb_cap_dirty']
                + (['set alb_op_v_saved'] if (need_op_em_v and op_em_voltages) else ['unset alb_op_v_saved'])
                + ['end']
            )
        if op_em_voltages and not disable_pruning:
            if need_op_em_v:
                seq += (
                    ['if $?alb_op_v_saved', 'else']
                    + save_commands(vectors=op_em_voltages)
                    + ['set alb_op_v_saved', 'end']
                )
            else:
                seq += (
                    ['if $?alb_op_v_saved', 'delete all']
                    + circuit_saves(include_op_em_v=False)
                    + ['unset alb_op_v_saved alb_cap_saved alb_cap_dirty alb_ac_pruned', 'end']
                )
        return seq

    # Fail closed on unsupported dot-card analyses instead of silently omitting them.
    _in_ctrl_scan = False
    has_control_sp = False
    has_control_tran = False
    has_control_op_like = False
    has_native_sp = False
    for _line in rewritten:
        _low = _line.strip().lower()
        if _low.startswith('.control'):
            _in_ctrl_scan = True
            continue
        if _low.startswith('.endc'):
            _in_ctrl_scan = False
            continue
        if _in_ctrl_scan:
            for _part in _split_control_commands(_line):
                _part_low = _part.lower()
                if re.match(r'^sp(?:\s|$)', _part_low):
                    has_control_sp = True
                    has_control_op_like = True
                elif re.match(r'^tran(?:\s|$)', _part_low):
                    has_control_tran = True
                elif re.match(r'^(?:op|ac|noise)(?:\s|$)', _part_low):
                    has_control_op_like = True
        else:
            if not _low.startswith('*'):
                m_unsup = re.match(r'^\s*\.(tf|pz|sens|disto)\b', _line, re.I)
                if m_unsup:
                    raise ValueError('Unsupported batch analysis command for current capture: .' + m_unsup.group(1).lower())
                if re.match(r'^\s*\.sp\b', _line, re.I):
                    has_native_sp = True

    batch_tran = any(re.match(r'^\s*\.tran\b', line, re.I) for line in rewritten)
    if batch_tran and any(re.match(r'^\s*\.(op|dc|ac|noise|sp)\b', line, re.I) for line in rewritten):
        raise ValueError('Mixed batch transient analyses need separate native capture decks')
    has_transient = batch_tran or has_control_tran
    has_native_op = any(re.match(r'^\s*\.op\b', line, re.I) for line in rewritten)
    has_native_dc = any(re.match(r'^\s*\.dc\b', line, re.I) for line in rewritten)
    has_native_noise_card = any(re.match(r'^\s*\.noise\b', line, re.I) for line in rewritten)
    has_keepopinfo = any(re.search(r'(?i)^\s*\.options?\b.*\bkeepopinfo\b', line) for line in rewritten)
    has_native_ac = any(re.match(r'^\s*\.ac\b', line, re.I) for line in rewritten)
    has_sp = has_native_sp or has_control_sp
    has_batch_op_ac = has_native_ac and (has_native_op or has_keepopinfo)

    commands = []
    inside = False
    append = False
    captures = []
    ac_captures = []
    ac_bias_captures = {}
    sp_captures = []
    sp_bias_captures = {}
    op_logs = {}
    op_log_wrappers = {}
    op_log_markers = {}
    analysis_coverage = []

    def auxiliary_op(path):
        # ngspice-47's analysis diagnostics bypass control redirection. With
        # capture_call's line-buffered stdout, echo delimits this synthetic OP.
        # Python extracts only the final attempt's blocks; paths never enter a
        # shell command or ngspice redirection (case/cd/metacharacter safe).
        log = path.with_suffix('.op.log')
        op_logs[str(path)] = str(log)
        token = uuid.uuid4().hex
        op_log_markers[token] = str(log)
        return [f'echo ALB_AUX_OP_BEGIN_{token}', 'op', f'echo ALB_AUX_OP_END_{token}']

    def auxiliary_capture(path, writes):
        # Keep native $&vector expressions in their original active plot AND
        # destroy the temporary auxiliary OP plot after writing its snapshot so
        # ngspice-47 plot numbering (noise1/noise2, ac1, setplot previous) is
        # never shifted by injected OP captures.
        return (
            ['set alb_aux_before = $#plots',
             'if $?curplot', 'set alb_prev_plot = $curplot', 'end']
            + auxiliary_op(path)
            + writes
            + ['if $#plots gt $alb_aux_before', 'destroy $curplot', 'end',
               'unset alb_aux_before',
               'if $?alb_prev_plot', 'setplot $alb_prev_plot', 'unset alb_prev_plot', 'end']
        )

    def snapshot(index, restore, ac=False, sp=False):
        if sp:
            path = output / f'alb_current_sp_{len(sp_captures):04d}.raw'
            if not captures:
                raise ValueError('SP capture lacks paired native OP')
            sp_bias_captures[str(path)] = captures[-1]
            sp_captures.append(str(path))
        elif ac:
            path = output / f'alb_current_ac_{len(ac_captures):04d}.raw'
            if not captures:
                raise ValueError('AC capture lacks paired native OP')
            ac_bias_captures[str(path)] = captures[-1]
            ac_captures.append(str(path))
        else:
            path = output / f'alb_current_{index:04d}.raw'
            captures.append(str(path))
        return (['set appendwrite'] if not restore else []) + binary_write(path, 'all') + (['unset appendwrite'] if not restore else [])

    def multi_plot_op_ac_run(restore_append, *, write_native_raw=None, alias_names=None):
        """Enumerate all plots produced by a combined .op/.keepopinfo + .ac `run`."""
        op_path = output / f'alb_current_{len(captures):04d}.raw'
        ac_path = output / f'alb_current_ac_{len(ac_captures):04d}.raw'
        combined_path = output / f'alb_run_combined_{len(captures):04d}.raw'
        captures.append(str(op_path))
        ac_captures.append(str(ac_path))
        ac_bias_captures[str(ac_path)] = str(op_path)
        analysis_coverage.append({
            'command': 'run(op+ac)', 'captured': True, 'capture_kind': 'op+ac',
            'op_capture': str(op_path), 'ac_capture': str(ac_path), 'bias_capture': str(op_path),
        })
        seq = ['set alb_batch_before = $#plots', 'run',
               'if $?curplot', 'set alb_prev_plot = $curplot', 'end',
               'let alb_batch_count = $#plots - $alb_batch_before',
               'set alb_batch_plots = ( )', 'repeat $&alb_batch_count',
               'set alb_batch_plots = ( $curplot $alb_batch_plots )',
               'setplot previous', 'end', 'unset appendwrite',
               'foreach alb_batch_plot $alb_batch_plots', 'setplot $alb_batch_plot']
        seq += binary_write(combined_path, 'all')
        seq += ['set appendwrite', 'end', 'unset appendwrite',
                split_run_plots_cmd(combined_path, op_path, ac_path, append_mode=restore_append)]
        if write_native_raw is not None:
            seq += ['unset appendwrite', 'foreach alb_batch_plot $alb_batch_plots', 'setplot $alb_batch_plot']
            seq += binary_write(write_native_raw, raw_output_vectors)
            seq += ['set appendwrite', 'end', 'unset appendwrite', native_ascii(write_native_raw)]
        if restore_append:
            seq.append('set appendwrite')
        if alias_names is not None:
            op_alias, ac_alias = alias_names
            if has_native_op:
                seq += [f'set alb_plot_{ac_alias} = $alb_batch_plots[1]',
                        f'set alb_plot_{op_alias} = $alb_batch_plots[2]']
            else:
                seq += [f'set alb_plot_{op_alias} = $alb_batch_plots[1]',
                        f'set alb_plot_{ac_alias} = $alb_batch_plots[2]']
        seq += ['if $?alb_prev_plot', 'setplot $alb_prev_plot', 'unset alb_prev_plot', 'end',
                'unset alb_batch_before alb_batch_plots alb_batch_plot']
        return seq

    def _build_receipt():
        return {
            'sensors': sensors, 'captures': captures, 'ac_captures': ac_captures,
            'ac_bias_captures': ac_bias_captures, 'sp_captures': sp_captures,
            'sp_bias_captures': sp_bias_captures,
            'auxiliary_op_logs': op_logs, 'op_log_wrappers': op_log_wrappers,
            'op_log_markers': op_log_markers,
            'analysis_coverage': analysis_coverage,
            'method': 'native_analysis_port_sensors',
            'native_capacitor_currents': capacitors if cap_capture_count else [],
            'pruned_ac_em_vectors_count': len(ac_dead_vectors),
            'op_em_voltage_count': len(op_em_voltages),
            'save_pruning_disabled': disable_pruning,
            'save_pruning_disabled_reasons': disable_pruning_reasons,
        }

    if not any(line.strip().lower().startswith('.control') for line in rewritten):
        end = next((i for i, line in enumerate(rewritten) if line.strip().lower() == '.end'), None)
        if end is None:
            raise ValueError('Missing native deck end')
        batch_noise = any(re.match(r'^\s*\.noise\b', line, re.I) for line in rewritten)
        if batch_noise and any(re.match(r'^\s*\.(op|dc|ac|tran|sp)\b', line, re.I) for line in rewritten):
            raise ValueError('Mixed batch noise/circuit analyses need separate native capture decks')
        if has_batch_op_ac:
            body = (
                ['.control']
                + (['save all'] if emit_save_all_for_pruning else [])
                + save_commands(vectors=op_save_vectors)
            )
            body += multi_plot_op_ac_run(False, write_native_raw=raw_output)
            body += ['quit', '.endc']
            rewritten[end:end] = body
            return '\n'.join(rewritten) + '\n', _build_receipt()
        only_ac = not any(re.match(r'^\s*\.(op|dc|tran)\b', line, re.I) for line in rewritten)
        batch_needs_op_em_v = bool(op_em_voltages) and (
            only_ac or (has_native_op and not batch_tran and not has_native_dc)
        )
        # ngspice-47 omits s_i_j vectors during `sp` unless `save all` is active
        # alongside any explicit vector saves.
        body = (
            ['.control']
            + (['save all'] if (has_native_sp or emit_save_all_for_pruning) else [])
            + save_commands(vectors=op_save_vectors if batch_needs_op_em_v else save_vectors)
            + (['set alb_op_v_saved'] if (batch_needs_op_em_v and op_em_voltages and not disable_pruning) else [])
        )
        if only_ac:
            body += auxiliary_capture(output / f'alb_current_{len(captures):04d}.raw', snapshot(len(captures), False))
            if has_native_ac and not has_native_sp and ac_dead_vectors:
                # Complex AC plots never call mesh_current_case; prune dead EM/thermal
                # terminal sensors before `.ac` runs (100x+ smaller AC .raw & ~4.5x faster).
                body += ['delete all'] + circuit_saves(prune_ac=True)
        if batch_noise and raw_output is not None:
            body += ['set alb_batch_before = $#plots']
        body += (capacitor_capture() if batch_tran else []) + ['run']
        if only_ac and has_native_sp:
            body += snapshot(len(captures), False, sp=True)
            sp_expected = sorted({v.lower() for v in native_vectors if re.fullmatch(r's_\d+_\d+', v, re.I)})
            analysis_coverage.append({
                'command': 'sp', 'captured': True, 'capture_kind': 'sp',
                'snapshot': sp_captures[-1], 'bias_capture': captures[-1],
                'expected_vectors': sp_expected,
            })
        elif only_ac and has_native_ac:
            body += snapshot(len(captures), False, ac=True)
            analysis_coverage.append({
                'command': 'ac', 'captured': True, 'capture_kind': 'ac',
                'snapshot': ac_captures[-1], 'bias_capture': captures[-1],
            })
        elif only_ac:
            analysis_coverage.append({
                'command': 'noise' if batch_noise else 'op', 'captured': True,
                'capture_kind': 'op', 'snapshot': captures[-1],
            })
        else:
            body += snapshot(len(captures), False, ac=False)
            kind = 'tran' if batch_tran else ('dc' if has_native_dc else 'op')
            analysis_coverage.append({
                'command': kind, 'captured': True, 'capture_kind': kind,
                'snapshot': captures[-1],
            })
        if raw_output is not None:
            if batch_noise:
                # Native -b -r writes both spectral and integrated plots.
                # Discover plots made by run, not hardcoded noise1/noise2:
                # auxiliary OPs and .spiceinit can change plot numbering.
                body += ['let alb_batch_count = $#plots - $alb_batch_before',
                         'set alb_batch_plots = ( )', 'repeat $&alb_batch_count',
                         'set alb_batch_plots = ( $curplot $alb_batch_plots )',
                         'setplot previous', 'end', 'unset appendwrite',
                         'foreach alb_batch_plot $alb_batch_plots', 'setplot $alb_batch_plot']
                body += binary_write(raw_output, 'all')
                body += ['set appendwrite', 'end', 'unset appendwrite',
                         'unset alb_batch_before alb_batch_plots alb_batch_plot']
            else:
                body.extend(binary_write(raw_output, raw_output_vectors))
            body.append(native_ascii(raw_output))
        body += ['quit', '.endc']
        rewritten[end:end] = body
        return '\n'.join(rewritten) + '\n', _build_receipt()

    blocks = []
    dc_bias_fresh = False
    native_plot_num = 1
    native_live_plots = set()
    recorded_native_plots = set()
    plot_tracking_exact = True

    def alloc_native_plot(kind):
        nonlocal native_plot_num
        while f'{kind}{native_plot_num}' in native_live_plots:
            native_plot_num += 1
        name = f'{kind}{native_plot_num}'
        native_live_plots.add(name)
        recorded_native_plots.add(name)
        return name

    def record_native_plot_alias(kind):
        nonlocal plot_tracking_exact
        if blocks or not plot_tracking_exact:
            plot_tracking_exact = False
            return []
        if kind == 'noise':
            spec_name = alloc_native_plot('noise')
            int_name = alloc_native_plot('noise')
            return [
                f'set alb_plot_{int_name} = $curplot',
                'setplot previous',
                f'set alb_plot_{spec_name} = $curplot',
                f'setplot $alb_plot_{int_name}',
            ]
        expected = alloc_native_plot(kind)
        return [f'set alb_plot_{expected} = $curplot']

    has_native_noise = any(re.match(r'^\s*\.noise\b', l, re.I) for l in rewritten)

    for line in rewritten:
        stripped = line.strip().lower()
        if stripped.startswith('.control'):
            inside = True
            dc_bias_fresh = False
            commands.append(line)
            if (has_sp and not has_transient) or emit_save_all_for_pruning:
                commands.append('save all')
            commands.extend(save_commands())
            continue
        if stripped.startswith('.endc'):
            inside = False
        if not inside:
            commands.append(line)
            continue
        if line.lstrip().startswith('*'):
            commands.append(line)
            continue
        for command in _split_control_commands(line):
            token = command.strip().lower()
            verb = token.split()[0] if token.split() else ''
            if verb in _UNSUPPORTED_ANALYSES:
                raise ValueError('Unsupported control analysis command for current capture: ' + verb)
            ac_only_alter = re.fullmatch(r'alter\s+(?:[vi]\S*\s+ac|@[vi][^\s\[\]]+\[(?:acmag|acphase)\])\s*=?\s+.+', token)
            # Unknown commands conservatively invalidate the captured bias.
            # Control-flow boundaries must invalidate it on both entry and
            # exit: a capture emitted in a branch may never execute.
            observational = {'ac', 'noise', 'sp', 'let', 'print', 'echo', 'meas', 'measure', 'write', 'wrdata',
                             'save', 'display', 'plot', 'hardcopy', 'setplot', 'destroy', 'quit'}
            harmless_setting = re.fullmatch(r'(?:set|unset)\s+(?:filetype|appendwrite|numdgt|noaskquit|num_threads|wr_singlescale|wr_vecnames)(?:\s*=\s*\S+)?', token)
            if token and not token.startswith('*') and not (verb in observational or ac_only_alter or harmless_setting):
                dc_bias_fresh = False
            if token.split() and token.split()[0] == 'save':
                # Required saves are already installed at control entry and
                # after reset. Never re-enable unrestricted `save all` on
                # transient decks unless pruning was conservatively disabled;
                # `sp` enables `save all` only immediately before `sp` and
                # clears it before any subsequent `tran`.
                raw_vectors = command.split()[1:]
                if ((has_sp and not has_transient) or emit_save_all_for_pruning) and any(v.lower() == 'all' for v in raw_vectors):
                    commands.append('save all')
                vectors = [v for v in raw_vectors if v.lower() not in ('all', 'allv', 'alli') and '*' not in v and '?' not in v and '$' not in v]
                commands.extend(save_commands(vectors=vectors))
                continue

            if token.split() and token.split()[0] in ('if', 'foreach', 'while', 'repeat', 'dowhile'):
                blocks.append(token.split()[0])
            if token == 'end' and blocks:
                blocks.pop()
            if token in ('set appendwrite', 'unset appendwrite'):
                if 'if' in blocks:
                    raise ValueError('Conditional appendwrite needs explicit native capture support')
                append = token == 'set appendwrite'

            if verb == 'run' and has_batch_op_ac:
                commands.extend(clear_capacitor_saves())
                commands.extend(restore_full_saves_before_real(need_op_em_v=True))
                if blocks or not plot_tracking_exact:
                    plot_tracking_exact = False
                    commands.extend(multi_plot_op_ac_run(append))
                else:
                    if has_native_op:
                        ac_name = alloc_native_plot('ac')
                        op_name = alloc_native_plot('op')
                    else:
                        op_name = alloc_native_plot('op')
                        ac_name = alloc_native_plot('ac')
                    commands.extend(multi_plot_op_ac_run(append, alias_names=(op_name, ac_name)))
                dc_bias_fresh = True
                continue

            # AC/noise/sp also have a DC bias. Snapshot it at the exact current
            # control state (after any alters/resets), not at deck startup.
            small_signal = re.match(r'^(ac|noise|sp)(?:\s|$)', token)
            run_ac = token == 'run' and not any(re.match(r'^\s*\.(op|dc|tran)\b', l, re.I) for l in rewritten)
            is_sp_cmd = bool(re.match(r'^sp(?:\s|$)', token)) or (run_ac and has_native_sp)
            is_ac_cmd = bool(re.match(r'^ac(?:\s|$)', token)) or (run_ac and has_native_ac and not has_native_sp)
            if small_signal or run_ac:
                commands.extend(clear_capacitor_saves(preserve_all=is_sp_cmd))
            if (small_signal or run_ac) and not (dc_bias_fresh and captures):
                commands.extend(restore_full_saves_before_real(need_op_em_v=True))
                commands.extend(auxiliary_capture(output / f'alb_current_{len(captures):04d}.raw', snapshot(len(captures), append)))
                dc_bias_fresh = True
            analysis = re.match(r'^(op|dc|tran|run)(?:\s|$)', token) and not run_ac
            if analysis:
                is_op_cmd = (verb == 'op') or (verb == 'run' and has_native_op and not batch_tran and not has_native_dc)
                commands.extend(restore_full_saves_before_real(need_op_em_v=is_op_cmd))
            if verb == 'tran' or (verb == 'run' and batch_tran):
                commands.extend(clear_sp_all_saves())
                commands.extend(capacitor_capture())
            if is_ac_cmd:
                commands.extend(prune_saves_for_ac())
            if is_sp_cmd and ac_dead_vectors and not has_transient:
                # Re-enable `save all` if an earlier `ac` pruned saves with `delete all`.
                commands.extend(['if $?alb_ac_pruned', 'save all', 'unset alb_ac_pruned', 'end'])
            if is_sp_cmd and has_transient:
                # Preserve `s_i_j` vectors for `sp` without dropping explicit
                # saves; mark dirty so any subsequent `tran` resets to bounded saves.
                commands.extend(['save all', 'set alb_sp_all_dirty', 'unset alb_ac_pruned'])
            rewritten_cmd = _rewrite_native_plot_refs(command, recorded_native_plots)
            if verb == 'destroy':
                destroy_args = token.split()[1:]
                if not destroy_args:
                    plot_tracking_exact = False
                elif 'all' in destroy_args:
                    if blocks:
                        plot_tracking_exact = False
                        recorded_native_plots.clear()
                    else:
                        native_plot_num = 1
                        native_live_plots.clear()
                        recorded_native_plots.clear()
                        plot_tracking_exact = True
                else:
                    if blocks:
                        plot_tracking_exact = False
                    for arg in destroy_args:
                        native_live_plots.discard(arg)
                        recorded_native_plots.discard(arg)
            if re.match(r'^write\s+', token):
                parts = rewritten_cmd.split(maxsplit=2)
                vectors = parts[2] if len(parts) > 2 else 'all'
                commands.extend(binary_write(parts[1], vectors))
                commands.append(native_ascii(parts[1]))
            else:
                commands.append(rewritten_cmd)
            if re.match(r'^reset(?:\s|$)', token):
                if (has_sp and not has_transient) or emit_save_all_for_pruning:
                    commands.append('save all')
                commands.extend(save_commands())
                if ac_dead_vectors or op_em_voltages:
                    commands.append('unset alb_ac_pruned alb_op_v_saved')
                # Re-add C saves after reset, but retain the dirty marker:
                # an AC transition must clear C records whether reset kept
                # or discarded the circuit's existing save database.
                if has_transient and capacitors:
                    commands.append('unset alb_cap_saved')
            if analysis:
                commands.extend(snapshot(len(captures), append, ac=False))
                kind = verb if verb != 'run' else ('tran' if batch_tran else ('dc' if has_native_dc else 'op'))
                commands.extend(record_native_plot_alias(kind))
                analysis_coverage.append({
                    'command': verb, 'captured': True, 'capture_kind': verb,
                    'snapshot': captures[-1],
                })
                # DC sweeps/transients are not a single current OP capture.
                dc_bias_fresh = verb == 'op'
            elif re.match(r'^ac(?:\s|$)', token) or (run_ac and has_native_ac):
                commands.extend(snapshot(len(captures), append, ac=True))
                commands.extend(record_native_plot_alias('ac'))
                analysis_coverage.append({
                    'command': 'ac', 'captured': True, 'capture_kind': 'ac',
                    'snapshot': ac_captures[-1], 'bias_capture': captures[-1],
                })
            elif re.match(r'^sp(?:\s|$)', token) or (run_ac and has_native_sp):
                commands.extend(snapshot(len(captures), append, sp=True))
                commands.extend(record_native_plot_alias('sp'))
                sp_expected = sorted({v.lower() for v in native_vectors if re.fullmatch(r's_\d+_\d+', v, re.I)})
                analysis_coverage.append({
                    'command': 'sp', 'captured': True, 'capture_kind': 'sp',
                    'snapshot': sp_captures[-1], 'bias_capture': captures[-1],
                    'expected_vectors': sp_expected,
                })
            elif re.match(r'^noise(?:\s|$)', token) or run_ac:
                if re.match(r'^noise(?:\s|$)', token) or (run_ac and has_native_noise):
                    commands.extend(record_native_plot_alias('noise'))
                analysis_coverage.append({
                    'command': verb, 'captured': True, 'capture_kind': 'op_bias',
                    'bias_capture': captures[-1],
                })
    if not captures:
        # AC/noise-only native jobs carry no independent DC/load operating case.
        # Their .op state is needed for the static current envelope.
        index = next(i for i, line in enumerate(commands) if line.strip().lower().startswith('.control')) + 1
        index += len(save_commands()) + (1 if ((has_sp and not has_transient) or emit_save_all_for_pruning) else 0)
        commands[index:index] = auxiliary_capture(output / 'alb_current_0000.raw', snapshot(0, False))
    return '\n'.join(commands) + '\n', _build_receipt()


def clear_attempt_captures(source):
    """Discard only this call's sidecars before a native solver fallback."""
    root = os.environ.get('ALB_NATIVE_CAPTURE_DIRECTORY')
    if not root:
        return
    root = Path(root).resolve()
    for name in re.findall(r'(?im)^write\s+(\S+/alb_(?:current(?:_ac|_sp)?|thermal|run_combined)_\d+\.raw)\s+[^\n]+$', source):
        path = Path(name).resolve()
        if not path.is_relative_to(root):
            raise ValueError('Current capture path escapes private output')
        path.unlink(missing_ok=True)
        path.with_suffix('.op.log').unlink(missing_ok=True)
    for match in re.findall(r'--split-run-plots(?:\s+--append)?\s+(\S+)\s+(\S+)\s+(\S+)', source):
        for raw_name in match:
            path = Path(raw_name.strip("'\"")).resolve()
            if not path.is_relative_to(root):
                raise ValueError('Current capture path escapes private output')
            path.unlink(missing_ok=True)


def iter_current_plots(path, *, include_complex=True, variables=None, chunk_bytes=_DEFAULT_CHUNK_BYTES, as_numpy=False, only_op=False, skip_sp_admittance=False):
    """Stream native real AND complex current/voltage plots in bounded chunks.

    Complex amplitudes remain complex until the caller computes RMS; never use
    their real part as a physical current or silently discard a native AC case
    when `include_complex=True`. When `include_complex=False`, complex binary
    plots are skipped by direct byte offset without unpacking. When `only_op=True`,
    non-Operating-Point binary plots are skipped by direct byte offset without
    unpacking (while still validating every header & byte-length truncation).
    Finiteness is checked on scale plus selected variables. The EM-only
    `skip_sp_admittance` option excludes unused y_i_j columns of SP plots;
    default unfiltered reads and serializers remain strict over every column.
    When `as_numpy=True` and NumPy is available, binary plots are returned as
    preallocated contiguous `float64`/`complex128` 1D arrays.
    """
    if chunk_bytes <= 0:
        raise ValueError('chunk_bytes must be positive')
    wanted = {name.casefold() for name in variables} if variables is not None else None
    np_mod = _try_numpy()
    with Path(path).open('rb') as stream:
        file_size = os.fstat(stream.fileno()).st_size

        def read_line():
            raw = stream.readline()
            if not raw:
                return None
            return raw.decode('ascii').strip()

        while stream.tell() < file_size:
            text = read_line()
            while text == '':
                text = read_line()
            if text is None:
                break
            if not text.startswith('Title:'):
                raise ValueError('Malformed native raw header')
            header = {}
            while text != 'Variables:':
                if ':' in text:
                    key, value = text.split(':', 1)
                    header[key] = value.strip()
                text = read_line()
                if text is None:
                    raise ValueError('Truncated raw header')
            nv, np_points = int(header['No. Variables']), int(header['No. Points'])
            if nv <= 0 or np_points <= 0:
                raise ValueError('Empty current plot')
            var_names = []
            for i in range(nv):
                var_line = read_line()
                if var_line is None:
                    raise ValueError('Truncated raw header')
                tokens = var_line.split()
                if len(tokens) < 3 or int(tokens[0]) != i:
                    raise ValueError('Invalid raw variable')
                var_names.append(tokens[1].casefold())
            if len(set(var_names)) != nv:
                raise ValueError('Duplicate raw variable')
            complex_plot = 'complex' in header['Flags'].split()
            width = 2 if complex_plot else 1
            mode = read_line()
            if mode is None:
                raise ValueError('Truncated raw header')
            selected = [i for i, name in enumerate(var_names) if wanted is None or name in wanted]
            if (skip_sp_admittance and complex_plot
                    and header.get('Plotname', '').casefold() in ('sp analysis', 's-parameter analysis')):
                selected = [i for i in selected if i == 0 or not (
                    re.fullmatch(r'y_\d+_\d+', var_names[i])
                    and (wanted is None or var_names[i] not in wanted)
                )]
            # An empty filter is not a non-empty selection: retain the legacy
            # full validation even though it requests no returned vectors.
            checked_set = set(range(nv)) if wanted == set() else {0, *selected}
            checked = sorted(checked_set)
            if mode == 'Binary:':
                size = 8 * nv * np_points * width
                if file_size - stream.tell() < size:
                    raise ValueError('Truncated native raw data')
                is_op_plot = (not complex_plot) and np_points == 1 and ('operating point' in header.get('Plotname', '').lower())
                if (complex_plot and not include_complex) or (only_op and not is_op_plot):
                    stream.seek(size, os.SEEK_CUR)
                    continue
                use_np_real = bool(as_numpy and np_mod is not None and not complex_plot)
                use_np_complex = bool(as_numpy and np_mod is not None and complex_plot)
                if use_np_real:
                    vectors = {var_names[i]: np_mod.empty(np_points, dtype=np_mod.float64) for i in selected}
                elif use_np_complex:
                    vectors = {
                        var_names[i]: np_mod.empty(np_points, dtype=np_mod.float64 if i == 0 else np_mod.complex128)
                        for i in selected
                    }
                else:
                    vectors = {var_names[i]: [] for i in selected}
                row_bytes = 8 * nv * width
                pts_per_chunk = max(1, min(np_points, chunk_bytes // row_bytes))
                remaining = np_points
                offset = 0
                while remaining > 0:
                    take = min(remaining, pts_per_chunk)
                    raw_chunk = stream.read(take * row_bytes)
                    if len(raw_chunk) != take * row_bytes:
                        raise ValueError('Truncated native raw data')
                    if np_mod is not None:
                        if complex_plot:
                            arr = np_mod.frombuffer(raw_chunk, dtype=np_mod.dtype('=c16')).reshape(take, nv)
                            if not np_mod.isfinite(arr[:, checked]).all():
                                raise ValueError('Nonfinite native raw')
                            if np_mod.any(arr[:, 0].imag != 0):
                                raise ValueError('Complex native scale')
                            if use_np_complex:
                                end_off = offset + take
                                for i in selected:
                                    if i == 0:
                                        vectors[var_names[0]][offset:end_off] = arr[:, 0].real
                                    else:
                                        vectors[var_names[i]][offset:end_off] = arr[:, i]
                            else:
                                for i in selected:
                                    if i == 0:
                                        vectors[var_names[0]].extend(arr[:, 0].real.tolist())
                                    else:
                                        vectors[var_names[i]].extend(arr[:, i].tolist())
                        else:
                            arr = np_mod.frombuffer(raw_chunk, dtype=np_mod.dtype('=f8')).reshape(take, nv)
                            if not np_mod.isfinite(arr[:, checked]).all():
                                raise ValueError('Nonfinite native raw')
                            if use_np_real:
                                end_off = offset + take
                                for i in selected:
                                    vectors[var_names[i]][offset:end_off] = arr[:, i]
                            else:
                                for i in selected:
                                    vectors[var_names[i]].extend(arr[:, i].tolist())
                    else:
                        values = struct.unpack('=' + str(take * nv * width) + 'd', raw_chunk)
                        if not all(math.isfinite(values[p * nv * width + i * width + c])
                                   for p in range(take) for i in checked for c in range(width)):
                            raise ValueError('Nonfinite native raw')
                        if complex_plot:
                            for p_idx in range(take):
                                base = p_idx * nv * 2
                                if values[base + 1] != 0.0:
                                    raise ValueError('Complex native scale')
                                for i in selected:
                                    off = base + i * 2
                                    if i == 0:
                                        vectors[var_names[0]].append(values[off])
                                    else:
                                        vectors[var_names[i]].append(complex(values[off], values[off + 1]))
                        else:
                            for i in selected:
                                vectors[var_names[i]].extend(values[i::nv])
                    offset += take
                    remaining -= take
            elif mode == 'Values:':
                is_op_plot = (not complex_plot) and np_points == 1 and ('operating point' in header.get('Plotname', '').lower())
                skip_plot = (complex_plot and not include_complex) or (only_op and not is_op_plot)
                vectors = None if skip_plot else {var_names[i]: [] for i in selected}
                selected_set = set(selected)
                for i in range(np_points):
                    point_line = read_line()
                    while point_line == '':
                        point_line = read_line()
                    if point_line is None:
                        raise ValueError('Truncated native raw data')
                    tokens = point_line.split(maxsplit=1)
                    if len(tokens) != 2 or int(tokens[0]) != i:
                        raise ValueError('Invalid raw point')
                    cells_iter = [tokens[1]]
                    for _ in range(nv - 1):
                        cell_line = read_line()
                        while cell_line == '':
                            cell_line = read_line()
                        if cell_line is None:
                            raise ValueError('Truncated native raw data')
                        cells_iter.append(cell_line)
                    if skip_plot:
                        continue
                    for var_idx, cell in enumerate(cells_iter):
                        if complex_plot:
                            re_s, im_s = cell.split(',')
                            val = complex(float(re_s), float(im_s))
                            if var_idx in checked_set and not (math.isfinite(val.real) and math.isfinite(val.imag)):
                                raise ValueError('Nonfinite native raw')
                            if var_idx == 0:
                                if val.imag != 0:
                                    raise ValueError('Complex native scale')
                                if 0 in selected_set:
                                    vectors[var_names[0]].append(val.real)
                            elif var_idx in selected_set:
                                vectors[var_names[var_idx]].append(val)
                        else:
                            val = float(cell)
                            if var_idx in checked_set and not math.isfinite(val):
                                raise ValueError('Nonfinite native raw')
                            if var_idx in selected_set:
                                vectors[var_names[var_idx]].append(val)
                if skip_plot:
                    continue
            else:
                raise ValueError('Unknown raw encoding')
            yield {
                'name': header.get('Plotname', ''),
                'vectors': vectors,
                'scale': var_names[0],
                'point_count': np_points,
                'complex': complex_plot,
            }


def read_current_plots(path, *, include_complex=True, variables=None, chunk_bytes=_DEFAULT_CHUNK_BYTES, as_numpy=False, only_op=False, skip_sp_admittance=False):
    """Read native real AND complex current/voltage plots, ASCII or binary."""
    return list(iter_current_plots(
        path, include_complex=include_complex, variables=variables, chunk_bytes=chunk_bytes, as_numpy=as_numpy, only_op=only_op,
        skip_sp_admittance=skip_sp_admittance
    ))


def _write_binary_plot(stream, plot):
    names = list(plot['vectors'])
    complex_plot = bool(plot.get('complex'))
    np_points = int(plot['point_count'])
    header = (
        'Title: native selected vectors\n'
        + 'Plotname: ' + plot['name'] + '\n'
        + 'Flags: ' + ('complex' if complex_plot else 'real') + '\n'
        + f'No. Variables: {len(names)}\n'
        + f'No. Points: {np_points}\n'
        + 'Variables:\n'
    )
    lines = [header]
    for i, name in enumerate(names):
        kind = (
            name if name in ('time', 'frequency')
            else 'current' if '#branch' in name or name.startswith('i(') or name.endswith('[i]')
            else 'voltage'
        )
        lines.append(f'{i}\t{name}\t{kind}\n')
    lines.append('Binary:\n')
    stream.write(''.join(lines).encode('ascii'))
    np_mod = _try_numpy()
    if np_mod is not None and names:
        if complex_plot:
            arr = np_mod.empty((np_points, len(names)), dtype=np_mod.dtype('=c16'))
            for i, name in enumerate(names):
                arr[:, i] = plot['vectors'][name]
            stream.write(arr.tobytes())
        else:
            arr = np_mod.empty((np_points, len(names)), dtype=np_mod.dtype('=f8'))
            for i, name in enumerate(names):
                arr[:, i] = plot['vectors'][name]
            stream.write(arr.tobytes())
    else:
        for point in range(np_points):
            row = []
            for name in names:
                value = plot['vectors'][name][point]
                if complex_plot:
                    c = complex(value)
                    row.extend((c.real, c.imag))
                else:
                    row.append(float(value))
            stream.write(struct.pack('=' + str(len(row)) + 'd', *row))


def split_run_plots(combined_path, op_path, ac_path, *, append=False):
    """Split a combined multi-plot binary raw (from .op/.keepopinfo + .ac run) into OP and AC raw files.

    Drops dead EM/thermal terminal sensors (`v.*.valb_em_*#branch`, `v.*.valb_heat_*#branch`,
    `v(*.alb_em_*)`) from complex AC plots since `mesh_current_case` never consumes complex plots.
    """
    combined = Path(combined_path)
    op_target = Path(op_path)
    ac_target = Path(ac_path)
    op_count = 0
    ac_count = 0
    mode = 'ab' if append else 'wb'
    op_tmp = op_target if append else op_target.with_name(f'.{op_target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    ac_tmp = ac_target if append else ac_target.with_name(f'.{ac_target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        with op_tmp.open(mode) as op_stream, ac_tmp.open(mode) as ac_stream:
            for plot in iter_current_plots(combined):
                if plot['complex']:
                    scale = plot.get('scale', '')
                    pruned_vectors = {
                        k: v for k, v in plot['vectors'].items()
                        if k == scale or not (
                            _is_em_terminal_branch_vector(k)
                            or _is_heat_terminal_branch_vector(k)
                            or _is_em_terminal_voltage_vector(k)
                        )
                    }
                    _write_binary_plot(ac_stream, {**plot, 'vectors': pruned_vectors})
                    ac_count += 1
                else:
                    _write_binary_plot(op_stream, plot)
                    op_count += 1
            op_stream.flush()
            ac_stream.flush()
        if op_count == 0 or ac_count == 0:
            raise ValueError(f'Combined OP+AC run produced incomplete plots: op={op_count}, ac={ac_count}')
        if not append:
            os.replace(op_tmp, op_target)
            os.replace(ac_tmp, ac_target)
    except BaseException:
        if not append:
            op_tmp.unlink(missing_ok=True)
            ac_tmp.unlink(missing_ok=True)
        raise
    combined.unlink(missing_ok=True)
    return {'op_plots': op_count, 'ac_plots': ac_count}


def restore_native_ascii(path, *, chunk_bytes=_DEFAULT_CHUNK_BYTES):
    """Lossless selected-vector Binary/ASCII -> ASCII serializer for unchanged frozen readers.

    Preserves exact positional variable columns, order, and declared kinds even
    when ngspice emits duplicate scale variables (e.g. ngspice-47 OP `write`
    prepending `0 i(vdd)` alongside explicit `3 i(vdd)`), and handles mixed
    ASCII + appended Binary multi-plot files in bounded streaming memory.
    """
    if chunk_bytes <= 0:
        raise ValueError('chunk_bytes must be positive')
    target = Path(path)
    np_mod = _try_numpy()
    tmp = target.with_name(f'.{target.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    try:
        with target.open('rb') as src, tmp.open('w', encoding='ascii') as dst:
            file_size = os.fstat(src.fileno()).st_size

            def read_line():
                raw = src.readline()
                if not raw:
                    return None
                return raw.decode('ascii').strip()

            while src.tell() < file_size:
                text = read_line()
                while text == '':
                    text = read_line()
                if text is None:
                    break
                if not text.startswith('Title:'):
                    raise ValueError('Malformed native raw header')
                header = {}
                while text != 'Variables:':
                    if ':' in text:
                        key, value = text.split(':', 1)
                        header[key] = value.strip()
                    text = read_line()
                    if text is None:
                        raise ValueError('Truncated raw header')
                nv, np_points = int(header['No. Variables']), int(header['No. Points'])
                if nv <= 0 or np_points <= 0:
                    raise ValueError('Empty current plot')
                var_specs = []
                for i in range(nv):
                    var_line = read_line()
                    if var_line is None:
                        raise ValueError('Truncated raw header')
                    tokens = var_line.split()
                    if len(tokens) < 3 or int(tokens[0]) != i:
                        raise ValueError('Invalid raw variable')
                    var_specs.append((tokens[1], tokens[2]))
                complex_plot = 'complex' in header['Flags'].split()
                width = 2 if complex_plot else 1
                mode = read_line()
                if mode is None:
                    raise ValueError('Truncated raw header')

                dst.write(
                    'Title: ' + header.get('Title', 'native selected vectors') + '\n'
                    + 'Plotname: ' + header.get('Plotname', '') + '\n'
                    + 'Flags: ' + ('complex' if complex_plot else 'real') + '\n'
                    + f'No. Variables: {nv}\nNo. Points: {np_points}\nVariables:\n'
                )
                for i, (vname, vkind) in enumerate(var_specs):
                    dst.write(f'{i}\t{vname}\t{vkind}\n')
                dst.write('Values:\n')

                if mode == 'Binary:':
                    row_bytes = 8 * nv * width
                    total_bytes = row_bytes * np_points
                    if file_size - src.tell() < total_bytes:
                        raise ValueError('Truncated native raw data')
                    pts_per_chunk = max(1, min(np_points, chunk_bytes // row_bytes))
                    point_index = 0
                    remaining = np_points
                    while remaining > 0:
                        take = min(remaining, pts_per_chunk)
                        raw_chunk = src.read(take * row_bytes)
                        if len(raw_chunk) != take * row_bytes:
                            raise ValueError('Truncated native raw data')
                        if np_mod is not None:
                            if complex_plot:
                                arr = np_mod.frombuffer(raw_chunk, dtype=np_mod.dtype('=c16')).reshape(take, nv)
                                if not (np_mod.isfinite(arr.real).all() and np_mod.isfinite(arr.imag).all()):
                                    raise ValueError('Nonfinite native raw')
                                if np_mod.any(arr[:, 0].imag != 0):
                                    raise ValueError('Complex native scale')
                                for row in arr:
                                    for ci in range(nv):
                                        cval = row[ci]
                                        tok = f'{float(cval.real):.17g},{float(cval.imag):.17g}'
                                        dst.write((f'{point_index}\t' if ci == 0 else '\t') + tok + '\n')
                                    dst.write('\n')
                                    point_index += 1
                            else:
                                arr = np_mod.frombuffer(raw_chunk, dtype=np_mod.dtype('=f8')).reshape(take, nv)
                                if not np_mod.isfinite(arr).all():
                                    raise ValueError('Nonfinite native raw')
                                for row in arr:
                                    for ci in range(nv):
                                        dst.write((f'{point_index}\t' if ci == 0 else '\t') + f'{float(row[ci]):.17g}\n')
                                    dst.write('\n')
                                    point_index += 1
                        else:
                            values = struct.unpack('=' + str(take * nv * width) + 'd', raw_chunk)
                            if not all(math.isfinite(v) for v in values):
                                raise ValueError('Nonfinite native raw')
                            for p_idx in range(take):
                                base = p_idx * nv * width
                                if complex_plot:
                                    if values[base + 1] != 0.0:
                                        raise ValueError('Complex native scale')
                                    for ci in range(nv):
                                        off = base + ci * 2
                                        tok = f'{values[off]:.17g},{values[off + 1]:.17g}'
                                        dst.write((f'{point_index}\t' if ci == 0 else '\t') + tok + '\n')
                                else:
                                    for ci in range(nv):
                                        dst.write((f'{point_index}\t' if ci == 0 else '\t') + f'{values[base + ci]:.17g}\n')
                                dst.write('\n')
                                point_index += 1
                        remaining -= take
                elif mode == 'Values:':
                    for i in range(np_points):
                        point_line = read_line()
                        while point_line == '':
                            point_line = read_line()
                        if point_line is None:
                            raise ValueError('Truncated native raw data')
                        tokens = point_line.split(maxsplit=1)
                        if len(tokens) != 2 or int(tokens[0]) != i:
                            raise ValueError('Invalid raw point')
                        cells = [tokens[1]]
                        for _ in range(nv - 1):
                            cell_line = read_line()
                            while cell_line == '':
                                cell_line = read_line()
                            if cell_line is None:
                                raise ValueError('Truncated native raw data')
                            cells.append(cell_line)
                        for ci, cell in enumerate(cells):
                            if complex_plot:
                                re_s, im_s = cell.split(',')
                                cval = complex(float(re_s), float(im_s))
                                if not math.isfinite(abs(cval)):
                                    raise ValueError('Nonfinite native raw')
                                if ci == 0 and cval.imag != 0:
                                    raise ValueError('Complex native scale')
                                tok = f'{cval.real:.17g},{cval.imag:.17g}'
                            else:
                                fval = float(cell)
                                if not math.isfinite(fval):
                                    raise ValueError('Nonfinite native raw')
                                tok = f'{fval:.17g}'
                            dst.write((f'{i}\t' if ci == 0 else '\t') + tok + '\n')
                        dst.write('\n')
                else:
                    raise ValueError('Unknown raw encoding')
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def append_op_log(stage_path, target_path):
    """Append a staged lowercase auxiliary OP log to an exact-case target path."""
    stage = Path(stage_path)
    if not stage.is_file():
        raise FileNotFoundError(f'Missing staged auxiliary OP log: {stage}')
    target = Path(target_path)
    if not target.parent.is_dir():
        raise FileNotFoundError(f'Missing target directory for auxiliary OP log: {target.parent}')
    data = stage.read_bytes()
    with target.open('ab') as dst:
        dst.write(data)
        dst.flush()
        os.fsync(dst.fileno())
    stage.unlink(missing_ok=True)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--native-ascii':
        restore_native_ascii(sys.argv[2])
    elif len(sys.argv) == 4 and sys.argv[1] == '--append-op-log':
        append_op_log(sys.argv[2], sys.argv[3])
    elif len(sys.argv) == 5 and sys.argv[1] == '--split-run-plots':
        split_run_plots(sys.argv[2], sys.argv[3], sys.argv[4])
    elif len(sys.argv) == 6 and sys.argv[1] == '--split-run-plots' and sys.argv[2] == '--append':
        split_run_plots(sys.argv[3], sys.argv[4], sys.argv[5], append=True)
    else:
        raise SystemExit(
            'Expected --native-ascii <raw>, --append-op-log <stage> <target>, '
            'or --split-run-plots [--append] <combined> <op> <ac>'
        )
