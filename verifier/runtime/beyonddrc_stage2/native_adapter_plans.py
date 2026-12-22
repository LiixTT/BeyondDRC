"""Hash-bound plans for private copies of frozen native characterization drivers.

Schedule discovery evaluates only dependency-selected pure expressions, never a
native module or its simulator entry point. A compiled patch is not an electrical
receipt. Incomplete metric/current plans remain explicitly blocked.
"""
from __future__ import annotations

import argparse
import ast
import csv
from dataclasses import asdict
import hashlib
import itertools
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
import stat
import tempfile

from beyonddrc_stage2 import electrical_response as protocol
import importlib.util
TASK_PACKAGE_DIR = 'tests'
REGISTRY = Path('/tests/native_adapter_registry.json')

def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def frozen_task_paths(tasks):
    """Select the locked cohort, excluding unadmitted candidates in tasks/."""
    names = sorted(row['task_id'] for row in json.loads(REGISTRY.read_text())['tasks'])
    paths = [Path(tasks) / name for name in names]
    missing = [path.name for path in paths if not (path / 'tests/contract.json').is_file()]
    if missing:
        raise ValueError('Missing frozen cohort tasks: ' + ', '.join(missing))
    return paths


def _ensure_writable_tree(root):
    """Ensure copied scratch trees are user-writable even when sourced from 0444/0555 RO mounts."""
    root = Path(root)
    if root.is_dir():
        root.chmod(root.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    for cur_root, dirnames, filenames in os.walk(root):
        cur = Path(cur_root)
        for dname in dirnames:
            dpath = cur / dname
            if not dpath.is_symlink():
                dpath.chmod(dpath.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        for fname in filenames:
            fpath = cur / fname
            if not fpath.is_symlink():
                fpath.chmod(fpath.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR)


def guarded_source(task):
    task = Path(task)
    records = json.loads(REGISTRY.read_text())['tasks']
    record = next((r for r in records if r['task_id'] == task.name), None)
    if record is None:
        raise ValueError('Unreviewed native driver: ' + task.name)
    public_paths = {'driver_sha256': 'tests/benches/characterize.py',
                    'conditions_sha256': 'tests/benches/conditions.csv',
                    'limits_sha256': 'tests/benches/limits.csv'}
    for key, relative in public_paths.items():
        if sha256(task / relative) != record[key]:
            raise ValueError('Frozen source hash mismatch: ' + relative)
    contract_path = task / 'tests/contract.json'
    contract_raw = json.loads(contract_path.read_text())
    if isinstance(contract_raw, dict) and contract_raw.get('public_online_contract') is True:
        if contract_raw.get('task_id') != record['task_id']:
            raise ValueError('Public online contract task_id mismatch')
        if contract_raw.get('public_specs') != record.get('contract_specs'):
            raise ValueError('Public online contract specs mismatch')
    elif sha256(contract_path) != record['contract_sha256']:
        raise ValueError('Frozen source hash mismatch: tests/contract.json')
    return (task / public_paths['driver_sha256']).read_text(), record


def sampler_window(task):
    """Read a pair of constant values from the hash-checked native driver."""
    fields = json.loads((task / 'tests/adapter/policy.json').read_bytes()).get('sampler_fields')
    if not fields:
        return None
    source, _ = guarded_source(task)
    values = {target.id: ast.literal_eval(stmt.value) for stmt in ast.parse(source).body
              if isinstance(stmt, ast.Assign) for target in stmt.targets
              if isinstance(target, ast.Name) and target.id in fields}
    start, stop = (values[key] for key in fields)
    return start, stop


def _corner(name, supply, temperature):
    return protocol.Corner(str(name).upper(), float(supply), float(temperature))


def concrete_csv_corners(path):
    corners = set()
    for row in csv.DictReader(Path(path).read_text().splitlines()):
        process = row.get('corner', row.get('process'))
        supply = row.get('vdd_v', row.get('supply_v'))
        temperature = row.get('temperature_c', row.get('temp_c'))
        if process and supply is not None and temperature is not None:
            corners.add(_corner(process, supply, temperature))
    return corners


def driver_schedule(task, *, include_skewed=False):
    """Return authoritative scheduled PVTs plus explicit CSV discrepancies."""
    task = Path(task)
    _, record = guarded_source(task)
    bench = task / 'tests/benches'
    # The registry records the reviewed driver's complete schedule.
    corners = {protocol.Corner(**c) for c in record['native_corners']}
    if not corners:
        raise ValueError('Empty native driver schedule')
    csv_corners = concrete_csv_corners(bench / 'conditions.csv')
    ordered = lambda rows: [asdict(c) for c in sorted(rows, key=lambda c: (c.name, c.voltage_v, c.temperature_c))]
    discrepancy = {'driver_only': ordered(corners - csv_corners), 'csv_only': ordered(csv_corners - corners),
                   'csv_has_concrete_pvt': bool(csv_corners)}
    if not isinstance(include_skewed, bool):
        raise ValueError('include_skewed must be Boolean')
    return {'task_id': task.name, 'driver_sha256': record['driver_sha256'],
            **({'include_skewed_corners': True} if include_skewed else {}),
            'native_corners': ordered(corners),
            'selected_corners': [asdict(c) for c in protocol.select_task_extreme_corners(corners, include_skewed=include_skewed)],
            'csv_vs_driver_discrepancy': discrepancy,
            'schedule_authority': 'frozen characterize.py execution schedule'}




def _bindings(task, record, schedule, specs):
    table = json.loads((task / 'tests/adapter/bindings.json').read_bytes())
    for key in ('task_id', 'driver_sha256', 'conditions_sha256', 'limits_sha256'):
        if table[key] != record[key]:
            raise ValueError(f'Stale circuit bindings: {key}')
    changes = table.pop('with_skewed', {})
    if schedule.get('include_skewed_corners'):
        table['metric_rules'].update(changes.pop('metric_rules', {}))
        table.update(changes)
    if table['selected_corners'] != schedule['selected_corners']:
        raise ValueError('Unsupported schedule for circuit bindings')
    if set(table['metric_rules']) != {spec.key for spec in specs}:
        raise ValueError('Circuit bindings must cover every contract metric')
    return table


def build_plan(task, *, include_skewed=False):
    task = Path(task)
    schedule = driver_schedule(task, include_skewed=include_skewed)
    _, record = guarded_source(task)
    slug = task.name.split('-')[1]
    bundle = protocol.load_contract(task / 'tests/contract.json')
    names = [c['name'] for c in schedule['selected_corners']]
    rules, rows = {}, []
    table = _bindings(task, record, schedule, bundle['specs'])
    for spec in bundle['specs']:
        row = {'key': spec.key, 'metric': spec.metric, 'unit': spec.unit, 'scope': spec.scope,
               'status': 'blocked', 'reason': 'No reviewed unrounded binding'}
        rule = {'metric': spec.metric, 'direction': spec.direction, 'lower': spec.lower,
                'upper': spec.upper, 'unit': spec.unit, 'kind': spec.kind,
                'corners': list(names), 'scale': 1.0}
        rule.update(table['metric_rules'][spec.key])
        rules[spec.key] = rule
        if rule.get('measurement_setting'):
            rule['corners'] = []
        row.update(status='bound' if rule['corners'] else 'not_selected_native_corner',
                   reason='Explicit native numeric binding',
                   per_corner={n: 'applicable' if n in rule['corners'] else 'not_applicable_at_corner'
                               for n in names})
        if rule.get('measurement_setting'):
            row.update(status='measurement_dependency', reason=rule['measurement_setting']['reason'],
                       measurement_setting=rule['measurement_setting'])
        rows.append(row)
    plan = {**schedule, 'schema': 'native-executable-plan-v1',
            'contract_sha256': record['contract_sha256'], 'limits_sha256': record['limits_sha256'],
            'conditions_sha256': record['conditions_sha256'],
            'bench_sha256': {str(p.relative_to(task / 'tests')): sha256(p)
                             for p in sorted((task / 'tests').rglob('*'))
                             if p.is_file() and 'beyonddrc_stage2' not in p.parts and '__pycache__' not in p.parts},
            'metric_rules': rules, 'contract_rows': rows,
            'metric_bindings_complete': bool(rules) and len(rules) == len(bundle['specs']),
            'corner_filter_verified': True,
            'execution_recipe': slug,
            'current_envelope_complete': False, 'publication_ready': False,
            'measurement_dependencies': table['measurement_dependencies']}
    if 'jobs_by_corner' in table:
        plan['jobs_by_corner'] = table['jobs_by_corner']
    return plan


def _harden_private_runner_file(runner):
    """Inject offline timeout floor (ALB_SIM_TIMEOUT_SEC) & PGID tracking into one private runner copy."""
    runner = Path(runner)
    if not runner.is_file():
        return False
    source = runner.read_text()
    if '# ALB_PRIVATE_RUNNER_HARDENED' in source:
        return True
    # SKY130 behavioral poly resistors (e.g. res_xhigh_po brbody) can emit
    # recoverable intermediate Newton trial domain errors (`Error: <num>[, <num>]
    # out of range for (*|^|sqrt)\n    in line b.<dev>`) during dynamic/true gmin
    # or source stepping before converging cleanly with rc=0.
    # Pillar 2a: do NOT SIGKILL KLU on recoverable intermediate `out of range for
    # (*|^|sqrt)` inside dynamic/true gmin or source stepping; still abort KLU
    # immediately on non-gmin errors, `doAnalyses: ... failed`, `operating point
    # failed`, `timestep too small`, or `simulation(s) aborted`. On clean rc=0
    # exit, strip paired behavioral-source domain-error blocks ONLY when:
    #   (1) returncode == 0 and non-empty output,
    #   (2) a subsequent `Note: (Dynamic gmin|True gmin|Source) stepping completed`
    #       marker exists in the same analysis block, and
    #   (3) ZERO `Error:` lines appear AFTER the last `... stepping completed`
    #       marker in that analysis block.
    bsrc_err_defs = (
        "_ALB_BSRC_DOMAIN_ERR_LINE = re.compile(\n"
        "    r'(?i)^[ \\t]*Error:[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?'\n"
        "    r'(?:[ \\t]*,[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?)?'\n"
        "    r'[ \\t]+out of range for[ \\t]+(?:[*^]|sqrt|pow)[ \\t]*\\r?\\n?$'\n"
        ")\n"
        "_ALB_BSRC_DOMAIN_ERR_BLOCK = re.compile(\n"
        "    r'(?im)^[ \\t]*Error:[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?'\n"
        "    r'(?:'\n"
        "    r'(?:[ \\t]*,[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?)?'\n"
        "    r'[ \\t]+out of range for[ \\t]+(?:[*^]|sqrt|pow)[ \\t]*\\r?\\n[ \\t]+in line[ \\t]+b\\.[A-Za-z0-9_.$#:-]+[ \\t]*\\r?$'\n"
        "    r'|[ \\t]*,[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?'\n"
        "    r'[ \\t]+out of range for[ \\t]+[*^][ \\t]*\\r?$(?!\\r?\\n[ \\t]+in line\\b)'\n"
        "    r')'\n"
        ")\n"
        "_ALB_PSEUDO_TRAN_RE = re.compile(r'(?im)^[ \\t]*(?:(?:Note|Warning|Error):[ \\t]*)?.*(?:pseudo[- ]?transient|transient[ \\t]+op)\\b')\n"
        "_ALB_GMIN_START_RE = re.compile(r'(?im)^[ \\t]*Note:[ \\t]*Starting[ \\t]+(?:dynamic[ \\t]+gmin|true[ \\t]+gmin|source)[ \\t]+stepping\\b')\n"
        "_ALB_GMIN_DONE_RE = re.compile(r'(?im)^[ \\t]*Note:[ \\t]*(?:Dynamic[ \\t]+gmin|True[ \\t]+gmin|Source)[ \\t]+stepping[ \\t]+completed\\b')\n"
        "_ALB_GMIN_FAIL_RE = re.compile(r'(?im)^[ \\t]*(?:Warning|Error|Note):[ \\t]*(?:Dynamic[ \\t]+gmin|True[ \\t]+gmin|Source)[ \\t]+stepping[ \\t]+failed\\b')\n"
        "_ALB_PURE_TRAN_ANALYSIS_RE = re.compile(r'(?i)^\\.?\\s*(op|dc|ac|tran|noise|sp|tf|pz|disto|sens)\\b')\n"
        "def _alb_is_pure_tran_deck(src):\n"
        "    if not src:\n"
        "        return False\n"
        "    found = set()\n"
        "    in_ctrl = False\n"
        "    for raw_ln in str(src).splitlines()[1:]:\n"
        "        st = raw_ln.strip()\n"
        "        if not st:\n"
        "            continue\n"
        "        if st.startswith('*#'):\n"
        "            st = st[2:].strip()\n"
        "            ctrl_ln = True\n"
        "        elif st.startswith(('*', ';', '$')):\n"
        "            continue\n"
        "        else:\n"
        "            low = st.lower()\n"
        "            if low.startswith('.control'):\n"
        "                in_ctrl = True\n"
        "                continue\n"
        "            if low.startswith('.endc'):\n"
        "                in_ctrl = False\n"
        "                continue\n"
        "            ctrl_ln = in_ctrl\n"
        "        for part in (st.split(';') if ctrl_ln else (st,)):\n"
        "            tok = part.strip()\n"
        "            if not tok or tok.startswith(('*', ';', '$')):\n"
        "                continue\n"
        "            if not ctrl_ln and not tok.startswith('.'):\n"
        "                continue\n"
        "            m = _ALB_PURE_TRAN_ANALYSIS_RE.match(tok)\n"
        "            if m:\n"
        "                found.add(m.group(1).lower())\n"
        "    return bool(found) and found == {'tran'}\n"
        "\n"
        "_ALB_DEGRADED_GMIN_ABORT_RE = re.compile(\n"
        "    r'(?im)^[ \\t]*(?:'\n"
        "    r'(?:Warning|Error):[ \\t]*.*(?:dynamic[ \\t]+gmin|true[ \\t]+gmin|gmin|source)[ \\t]+stepping[ \\t]+failed'\n"
        "    r'|Note:[ \\t]*Starting[ \\t]+(?:true[ \\t]+gmin|source)[ \\t]+stepping'\n"
        "    r'|Note:[ \\t]*(?:True[ \\t]+gmin|Source)[ \\t]+stepping[ \\t]+completed'\n"
        "    r'|(?:Note:[ \\t]*|Warning:[ \\t]*|Error:[ \\t]*)?.*pseudo[- ]?transient(?:[ \\t]+operating[ \\t]+point|[ \\t]+stepping|[ \\t]+op|[ \\t]+completed|[ \\t]+failed)?'\n"
        "    r'|(?:Note:[ \\t]*|Warning:[ \\t]*|Error:[ \\t]*)?.*transient[ \\t]+op[ \\t]+(?:started|finished|failed|aborted|did[ \\t]+not[ \\t]+converge)'\n"
        "    r')\\b'\n"
        ")\n"
        "_ALB_BLOCK_SPLIT_RE = re.compile(r'(?im)(?=^[ \\t]*(?:MARK_\\w+|ALB_(?:BEGIN|END)_\\d+|Doing[ \\t]+analysis[ \\t]+at[ \\t]+TEMP[ \\t]*=|Circuit:))')\n"
        "_ALB_HARD_FATAL_RE = re.compile(r'(?im)(?:timestep[ \\t]+too[ \\t]+small|simulation(?:\\(s\\))?[ \\t]+(?:interrupted|aborted)|doAnalyses:.*(?:failed|no[ \\t]+convergence)|operating[ \\t]+point[ \\t]+failed|^[ \\t]*fatal\\b)')\n"
        "_ALB_POST_GMIN_ERROR_RE = re.compile(r'(?im)^[ \\t]*Error[ \\t]*:')\n"
        "_ALB_VALID_OUTPUT_RE = re.compile(\n"
        "    r'(?im)(?:^[ \\t]*No\\.\\s+of\\s+Data\\s+Rows\\s*:\\s*[1-9]\\d*\\b'\n"
        "    r'|^[ \\t]*Reference\\s+value\\s*:\\s*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)'\n"
        "    r'|^[ \\t]*Initial\\s+Transient\\s+Solution\\b'\n"
        "    r'|^[ \\t]*[A-Za-z_][\\w.$#()\\[\\]-]*[ \\t]*=[ \\t]*[-+]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[-+]?\\d+)?(?:\\s|$)'\n"
        "    r'|^[ \\t]*Index[ \\t]+\\S+)'\n"
        ")\n"
        "\n"
        "_ALB_VALID_RAW_PLOT_KINDS = frozenset({'op', 'dc', 'ac', 'tran', 'noise_spectrum', 'noise_integrated', 'sp'})\n"
        "_ALB_BATCH_ANALYSIS_ORDER = {'ac': 0, 'dc': 1, 'op': 2, 'tran': 3, 'tf': 4, 'pz': 5, 'disto': 6, 'noise': 7, 'sens': 8, 'sp': 9}\n"
        "\n"
        "def _alb_expand_analysis_plots(verb):\n"
        "    if verb == 'noise':\n"
        "        return (('noise_spectrum', 'noise'), ('noise_integrated', 'noise'))\n"
        "    return ((verb, verb),)\n"
        "\n"
        "def _alb_analysis_kinds_compatible(deck_kind, log_kind):\n"
        "    if deck_kind is None:\n"
        "        return False\n"
        "    if log_kind is None or log_kind == deck_kind:\n"
        "        return True\n"
        "    if log_kind == 'noise' and deck_kind in ('noise_spectrum', 'noise_integrated'):\n"
        "        return True\n"
        "    return False\n"
        "\n"
        "def _alb_classify_raw_plotname(plotname):\n"
        "    _low = (plotname or '').strip().lower()\n"
        "    if not _low:\n"
        "        return None\n"
        "    if 'operating point' in _low or _low == 'op':\n"
        "        return 'op'\n"
        "    if 'transient' in _low or _low == 'tran':\n"
        "        return 'tran'\n"
        "    if 'ac analysis' in _low or _low == 'ac':\n"
        "        return 'ac'\n"
        "    if 'dc transfer' in _low or _low == 'dc':\n"
        "        return 'dc'\n"
        "    if 'noise spectral' in _low or 'spectral density' in _low:\n"
        "        return 'noise_spectrum'\n"
        "    if 'integrated noise' in _low:\n"
        "        return 'noise_integrated'\n"
        "    if 's-parameter' in _low or 'sp analysis' in _low:\n"
        "        return 'sp'\n"
        "    if 'transfer function' in _low:\n"
        "        return 'tf'\n"
        "    if 'pole-zero' in _low or 'pole zero' in _low:\n"
        "        return 'pz'\n"
        "    if 'distortion' in _low:\n"
        "        return 'disto'\n"
        "    if 'sensitivity' in _low:\n"
        "        return 'sens'\n"
        "    return None\n"
        "\n"
        "def _alb_parse_valid_raw_plots(path):\n"
        "    import math as _alb_math\n"
        "    import struct as _alb_struct\n"
        "    try:\n"
        "        p = Path(path)\n"
        "        if not p.is_file() or p.stat().st_size <= 0:\n"
        "            return None\n"
        "        with p.open('rb') as stream:\n"
        "            file_size = os.fstat(stream.fileno()).st_size\n"
        "            def _read_line():\n"
        "                raw = stream.readline()\n"
        "                if not raw:\n"
        "                    return None\n"
        "                return raw.decode('ascii').strip()\n"
        "            plots = []\n"
        "            while stream.tell() < file_size:\n"
        "                line = _read_line()\n"
        "                while line == '':\n"
        "                    line = _read_line()\n"
        "                if line is None:\n"
        "                    break\n"
        "                if not line.lower().startswith('title:'):\n"
        "                    return None\n"
        "                header = {}\n"
        "                saw_vars = False\n"
        "                while line is not None:\n"
        "                    if line.lower() == 'variables:':\n"
        "                        saw_vars = True\n"
        "                        break\n"
        "                    if ':' in line:\n"
        "                        k, v = line.split(':', 1)\n"
        "                        header[k.strip().lower()] = v.strip()\n"
        "                    line = _read_line()\n"
        "                _raw_plotname = header.get('plotname', '').strip()\n"
        "                _plot_kind = _alb_classify_raw_plotname(_raw_plotname)\n"
        "                if not saw_vars or 'title' not in header or not _raw_plotname or _plot_kind not in _ALB_VALID_RAW_PLOT_KINDS:\n"
        "                    return None\n"
        "                nv = int(header['no. variables'])\n"
        "                np_pts = int(header['no. points'])\n"
        "                if nv < 1 or np_pts < 1:\n"
        "                    return None\n"
        "                for idx in range(nv):\n"
        "                    vline = _read_line()\n"
        "                    if vline is None:\n"
        "                        return None\n"
        "                    toks = vline.split()\n"
        "                    if len(toks) < 2 or int(toks[0]) != idx:\n"
        "                        return None\n"
        "                mode = _read_line()\n"
        "                while mode == '':\n"
        "                    mode = _read_line()\n"
        "                if mode is None or mode.lower() not in ('binary:', 'values:'):\n"
        "                    return None\n"
        "                flags = header.get('flags', '').lower().split()\n"
        "                is_complex = 'complex' in flags\n"
        "                width = 2 if is_complex else 1\n"
        "                if mode.lower() == 'binary:':\n"
        "                    row_doubles = nv * width\n"
        "                    row_bytes = row_doubles * 8\n"
        "                    total_bytes = np_pts * row_bytes\n"
        "                    if file_size - stream.tell() < total_bytes:\n"
        "                        return None\n"
        "                    pts_per_chunk = max(1, min(np_pts, (4 * 1024 * 1024) // row_bytes))\n"
        "                    remaining = np_pts\n"
        "                    while remaining > 0:\n"
        "                        take = min(remaining, pts_per_chunk)\n"
        "                        chunk = stream.read(take * row_bytes)\n"
        "                        if len(chunk) != take * row_bytes:\n"
        "                            return None\n"
        "                        vals = _alb_struct.unpack('=' + str(take * row_doubles) + 'd', chunk)\n"
        "                        if not all(_alb_math.isfinite(x) for x in vals):\n"
        "                            return None\n"
        "                        remaining -= take\n"
        "                else:\n"
        "                    for pt_idx in range(np_pts):\n"
        "                        pline = _read_line()\n"
        "                        while pline == '':\n"
        "                            pline = _read_line()\n"
        "                        if pline is None:\n"
        "                            return None\n"
        "                        ptoks = pline.split()\n"
        "                        if not ptoks or int(ptoks[0]) != pt_idx:\n"
        "                            return None\n"
        "                        cells = list(ptoks[1:])\n"
        "                        while len(cells) < nv:\n"
        "                            cline = _read_line()\n"
        "                            while cline == '':\n"
        "                                cline = _read_line()\n"
        "                            if cline is None:\n"
        "                                return None\n"
        "                            cells.extend(cline.split())\n"
        "                        if len(cells) != nv:\n"
        "                            return None\n"
        "                        for cell in cells:\n"
        "                            if is_complex:\n"
        "                                parts = cell.split(',')\n"
        "                                if len(parts) != 2:\n"
        "                                    return None\n"
        "                                re_v, im_v = float(parts[0]), float(parts[1])\n"
        "                                if not (_alb_math.isfinite(re_v) and _alb_math.isfinite(im_v)):\n"
        "                                    return None\n"
        "                            else:\n"
        "                                val = float(cell)\n"
        "                                if not _alb_math.isfinite(val):\n"
        "                                    return None\n"
        "                plots.append((_plot_kind, np_pts))\n"
        "            return plots if plots else None\n"
        "    except (OSError, ValueError, KeyError, UnicodeDecodeError, _alb_struct.error):\n"
        "        return None\n"
        "\n"
        "def _alb_validate_raw_file(path):\n"
        "    return _alb_parse_valid_raw_plots(path) is not None\n"
        "\n"
        "def _alb_effective_run_analyses(deck_analyses, log_analyses, stream_ambiguous=False):\n"
        "    if stream_ambiguous:\n"
        "        return None\n"
        "    if not deck_analyses or not log_analyses or len(deck_analyses) != len(log_analyses):\n"
        "        return None\n"
        "    _eff = []\n"
        "    for _dk, (_lk, _rc) in zip(deck_analyses, log_analyses):\n"
        "        if isinstance(_rc, bool) or not isinstance(_rc, int) or _rc <= 0:\n"
        "            return None\n"
        "        if not _alb_analysis_kinds_compatible(_dk, _lk):\n"
        "            return None\n"
        "        if _dk == 'noise_integrated' and _rc != 1:\n"
        "            return None\n"
        "        _ek = _dk if (_lk is None or _lk == 'noise') else _lk\n"
        "        if _ek is None:\n"
        "            return None\n"
        "        _eff.append((_ek, _rc))\n"
        "    return _eff\n"
        "\n"
        "def _alb_raw_plots_cover_analyses(raw_plots, expected_analyses):\n"
        "    if not raw_plots or not expected_analyses:\n"
        "        return False\n"
        "    if any(_rk not in _ALB_VALID_RAW_PLOT_KINDS for _rk, _ in raw_plots):\n"
        "        return False\n"
        "    _used = set()\n"
        "    for _req_kind, _req_rows in expected_analyses:\n"
        "        if isinstance(_req_rows, bool) or not isinstance(_req_rows, int) or _req_rows <= 0:\n"
        "            return False\n"
        "        if _req_kind not in _ALB_VALID_RAW_PLOT_KINDS:\n"
        "            return False\n"
        "        _matched = None\n"
        "        for _idx, (_rk, _rpts) in enumerate(raw_plots):\n"
        "            if _idx in _used:\n"
        "                continue\n"
        "            if _rk != _req_kind or _rpts < _req_rows:\n"
        "                continue\n"
        "            _matched = _idx\n"
        "            break\n"
        "        if _matched is None:\n"
        "            return False\n"
        "        _used.add(_matched)\n"
        "    return True\n"
        "\n"
        "def _alb_validate_wrdata_file(path, expected_rows=None, exact_rows=False):\n"
        "    import math as _alb_math\n"
        "    try:\n"
        "        p = Path(path)\n"
        "        if exact_rows and p.is_symlink():\n"
        "            return False\n"
        "        if not p.is_file() or p.stat().st_size <= 0:\n"
        "            return False\n"
        "        text = p.read_text(encoding='utf-8')\n"
        "    except (OSError, UnicodeDecodeError):\n"
        "        return False\n"
        "    numeric_rows = 0\n"
        "    expected_cols = None\n"
        "    for raw_line in text.splitlines():\n"
        "        s = raw_line.strip()\n"
        "        if not s or s.startswith(('#', '*', ';')):\n"
        "            continue\n"
        "        toks = [t for t in re.split(r'[\\s,]+', s) if t]\n"
        "        if not toks:\n"
        "            continue\n"
        "        row_ok = True\n"
        "        for tok in toks:\n"
        "            try:\n"
        "                val = float(tok)\n"
        "            except ValueError:\n"
        "                row_ok = False\n"
        "                break\n"
        "            if not _alb_math.isfinite(val):\n"
        "                return False\n"
        "        if row_ok:\n"
        "            if len(toks) < 2:\n"
        "                return False\n"
        "            if expected_cols is None:\n"
        "                expected_cols = len(toks)\n"
        "            elif len(toks) != expected_cols:\n"
        "                return False\n"
        "            numeric_rows += 1\n"
        "        else:\n"
        "            if numeric_rows > 0:\n"
        "                return False\n"
        "            if any(t.lower() in ('nan', '+nan', '-nan', 'inf', '+inf', '-inf', 'infinity', '+infinity', '-infinity') for t in toks):\n"
        "                return False\n"
        "    if numeric_rows < 1:\n"
        "        return False\n"
        "    if expected_rows is not None:\n"
        "        if exact_rows:\n"
        "            if numeric_rows != int(expected_rows):\n"
        "                return False\n"
        "        elif numeric_rows < int(expected_rows):\n"
        "            return False\n"
        "    return True\n"
        "\n"
        "def _alb_parse_log_analyses(output):\n"
        "    _entries = []\n"
        "    _cur_kind = None\n"
        "    for _raw_ln in (output or '').splitlines():\n"
        "        _ln = _raw_ln.strip()\n"
        "        if not _ln:\n"
        "            continue\n"
        "        if re.match(r'(?i)^Circuit\\s*:', _ln):\n"
        "            continue\n"
        "        if re.match(r'(?i)^Doing\\s+analysis\\s+at\\s+TEMP\\b', _ln):\n"
        "            _cur_kind = None\n"
        "            continue\n"
        "        if re.search(r'(?i)\\b(?:dc\\s+operating\\s+point|operating\\s+point)\\b', _ln):\n"
        "            _cur_kind = 'op'\n"
        "        elif re.search(r'(?i)\\b(?:initial\\s+transient\\s+solution|transient\\s+analysis)\\b', _ln):\n"
        "            _cur_kind = 'tran'\n"
        "        elif re.search(r'(?i)\\bac\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'ac'\n"
        "        elif re.search(r'(?i)\\bdc\\s+transfer\\b', _ln):\n"
        "            _cur_kind = 'dc'\n"
        "        elif re.search(r'(?i)\\b(?:noise\\s+spectral\\s+density|spectral\\s+density)\\b', _ln):\n"
        "            _cur_kind = 'noise_spectrum'\n"
        "        elif re.search(r'(?i)\\bintegrated\\s+noise\\b', _ln):\n"
        "            _cur_kind = 'noise_integrated'\n"
        "        elif re.search(r'(?i)\\bnoise\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'noise'\n"
        "        elif re.search(r'(?i)\\bsp\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'sp'\n"
        "        elif re.search(r'(?i)\\b(?:tf|transfer\\s+function)\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'tf'\n"
        "        elif re.search(r'(?i)\\b(?:pz|pole-?zero)\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'pz'\n"
        "        elif re.search(r'(?i)\\bdistortion\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'disto'\n"
        "        elif re.search(r'(?i)\\bsensitivity\\s+analysis\\b', _ln):\n"
        "            _cur_kind = 'sens'\n"
        "        _rm = re.match(r'(?i)^No\\.\\s+of\\s+Data\\s+Rows\\s*:\\s*(\\d+)\\b', _ln)\n"
        "        if _rm:\n"
        "            _entries.append((_cur_kind, int(_rm.group(1))))\n"
        "            _cur_kind = None\n"
        "    return _entries\n"
        "\n"
        "def _alb_split_ctrl_semicolons(line):\n"
        "    _parts, _buf, _q = [], [], None\n"
        "    for _ch in line:\n"
        "        if _q is not None:\n"
        "            _buf.append(_ch)\n"
        "            if _ch == _q:\n"
        "                _q = None\n"
        "        elif _ch in ('\"', \"'\"):\n"
        "            _q = _ch\n"
        "            _buf.append(_ch)\n"
        "        elif _ch == ';':\n"
        "            _seg = ''.join(_buf).strip()\n"
        "            if _seg:\n"
        "                _parts.append(_seg)\n"
        "            _buf = []\n"
        "        else:\n"
        "            _buf.append(_ch)\n"
        "    _tail = ''.join(_buf).strip()\n"
        "    if _tail:\n"
        "        _parts.append(_tail)\n"
        "    return _parts\n"
        "\n"
        "def _alb_parse_deck_targets_and_bindings(source, work):\n"
        "    _ANALYSES = {'op', 'dc', 'ac', 'tran', 'noise', 'sp', 'tf', 'pz', 'disto', 'sens'}\n"
        "    _DYN_FLOW = {'foreach', 'while', 'dowhile', 'repeat', 'goto', 'source', 'eval', 'alias'}\n"
        "    _dot_analyses = []\n"
        "    _has_keepopinfo = False\n"
        "    _in_ctrl = False\n"
        "    for _line in (source or '').splitlines():\n"
        "        if re.match(r'^[ \\t]*\\*#', _line):\n"
        "            continue\n"
        "        _st = _line.strip()\n"
        "        if not _st or _st.startswith(('*', ';', '$')):\n"
        "            continue\n"
        "        _low = _st.lower()\n"
        "        if re.match(r'^\\.control', _low):\n"
        "            _in_ctrl = True\n"
        "            continue\n"
        "        if re.match(r'^\\.endc', _low):\n"
        "            _in_ctrl = False\n"
        "            continue\n"
        "        if not _in_ctrl and _low.startswith('.'):\n"
        "            if re.match(r'^\\.options?\\b', _low) and re.search(r'\\bkeepopinfo\\b', _low):\n"
        "                _has_keepopinfo = True\n"
        "            _dm = re.match(r'^\\.([a-z]+)\\b', _low)\n"
        "            if _dm and _dm.group(1) in _ANALYSES:\n"
        "                _dot_analyses.append(_dm.group(1))\n"
        "    _write_targets = []\n"
        "    _write_bindings = {}\n"
        "    _wrdata_targets = []\n"
        "    _wrdata_by_path = {}\n"
        "    _deck_analyses = []\n"
        "    _plot_num = 1\n"
        "    _plot_name_to_idx = {}\n"
        "    _destroyed_any = False\n"
        "    _cur_idx = None\n"
        "    _cur_ambiguous = False\n"
        "    _stream_ambiguous = False\n"
        "    _appendwrite = False\n"
        "    _has_dynamic_target = False\n"
        "    _if_depth = 0\n"
        "    _in_ctrl = False\n"
        "    def _record_analysis(_verb):\n"
        "        nonlocal _plot_num, _cur_idx, _cur_ambiguous\n"
        "        _expanded = list(_alb_expand_analysis_plots(_verb))\n"
        "        if _has_keepopinfo and _verb in ('ac', 'noise', 'pz', 'sp', 'disto'):\n"
        "            _expanded = [('op', 'op'), *_expanded]\n"
        "        for _eff_kind, _pfx in _expanded:\n"
        "            _aidx = len(_deck_analyses)\n"
        "            _deck_analyses.append(_eff_kind)\n"
        "            while (_pfx + str(_plot_num)) in _plot_name_to_idx:\n"
        "                _plot_num += 1\n"
        "            _plot_name_to_idx[_pfx + str(_plot_num)] = _aidx\n"
        "            _cur_idx = _aidx\n"
        "            _cur_ambiguous = False\n"
        "    for _line in (source or '').splitlines():\n"
        "        _imp = re.match(r'^[ \\t]*\\*#[ \\t]*(.*)$', _line)\n"
        "        if _imp is not None:\n"
        "            _ctrl_body = _imp.group(1).strip()\n"
        "            _is_ctrl_line = True\n"
        "        else:\n"
        "            _st = _line.strip()\n"
        "            if not _st or _st.startswith(('*', ';', '$')):\n"
        "                continue\n"
        "            _low = _st.lower()\n"
        "            if re.match(r'^\\.control', _low):\n"
        "                _in_ctrl = True\n"
        "                continue\n"
        "            if re.match(r'^\\.endc', _low):\n"
        "                _in_ctrl = False\n"
        "                continue\n"
        "            _ctrl_body = _st\n"
        "            _is_ctrl_line = _in_ctrl\n"
        "        if not _ctrl_body:\n"
        "            continue\n"
        "        for _cmd in _alb_split_ctrl_semicolons(_ctrl_body):\n"
        "            if not _cmd or _cmd.startswith(('*', '$')):\n"
        "                continue\n"
        "            _toks = _cmd.split()\n"
        "            if not _toks:\n"
        "                continue\n"
        "            _head = _toks[0].lower()\n"
        "            if _is_ctrl_line:\n"
        "                if _head.startswith('pre_') or re.match(r'(?i)^pre_', _cmd):\n"
        "                    _stream_ambiguous = True\n"
        "                    _has_dynamic_target = True\n"
        "                    continue\n"
        "                if _head == 'if':\n"
        "                    _if_depth += 1\n"
        "                    continue\n"
        "                if _head == 'end' and _if_depth > 0:\n"
        "                    _if_depth -= 1\n"
        "                    continue\n"
        "                if _head in _DYN_FLOW:\n"
        "                    _stream_ambiguous = True\n"
        "                    continue\n"
        "                if _head in ('set', 'setcs'):\n"
        "                    _set_rest = _cmd[len(_toks[0]):].strip()\n"
        "                    if re.search(r'(?i)\\bappendwrite\\b', _set_rest):\n"
        "                        _appendwrite = True\n"
        "                    if _set_rest and (not re.fullmatch(r'[A-Za-z0-9_.\\-+/:=\\s]*', _set_rest) or 'curplot' in _set_rest.lower()):\n"
        "                        _destroyed_any = True\n"
        "                        _cur_idx = None\n"
        "                        _cur_ambiguous = True\n"
        "                    continue\n"
        "                if _head == 'unset':\n"
        "                    _unset_rest = _cmd[len(_toks[0]):].strip()\n"
        "                    if _unset_rest and (not re.fullmatch(r'[A-Za-z0-9_.\\-+\\s]*', _unset_rest) or 'curplot' in _unset_rest.lower()):\n"
        "                        _destroyed_any = True\n"
        "                        _cur_idx = None\n"
        "                        _cur_ambiguous = True\n"
        "                    continue\n"
        "                if _head == 'load':\n"
        "                    _destroyed_any = True\n"
        "                    _cur_idx = None\n"
        "                    _cur_ambiguous = True\n"
        "                    continue\n"
        "                if _head == 'destroy':\n"
        "                    _cur_idx = None\n"
        "                    _cur_ambiguous = True\n"
        "                    _destroyed_any = True\n"
        "                    continue\n"
        "                if _head in _ANALYSES:\n"
        "                    if _if_depth > 0:\n"
        "                        _stream_ambiguous = True\n"
        "                    _record_analysis(_head)\n"
        "                    continue\n"
        "                if _head == 'run':\n"
        "                    if _if_depth > 0 or not _dot_analyses:\n"
        "                        _stream_ambiguous = True\n"
        "                    for _dk in sorted(_dot_analyses, key=lambda _k: _ALB_BATCH_ANALYSIS_ORDER.get(_k, 99)):\n"
        "                        _record_analysis(_dk)\n"
        "                    continue\n"
        "                if _head == 'setplot':\n"
        "                    _raw_pk = _toks[1] if len(_toks) >= 2 else ''\n"
        "                    if len(_toks) > 2 or (_raw_pk and (not re.fullmatch(r'[A-Za-z0-9_]+', _raw_pk) or _raw_pk.lower() == 'new')):\n"
        "                        _destroyed_any = True\n"
        "                        _cur_idx = None\n"
        "                        _cur_ambiguous = True\n"
        "                    elif _destroyed_any or _if_depth > 0 or len(_toks) < 2:\n"
        "                        _cur_idx = None\n"
        "                        _cur_ambiguous = True\n"
        "                    elif _raw_pk.lower() == 'previous':\n"
        "                        if _cur_idx is not None and not _cur_ambiguous and _cur_idx > 0:\n"
        "                            _cur_idx -= 1\n"
        "                            _cur_ambiguous = False\n"
        "                        else:\n"
        "                            _cur_idx = None\n"
        "                            _cur_ambiguous = True\n"
        "                    elif _raw_pk.lower() in _plot_name_to_idx:\n"
        "                        _cur_idx = _plot_name_to_idx[_raw_pk.lower()]\n"
        "                        _cur_ambiguous = False\n"
        "                    else:\n"
        "                        _cur_idx = None\n"
        "                        _cur_ambiguous = True\n"
        "                    continue\n"
        "            _m = re.match(r'(?i)^(write|wrdata)[ \\t]+(?:\"([^\"\\n]+)\"|\\'([^\\'\\n]+)\\'|([^\\s\"\\';]+))(.*)$', _cmd)\n"
        "            if not _m:\n"
        "                if _head in ('write', 'wrdata'):\n"
        "                    _has_dynamic_target = True\n"
        "                continue\n"
        "            _kind = _m.group(1).lower()\n"
        "            _wt = _m.group(2) or _m.group(3) or _m.group(4) or ''\n"
        "            _rest = _m.group(5) or ''\n"
        "            if not _wt or '$' in _wt or '`' in _wt:\n"
        "                _has_dynamic_target = True\n"
        "                continue\n"
        "            _wp = Path(_wt)\n"
        "            _wp_abs = (_wp if _wp.is_absolute() else (work / _wp)).resolve()\n"
        "            if _kind == 'write':\n"
        "                if _wp_abs not in _write_targets:\n"
        "                    _write_targets.append(_wp_abs)\n"
        "                if not _is_ctrl_line or _stream_ambiguous:\n"
        "                    _w_bound = None\n"
        "                else:\n"
        "                    _w_ref_plots = {p.lower() for p in re.findall(r'(?i)(?<![A-Za-z0-9_.])((?:op|dc|ac|tran|noise|sp|tf|pz|disto|sens)\\d+)\\.', _rest)}\n"
        "                    if _w_ref_plots:\n"
        "                        if _destroyed_any:\n"
        "                            _w_bound = None\n"
        "                        elif len(_w_ref_plots) == 1:\n"
        "                            _rp_name = next(iter(_w_ref_plots))\n"
        "                            _r_idx = _plot_name_to_idx.get(_rp_name)\n"
        "                            if _r_idx is None:\n"
        "                                _w_bound = None\n"
        "                            elif _cur_idx is not None and not _cur_ambiguous and _r_idx == _cur_idx:\n"
        "                                _w_bound = _r_idx\n"
        "                            else:\n"
        "                                _rtoks = [t for t in _rest.split() if t]\n"
        "                                _w_bound = _r_idx if (_rtoks and all((_rp_name + '.') in t.lower() for t in _rtoks)) else None\n"
        "                        else:\n"
        "                            _w_bound = None\n"
        "                    elif _cur_ambiguous or _cur_idx is None:\n"
        "                        _w_bound = None\n"
        "                    else:\n"
        "                        _w_bound = _cur_idx\n"
        "                if _w_bound is None:\n"
        "                    _write_bindings[_wp_abs] = None\n"
        "                elif _wp_abs not in _write_bindings:\n"
        "                    _write_bindings[_wp_abs] = [_w_bound]\n"
        "                elif _write_bindings[_wp_abs] is None:\n"
        "                    pass\n"
        "                elif _appendwrite:\n"
        "                    _write_bindings[_wp_abs].append(_w_bound)\n"
        "                elif _write_bindings[_wp_abs] != [_w_bound]:\n"
        "                    _write_bindings[_wp_abs] = None\n"
        "            else:\n"
        "                if not _is_ctrl_line or _stream_ambiguous or _appendwrite:\n"
        "                    _bound = None\n"
        "                else:\n"
        "                    _ref_plots = {p.lower() for p in re.findall(r'(?i)(?<![A-Za-z0-9_.])((?:op|dc|ac|tran|noise|sp|tf|pz|disto|sens)\\d+)\\.', _rest)}\n"
        "                    if _ref_plots:\n"
        "                        if _destroyed_any:\n"
        "                            _bound = None\n"
        "                        elif len(_ref_plots) == 1:\n"
        "                            _rp_name = next(iter(_ref_plots))\n"
        "                            _r_idx = _plot_name_to_idx.get(_rp_name)\n"
        "                            if _r_idx is None:\n"
        "                                _bound = None\n"
        "                            elif _cur_idx is not None and not _cur_ambiguous and _r_idx == _cur_idx:\n"
        "                                _bound = _r_idx\n"
        "                            else:\n"
        "                                _rtoks = [t for t in _rest.split() if t]\n"
        "                                _bound = _r_idx if (_rtoks and all((_rp_name + '.') in t.lower() for t in _rtoks)) else None\n"
        "                        else:\n"
        "                            _bound = None\n"
        "                    elif _cur_ambiguous or _cur_idx is None:\n"
        "                        _bound = None\n"
        "                    else:\n"
        "                        _bound = _cur_idx\n"
        "                if _wp_abs in _wrdata_by_path and _wrdata_by_path[_wp_abs] != _bound:\n"
        "                    _wrdata_by_path[_wp_abs] = None\n"
        "                else:\n"
        "                    _wrdata_by_path[_wp_abs] = _bound\n"
        "                if _wp_abs not in _wrdata_targets:\n"
        "                    _wrdata_targets.append(_wp_abs)\n"
        "    if not _deck_analyses and _dot_analyses:\n"
        "        for _dk in sorted(_dot_analyses, key=lambda _k: _ALB_BATCH_ANALYSIS_ORDER.get(_k, 99)):\n"
        "            _expanded = list(_alb_expand_analysis_plots(_dk))\n"
        "            if _has_keepopinfo and _dk in ('ac', 'noise', 'pz', 'sp', 'disto'):\n"
        "                _expanded = [('op', 'op'), *_expanded]\n"
        "            for _eff_kind, _pfx in _expanded:\n"
        "                _deck_analyses.append(_eff_kind)\n"
        "    return _write_targets, _write_bindings, _wrdata_targets, _wrdata_by_path, _deck_analyses, _stream_ambiguous, _has_dynamic_target\n"
        "\n"
        "def _alb_resolve_wrdata_expected_rows(log_analyses, deck_analyses, stream_ambiguous, bound_idx):\n"
        "    _eff = _alb_effective_run_analyses(deck_analyses, log_analyses, stream_ambiguous=stream_ambiguous)\n"
        "    if _eff is None or bound_idx is None:\n"
        "        return False, None\n"
        "    if bound_idx < 0 or bound_idx >= len(_eff):\n"
        "        return False, None\n"
        "    return True, _eff[bound_idx][1]\n"
        "\n"
        "def _alb_snapshot_work_files(work):\n"
        "    _snap = {}\n"
        "    try:\n"
        "        _w_res = Path(work).resolve()\n"
        "        for _root_dir, _dirnames, _filenames in os.walk(_w_res):\n"
        "            for _fname in _filenames:\n"
        "                _fp = Path(_root_dir) / _fname\n"
        "                try:\n"
        "                    _st = _fp.stat()\n"
        "                except OSError:\n"
        "                    continue\n"
        "                try:\n"
        "                    _rel = str(_fp.relative_to(_w_res))\n"
        "                except ValueError:\n"
        "                    _rel = str(_fp)\n"
        "                _snap[_rel] = (_st.st_mtime_ns, _st.st_size)\n"
        "    except OSError:\n"
        "        pass\n"
        "    return _snap\n"
        "\n"
        "def _alb_validate_audited_range_sweep(work, wrdata_targets, log_analyses, output):\n"
        "    if not re.search(r'(?m)^ngspice-\\d+ done\\s*$', output or ''):\n"
        "        return None\n"
        "    _w_res = Path(work).resolve()\n"
        "    _req_names = {\n"
        "        'positive_sweep.txt': 27,\n"
        "        'negative_sweep.txt': 27,\n"
        "        'recovery_op.txt': 1,\n"
        "        'transfer.txt': 53,\n"
        "    }\n"
        "    _opt_coarse_names = {\n"
        "        'recovery_from_lower.txt': 3,\n"
        "        'recovery_from_upper.txt': 3,\n"
        "    }\n"
        "    _opt_fine_names = {\n"
        "        'recovery_fine_lower_4.txt': 9,\n"
        "        'recovery_fine_upper_4.txt': 9,\n"
        "        'recovery_fine_lower_8.txt': 17,\n"
        "        'recovery_fine_upper_8.txt': 17,\n"
        "    }\n"
        "    _opt_all_names = {**_opt_coarse_names, **_opt_fine_names}\n"
        "    _req_paths = {(_w_res / _n).resolve(): _r for _n, _r in _req_names.items()}\n"
        "    _opt_paths = {(_w_res / _n).resolve(): _r for _n, _r in _opt_all_names.items()}\n"
        "    _wr_set = {_wp.resolve() for _wp in wrdata_targets}\n"
        "    if not (_req_paths.keys() <= _wr_set <= (_req_paths.keys() | _opt_paths.keys())):\n"
        "        return None\n"
        "    for _n in (*_req_names, *_opt_all_names):\n"
        "        if (_w_res / _n).is_symlink():\n"
        "            return False\n"
        "    _existing_opt = {_n for _n in _opt_all_names if (_w_res / _n).exists()}\n"
        "    for _n in _existing_opt:\n"
        "        if (_w_res / _n).resolve() not in _wr_set:\n"
        "            return False\n"
        "    if not _existing_opt:\n"
        "        _exp_counts = [27, 27, 1]\n"
        "        _exp_kinds = ('dc', 'dc', 'op')\n"
        "    elif _existing_opt == set(_opt_coarse_names):\n"
        "        _exp_counts = [27, 27, 3, 3, 1]\n"
        "        _exp_kinds = ('dc', 'dc', 'dc', 'dc', 'op')\n"
        "    elif _existing_opt == set(_opt_all_names):\n"
        "        _exp_counts = [27, 27, 3, 3, 1, 9, 9, 17, 17]\n"
        "        _exp_kinds = ('dc', 'dc', 'dc', 'dc', 'op', 'dc', 'dc', 'dc', 'dc')\n"
        "    else:\n"
        "        return False\n"
        "    if ([_rc for _, _rc in log_analyses] != _exp_counts\n"
        "            or any(_ak not in (None, _ek) for (_ak, _), _ek in zip(log_analyses, _exp_kinds))):\n"
        "        return False\n"
        "    _validated = set()\n"
        "    for _n, _exp_r in _req_names.items():\n"
        "        _p = _w_res / _n\n"
        "        if not _alb_validate_wrdata_file(_p, expected_rows=_exp_r, exact_rows=True):\n"
        "            return False\n"
        "        _validated.add(_p.resolve())\n"
        "    for _n in sorted(_existing_opt):\n"
        "        _p = _w_res / _n\n"
        "        if not _alb_validate_wrdata_file(_p, expected_rows=_opt_all_names[_n], exact_rows=True):\n"
        "            return False\n"
        "        _validated.add(_p.resolve())\n"
        "    return _validated\n"
        "\n"
        "def _alb_validate_audited_cmrr_psrr(work, source, log_analyses, output):\n"
        "    _src = source or ''\n"
        "    if not (\n"
        "        re.search(r'(?im)^[ \\t]*foreach[ \\t]+rs[ \\t]+0\\.001[ \\t]+5000[ \\t]*$', _src)\n"
        "        and re.search(r'(?im)^[ \\t]*wrdata[ \\t]+dm_\\{\\$rs\\}\\.dat\\b', _src)\n"
        "        and re.search(r'(?im)^[ \\t]*wrdata[ \\t]+cm_\\{\\$rs\\}\\.dat\\b', _src)\n"
        "        and re.search(r'(?im)^[ \\t]*wrdata[ \\t]+psrrp\\.dat\\b', _src)\n"
        "        and re.search(r'(?im)^[ \\t]*wrdata[ \\t]+psrrn\\.dat\\b', _src)\n"
        "    ):\n"
        "        return None\n"
        "    # Reject if any unexpected dynamic write/wrdata targets appear in the deck.\n"
        "    _allowed_wr = {'dm_{$rs}.dat', 'cm_{$rs}.dat', 'psrrp.dat', 'psrrn.dat'}\n"
        "    for _ln in _src.splitlines():\n"
        "        for _m in re.finditer(r'(?i)(?:^|;)[ \\t]*(write|wrdata)[ \\t]+([^\\s;]+)', _ln):\n"
        "            if _m.group(1).lower() != 'wrdata' or _m.group(2).strip('\"\\'') not in _allowed_wr:\n"
        "                return None\n"
        "    if not re.search(r'(?m)^ngspice-\\d+ done\\s*$', output or ''):\n"
        "        return False\n"
        "    _has_keepopinfo = bool(re.search(r'(?im)^[ \\t]*\\.options?\\b[^\\n]*\\bkeepopinfo\\b', _src))\n"
        "    if _has_keepopinfo:\n"
        "        _exp_counts = [1, 4] * 6\n"
        "        _exp_kinds = ('op', 'ac') * 6\n"
        "    else:\n"
        "        _exp_counts = [4] * 6\n"
        "        _exp_kinds = ('ac',) * 6\n"
        "    if ([_rc for _, _rc in log_analyses] != _exp_counts\n"
        "            or any(_ak not in (None, _ek) for (_ak, _), _ek in zip(log_analyses, _exp_kinds))):\n"
        "        return False\n"
        "    _w_res = Path(work).resolve()\n"
        "    _req_files = ('dm_0.001.dat', 'cm_0.001.dat', 'dm_5000.dat', 'cm_5000.dat', 'psrrp.dat', 'psrrn.dat')\n"
        "    _validated = set()\n"
        "    for _fn in _req_files:\n"
        "        _p = _w_res / _fn\n"
        "        if not _alb_validate_wrdata_file(_p, expected_rows=4, exact_rows=True):\n"
        "            return False\n"
        "        try:\n"
        "            _rows = [ln.strip() for ln in _p.read_text(encoding='utf-8').splitlines() if ln.strip() and not ln.strip().startswith(('#', '*', ';'))]\n"
        "        except (OSError, UnicodeDecodeError):\n"
        "            return False\n"
        "        if len(_rows) != 4 or any(len(r.split()) != 11 for r in _rows):\n"
        "            return False\n"
        "        _validated.add(_p.resolve())\n"
        "    return _validated\n"
        "\n"
        "def _alb_has_valid_output(argv, work, before_entries, output, source='', complete_iteration=None):\n"
        "    _log_analyses = _alb_parse_log_analyses(output)\n"
        "    if any(_rc <= 0 for _, _rc in _log_analyses):\n"
        "        return False\n"
        "    _has_completion = bool(complete_iteration(output)) if complete_iteration is not None else bool(_ALB_VALID_OUTPUT_RE.search(output or ''))\n"
        "    _raw_args = []\n"
        "    for _i, _tok in enumerate(argv[:-1]):\n"
        "        if _tok == '-r' and _i + 1 < len(argv):\n"
        "            _rp = Path(argv[_i + 1])\n"
        "            _rp_abs = (_rp if _rp.is_absolute() else (work / _rp)).resolve()\n"
        "            if _rp_abs not in _raw_args:\n"
        "                _raw_args.append(_rp_abs)\n"
        "    _write_targets, _write_bindings, _wrdata_targets, _wrdata_by_path, _deck_analyses, _stream_ambiguous, _has_dyn = _alb_parse_deck_targets_and_bindings(source, work)\n"
        "    _audited_cmrr_checked = None\n"
        "    if _has_dyn and _stream_ambiguous and not _write_targets and not _raw_args:\n"
        "        _audited_cmrr_checked = _alb_validate_audited_cmrr_psrr(work, source, _log_analyses, output)\n"
        "        if _audited_cmrr_checked is False:\n"
        "            return False\n"
        "    if _has_dyn and _audited_cmrr_checked is None:\n"
        "        return False\n"
        "    _audited_range_checked = None\n"
        "    if _audited_cmrr_checked is None and (complete_iteration is None or not _has_completion) and _stream_ambiguous and not _has_dyn and not _write_targets and not _raw_args and _wrdata_targets:\n"
        "        _audited_range_checked = _alb_validate_audited_range_sweep(work, _wrdata_targets, _log_analyses, output)\n"
        "        if _audited_range_checked is False:\n"
        "            return False\n"
        "    if _audited_cmrr_checked is not None or _audited_range_checked is not None:\n"
        "        _has_completion = True\n"
        "    elif complete_iteration is not None and not _has_completion:\n"
        "        return False\n"
        "    _effective_analyses = _alb_effective_run_analyses(_deck_analyses, _log_analyses, stream_ambiguous=_stream_ambiguous)\n"
        "    _wrdata_covered_indices = set()\n"
        "    if _audited_range_checked is None and _audited_cmrr_checked is None:\n"
        "        for _wp_abs in _wrdata_targets:\n"
        "            _w_bidx = _wrdata_by_path.get(_wp_abs)\n"
        "            _bind_ok, _exp_rows = _alb_resolve_wrdata_expected_rows(_log_analyses, _deck_analyses, _stream_ambiguous, _w_bidx)\n"
        "            if not _bind_ok or _exp_rows is None:\n"
        "                if complete_iteration is not None and _has_completion and _stream_ambiguous and not _has_dyn:\n"
        "                    if not _alb_validate_wrdata_file(_wp_abs, expected_rows=1):\n"
        "                        return False\n"
        "                    continue\n"
        "                return False\n"
        "            if not _alb_validate_wrdata_file(_wp_abs, expected_rows=_exp_rows):\n"
        "                return False\n"
        "            if _w_bidx is not None:\n"
        "                _wrdata_covered_indices.add(_w_bidx)\n"
        "    _write_covered_indices = set()\n"
        "    _parsed_raw_cache = {}\n"
        "    for _wp_abs in _write_targets:\n"
        "        _plots = _alb_parse_valid_raw_plots(_wp_abs)\n"
        "        if _plots is None or _effective_analyses is None:\n"
        "            return False\n"
        "        _parsed_raw_cache[_wp_abs] = _plots\n"
        "        _wt_indices = _write_bindings.get(_wp_abs)\n"
        "        if not _wt_indices:\n"
        "            return False\n"
        "        _expected_for_wt = []\n"
        "        for _w_idx in _wt_indices:\n"
        "            if _w_idx < 0 or _w_idx >= len(_effective_analyses):\n"
        "                return False\n"
        "            _expected_for_wt.append(_effective_analyses[_w_idx])\n"
        "            _write_covered_indices.add(_w_idx)\n"
        "        if not _alb_raw_plots_cover_analyses(_plots, _expected_for_wt):\n"
        "            return False\n"
        "    if _raw_args:\n"
        "        if _effective_analyses is None:\n"
        "            return False\n"
        "        _cli_raw_plots = []\n"
        "        for _rp_abs in _raw_args:\n"
        "            _plots = _parsed_raw_cache.get(_rp_abs)\n"
        "            if _plots is None:\n"
        "                _plots = _alb_parse_valid_raw_plots(_rp_abs)\n"
        "                if _plots is None:\n"
        "                    return False\n"
        "                _parsed_raw_cache[_rp_abs] = _plots\n"
        "            _cli_raw_plots.extend(_plots)\n"
        "        _uncovered = [\n"
        "            _entry for _idx_ea, _entry in enumerate(_effective_analyses)\n"
        "            if _idx_ea not in _wrdata_covered_indices and _idx_ea not in _write_covered_indices\n"
        "        ]\n"
        "        _target_analyses = _uncovered if _uncovered else _effective_analyses\n"
        "        if not _alb_raw_plots_cover_analyses(_cli_raw_plots, _target_analyses):\n"
        "            return False\n"
        "    _checked_raw = {_rp.resolve() for _rp in (*_raw_args, *_write_targets)}\n"
        "    _checked_wrdata = (\n"
        "        _audited_cmrr_checked if _audited_cmrr_checked is not None else (\n"
        "            _audited_range_checked if _audited_range_checked is not None else {_wp.resolve() for _wp in _wrdata_targets}\n"
        "        )\n"
        "    )\n"
        "    _w_res = Path(work).resolve()\n"
        "    _deck_res = None\n"
        "    if argv:\n"
        "        try:\n"
        "            _dp = Path(str(argv[-1]))\n"
        "            _deck_res = (_dp if _dp.is_absolute() else (_w_res / _dp)).resolve()\n"
        "        except OSError:\n"
        "            _deck_res = None\n"
        "    _stem_raw_cands = set()\n"
        "    if _deck_res is not None:\n"
        "        _stem_raw_cands.add((_w_res / (_deck_res.stem + '.raw')).resolve())\n"
        "        _stem_raw_cands.add((_deck_res.parent / (_deck_res.stem + '.raw')).resolve())\n"
        "    _is_snap_dict = isinstance(before_entries, dict)\n"
        "    _before_files = before_entries if _is_snap_dict else None\n"
        "    _before_file_set = None if _is_snap_dict else {Path(_b).resolve() for _b in (before_entries or ()) if Path(_b).is_file()}\n"
        "    _validated_new_file = False\n"
        "    try:\n"
        "        for _root_dir, _dirnames, _filenames in os.walk(_w_res):\n"
        "            _dirnames.sort()\n"
        "            for _fname in sorted(_filenames):\n"
        "                _p = Path(_root_dir) / _fname\n"
        "                if not _p.is_file():\n"
        "                    continue\n"
        "                _p_res = _p.resolve()\n"
        "                if _deck_res is not None and _p_res == _deck_res:\n"
        "                    continue\n"
        "                if _is_snap_dict:\n"
        "                    try:\n"
        "                        _st = _p.stat()\n"
        "                    except OSError:\n"
        "                        return False\n"
        "                    try:\n"
        "                        _rel = str(_p.relative_to(_w_res))\n"
        "                    except ValueError:\n"
        "                        _rel = str(_p)\n"
        "                    if _rel in _before_files and _before_files[_rel] == (_st.st_mtime_ns, _st.st_size):\n"
        "                        continue\n"
        "                elif _p_res in _before_file_set:\n"
        "                    continue\n"
        "                _suf = _p.suffix.lower()\n"
        "                if _suf == '.raw':\n"
        "                    if _p_res in _checked_raw:\n"
        "                        continue\n"
        "                    if _raw_args or _write_targets or _wrdata_targets or _p_res not in _stem_raw_cands or _effective_analyses is None:\n"
        "                        return False\n"
        "                    _stem_plots = _alb_parse_valid_raw_plots(_p)\n"
        "                    if _stem_plots is None or not _alb_raw_plots_cover_analyses(_stem_plots, _effective_analyses):\n"
        "                        return False\n"
        "                    _checked_raw.add(_p_res)\n"
        "                    _validated_new_file = True\n"
        "                elif _suf in ('.dat', '.csv', '.txt'):\n"
        "                    if _p_res in _checked_wrdata:\n"
        "                        continue\n"
        "                    return False\n"
        "    except OSError:\n"
        "        return False\n"
        "    if _raw_args or _write_targets or _wrdata_targets:\n"
        "        return _has_completion\n"
        "    if complete_iteration is not None:\n"
        "        return True\n"
        "    if _validated_new_file:\n"
        "        return _has_completion\n"
        "    if re.search(r'(?im)^[ \\t]*(?:Using[ \\t]+(?:KLU|SPARSE)|Circuit:)', output or ''):\n"
        "        return None\n"
        "    return bool((output or '').strip())\n"
        "\n"
        "def _alb_strip_recoverable_outside_post_gmin(log_text, recoverable_re):\n"
        "    if not log_text:\n"
        "        return log_text\n"
        "    blocks = _ALB_BLOCK_SPLIT_RE.split(log_text)\n"
        "    cleaned = []\n"
        "    for block in blocks:\n"
        "        if not block:\n"
        "            continue\n"
        "        if _ALB_HARD_FATAL_RE.search(block) or _ALB_GMIN_DONE_RE.search(block):\n"
        "            cleaned.append(block)\n"
        "            continue\n"
        "        kept = []\n"
        "        for _ln in block.splitlines(keepends=True):\n"
        "            if recoverable_re.fullmatch(_ln.rstrip('\\r\\n')):\n"
        "                continue\n"
        "            kept.append(_ln)\n"
        "        cleaned.append(''.join(kept))\n"
        "    return ''.join(cleaned)\n"
        "\n"
        "def _alb_override_ctrl_num_threads(deck_text, num_threads):\n"
        "    if not deck_text or num_threads <= 1:\n"
        "        return deck_text\n"
        "    _out = []\n"
        "    _in_ctrl = False\n"
        "    for _ln in deck_text.splitlines(keepends=True):\n"
        "        _imp = re.match(r'^([ \\t]*\\*#[ \\t]*)(.*)$', _ln)\n"
        "        if _imp is not None:\n"
        "            _out.append(_imp.group(1) + re.sub(r'(?i)\\b(set\\s+num_threads\\s*=\\s*)\\d+\\b', lambda _m: _m.group(1) + str(num_threads), _imp.group(2)) + ('\\n' if _ln.endswith('\\n') else ''))\n"
        "            continue\n"
        "        _low = _ln.strip().lower()\n"
        "        if re.match(r'^\\.control\\b', _low):\n"
        "            _in_ctrl = True\n"
        "            _out.append(_ln)\n"
        "            continue\n"
        "        if re.match(r'^\\.endc\\b', _low):\n"
        "            _in_ctrl = False\n"
        "            _out.append(_ln)\n"
        "            continue\n"
        "        if _in_ctrl and not _low.startswith(('*', ';', '$')):\n"
        "            _out.append(re.sub(r'(?i)\\b(set\\s+num_threads\\s*=\\s*)\\d+\\b', lambda _m: _m.group(1) + str(num_threads), _ln))\n"
        "        else:\n"
        "            _out.append(_ln)\n"
        "    return ''.join(_out)\n"
        "\n"
        "def _alb_strip_recovered_gmin_math_warnings(log_text, *, returncode=0, valid_output=None):\n"
        "    if returncode != 0 or valid_output is False or not log_text or not log_text.strip():\n"
        "        return log_text\n"
        "    blocks = [b for b in _ALB_BLOCK_SPLIT_RE.split(log_text) if b]\n"
        "    if not blocks:\n"
        "        return log_text\n"
        "    def _clean_block(block, *, force_valid_tail=False):\n"
        "        if _ALB_HARD_FATAL_RE.search(block) or _ALB_PSEUDO_TRAN_RE.search(block):\n"
        "            return block\n"
        "        completed = list(_ALB_GMIN_DONE_RE.finditer(block))\n"
        "        if not completed:\n"
        "            return block\n"
        "        last = completed[-1]\n"
        "        tail = block[last.end():]\n"
        "        if _ALB_POST_GMIN_ERROR_RE.search(tail):\n"
        "            return block\n"
        "        has_valid_tail = force_valid_tail or (valid_output is True) or bool(_ALB_VALID_OUTPUT_RE.search(tail))\n"
        "        if not has_valid_tail:\n"
        "            return block\n"
        "        prefix = _ALB_BSRC_DOMAIN_ERR_BLOCK.sub('', block[:last.start()])\n"
        "        return prefix + block[last.start():]\n"
        "    cleaned_rest = [_clean_block(b) for b in blocks[1:]]\n"
        "    preamble_follow_ok = False\n"
        "    if (\n"
        "        not _ALB_BLOCK_SPLIT_RE.match(blocks[0])\n"
        "        and not _ALB_HARD_FATAL_RE.search(log_text)\n"
        "        and not _ALB_PSEUDO_TRAN_RE.search(log_text)\n"
        "        and cleaned_rest\n"
        "    ):\n"
        "        _follow = cleaned_rest[0]\n"
        "        if _follow.lstrip().lower().startswith('circuit:') and len(cleaned_rest) >= 2:\n"
        "            _follow = _follow + cleaned_rest[1]\n"
        "        if (\n"
        "            _follow\n"
        "            and not _ALB_HARD_FATAL_RE.search(_follow)\n"
        "            and not _ALB_PSEUDO_TRAN_RE.search(_follow)\n"
        "            and not _ALB_POST_GMIN_ERROR_RE.search(_follow)\n"
        "            and _ALB_VALID_OUTPUT_RE.search(_follow)\n"
        "        ):\n"
        "            preamble_follow_ok = True\n"
        "    cleaned_first = _clean_block(blocks[0], force_valid_tail=preamble_follow_ok)\n"
        "    return ''.join([cleaned_first, *cleaned_rest])\n"
    )
    post_std = "                error = _ERRORS.search(output)"
    post_std_bsrc = (
        "                diagnostic = _strip_recoverable_bsrc_gmin_errors(output)\n"
        "                error = _ERRORS.search(diagnostic)"
    )
    post_rec_block = (
        "                diagnostic = output\n"
        "                if solver == 'klu' and complete_iteration and complete_iteration(output):\n"
        "                    diagnostic = '\\n'.join(line for line in output.splitlines() if not recoverable.fullmatch(line))\n"
        "                error = _ERRORS.search(diagnostic)"
    )
    post_rec_block_bsrc = (
        "                diagnostic = _strip_recoverable_bsrc_gmin_errors(output)\n"
        "                if solver == 'klu' and complete_iteration and complete_iteration(output):\n"
        "                    diagnostic = '\\n'.join(line for line in diagnostic.splitlines() if not recoverable.fullmatch(line))\n"
        "                error = _ERRORS.search(diagnostic)"
    )
    post_rec = "                error = _ERRORS.search(diagnostic)"
    before_marker = "            before = set(work.iterdir())"
    _before_arg = "before"
    if source.count('_ERRORS = re.compile(') == 1:
        if source.count(before_marker) == 1:
            source = source.replace(
                before_marker,
                "            before = set(work.iterdir())\n"
                "            _alb_before_files = _alb_snapshot_work_files(work)",
                1,
            )
            _before_arg = "_alb_before_files"
        if source.count(post_std_bsrc) == 1:
            source = source.replace('_ERRORS = re.compile(', bsrc_err_defs + '_ERRORS = re.compile(', 1)
            source = source.replace(
                post_std_bsrc,
                f"                _alb_vo = _alb_has_valid_output(argv, work, {_before_arg}, output, source=source)\n"
                "                error = _ERRORS.search(_alb_strip_recovered_gmin_math_warnings(output, returncode=process.returncode, valid_output=_alb_vo))",
                1,
            )
        elif source.count(post_std) == 1:
            source = source.replace('_ERRORS = re.compile(', bsrc_err_defs + '_ERRORS = re.compile(', 1)
            source = source.replace(
                post_std,
                f"                _alb_vo = _alb_has_valid_output(argv, work, {_before_arg}, output, source=source)\n"
                "                error = _ERRORS.search(_alb_strip_recovered_gmin_math_warnings(output, returncode=process.returncode, valid_output=_alb_vo))",
                1,
            )
        elif source.count(post_rec_block_bsrc) == 1:
            source = source.replace('_ERRORS = re.compile(', bsrc_err_defs + '_ERRORS = re.compile(', 1)
            source = source.replace(
                post_rec_block_bsrc,
                f"                _alb_vo = _alb_has_valid_output(argv, work, {_before_arg}, output, source=source, complete_iteration=complete_iteration)\n"
                "                _alb_diag = _alb_strip_recovered_gmin_math_warnings(output, returncode=process.returncode, valid_output=_alb_vo)\n"
                "                if solver == 'klu' and process.returncode == 0 and _alb_vo is not False and complete_iteration and complete_iteration(output):\n"
                "                    _alb_diag = _alb_strip_recoverable_outside_post_gmin(_alb_diag, recoverable)\n"
                "                error = _ERRORS.search(_alb_diag)",
                1,
            )
        elif source.count(post_rec_block) == 1:
            source = source.replace('_ERRORS = re.compile(', bsrc_err_defs + '_ERRORS = re.compile(', 1)
            source = source.replace(
                post_rec_block,
                f"                _alb_vo = _alb_has_valid_output(argv, work, {_before_arg}, output, source=source, complete_iteration=complete_iteration)\n"
                "                _alb_diag = _alb_strip_recovered_gmin_math_warnings(output, returncode=process.returncode, valid_output=_alb_vo)\n"
                "                if solver == 'klu' and process.returncode == 0 and _alb_vo is not False and complete_iteration and complete_iteration(output):\n"
                "                    _alb_diag = _alb_strip_recoverable_outside_post_gmin(_alb_diag, recoverable)\n"
                "                error = _ERRORS.search(_alb_diag)",
                1,
            )
        elif source.count(post_rec) == 1:
            source = source.replace('_ERRORS = re.compile(', bsrc_err_defs + '_ERRORS = re.compile(', 1)
            source = source.replace(
                post_rec,
                f"                _alb_vo = _alb_has_valid_output(argv, work, {_before_arg}, output, source=source, complete_iteration=complete_iteration)\n"
                "                _alb_diag = _alb_strip_recovered_gmin_math_warnings(output, returncode=process.returncode, valid_output=_alb_vo)\n"
                "                if solver == 'klu' and process.returncode == 0 and _alb_vo is not False and complete_iteration and complete_iteration(output):\n"
                "                    _alb_diag = _alb_strip_recoverable_outside_post_gmin(_alb_diag, recoverable)\n"
                "                error = _ERRORS.search(_alb_diag)",
                1,
            )
    collect_hdr = (
        "                def collect_output():\n"
        "                    for line in process.stdout:\n"
        "                        chunks.append(line)"
    )
    collect_hdr_bsrc = (
        "                def collect_output():\n"
        "                    nonlocal in_stepping\n"
        "                    for line in process.stdout:\n"
        "                        chunks.append(line)"
    )
    _matched_collect = (
        collect_hdr_bsrc if source.count(collect_hdr_bsrc) == 1
        else collect_hdr if source.count(collect_hdr) == 1
        else None
    )
    if _matched_collect is not None and '_ALB_GMIN_START_RE' in source:
        _nonlocal_line = "                    nonlocal in_stepping\n" if _matched_collect == collect_hdr_bsrc else ""
        source = source.replace(
            _matched_collect,
            "                def collect_output():\n"
            + _nonlocal_line
            + "                    _alb_in_gmin = False\n"
            "                    _alb_after_gmin_done = False\n"
            "                    _alb_abort_degraded_klu = (\n"
            "                        bool(str(run_env.get('ALB_SOLVER_RECEIPT_PATH', '')).strip())\n"
            "                        and str(run_env.get('ALB_DISABLE_DEGRADED_KLU_FAST_ABORT', '')).strip() != '1'\n"
            "                        and not _alb_is_pure_tran_deck(source)\n"
            "                    )\n"
            "                    for line in process.stdout:\n"
            "                        chunks.append(line)\n"
            "                        if _ALB_BLOCK_SPLIT_RE.match(line):\n"
            "                            _alb_in_gmin = False\n"
            "                            _alb_after_gmin_done = False\n"
            "                        if _ALB_GMIN_START_RE.search(line):\n"
            "                            _alb_in_gmin = True\n"
            "                            _alb_after_gmin_done = False\n"
            "                        elif _ALB_GMIN_DONE_RE.search(line):\n"
            "                            _alb_in_gmin = False\n"
            "                            _alb_after_gmin_done = True\n"
            "                        elif _ALB_GMIN_FAIL_RE.search(line):\n"
            "                            _alb_in_gmin = False\n"
            "                        if solver == 'klu' and not reported_errors and _alb_abort_degraded_klu and _ALB_DEGRADED_GMIN_ABORT_RE.search(line):\n"
            "                            reported_errors.append('alb_degraded_klu_fast_abort: ' + line.strip()[:200])\n"
            "                            try:\n"
            "                                os.killpg(process.pid, signal.SIGKILL)\n"
            "                            except ProcessLookupError:\n"
            "                                pass\n"
            "                            continue",
            1,
        )
        std_kill = (
            "                            match = _ERRORS.search(line)\n"
            "                            if match:"
        )
        std_kill_bsrc = (
            "                            match = _ERRORS.search(line)\n"
            "                            if match and not (in_stepping and _BSRC_DOMAIN_ERR_LINE.match(line)):"
        )
        rec_kill = (
            "                            match = _ERRORS.search(line)\n"
            "                            if match and not (complete_iteration and recoverable.fullmatch(line)):"
        )
        rec_kill_bsrc = (
            "                            match = _ERRORS.search(line)\n"
            "                            if match and not (\n"
            "                                (complete_iteration and recoverable.fullmatch(line))\n"
            "                                or (in_stepping and _BSRC_DOMAIN_ERR_LINE.match(line))\n"
            "                            ):"
        )
        if source.count(std_kill_bsrc) == 1:
            source = source.replace(
                std_kill_bsrc,
                "                            match = _ERRORS.search(line)\n"
                "                            if match and not _ALB_BSRC_DOMAIN_ERR_LINE.fullmatch(line):",
                1,
            )
        elif source.count(std_kill) == 1:
            source = source.replace(
                std_kill,
                "                            match = _ERRORS.search(line)\n"
                "                            if match and not _ALB_BSRC_DOMAIN_ERR_LINE.fullmatch(line):",
                1,
            )
        elif source.count(rec_kill_bsrc) == 1:
            source = source.replace(
                rec_kill_bsrc,
                "                            match = _ERRORS.search(line)\n"
                "                            if match and not (_ALB_BSRC_DOMAIN_ERR_LINE.fullmatch(line) or (complete_iteration and not _alb_after_gmin_done and recoverable.fullmatch(line))):",
                1,
            )
        elif source.count(rec_kill) == 1:
            source = source.replace(
                rec_kill,
                "                            match = _ERRORS.search(line)\n"
                "                            if match and not (_ALB_BSRC_DOMAIN_ERR_LINE.fullmatch(line) or (complete_iteration and not _alb_after_gmin_done and recoverable.fullmatch(line))):",
                1,
            )
    omp_marker = "    run_env.update(SPICE_USERINIT_DIR=str(work), OMP_NUM_THREADS='1',"
    if source.count(omp_marker) == 1:
        source = source.replace(
            omp_marker,
            "    try:\n"
            "        _alb_nt = max(1, min(8, int(str(run_env.get('ALB_NGSPICE_NUM_THREADS', '1')).strip() or '1')))\n"
            "    except ValueError:\n"
            "        _alb_nt = 1\n"
            "    run_env.update(SPICE_USERINIT_DIR=str(work), OMP_NUM_THREADS=str(_alb_nt),",
            1,
        )
        nt_init_marker = "'\\nset num_threads=1\\noption '"
        if source.count(nt_init_marker) == 1:
            source = source.replace(nt_init_marker, "f'\\nset num_threads={_alb_nt}\\noption '", 1)
        solver_src_marker = "            solver_source = source\n"
        if source.count(solver_src_marker) == 1 and '_alb_override_ctrl_num_threads' in source:
            source = source.replace(
                solver_src_marker,
                "            solver_source = _alb_override_ctrl_num_threads(source, _alb_nt) if _alb_nt > 1 else source\n",
                1,
            )
    fb_marker = "'is_fallback': attempt_index > 0,"
    if source.count(fb_marker) == 1:
        source = source.replace(
            fb_marker,
            "'is_fallback': bool(attempt_index > 0 or str(run_env.get('ALB_FORCE_IS_FALLBACK', '')).strip() == '1'),",
            1,
        )
    slots_marker = "    with _SLOTS, (work / '.ngspice.lock').open('a') as lock:"
    if source.count(slots_marker) == 1:
        source = source.replace(
            slots_marker,
            "    class _AlbNullSlot:\n"
            "        def __enter__(self): return None\n"
            "        def __exit__(self, *a): return False\n"
            "    _alb_slot_guard = _AlbNullSlot() if (str(run_env.get('ALB_HEDGE_SLOT_GRANTED', '')).strip() == '1' or str(run_env.get('ALB_SUBDECK_SLOT_GRANTED', '')).strip() == '1') else _SLOTS\n"
            "    with _alb_slot_guard, (work / '.ngspice.lock').open('a') as lock:",
            1,
        )
    loop_marker = "        for attempt_index, solver in enumerate(solvers):"
    if source.count(loop_marker) == 1:
        source = source.replace(
            loop_marker,
            "        if str(run_env.get('ALB_SINGLE_SOLVER_ONLY', '')).strip() == '1' and len(solvers) > 1:\n"
            "            solvers = (solvers[0],)\n"
            "        for attempt_index, solver in enumerate(solvers):",
            1,
        )
    popen_marker = 'start_new_session=True) as process:'
    if source.count(popen_marker) == 1:
        pgid_snippet = (
            popen_marker + "\n"
            "                _alb_pgid_file = run_env.get('ALB_CHILD_PGID_FILE') or os.environ.get('ALB_CHILD_PGID_FILE')\n"
            "                if _alb_pgid_file:\n"
            "                    try:\n"
            "                        _alb_st = ''\n"
            "                        _alb_sp = Path(f'/proc/{process.pid}/stat')\n"
            "                        if _alb_sp.is_file():\n"
            "                            _alb_rs = _alb_sp.read_text(errors='replace')\n"
            "                            _alb_rp = _alb_rs.rfind(')')\n"
            "                            _alb_sf = _alb_rs[_alb_rp + 2:].split() if _alb_rp >= 0 else []\n"
            "                            if len(_alb_sf) >= 20:\n"
            "                                _alb_st = 'proc:' + _alb_sf[19]\n"
            "                        if not _alb_st:\n"
            "                            _alb_po = subprocess.run(['ps', '-o', 'lstart=', '-p', str(process.pid)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=False).stdout.strip()\n"
            "                            _alb_st = ' '.join(_alb_po.split())\n"
            "                        if _alb_st:\n"
            "                            _alb_lin_raw = run_env.get('ALB_CHILD_PGID_LINEAGE') or os.environ.get('ALB_CHILD_PGID_LINEAGE') or ''\n"
            "                            _alb_lin = [t for t in _alb_lin_raw.split(',') if t]\n"
            "                            _alb_pf_path = Path(_alb_pgid_file)\n"
            "                            _alb_pf_path.parent.mkdir(parents=True, exist_ok=True)\n"
            "                            with open(_alb_pf_path, 'a') as _alb_pf:\n"
            "                                fcntl.flock(_alb_pf, fcntl.LOCK_EX)\n"
            "                                _alb_pf.write(json.dumps({'pid': process.pid, 'pgid': process.pid, 'start_time': _alb_st, 'cmdline': Path(str(argv[0])).name, 'lineage': _alb_lin}, sort_keys=True) + '\\n')\n"
            "                                _alb_pf.flush()\n"
            "                    except Exception:\n"
            "                        pass"
        )
        source = source.replace(popen_marker, pgid_snippet, 1)
    # Mixed KLU+noise decks use `solvers = ('deck',)` with no Sparse fallback and
    # no early abort on KLU OP errors. Upgrade the private copy only to `('deck', 'sparse')`
    # with early error kill, proper `option sparse` init on fallback, and pre-retry rollback
    # of any external `write` / `.op.log` capture files so failed KLU runs cannot poison Sparse.
    mixed_m1 = "        mixed = (has_noise_analysis(source) and\n"
    mixed_m2 = "            solvers, route_reason = ('deck',), 'explicit_ac_to_noise_solver_switch'\n"
    mixed_m3 = "            deck.write_text(solver_source if mixed else select_solver(solver_source, solver))\n"
    mixed_m4 = "            init_path.write_text(init)\n"
    mixed_m5 = "                        if solver == 'klu' and not reported_errors:\n"
    mixed_m6 = "            if solver == 'klu':\n"
    if all(source.count(m) == 1 for m in (mixed_m1, mixed_m2, mixed_m3, mixed_m4, mixed_m5, mixed_m6)):
        source = source.replace(
            mixed_m1,
            "        mixed = (preferred_solver != 'sparse' and has_noise_analysis(source) and\n",
            1,
        )
        source = source.replace(
            mixed_m2,
            "            solvers, route_reason = ('deck', 'sparse'), 'explicit_ac_to_noise_solver_switch'\n",
            1,
        )
        source = source.replace(
            mixed_m3,
            "            _alb_ext_snap = {}\n"
            "            _alb_snap_ok = True\n"
            "            if solver == 'deck':\n"
            "                import shlex as _alb_shlex\n"
            "                for _alb_wl in re.findall(r'(?im)^\\s*write\\b[^\\n]*', solver_source):\n"
            "                    try:\n"
            "                        _alb_toks = _alb_shlex.split(_alb_wl)\n"
            "                    except ValueError:\n"
            "                        _alb_snap_ok = False\n"
            "                        break\n"
            "                    if len(_alb_toks) < 2 or not _alb_toks[1]:\n"
            "                        _alb_snap_ok = False\n"
            "                        break\n"
            "                    _alb_wp = Path(_alb_toks[1])\n"
            "                    if not _alb_wp.is_absolute():\n"
            "                        _alb_wp = work / _alb_wp\n"
            "                    for _alb_cand in (_alb_wp, _alb_wp.with_suffix('.op.log')):\n"
            "                        if _alb_cand not in _alb_ext_snap:\n"
            "                            try:\n"
            "                                _alb_ext_snap[_alb_cand] = _alb_cand.read_bytes() if _alb_cand.is_file() else None\n"
            "                            except OSError:\n"
            "                                _alb_snap_ok = False\n"
            "                                break\n"
            "                    if not _alb_snap_ok:\n"
            "                        break\n"
            "            deck.write_text(solver_source if solver == 'deck' else select_solver(solver_source, solver))\n",
            1,
        )
        source = source.replace(
            mixed_m4,
            "            _alb_init_nt = re.sub(r'(?im)^set\\s+num_threads\\s*=\\s*\\d+\\s*$', f'set num_threads={_alb_nt}', init)\n"
            "            init_path.write_text(re.sub(r'(?im)^option\\s+(?:klu|sparse)\\s*$', 'option sparse', _alb_init_nt) if solver == 'sparse' else _alb_init_nt)\n",
            1,
        )
        source = source.replace(
            mixed_m5,
            "                        if solver in ('klu', 'deck') and not reported_errors:\n",
            1,
        )
        source = source.replace(
            mixed_m6,
            "            if solver in ('klu', 'deck'):\n"
            "                if solver == 'deck':\n"
            "                    if not _alb_snap_ok:\n"
            "                        break\n"
            "                    _alb_rollback_ok = True\n"
            "                    for _alb_cand, _alb_orig in _alb_ext_snap.items():\n"
            "                        try:\n"
            "                            if _alb_orig is None:\n"
            "                                if _alb_cand.is_file():\n"
            "                                    _alb_cand.unlink()\n"
            "                            else:\n"
            "                                _alb_cand.write_bytes(_alb_orig)\n"
            "                        except OSError:\n"
            "                            _alb_rollback_ok = False\n"
            "                            break\n"
            "                    if not _alb_rollback_ok:\n"
            "                        break\n",
            1,
        )
    timeout_hook = '''

# ALB_PRIVATE_RUNNER_HARDENED
_alb_pre_hardened_run_ngspice = run_ngspice

def run_ngspice(args, *, cwd, timeout=600, **kwargs):
    _alb_floor_raw = os.environ.get('ALB_SIM_TIMEOUT_SEC')
    if _alb_floor_raw and str(_alb_floor_raw).strip():
        _alb_floor = int(_alb_floor_raw)
        if _alb_floor > 0 and (timeout is None or int(timeout) < _alb_floor):
            timeout = _alb_floor
    return _alb_pre_hardened_run_ngspice(args, cwd=cwd, timeout=timeout, **kwargs)

run_ngspice._alb_single_solver_supported = True
'''
    source = source + timeout_hook
    ast.parse(source)
    runner.write_text(source)
    py_compile.compile(str(runner), doraise=True)
    return True


def install_private_runner_hardening(driver):
    """Inject offline timeout floor (ALB_SIM_TIMEOUT_SEC) & PGID tracking into private runner copies only."""
    driver = Path(driver)
    runner = driver.with_name('spice_runner.py')
    hardened = _harden_private_runner_file(runner)
    if driver.parent.name == 'benches':
        top_runner = driver.parent.parent / 'spice_runner.py'
        if top_runner.is_file() and (not runner.is_file() or top_runner.resolve() != runner.resolve()):
            hardened = _harden_private_runner_file(top_runner) or hardened
    return hardened


def prepare_executable_copy(task, destination, plan, corners=None):
    """Install a serial native entry point in a new, private tests directory."""
    task, destination = Path(task).resolve(), Path(destination).resolve()
    if destination == task or destination.is_relative_to(task) or task.is_relative_to(destination):
        raise ValueError('Private bench copy must not overlap frozen task')
    source, record = guarded_source(task)
    if plan['task_id'] != task.name or plan['driver_sha256'] != record['driver_sha256']:
        raise ValueError('Plan source identity mismatch')
    if not plan['corner_filter_verified'] or not plan['metric_bindings_complete']:
        raise ValueError('Native execution recipe or complete metric bindings unavailable')
    expected = build_plan(task, include_skewed=plan.get('include_skewed_corners', False))
    if json.dumps(plan, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError('Native plan differs from reviewed source-bound plan')
    plan = json.loads(json.dumps(plan))
    if corners is not None:
        requested = [asdict(c) for c in corners]
        if not requested or len(requested) > (4 if plan.get('include_skewed_corners') else 3) or any(c not in plan['selected_corners'] for c in requested):
            raise ValueError('Requested corner is not a selected native extreme')
        plan['selected_corners'] = requested
    tests_root = (task / 'tests').resolve()
    for relative, checksum in plan['bench_sha256'].items():
        path = tests_root / relative
        if path.is_symlink() or not path.resolve().is_relative_to(tests_root) or sha256(path) != checksum:
            raise ValueError('Native bench dependency hash mismatch: ' + relative)
    shutil.copytree(tests_root, destination, ignore=shutil.ignore_patterns('beyonddrc_stage2', '__pycache__'))
    _ensure_writable_tree(destination)
    driver = destination / 'benches/characterize.py'
    tree = ast.parse(source)
    guards = [n for n in tree.body if isinstance(n, ast.If) and
              isinstance(n.test, ast.Compare) and ast.unparse(n.test) == "__name__ == '__main__'"]
    if len(guards) != 1:
        raise ValueError('Unambiguous native CLI entry point required')
    guards[0].body = ast.parse('from alb_native_runtime import main as _alb_main\n_alb_main(globals(), __file__)').body
    adapter = tests_root / 'adapter'
    policy = json.loads((adapter / 'policy.json').read_bytes())
    hooks = None
    if (adapter / 'driver.py').exists():
        spec = importlib.util.spec_from_file_location('task_driver', adapter / 'driver.py')
        hooks = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hooks)
        hooks.patch_driver(tree)
    # literal deck settings too, under the same whole-source SHA256 guard.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if 14 in policy.get('precision', {}).values() and node.value == 'set numdgt=14':
                continue
            node.value = re.sub(r'\bset numdgt\s*=\s*\d+', 'set numdgt=17', node.value)
    patched = ast.unparse(ast.fix_missing_locations(tree)) + '\n'
    ast.parse(patched)
    driver.write_text(patched)
    py_compile.compile(str(driver), doraise=True)
    runtime = Path(__file__).with_name('native_adapter_runtime.py')
    shutil.copyfile(runtime, driver.with_name('alb_native_runtime.py'))
    shutil.copyfile(adapter / 'recipe.py', driver.with_name('alb_recipe.py'))
    shutil.copyfile(Path(__file__).with_name('native_adapter_cases.py'), driver.with_name('alb_native_cases.py'))
    shutil.copyfile(Path(__file__).with_name('task_policy.py'), driver.with_name('alb_task_policy.py'))
    guards = Path(__file__).with_name('solver_guards.py').read_text()
    if (adapter / 'op_guard.py').is_file():
        shutil.copyfile(adapter / 'op_guard.py', driver.with_name('alb_op_guard.py'))
        guards += '\nfrom alb_op_guard import *\n'
    driver.with_name('alb_solver_guards.py').write_text(guards)
    driver.with_name('alb_native_plan.json').write_text(json.dumps(plan, indent=2, allow_nan=False) + '\n')
    for deck in driver.parent.glob('*.spi'):
        if deck.name in policy.get('preserve_precision', ()):
            continue
        deck_numdgt = policy.get('precision', {}).get(deck.name, 17)
        text = deck.read_text()
        if hooks:
            text = hooks.patch_deck(deck, text)
        text = re.sub(r'(?im)^(\s*set\s+numdgt\s*=?)\s*\d+', rf'\g<1> {deck_numdgt}', text)
        text = re.sub(r'(?im)^\s*\.control\s*$', f'.control\nset numdgt={deck_numdgt}', text)
        deck.write_text(text)
    init = driver.parent / '.spiceinit'
    init.write_text((init.read_text() if init.exists() else '') + '\nset numdgt=17\n')
    install_private_runner_hardening(driver)
    return driver


def dry_run_audit(tasks):
    """No subprocess/native module/simulator execution; counts never imply signoff."""
    from beyonddrc_stage2.native_operating_capture import install_original_capture
    rows = []
    for task in frozen_task_paths(tasks):
        if not (task / 'tests/contract.json').is_file():
            continue
        plan = build_plan(task)
        row = {**plan, 'source_hash_matched': True, 'patched_ast_clean': False,
               'executable_plan_verified': False, 'full_schedule_capture_ast_clean': False}
        if plan['corner_filter_verified'] and plan['metric_bindings_complete']:
            with tempfile.TemporaryDirectory(prefix='alb-plan-dry-run-') as temp:
                driver = prepare_executable_copy(task, Path(temp) / 'tests', plan)
                ast.parse(driver.read_text())
                row.update(patched_ast_clean=True, executable_plan_verified=True)
                capture = install_original_capture(task,Path(temp)/'full-schedule',plan)
                for name in ('characterize.py','spice_runner.py','alb_operating_capture.py','alb_current_capture.py'):
                    source=capture.with_name(name)
                    if name=='spice_runner.py' and json.loads((task / 'tests/adapter/policy.json').read_bytes()).get('embedded_executor'):continue
                    ast.parse(source.read_text());py_compile.compile(str(source),doraise=True)
                row['full_schedule_capture_ast_clean']=True
        rows.append(row)
    import importlib
    hooks={module:callable(getattr(importlib.import_module('beyonddrc_stage2.'+module),function,None))
           for module,function in (('native_physical_plan','automatic_execution_inputs'),
               ('native_current_envelope','acquire'))}
    return {'schema': 'native-plan-dry-run-v1', 'task_count': len(rows), 'tasks': rows,
            'source_hash_matched': sum(r['source_hash_matched'] for r in rows),
            'patched_ast_clean': sum(r['patched_ast_clean'] for r in rows),
            'corner_filter_verified': sum(r['corner_filter_verified'] for r in rows),
            'metric_bindings_complete': sum(r['metric_bindings_complete'] for r in rows),
            'full_schedule_capture_ast_clean':sum(r['full_schedule_capture_ast_clean'] for r in rows),
            'hook_entry_points':hooks,'full_hooks_wired':all(hooks.values()),
            'hook_validation':'Importable automatic hooks; call wiring covered by mocked unit tests, not native execution',
            'ngspice_executions': 0, 'publication_ready': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks-dir', type=Path, default=Path(__file__).resolve().parents[3])
    parser.add_argument('--audit-out', type=Path, required=True)
    args = parser.parse_args(argv)
    report = dry_run_audit(args.tasks_dir)
    with args.audit_out.open('x') as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
    print({k: v for k, v in report.items() if k != 'tasks'})


if __name__ == '__main__':
    main()
