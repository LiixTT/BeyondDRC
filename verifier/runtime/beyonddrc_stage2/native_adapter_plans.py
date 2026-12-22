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
from beyonddrc_stage2 import native_adapter_additional as additional
from beyonddrc_stage2 import native_adapter_amplifiers as amplifiers
from beyonddrc_stage2 import native_adapter_sweeps as sweeps
from beyonddrc_stage2 import native_adapter_sampled as sampled
from beyonddrc_stage2 import native_adapter_cases as cases
from beyonddrc_stage2 import native_adapter_loads as loads

TASK_PACKAGE_DIR = 'tests'
REGISTRY = Path('/tests/native_adapter_registry.json')
SCHEDULES = {
    'adb02': ('CORNERS',), 'adb03': ('PVT_POINTS',), 'adb04': ('PVT_POINTS',),
    'adb09': ('CORNERS',), 'adb13': ('CORNERS', 'SUPPLIES', 'TEMPERATURES'),
    'adb14': ('POINTS', 'PUSH_HIGH'), 'adb15': ('PVT',), 'adb16': ('PVT',),
    'adb21': ('PVT',), 'adb22': ('CASES',), 'adb23': ('POINTS',),
    'adb25': ('PVT',), 'adb29': ('CORNERS', 'SUPPLIES', 'TEMPERATURES'),
    'adb30': ('RF_POINTS', 'LINEARITY_POINTS'), 'adb31': ('HOLD_POINTS', 'FFT_PVT'),
    'adb33': ('points',), 'adb36': ('PVT_POINTS',), 'adb37': ('PVT',),
    'adb39': ('PVT',), 'adb41': ('PVT',), 'adb42': ('CORNERS', 'DRIFT_CASES'),
    'adb44': ('PVT',), 'adb45': ('CORNERS',), 'adb47': ('PVT',),
    'adb50': ('PVT_POINTS',),
}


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


class PureAssignments:
    """Evaluate reviewed constant schedules without importing a bench module."""

    def __init__(self, source):
        self.tree = ast.parse(source)
        self.nodes = {n.targets[0].id: n.value for n in self.tree.body
                      if isinstance(n, ast.Assign) and len(n.targets) == 1
                      and isinstance(n.targets[0], ast.Name)}
        self.values = {'tuple': tuple, 'list': list, 'range': range, 'len': len,
                       'product': itertools.product,
                       'RfPoint': lambda *a, **kw: a,
                       'LinearityPoint': lambda *a, **kw: a}
        self.active = set()

    def get(self, name):
        if name in self.values:
            return self.values[name]
        if name in self.active or name not in self.nodes:
            raise ValueError('Unresolved native schedule dependency: ' + name)
        self.active.add(name)
        try:
            node = self.nodes[name]
            bound = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)
                     and isinstance(n.ctx, ast.Store)}
            allowed = (ast.Expression, ast.Constant, ast.Name, ast.Load, ast.Store,
                       ast.Tuple, ast.List, ast.Dict, ast.Set, ast.Starred,
                       ast.UnaryOp, ast.USub, ast.UAdd, ast.BinOp, ast.Add, ast.Sub,
                       ast.Mult, ast.Div, ast.Mod, ast.Subscript, ast.Slice,
                       ast.GeneratorExp, ast.ListComp, ast.comprehension,
                       ast.Compare, ast.NotEq, ast.Eq, ast.In, ast.NotIn,
                       ast.Call, ast.keyword, ast.Attribute)
            for part in ast.walk(node):
                if not isinstance(part, allowed):
                    raise ValueError('Non-pure schedule expression: ' + type(part).__name__)
                if isinstance(part, ast.Attribute) and part.attr != 'index':
                    raise ValueError('Unapproved schedule attribute')
                if isinstance(part, ast.Call):
                    if isinstance(part.func, ast.Name) and part.func.id not in self.values:
                        raise ValueError('Unapproved schedule call')
                    if not isinstance(part.func, (ast.Name, ast.Attribute)):
                        raise ValueError('Unapproved schedule call target')
                if isinstance(part, ast.Name) and isinstance(part.ctx, ast.Load) and part.id not in bound:
                    self.get(part.id)
            value = eval(compile(ast.Expression(node), '<native-schedule>', 'eval'),
                         {'__builtins__': {}, **self.values})
            self.values[name] = value
            return value
        finally:
            self.active.remove(name)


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


def deck_bias(path):
    """Literal deck supply/temperature only; no process-name inference."""
    text = Path(path).read_text()
    params = dict(re.findall(r'(?im)^\s*\.param\s+(\w+)\s*=\s*([-+\d.eE]+)\s*$', text))
    text = re.sub(r'\{(\w+)\}', lambda m: params.get(m[1], m[0]), text)
    temperatures = re.findall(r'(?im)^\s*\.temp\s+([-+\d.eE]+)\s*$', text)
    supplies = re.findall(r'(?im)^\s*V(?:DD|AVDD)\s+\S+\s+\S+\s+(?:DC\s+)?([-+\d.eE]+)(?:\s+AC\s+\S+)?\s*$', text)
    if not temperatures and 'temperature' in params:
        temperatures = [params['temperature']]
    if not supplies:
        supplies = re.findall(r'(?im)^\s*V(?:DD|AVDD)\s+\S+\s+\S+\s+PULSE\(\s*([-+\d.eE]+)', text)
    if not supplies and 'supply' in params:
        supplies = [params['supply']]
    if len(set(temperatures)) != 1 or len(set(supplies)) != 1:
        raise ValueError('Unresolved literal native bias: ' + Path(path).name)
    return float(supplies[0]), float(temperatures[0])


# Driver schedules and their comparison against the independently frozen CSV.


def ldo_jobs(source):
    assignments = PureAssignments(source)
    import tomllib
    spec_node = assignments.nodes['SPEC']
    spec = tomllib.loads(ast.literal_eval(spec_node.args[0]))
    fn = next(n for n in assignments.tree.body if isinstance(n, ast.FunctionDef) and n.name == 'jobs')
    namespace = {'__builtins__': {'dict': dict, 'list': list, 'zip': zip,
                 'min': min, 'max': max, 'int': int, 'str': str, 'object': object, 'bool': bool}}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), '<native-jobs>', 'exec'), namespace)
    return namespace['jobs'](spec, False)


def driver_schedule(task, *, include_skewed=False):
    """Return authoritative scheduled PVTs plus explicit CSV discrepancies."""
    task = Path(task)
    source, record = guarded_source(task)
    slug = task.name.split('-')[1]
    bench = task / 'tests/benches'
    assignments = PureAssignments(source)
    corners = set()
    if slug == 'adb50':
        # The final entry point supersedes the earlier full-matrix runner.
        main = [n for n in assignments.tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main'][-1]
        expression = next(n.value for n in main.body if isinstance(n, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id == 'plan' for t in n.targets))
        assignments.nodes['entrypoint_plan'] = expression
        corners = {_corner(*point) for group, point in assignments.get('entrypoint_plan')}
    elif slug in ('adb20', 'adb24'):
        # These two frozen drivers actually consume these concrete CSV rows.
        corners = concrete_csv_corners(bench / 'conditions.csv')
        if slug == 'adb24':
            corners.update(_corner(c, 1.80, 27) for c in assignments.get('CORNERS'))
    elif slug == 'adb06':
        for filename in assignments.get('BENCHES').values():
            corners.add(_corner('tt', *deck_bias(bench / filename)))
    elif slug == 'adb08':
        main = next(n for n in assignments.tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main')
        keys = ast.literal_eval(main.body[0].value)
        for key in keys:
            corners.add(_corner(key.split('-')[-1], *deck_bias(bench / (key + '.spi'))))
    elif slug == 'adb07':
        corners = {_corner(r['corner'], r['vin'], r['temp']) for r in ldo_jobs(source)}
    elif slug in ('adb13', 'adb29'):
        corners = {_corner(*point) for point in itertools.product(*(assignments.get(n) for n in SCHEDULES[slug]))}
    else:
        for name in SCHEDULES[slug]:
            values = assignments.get(name)
            if slug == 'adb02':
                corners.update(_corner(n, v['supply'], v['temperature']) for n, v in values.items())
                continue
            if name == 'PUSH_HIGH':
                values = [values]
            for value in values:
                if slug in ('adb09', 'adb45'):
                    deck = 'tb_power.spi' if slug == 'adb09' else 'tb_divide.spi'
                    corners.add(_corner(value, *deck_bias(bench / deck)))
                elif slug in ('adb03', 'adb04', 'adb15'):
                    deck = 'tb_charge_pump.spi' if slug == 'adb15' else 'tb_ac_power.spi'
                    supply, _ = deck_bias(bench / deck)
                    corners.add(_corner(value[0], supply, value[1]))
                elif slug == 'adb42':
                    corners.add(_corner(value[1], value[2], value[4]))
                elif slug in ('adb22', 'adb23', 'adb30'):
                    corners.add(_corner(*value[1:4]))
                else:
                    corners.add(_corner(*value[:3]))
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


# Reviewed metric bindings: explicit source paths, units and corner applicability.
# Unsupported rows are retained as blocked entries, never inferred from names.


def _adb02_bindings(spec):
    metric = spec.metric
    single = {'output_current_error': ('cw', 'ierr'),
              'output_current_positive': ('cw', 'iout_min'),
              'ratio_accuracy': ('cw', 'ratio_err'),
              'reference_pin_isolation_perturbation': ('cw', 'iso_pert'),
              'reference_pin_isolation_code': ('cw', 'iso_code'),
              'static_vdd_current': ('cw', 'iaux'),
              'compliance_flatness': ('compliance', 'worst_dev'),
              'output_resistance': ('compliance', 'rout')}
    if metric in single:
        group, field = single[metric]
        return [[group, i, field] for i in range(4)]
    fields = {'weight_accuracy': ('acc_err', 'aptat_err'),
              'digital_pin_current': ('idigb0', 'idigb1'),
              'reference_pin_headroom': ('vicc_min', 'vicc_max', 'viptat_min', 'viptat_max')}
    if metric in fields:
        return [['cw', i, f] for i in range(4) for f in fields[metric]]
    if metric in ('zout_1khz_ohm', 'zout_100khz_ohm', 'psrr_100khz_db',
                  'code_glitch_overshoot_a', 'post_5ns_settling_err'):
        return [['dynamic', metric]]
    if metric == 'output_current_noise_rms_a':
        return [['noise', metric]]
    if metric == 'all_postlayout_electrical_checks_pass':
        return []
    raise ValueError('Unreviewed adb02 metric: ' + spec.key)



EXECUTABLE_RECIPES = (('adb02', 'adb03', 'adb04', 'adb08', 'adb41', 'adb44', 'adb47')
    + additional.RECIPES + amplifiers.RECIPES + sweeps.RECIPES + sampled.RECIPES + cases.RECIPES + loads.RECIPES)


def _direct_bindings(slug, spec):
    metric = spec.metric
    if metric == 'all_postlayout_electrical_checks_pass':
        return {'bindings': [], 'gate_from_complete_native_metrics': True}
    if slug in additional.RECIPES:
        return additional.bindings(slug, spec)
    if slug in amplifiers.RECIPES:
        return amplifiers.bindings(slug, spec)
    if slug in sweeps.RECIPES:
        return sweeps.bindings(slug, spec)
    if slug in sampled.RECIPES:
        return sampled.bindings(slug, spec)
    if slug in cases.RECIPES:
        return cases.bindings(slug, spec)
    if slug in loads.RECIPES:
        return loads.bindings(slug, spec)
    if slug in ('adb03', 'adb04'):
        aliases = {'bandwidth_mhz': ('bandwidth_hz', 1e-6), 'power_mw': ('power_w', 1e3),
                   'offset_dc_mv': ('offset_dc_v', 1e3), 'input_noise_uvrms': ('input_noise_vrms', 1e6),
                   'sdr_3mhz_db': ('dynamic_range_db', 1), 'sdr_db': ('dynamic_range_db', 1),
                   'fundamental_gain_3mhz_vv': ('fundamental_gain_vv', 1)}
        field, scale = aliases.get(metric, (metric, 1))
        group = 'dynamic' if field in ('dynamic_range_db', 'fundamental_gain_vv') else 'ac'
        return {'bindings': [[group, field]], 'scale': scale}
    if slug == 'adb41':
        groups = {'op_ac': ('dc_gain_db', 'ugb_hz', 'phase_margin_deg', 'output_common_mode_error_v', 'power_w'),
                  'noise': ('input_noise_vrms',), 'swing': ('closed_loop_range_vpp',),
                  'cmrr': ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1mhz_db'),
                  'psrr': ('psrr_1khz_db', 'psrr_1mhz_db'),
                  'settling': ('settling_time_s', 'settling_error_fraction', 'settling_static_error_v'),
                  'slew': ('slew_rise_v_per_us', 'slew_fall_v_per_us', 'slew_asym_ratio')}
        if metric == 'slew_rate_v_per_us':
            return {'bindings': [['slew', f'slew_{edge}_v_per_us'] for edge in ('rise', 'fall')]}
        for group, fields in groups.items():
            if metric in fields:
                return {'bindings': [[group, metric]]}
    if slug == 'adb44':
        aliases = {'cmrr_1khz_db': 'cmrr_db_1khz', 'cmrr_1mhz_db': 'cmrr_db_1mhz',
                   'cmrr_rsig_1mhz_db': 'cmrr_rsig_db_1mhz',
                   'psrr_1khz_db': 'psrr_db_1khz', 'psrr_1mhz_db': 'psrr_db_1mhz',
                   'rise_slew_v_per_us': 'rise_slew_v_us', 'fall_slew_v_per_us': 'fall_slew_v_us'}
        field = aliases.get(metric, metric)
        if field in ('dc_gain_db', 'ugb_hz', 'phase_margin_deg', 'vos_syst_v', 'power_w', 'input_noise_vrms'):
            return {'bindings': [['pvt', field]]}
        if field.startswith('cmrr'):
            return {'bindings': [['cmrr', field]]}
        if field.startswith('psrr'):
            return {'bindings': [[group, field] for group in ('psrr_plus', 'psrr_minus')]}
        if field.startswith(('rise_', 'fall_')):
            return {'bindings': [['step', field]]}
    if slug == 'adb47':
        aliases = {'both_net_current_a': 'both_net_current_max_a', 'off_leakage_a': 'off_leakage_max_a',
                   'up_dn_mismatch_core': 'up_dn_mismatch_core_max', 'up_dn_mismatch_full': 'up_dn_mismatch_full_max'}
        field = aliases.get(metric, metric)
        if field in ('up_current_a', 'dn_current_a'):
            branch = field.split('_')[0]
            return {'bindings': [['dc', f'{branch}_current_{which}_a'] for which in ('min', 'max')]}
        dc = ('up_current_min_a', 'up_current_max_a', 'dn_current_min_a', 'dn_current_max_a',
              'up_flatness_fraction', 'dn_flatness_fraction', 'up_dn_mismatch_core_max',
              'up_dn_mismatch_full_max', 'off_leakage_max_a', 'both_net_current_max_a')
        return {'bindings': [['dc' if field in dc else 'pulse', field]]}
    raise ValueError('Unreviewed native metric binding: ' + slug + ':' + spec.key)

def build_plan(task, *, include_skewed=False):
    task = Path(task)
    schedule = driver_schedule(task, include_skewed=include_skewed)
    source, record = guarded_source(task)
    slug = task.name.split('-')[1]
    bundle = protocol.load_contract(task / 'tests/contract.json')
    names = [c['name'] for c in schedule['selected_corners']]
    rules, rows = {}, []
    limits = list(csv.DictReader((task / 'tests/benches/limits.csv').read_text().splitlines()))
    for spec in bundle['specs']:
        row = {'key': spec.key, 'metric': spec.metric, 'unit': spec.unit, 'scope': spec.scope,
               'status': 'blocked', 'reason': 'No reviewed unrounded binding'}
        rule = {'metric': spec.metric, 'direction': spec.direction, 'lower': spec.lower,
                'upper': spec.upper, 'unit': spec.unit, 'kind': spec.kind,
                'corners': list(names), 'scale': 1.0}
        if slug == 'adb02':
            rule['bindings'] = _adb02_bindings(spec)
            if spec.scope == 'nominal_tt':
                rule['corners'] = ['TT']
            if spec.metric == 'all_postlayout_electrical_checks_pass':
                rule['gate_from_complete_native_metrics'] = True
            rules[spec.key] = rule
        elif slug == 'adb08':
            if spec.key.startswith('limits:'):
                native_row = limits[int(spec.key.split(':')[1]) - 2]
                rule.update(bindings=[[native_row['job'], native_row['measure']]],
                            scale=float(native_row['scale']), corners=[native_row['job'].split('-')[-1].upper()])
            elif spec.key == 'electrical.offset_dc_mv':
                # One JSON spec applies to three separate native job observations.
                rule.update(bindings_by_corner={n: [[f'ac-{n.lower()}', 'offset_dc_v']] for n in names}, scale=1000)
                rule['bindings'] = []
            else:
                raise ValueError('Unreviewed adb08 metric: ' + spec.key)
            rules[spec.key] = rule
        elif slug in EXECUTABLE_RECIPES:
            rule.update(_direct_bindings(slug, spec))
            if slug == 'adb07' and rule.get('native_job_prefix'):
                rule['bindings_by_corner'] = {}
                for corner in schedule['selected_corners']:
                    jobs = loads.selected_ldo_jobs(ldo_jobs(source), corner)
                    paths = [['jobs', i, field] for i, job in enumerate(jobs)
                             if job['group'].startswith(rule['native_job_prefix']) for field in rule['native_fields']]
                    if paths:
                        rule['bindings_by_corner'][corner['name']] = paths
                rule['corners'] = list(rule['bindings_by_corner'])
            if slug == 'adb20':
                conditions = list(csv.DictReader((task/'tests/benches/conditions.csv').read_text().splitlines()))
                rule['bindings_by_corner'] = {}
                for corner in schedule['selected_corners']:
                    count = sum(asdict(_corner(r['corner'], r['vdd_v'], r['temp_c'])) == corner for r in conditions)
                    if rule.get('native_state_field'):
                        paths = [['states', i, rule['native_state_field']] for i in range(count * 8)]
                    else:
                        paths = [['groups', i, rule['native_group_field']] for i in range(count)]
                    if not paths:
                        raise ValueError('No native mux observations at selected anchor')
                    rule['bindings_by_corner'][corner['name']] = paths
            if rule.get('nominal_only'):
                rule['corners'] = ['TT']
            if rule.get('native_processes'):
                rule['corners'] = [name for name in names if name in rule['native_processes']]
            if rule.get('native_scope_axis'):
                applicable = [asdict(_corner(*(p[1:4] if slug == 'adb30' else p)))
                              for p in PureAssignments(source).get(rule['native_scope_axis'])]
                rule['corners'] = [c['name'] for c in schedule['selected_corners'] if c in applicable]
            if spec.scope.startswith('nominal_') or spec.scope.startswith('c01_tt_'):
                rule['corners'] = ['TT']
            if spec.metric == 'nominal_screen_sdr_db':
                rule['corners'] = ['TT']
            if slug == 'adb14' and spec.metric == 'supply_pushing':
                rule['corners'] = ['FF']
            if slug == 'adb42' and spec.metric in ('vos_cm_drift_mv', 'vos_ps_drift_mv'):
                rule['corners'] = ['TT']
            if slug in ('adb03', 'adb13', 'adb39') and spec.key.startswith('limits:') and spec.scope != 'all_27_pvt':
                csv_rows = list(csv.DictReader((task / 'tests/benches/conditions.csv').read_text().splitlines()))
                match = next((r for r in csv_rows if r.get('case_id') == spec.scope), None)
                if match is None:
                    raise ValueError('Unmapped exact native scope: ' + spec.scope)
                actual = asdict(_corner(match['corner'], match['vdd_v'], match['temperature_c']))
                rule['corners'] = [actual['name']] if actual in schedule['selected_corners'] else []
            rules[spec.key] = rule
        if spec.key in rules:
            if rule.get('measurement_setting'):
                rule['corners'] = []
            row.update(status='bound' if rule['corners'] else 'not_selected_native_corner', reason='Explicit native numeric binding',
                       per_corner={n: 'applicable' if n in rule['corners'] else 'not_applicable_at_corner' for n in names})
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
            'corner_filter_verified': slug in EXECUTABLE_RECIPES,
            'execution_recipe': slug if slug in EXECUTABLE_RECIPES else None,
            'current_envelope_complete': False, 'publication_ready': False,
            'measurement_dependencies': []}
    if slug == 'adb07':
        plan['jobs_by_corner'] = {c['name']: loads.selected_ldo_jobs(ldo_jobs(source), c)
                                  for c in schedule['selected_corners']}
        plan['measurement_dependencies'] = [{'metric': 'DC regulation / dropout / line transient',
            'anchor': c['name'], 'native_jobs': [j for j in plan['jobs_by_corner'][c['name']]
                if j['group'] in ('pvt_dc', 'dropout_pvt') or j['group'].startswith('line_tran')],
            'reason': 'Native DC/load and dropout VIN sweeps plus 1.98-to-1.62 V line step; sweep endpoints are measurement dependencies, separate from anchors'}
            for c in schedule['selected_corners']]
    if slug == 'adb08':
        plan['jobs_by_corner'] = {n: sorted({r['job'] for r in limits if r['job'].endswith('-' + n.lower())}) for n in names}
    if slug == 'adb14':
        plan['measurement_dependencies'] = [{'metric': 'supply_pushing', 'anchor': 'FF',
            'native_points': [['ff', 1.62, 27], list(PureAssignments(source).get('PUSH_HIGH'))],
            'reason': 'Native fixed supply-pushing pair; separate from extreme anchor count'}]
    if slug == 'adb42':
        plan['measurement_dependencies'] = [{'metric': 'vos_cm_drift_mv / vos_ps_drift_mv', 'anchor': 'TT',
            'native_cases': PureAssignments(source).get('DRIFT_CASES'),
            'reason': 'Native VCM/supply differential measurement; separate from anchor count'}]
    if slug == 'adb24':
        plan['measurement_dependencies'] = [{'metric': 'supply_pushing / supply_ripple_mod', 'anchor': n,
            'native_points': [[n.lower(), 1.8, 27]],
            'reason': 'Native supply-pushing/ripple sweep at fixed 27 C; separate from tune anchor'} for n in names]
    if slug == 'adb25':
        plan['measurement_dependencies'] = [{'metric': 'ugbw_max_min_ratio', 'anchor': 'TT',
            'native_points': PureAssignments(source).get('PVT'), 'common_mode_indices': [0, 1, 2],
            'reason': 'Native joint nine-point flatness observation; evaluated once at TT anchor across all three PVT points without 3x redundant execution on SS/FF'}]
    if slug == 'adb21':
        plan['measurement_dependencies'] = [{'metric': 'temperature drift / extended temperature drift',
            'anchor': n, 'native_temperature_c': [-40, 0, 27, 60, 85, 90, 125],
            'reason': 'Native temperature_grid OP sweep at each selected process/supply; distinct from anchor count'} for n in names]
    if slug == 'adb13':
        plan['measurement_dependencies'] = [{'metric': 'gain_spread_ratio',
            'native_points': list(itertools.product(*(PureAssignments(source).get(n)
                for n in ('CORNERS', 'SUPPLIES', 'TEMPERATURES')))),
            'reason': 'Native joint all-27-PVT gain spread requires the complete sweep; independent CSV observations retain only the selected anchors'}]
    if slug == 'adb29':
        plan['measurement_dependencies'] = [{'metric': 'phase_margin_deg / ugb_recross_count', 'anchor': name,
            'native_points': [[name.lower(), 1.8, 27]], 'load_pf': 63,
            'reason': 'Native intermediate-load guard at fixed supply/temperature; distinct from light/heavy anchor'} for name in names]
    plan['measurement_dependencies'].extend({'key': row['key'], **row['measurement_setting']}
        for row in rows if 'measurement_setting' in row)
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
    # or source stepping before converging cleanly with rc=0 (e.g. adb21/adb50).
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
    # adb08 mixed KLU+noise decks use `solvers = ('deck',)` with no Sparse fallback and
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


def _add_adb33_isolated_range_check(text):
    """Confirm an isolated in-rail range reversal against two native sweeps and one OP."""
    def replace_once(old, new):
        nonlocal text
        if text.count(old) != 1:
            raise ValueError('Unreviewed range recovery template anchor: ' + old.splitlines()[0])
        text = text.replace(old, new, 1)
    replace_once('.nodeset v(voutp)=0.9 v(voutn)=0.9',
                 '.param alb_seed_p=0.9 alb_seed_n=0.9\n.nodeset v(voutp)={alb_seed_p} v(voutn)={alb_seed_n}')
    for branch in ('p','n'):
        anchor = f'let do_{branch} = v(voutp)-v(voutn)\n'
        replace_once(anchor,anchor+f'let vp_{branch} = v(voutp)\nlet vn_{branch} = v(voutn)\n')
    replace_once('let op_vid = v(vid)\n','let op_vid = v(vid)\nlet op_target = v(target)\n')
    locate = """let isolated_count = 0
let isolated_index = -1
let bad_edges = 0 * vector(52)
let bad_count = 0
let k = 0
while k < 52
  if (differential_output[k] >= differential_output[k+1]) | (vid_all[k] >= vid_all[k+1])
    let bad_edges[k] = 1
    let bad_count = bad_count + 1
  end
  let k = k + 1
end
if (fix_cnt = 0) & (bad_count > 0)
  if (bad_count = 1) & ((bad_edges[0] = 1) | (bad_edges[51] = 1))
    let isolated_count = 1
  end
  let k = 1
  while k < 52
    if (bad_count = (bad_edges[k-1] + bad_edges[k])) & (differential_output[k-1] < differential_output[k+1]) & (vid_all[k-1] < vid_all[k+1])
      let isolated_index = k
      let isolated_count = isolated_count + 1
    end
    let k = k + 1
  end
end
let isolated = (isolated_count = 1) & (isolated_index > 0)
let t_fix = 0
"""
    replace_once('let t_fix = 0\n',locate)
    branches = """if isolated
  let li = isolated_index - 1
  let ui = isolated_index + 1
  let t_fix = vset_all[isolated_index]
  let left_t = vset_all[li]
  let right_t = vset_all[ui]
  let step_t = (right_t - left_t) / 2
  let step_r = -step_t
  if li < 26
    let ki = 26 - li
    let left_p = dc2.vp_n[ki]
    let left_n = dc2.vn_n[ki]
  else
    let ki = li - 26
    let left_p = dc1.vp_p[ki]
    let left_n = dc1.vn_p[ki]
  end
  if ui < 26
    let ki = 26 - ui
    let right_p = dc2.vp_n[ki]
    let right_n = dc2.vn_n[ki]
  else
    let ki = ui - 26
    let right_p = dc1.vp_p[ki]
    let right_n = dc1.vn_p[ki]
  end
  set al_t = $&left_t
  set ar_t = $&right_t
  set ad_t = $&step_t
  set ad_r = $&step_r
  set al_p = $&left_p
  set al_n = $&left_n
  set ar_p = $&right_p
  set ar_n = $&right_n
  alterparam alb_seed_p = $al_p
  alterparam alb_seed_n = $al_n
  reset
  dc VSET $al_t $ar_t $ad_t
  let check_vo = v(voutp)-v(voutn)
  let check_vid = v(vid)
  let check_target = v(target)
  set left_plot = $curplot
  wrdata recovery_from_lower.txt v(target) check_vo check_vid
  alterparam alb_seed_p = $ar_p
  alterparam alb_seed_n = $ar_n
  reset
  dc VSET $ar_t $al_t $ad_r
  let check_vo = v(voutp)-v(voutn)
  let check_vid = v(vid)
  let check_target = v(target)
  set right_plot = $curplot
  wrdata recovery_from_upper.txt v(target) check_vo check_vid
  alterparam alb_seed_p = 0.9
  alterparam alb_seed_n = 0.9
  reset
  setplot $stitch_plot
  option gmin=1e-11
end
"""
    replace_once('alter @vset[dc] = $&t_fix\n', branches + 'alter @vset[dc] = $&t_fix\n')
    replace_once('if fix_cnt = 1\n  option gmin=1e-12','if (fix_cnt = 1) | isolated\n  option gmin=1e-12')
    check = """if isolated
  let li = isolated_index - 1
  let ui = isolated_index + 1
  let left_vo = {$left_plot}.check_vo
  let left_vid = {$left_plot}.check_vid
  let right_vo = {$right_plot}.check_vo
  let right_vid = {$right_plot}.check_vid
  let vp = {$fix_op_plot}.op_vo
  let vd = {$fix_op_plot}.op_vid
  let left_target = {$left_plot}.check_target
  let right_target = {$right_plot}.check_target
  let op_t = {$fix_op_plot}.op_target
  let ok = 0
  if (length(left_vo) = 3) & (length(right_vo) = 3)
    let ok = (abs(left_vo[1]-right_vo[1]) <= 1e-6) & (abs(left_vo[1]-vp) <= 1e-6) & (abs(right_vo[1]-vp) <= 1e-6)
    let ok = ok & (abs(left_vid[1]-right_vid[1]) <= 1e-8) & (abs(left_vid[1]-vd) <= 1e-8) & (abs(right_vid[1]-vd) <= 1e-8)
    let ok = ok & (abs(left_vo[0]-differential_output[li]) <= 1e-6) & (abs(left_vid[0]-vid_all[li]) <= 1e-8)
    let ok = ok & (abs(right_vo[0]-differential_output[ui]) <= 1e-6) & (abs(right_vid[0]-vid_all[ui]) <= 1e-8)
    let ok = ok & (abs(left_vid[1]-(85e-6+0.01*(t_fix-left_vo[1]))) <= 1e-11) & (abs(right_vid[1]-(85e-6+0.01*(t_fix-right_vo[1]))) <= 1e-11)
    let ok = ok & (abs(vd-(85e-6+0.01*(t_fix-vp))) <= 1e-11) & (abs(vp) <= 1.8) & (abs(vd) <= 0.01)
    let j = 0
    while j < 3
      let il = li + j
      let ir = ui - j
      let ok = ok & (abs(left_target[j]-vset_all[il]) <= 1.7763568394002505e-15) & (abs(right_target[j]-vset_all[ir]) <= 1.7763568394002505e-15)
      let ok = ok & (abs(left_vo[j]) <= 1.8) & (abs(right_vo[j]) <= 1.8) & (abs(left_vid[j]) <= 0.01) & (abs(right_vid[j]) <= 0.01)
      let ok = ok & (abs(left_vid[j]-(85e-6+0.01*(left_target[j]-left_vo[j]))) <= 1e-11) & (abs(right_vid[j]-(85e-6+0.01*(right_target[j]-right_vo[j]))) <= 1e-11)
      let j = j + 1
    end
    let ok = ok & (abs(op_t-t_fix) <= 1.7763568394002505e-15)
    let ok = ok & (differential_output[li] < vp) & (vp < differential_output[ui]) & (vid_all[li] < vd) & (vd < vid_all[ui])
  end
  if ok
    let differential_output[isolated_index] = vp
    let vid_all[isolated_index] = vd
  end
end
"""
    replace_once('setscale vset_all\n',check+'setscale vset_all\n')
    return text


_ADB33_TERMINALS = 'v(voutp) v(voutn) v(vdd) v(vss)'
_ADB33_IN_RAIL = '(v(voutp) >= v(vss)) & (v(voutp) <= v(vdd)) & (v(voutn) >= v(vss)) & (v(voutn) <= v(vdd))'
_ADB33_RAILS_VALID = '(abs(v(vdd)-1.8) <= 1e-11) & (abs(v(vss)) <= 1e-11)'

def _adb33_fine_seed_strings():
    # A signed leading word and three binary fractions represent voltages on a
    # 2^-64 V grid. Every word for a physical 1.8 V DUT is a six-digit integer
    # or smaller. The remaining rounding is the simulator's .param formatting.
    blocks = []
    for key, node in (('al_p','left_p'), ('al_n','left_n'), ('ar_p','right_p'), ('ar_n','right_n')):
        blocks.append(f"""let bias_part = {node} * 65536
let bias_a = floor(bias_part)
let bias_part = (bias_part-bias_a)*65536
let bias_b = floor(bias_part)
let bias_part = (bias_part-bias_b)*65536
let bias_c = floor(bias_part)
let bias_d = floor((bias_part-bias_c)*65536)
set {key} = "((($&bias_a)+(($&bias_b)+(($&bias_c)+($&bias_d)/65536)/65536)/65536)/65536)"
""")
    return ''.join(blocks)


def _adb33_refinement_trace(direction, factor, slot):
    """One true signed DC continuation, preserving every sampled point and its native scale."""
    lower = direction == 'lower'
    start, stop = ('al', 'ar') if lower else ('ar','al')
    neighbor = 'li' if lower else 'ui'
    sign = '' if lower else '-'
    return f"""let sub_step = {sign}step_t/{factor}
set fine_step = $&sub_step
alterparam alb_seed_p = ${start}_p
alterparam alb_seed_n = ${start}_n
reset
option noopiter=0
dc VSET ${start}_t ${stop}_t $fine_step
option noopiter=1
let fvo = v(voutp)-v(voutn)
let fvid = v(vid)
let ft = v(target)
let fvalid = {_ADB33_IN_RAIL} & {_ADB33_RAILS_VALID} & (abs(fvo) <= 1.8) & (abs(fvid) <= 0.01) & (abs(fvid-(85e-6+0.01*(ft-fvo))) <= 1e-11)
wrdata recovery_fine_{direction}_{factor}.txt ft fvo fvid {_ADB33_TERMINALS}
set fine_plot = $curplot
setplot $stitch_plot
let fvo_obs = {{$fine_plot}}.fvo
let fvid_obs = {{$fine_plot}}.fvid
let ft_obs = {{$fine_plot}}.ft
let valid_obs = {{$fine_plot}}.fvalid
if length(ft_obs) = {2*factor+1}
  let fine_ok = fine_ok & (abs(fvo_obs[0]-differential_output[{neighbor}]) <= 1e-6) & (abs(fvid_obs[0]-vid_all[{neighbor}]) <= 1e-8)
  let m = 0
  while m < {2*factor+1}
    let expected_t = vset_all[{neighbor}] + m*sub_step
    let fine_ok = fine_ok & (abs(ft_obs[m]-expected_t) <= 1.7763568394002505e-15) & valid_obs[m]
    let m = m + 1
  end
  let vo_centers[{slot}] = fvo_obs[{factor}]
  let vid_centers[{slot}] = fvid_obs[{factor}]
else
  let fine_ok = 0
end
"""

def _add_adb33_rail_refinement(text):
    """Transform the already reviewed isolated-point private DC bench."""
    def replace(old, new, count=1):
        nonlocal text
        if text.count(old) != count:
            raise ValueError('Unexpected native rail-refinement anchor: '+old.splitlines()[0])
        text = text.replace(old, new)
    for direction,suffix in (('positive','p'),('negative','n')):
        anchor=f'wrdata {direction}_sweep.txt vset_{suffix} do_{suffix} vid_{suffix}'
        replace(anchor,f'let rail_{suffix} = {_ADB33_IN_RAIL}\nlet rails_ok_{suffix} = {_ADB33_RAILS_VALID}\n'+anchor+' '+_ADB33_TERMINALS)
    for direction in ('lower','upper'):
        anchor='wrdata recovery_from_'+direction+'.txt v(target) check_vo check_vid'
        replace(anchor,anchor+' '+_ADB33_TERMINALS)
    replace('  let check_target = v(target)\n',
            f'  let check_target = v(target)\n  let check_rail = {_ADB33_IN_RAIL}\n  let rails_ok = {_ADB33_RAILS_VALID}\n',2)
    anchor='wrdata recovery_op.txt v(target) op_vo op_vid'
    replace(anchor,f'let op_in_rail = {_ADB33_IN_RAIL}\nlet op_rails_ok = {_ADB33_RAILS_VALID}\n'+anchor+' '+_ADB33_TERMINALS)
    anchor='  let ok = 0\n  if (length(left_vo) = 3)'
    replace(anchor,"""  if isolated_index < 26
    let ki = 26 - isolated_index
    let original_rail = dc2.rail_n[ki]
    let original_rails_ok = dc2.rails_ok_n[ki]
  else
    let ki = isolated_index - 26
    let original_rail = dc1.rail_p[ki]
    let original_rails_ok = dc1.rails_ok_p[ki]
  end
  let lower_rail = {$left_plot}.check_rail
  let upper_rail = {$right_plot}.check_rail
  let lower_rails_ok = {$left_plot}.rails_ok
  let upper_rails_ok = {$right_plot}.rails_ok
  let independently_in_rail = {$fix_op_plot}.op_in_rail
  let independently_rails_ok = {$fix_op_plot}.op_rails_ok
"""+anchor)
    replace('    let ok = (abs(left_vo[1]-right_vo[1])','    let agree = (abs(left_vo[1]-right_vo[1])')
    replace('    let ok = ok & (abs(left_vid[1]-right_vid[1])','    let agree = agree & (abs(left_vid[1]-right_vid[1])')
    replace('    let ok = ok & (abs(left_vo[0]-differential_output[li])','    let ok = (abs(left_vo[0]-differential_output[li])')
    anchor='      let ok = ok & (abs(left_vo[j]) <= 1.8)'
    replace(anchor,'      let ok = ok & lower_rails_ok[j] & upper_rails_ok[j]\n'+anchor)
    anchor='  end\n  if ok\n    let differential_output[isolated_index]'
    start="""    let ok = ok & original_rails_ok & independently_rails_ok & independently_in_rail
    let ok = ok & lower_rail[0] & lower_rail[2] & upper_rail[0] & upper_rail[2]
    if ok
      if agree
        let ok = lower_rail[1] & upper_rail[1]
      else
        let ok = 0
        let right_matches = upper_rail[1] & (abs(right_vo[1]-vp) <= 1e-6) & (abs(right_vid[1]-vd) <= 1e-8)
        let left_matches = lower_rail[1] & (abs(left_vo[1]-vp) <= 1e-6) & (abs(left_vid[1]-vd) <= 1e-8)
        if (original_rail = 0) & (((lower_rail[1] = 0) & right_matches) | ((upper_rail[1] = 0) & left_matches))
          let fine_ok = 1
          let vo_centers = vector(5)
          let vid_centers = vector(5)
          let vo_centers[0] = vp
          let vid_centers[0] = vd
"""
    traces=[_adb33_refinement_trace(direction,factor,slot) for slot,(factor,direction) in
            enumerate(((4,'lower'),(4,'upper'),(8,'lower'),(8,'upper')),start=1)]
    middle=''.join(''.join('          '+line+'\n' for line in trace.splitlines()) for trace in traces)
    end="""          alterparam alb_seed_p = 0.9
          alterparam alb_seed_n = 0.9
          reset
          setplot $stitch_plot
          let ok = fine_ok & ((vecmax(vo_centers)-vecmin(vo_centers)) <= 1e-6) & ((vecmax(vid_centers)-vecmin(vid_centers)) <= 1e-8)
        end
      end
    end
"""
    # ngspice truncates direct $& vector substitutions to six significant digits.
    # Restore the two original measured neighbors for the fine scans only.
    digits = ''.join('          ' + line + '\n' for line in _adb33_fine_seed_strings().splitlines())
    replace(anchor,start+digits+middle+end+anchor)
    return text


def _inject_adb41_noopiter(source: str) -> str:
    """Ensure `noopiter` is present on top-level `.options` for adb41 OP/AC decks.

    Direct Newton-Raphson without `noopiter` can skip dynamic gmin stepping into a
    spurious out-of-rail DC root (`-1080 V` / `-122 mW`) under both Sparse and KLU.
    """
    lines = source.splitlines(keepends=True)
    in_ctrl = False
    patched = 0
    out = []
    for ln in lines:
        low = ln.strip().lower()
        if re.match(r'^\.control\b', low):
            in_ctrl = True
            out.append(ln)
            continue
        if re.match(r'^\.endc\b', low):
            in_ctrl = False
            out.append(ln)
            continue
        if not in_ctrl and re.match(r'^\.options?\b', low):
            if re.search(r'\bnoopiter\b', ln, re.I):
                patched += 1
                out.append(ln)
            else:
                updated = re.sub(
                    r'^(\s*\.options?\s+(?:(?:klu|sparse)\s+)?)',
                    r'\1noopiter ',
                    ln,
                    count=1,
                    flags=re.I,
                )
                patched += 1
                out.append(updated)
            continue
        out.append(ln)
    if patched == 0:
        raise ValueError('Unreviewed native adb41 options structure')
    return ''.join(out)


def _tighten_adb39_thd_reltol(source: str) -> str:
    """Replace `reltol=...` with `reltol=1e-4` in-place on adb39 `tb_thd.spi` `.options`.

    Replaces the existing `reltol=` token rather than appending a second `reltol=`
    (which ngspice ignores), eliminating single-step Sparse + Gear-2 crossover NR
    excursions at `reltol=2e-4`.
    """
    lines = source.splitlines(keepends=True)
    in_ctrl = False
    patched = 0
    out = []
    for ln in lines:
        low = ln.strip().lower()
        if re.match(r'^\.control\b', low):
            in_ctrl = True
            out.append(ln)
            continue
        if re.match(r'^\.endc\b', low):
            in_ctrl = False
            out.append(ln)
            continue
        if not in_ctrl and re.match(r'^\.options?\b', low) and re.search(r'\breltol\s*=', ln, re.I):
            updated = re.sub(r'\breltol\s*=\s*[^\s]+', 'reltol=1e-4', ln, flags=re.I)
            patched += 1
            out.append(updated)
            continue
        out.append(ln)
    if patched == 0:
        raise ValueError('Unreviewed native adb39 tb_thd.spi reltol options structure')
    return ''.join(out)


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
    if task.name.split('-')[1] == 'adb21':
        # Guard 1: detect ngspice silent TRAN_OP / pseudo-transient OP fallback
        # during adb21 bandgap temperature_op sweeps (which caused ~30x-48x false
        # temp-drift spikes when 27 C vbg jumped to a pseudo-transient root).
        # Re-solve with bounded alternate DC OP homotopy / tighter tolerances / KLU,
        # and fail closed if no clean non-TRAN_OP operating point is obtained.
        temp_op = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'temperature_op'),
            None,
        )
        if temp_op is None:
            raise ValueError('Unreviewed native adb21 temperature_op structure')
        with_nodes = [n for n in temp_op.body if isinstance(n, ast.With)]
        if len(with_nodes) != 1:
            raise ValueError('Unreviewed native adb21 temperature_op with-block structure')
        with_body = with_nodes[0].body
        run_insert_at = None
        for idx, stmt in enumerate(with_body):
            if (isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and stmt.targets[0].id == 'run'
                    and '_bounded_ngspice' in ast.unparse(stmt)):
                run_insert_at = idx + 1
                break
        if run_insert_at is None:
            raise ValueError('Unreviewed native adb21 temperature_op ngspice call structure')
        tran_op_guard_stmts = ast.parse(
            "try:\n"
            "    import alb_solver_guards as _alb_sg\n"
            "except ImportError:\n"
            "    from beyonddrc_stage2 import solver_guards as _alb_sg\n"
            "_alb_tran_det = _alb_sg.detect_tran_op_fallback(run.stdout or '')\n"
            "if _alb_tran_det.detected:\n"
            "    _alb_orig_op_src = (folder / 'op.spi').read_text()\n"
            "    _alb_recovered = False\n"
            "    _alb_fail_notes = [f\"initial:{','.join(_alb_tran_det.reasons)}\"]\n"
            "    for _alb_label, _alb_solver, _alb_retry_src in _alb_sg.build_adb21_op_recovery_decks(_alb_orig_op_src):\n"
            "        (folder / 'seed.raw').unlink(missing_ok=True)\n"
            "        (folder / 'op.spi').write_text(_alb_retry_src)\n"
            "        _alb_retry = _bounded_ngspice(['ngspice', '-b', 'op.spi'], cwd=folder, timeout=480,\n"
            "            preferred_solver=_alb_solver)\n"
            "        _alb_retry_out = _alb_retry.stdout or ''\n"
            "        _alb_retry_det = _alb_sg.detect_tran_op_fallback(_alb_retry_out)\n"
            "        if _alb_retry.returncode or not _re.search(r'No\\. of Data Rows\\s*:\\s*1\\b', _alb_retry_out):\n"
            "            _alb_fail_notes.append(f'{_alb_label}:rc={_alb_retry.returncode}')\n"
            "            continue\n"
            "        if _alb_retry_det.detected:\n"
            "            _alb_fail_notes.append(f\"{_alb_label}:{','.join(_alb_retry_det.reasons)}\")\n"
            "            continue\n"
            "        try:\n"
            "            _alb_vref = parse_measures(_alb_retry_out)['vref']\n"
            "        except Exception:\n"
            "            _alb_fail_notes.append(f'{_alb_label}:missing_vref')\n"
            "            continue\n"
            "        if not (math.isfinite(_alb_vref) and _alb_vref > 0.0):\n"
            "            _alb_fail_notes.append(f'{_alb_label}:invalid_vref={_alb_vref}')\n"
            "            continue\n"
            "        if guesses is None and not (folder / 'seed.raw').is_file():\n"
            "            _alb_fail_notes.append(f'{_alb_label}:missing_seed_raw')\n"
            "            continue\n"
            "        run = _alb_retry\n"
            "        _alb_recovered = True\n"
            "        break\n"
            "    if not _alb_recovered:\n"
            "        (folder / 'seed.raw').unlink(missing_ok=True)\n"
            "        raise ValueError(\n"
            "            f\"TRAN_OP fallback detected in adb21 OP at {point} {temp} and recovery exhausted: {'; '.join(_alb_fail_notes)}\"\n"
            "        )\n"
        ).body
        with_body[run_insert_at:run_insert_at] = tran_op_guard_stmts
    if task.name.split('-')[1] == 'adb33':
        scorer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'score')
        point_assignment = next(n for n in scorer.body if isinstance(n, ast.Assign)
                                and any(isinstance(t, ast.Name) and t.id == 'points' for t in n.targets))
        literal = ast.unparse(point_assignment.value)
        point_assignment.value = ast.parse('{name: point for name, point in ('+literal+
            ').items() if name in _alb_selected_names}', mode='eval').body
        if not isinstance(scorer.body[-1], ast.Return):
            raise ValueError('Unreviewed native CMFB score return structure')
        scorer.body[-1].value = ast.parse("{'totals': totals, 'missing': missing, 'results': results}", mode='eval').body
    if task.name.split('-')[1] in ('adb36', 'adb37', 'adb50'):
        runner = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'run_case')
        cleanups = [node for node in ast.walk(runner) if isinstance(node, ast.Try) and node.finalbody]
        if len(cleanups) != 1:
            raise ValueError('Unreviewed native case cleanup structure')
        # Only the final deletion is disabled; initial/fallback stale-file
        # cleanup remains intact. Each case receives a new private directory.
        cleanup = cleanups[0]
        cleanup.finalbody = [node for node in cleanup.finalbody if not isinstance(node, ast.For)] or [ast.Pass()]
    if task.name.split('-')[1] == 'adb36':
        # ngspice-47 lowercases `.control` redirection targets (`listing r > <path>`).
        # Rewrite the absolute path `{flat}` to relative `{flat.name}` (`dut.runnable.cir`)
        # since `run_ngspice` executes with `cwd=folder` (`flat.parent`), preventing
        # uppercase parent directories (e.g. `TT@1.8V@27C` / `TT`) from failing expansion.
        expander = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'expanded_source'), None)
        if expander is None:
            raise ValueError('Unreviewed native adb36 expanded_source structure')
        patched_listing = 0
        for node in ast.walk(expander):
            if isinstance(node, ast.JoinedStr):
                for idx, val in enumerate(node.values):
                    if (isinstance(val, ast.FormattedValue)
                            and isinstance(val.value, ast.Name) and val.value.id == 'flat'
                            and idx > 0 and isinstance(node.values[idx - 1], ast.Constant)
                            and isinstance(node.values[idx - 1].value, str)
                            and 'listing r >' in node.values[idx - 1].value):
                        val.value = ast.Attribute(
                            value=ast.Name(id='flat', ctx=ast.Load()), attr='name', ctx=ast.Load(),
                        )
                        patched_listing += 1
        if patched_listing != 1:
            raise ValueError('Unreviewed native adb36 listing redirection structure')
        # ngspice Sparse dynamic gmin stepping on adb36's 181-point independent DC
        # sweep can occasionally land on a spurious non-physical BSIM root strictly
        # outside the [0, VDD] supply rails (e.g. voutp=1.88V, voutn=-0.71V).
        # Retry only such out-of-rail points with source stepping (`gminsteps=0`)
        # without using any acceptance threshold or touching in-rail points.
        dc_sweep = next(
            (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'independent_dc_sweep'),
            None,
        )
        if dc_sweep is None:
            raise ValueError('Unreviewed native adb36 independent_dc_sweep structure')
        solve_fn = next(
            (n for n in dc_sweep.body if isinstance(n, ast.FunctionDef) and n.name == 'solve'),
            None,
        )
        if solve_fn is None:
            raise ValueError('Unreviewed native adb36 independent_dc_sweep solve structure')
        try_nodes = [n for n in solve_fn.body if isinstance(n, ast.Try)]
        if len(try_nodes) != 1:
            raise ValueError('Unreviewed native adb36 independent_dc_sweep try structure')
        try_body = try_nodes[0].body
        insert_at = None
        for idx, stmt in enumerate(try_body):
            if (isinstance(stmt, ast.If) and 'non-finite independent DC solve' in ast.unparse(stmt)):
                insert_at = idx + 1
                break
        if insert_at is None:
            raise ValueError('Unreviewed native adb36 independent_dc_sweep finite-check structure')
        retry_stmts = ast.parse(
            "_alb_vdd_lines = [line.strip() for line in point_source.splitlines() if re.match(r'(?i)^\\s*vdd\\b', line)]\n"
            "if len(_alb_vdd_lines) != 1:\n"
            "    raise ValueError('Missing or ambiguous VDD supply in adb36 DC deck')\n"
            "_alb_vdd_line_m = re.fullmatch(r'(?i)VDD\\s+vdd\\s+vss\\s+(?:DC\\s+)?(\\S+)(?:\\s+AC\\s+\\S+)?', _alb_vdd_lines[0])\n"
            "if not _alb_vdd_line_m:\n"
            "    raise ValueError(f'Invalid VDD supply syntax in adb36 DC deck: {_alb_vdd_lines[0]}')\n"
            "_alb_vdd_tok = re.fullmatch(r'(?i)([+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:e[+-]?\\d+)?)(meg|[tgkmunpf])?v?', _alb_vdd_line_m.group(1))\n"
            "if not _alb_vdd_tok:\n"
            "    raise ValueError(f'Invalid VDD supply token in adb36 DC deck: {_alb_vdd_line_m.group(1)}')\n"
            "_alb_vdd_scale = {'t': 1e12, 'g': 1e9, 'meg': 1e6, 'k': 1e3, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15}.get((_alb_vdd_tok.group(2) or '').lower(), 1.0)\n"
            "_alb_vdd = float(_alb_vdd_tok.group(1)) * _alb_vdd_scale\n"
            "if not math.isfinite(_alb_vdd) or _alb_vdd <= 0.0:\n"
            "    raise ValueError(f'Non-positive or non-finite VDD supply in adb36 DC deck: {_alb_vdd_line_m.group(1)}')\n"
            "if not (-0.01 <= vp <= _alb_vdd + 0.01 and -0.01 <= vn <= _alb_vdd + 0.01):\n"
            "    _alb_retry_src = re.sub(r'(?m)^\\.op\\s*$', '.options gminsteps=0\\n.op', point_source, count=1)\n"
            "    deck.write_text(_alb_retry_src)\n"
            "    raw.unlink(missing_ok=True)\n"
            "    with log.open('w') as stream:\n"
            "        proc = run_ngspice(['ngspice', '-b', '-r', str(raw), str(deck)], cwd=point_work,\n"
            "            preferred_solver='sparse', text=True,\n"
            "            stdout=stream, stderr=subprocess.STDOUT, env=environment, check=False, timeout=180)\n"
            "    if proc.returncode or not raw.is_file():\n"
            "        raise ValueError(f'independent DC source-step retry failed at command {command:g}')\n"
            "    op = plot(parse_raw(raw), 'Operating Point')\n"
            "    vp, vn = op.vector('v(voutp)')[0].real, op.vector('v(voutn)')[0].real\n"
            "    if not all(math.isfinite(x) for x in (vp, vn)):\n"
            "        raise ValueError(f'non-finite independent DC source-step retry at command {command:g}')\n"
        ).body
        try_body[insert_at:insert_at] = retry_stmts
        # Guard 2: detect isolated in-rail multi-root common-mode branch jumps
        # across the 181-point independent DC sweep and cross-check each jumped
        # point under both sparse(gminsteps=0) and tight(gminsteps=0). Recover
        # only when both solvers agree tightly on the continuous neighbor branch;
        # preserve confirmed real circuit defects and fail closed on contested roots.
        pool_insert_at = None
        for idx, stmt in enumerate(dc_sweep.body):
            if isinstance(stmt, ast.With) and 'pool.map(solve, range(count))' in ast.unparse(stmt):
                pool_insert_at = idx + 1
                break
        if pool_insert_at is None:
            raise ValueError('Unreviewed native adb36 independent_dc_sweep pool structure')
        branch_guard_stmts = ast.parse(
            "try:\n"
            "    import alb_solver_guards as _alb_sg\n"
            "except ImportError:\n"
            "    from beyonddrc_stage2 import solver_guards as _alb_sg\n"
            "_alb_sweep_vdd = _alb_sg.parse_vdd_supply(source)\n"
            "_alb_jumps = _alb_sg.detect_dc_branch_jumps(records, vdd=_alb_sweep_vdd, check_diff_reversal=False)\n"
            "if 0 < len(_alb_jumps) <= 4:\n"
            "    _alb_recovery_report = []\n"
            "    for _alb_anom in _alb_jumps:\n"
            "        _alb_j = _alb_anom['index']\n"
            "        _alb_cmd = float(records[_alb_j]['command_v'])\n"
            "        _alb_pt_src = re.sub(r'(?m)^VERR err0 vss .*$', f'VERR err0 vss {_alb_cmd:.12g}', source)\n"
            "        _alb_pt_src = re.sub(r'(?m)^\\.dc VERR .*$', '.op', _alb_pt_src)\n"
            "        _alb_pt_src = _alb_pt_src.replace('.options klu', '.options sparse')\n"
            "        _alb_hints = f'.nodeset v(voutp)={0.9 + _alb_cmd / 2:.12g} v(voutn)={0.9 - _alb_cmd / 2:.12g} v(vinp)=0.9 v(vinn)=0.9'\n"
            "        _alb_pt_src = re.sub(r'(?m)^(\\.temp .*)$', lambda m: m[1] + '\\n' + _alb_hints, _alb_pt_src)\n"
            "        _alb_gmin0_src = _alb_sg.inject_gminsteps_zero(_alb_pt_src)\n"
            "        _alb_tight_gmin0_src = _alb_sg.inject_tight_tolerances(_alb_gmin0_src)\n"
            "        _alb_candidates = {}\n"
            "        for _alb_tag, _alb_cand_src in (('sparse_gmin0', _alb_gmin0_src), ('tight_gmin0', _alb_tight_gmin0_src)):\n"
            "            _alb_cwork = work / f'dc-{index:03d}-{_alb_j:03d}-{_alb_tag}'\n"
            "            _alb_cwork.mkdir(parents=True, exist_ok=True)\n"
            "            _alb_cdeck = _alb_cwork / f'{index:03d}_swing_op_{_alb_j:03d}_{_alb_tag}.spi'\n"
            "            _alb_craw, _alb_clog = _alb_cdeck.with_suffix('.raw'), _alb_cdeck.with_suffix('.log')\n"
            "            _alb_cdeck.write_text(_alb_cand_src)\n"
            "            try:\n"
            "                with _alb_clog.open('w') as _alb_stream:\n"
            "                    _alb_proc = run_ngspice(['ngspice', '-b', '-r', str(_alb_craw), str(_alb_cdeck)],\n"
            "                        cwd=_alb_cwork, preferred_solver='sparse', text=True,\n"
            "                        stdout=_alb_stream, stderr=subprocess.STDOUT, env=environment, check=False, timeout=180)\n"
            "                _alb_log_txt = _alb_clog.read_text(errors='replace') if _alb_clog.is_file() else ''\n"
            "                _alb_tran = _alb_sg.detect_tran_op_fallback(_alb_log_txt)\n"
            "                if _alb_proc.returncode or not _alb_craw.is_file():\n"
            "                    _alb_candidates[_alb_tag] = {'ok': False, 'returncode': _alb_proc.returncode, 'tran_op': _alb_tran.detected}\n"
            "                else:\n"
            "                    _alb_op = plot(parse_raw(_alb_craw), 'Operating Point')\n"
            "                    _alb_vp = _alb_op.vector('v(voutp)')[0].real\n"
            "                    _alb_vn = _alb_op.vector('v(voutn)')[0].real\n"
            "                    _alb_candidates[_alb_tag] = {\n"
            "                        'ok': all(math.isfinite(x) for x in (_alb_vp, _alb_vn)),\n"
            "                        'voutp_v': _alb_vp, 'voutn_v': _alb_vn,\n"
            "                        'returncode': _alb_proc.returncode, 'tran_op': _alb_tran.detected,\n"
            "                    }\n"
            "            finally:\n"
            "                for _alb_item in (_alb_cdeck, _alb_craw, _alb_clog):\n"
            "                    if _alb_item.is_file():\n"
            "                        (evidence / _alb_item.name).write_bytes(_alb_item.read_bytes())\n"
            "                        _alb_item.unlink()\n"
            "        _alb_decision = _alb_sg.evaluate_dc_point_recovery(\n"
            "            records[_alb_j], _alb_candidates['sparse_gmin0'], _alb_candidates['tight_gmin0'],\n"
            "            neighbor_cm_mid=_alb_anom['neighbor_cm_mid'],\n"
            "            neighbor_cm_span=_alb_anom['neighbor_cm_span'],\n"
            "            vdd=_alb_sweep_vdd,\n"
            "        )\n"
            "        _alb_recovery_report.append({\n"
            "            'point': _alb_j, 'command_v': _alb_cmd, 'anomaly': _alb_anom,\n"
            "            'candidates': _alb_candidates, 'decision': _alb_decision,\n"
            "        })\n"
            "        if _alb_decision['status'] == 'recovered':\n"
            "            _alb_prev = dict(records[_alb_j])\n"
            "            records[_alb_j] = {\n"
            "                **records[_alb_j],\n"
            "                'voutp_v': _alb_decision['voutp_v'], 'voutn_v': _alb_decision['voutn_v'],\n"
            "                'raw_before_recovery': {'voutp_v': _alb_prev['voutp_v'], 'voutn_v': _alb_prev['voutn_v']},\n"
            "                'branch_jump_recovered': True,\n"
            "            }\n"
            "            (evidence / f'point-{_alb_j:03d}.json').write_text(json.dumps(records[_alb_j], indent=2) + '\\n')\n"
            "        elif _alb_decision['status'] == 'contested_fail_closed':\n"
            "            (evidence / 'branch-jump-recovery.json').write_text(json.dumps(_alb_recovery_report, indent=2) + '\\n')\n"
            "            raise ValueError(\n"
            "                f\"Contested multi-root DC branch jump at point {_alb_j} (command={_alb_cmd:g}V): {_alb_decision['reason']}\"\n"
            "            )\n"
            "    (evidence / 'branch-jump-recovery.json').write_text(json.dumps(_alb_recovery_report, indent=2) + '\\n')\n"
        ).body
        dc_sweep.body[pool_insert_at:pool_insert_at] = branch_guard_stmts
    if task.name.split('-')[1] == 'adb39':
        # adb39's `run_thd_group` synthesizes its own `.control` block (dropping
        # tb_thd.spi's `.control`) and runs via `run_spice` with an inline init
        # string lacking `numdgt`. Inject `set numdgt=14` directly into `ctrl`
        # so the 400u endpoint prints as 4.0000000000000e-04 instead of 1-ULP-short
        # 3.99999999999999965e-04 (`times[-1] < 4e-4`), which drops `fundamental_v`.
        thd_group = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'run_thd_group'), None)
        if thd_group is None:
            raise ValueError('Unreviewed native adb39 run_thd_group structure')
        patched_ctrl = 0
        for stmt in thd_group.body:
            if (isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and stmt.targets[0].id == 'ctrl'
                    and isinstance(stmt.value, ast.List)):
                stmt.value.elts.append(ast.Constant(value='set numdgt=14'))
                patched_ctrl += 1
        if patched_ctrl != 1:
            raise ValueError('Unreviewed native adb39 run_thd_group ctrl structure')
    # Some drivers build their decks in Python (adb25 corner sessions). Patch
    # literal deck settings too, under the same whole-source SHA256 guard.
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if task.name.split('-')[1] == 'adb39' and node.value == 'set numdgt=14':
                continue
            node.value = re.sub(r'\bset numdgt\s*=\s*\d+', 'set numdgt=17', node.value)
    patched = ast.unparse(ast.fix_missing_locations(tree)) + '\n'
    ast.parse(patched)
    driver.write_text(patched)
    py_compile.compile(str(driver), doraise=True)
    runtime = Path(__file__).with_name('native_adapter_runtime.py')
    shutil.copyfile(runtime, driver.with_name('alb_native_runtime.py'))
    shutil.copyfile(Path(amplifiers.__file__), driver.with_name('alb_native_amplifiers.py'))
    shutil.copyfile(Path(sweeps.__file__), driver.with_name('alb_native_sweeps.py'))
    shutil.copyfile(Path(sampled.__file__), driver.with_name('alb_native_sampled.py'))
    shutil.copyfile(Path(cases.__file__), driver.with_name('alb_native_cases.py'))
    shutil.copyfile(Path(loads.__file__), driver.with_name('alb_native_loads.py'))
    shutil.copyfile(Path(__file__).with_name('native_adapter_additional.py'), driver.with_name('alb_native_additional.py'))
    shutil.copyfile(Path(__file__).with_name('solver_guards.py'), driver.with_name('alb_solver_guards.py'))
    driver.with_name('alb_native_plan.json').write_text(json.dumps(plan, indent=2, allow_nan=False) + '\n')
    # Extend precision before native measures and wrdata, never parse rounded CTRF.
    # Preserve adb33 tb_cmrr_psrr.spi's explicit `set numdgt=14`: ngspice decade
    # frequencies (10**k) print as 9.99999999999999818e+03 at numdgt=17, breaking
    # adb33's exact `{1000, 10000, 100000, 1000000}` grid check.
    # For adb39 (tb_thd.spi and run_thd_group), use `set numdgt=14` so the final
    # transient timestamp 400u prints as 4.0000000000000e-04 instead of 1-ULP-short
    # 3.99999999999999965e-04, which breaks `times[-1] >= 4e-4` in harmonic_fit.
    slug = task.name.split('-')[1]
    for deck in driver.parent.glob('*.spi'):
        if slug == 'adb33' and deck.name == 'tb_cmrr_psrr.spi':
            continue
        deck_numdgt = 14 if (slug == 'adb39' and deck.name == 'tb_thd.spi') else 17
        text = deck.read_text()
        if slug == 'adb41' and deck.name in ('tb_op_ac.spi', 'tb_cmrr.spi', 'tb_psrr.spi'):
            text = _inject_adb41_noopiter(text)
        if slug == 'adb39' and deck.name == 'tb_thd.spi':
            text = _tighten_adb39_thd_reltol(text)
        if slug == 'adb33' and deck.name == 'tb_ranges.spi':
            # Architecture-PM-approved tangent linear servo + center-outward two-way DC sweep
            # + single-point out-of-rail spurious-root real ngspice `op` recovery for adb33 tb_ranges.spi:
            # 1) Replaces ±300 uV tanh saturation with its exact small-signal tangent
            #    `0.01 * (v(target) - (v(voutp) - v(voutn)))`.
            # 2) Adds `noopiter` and `.nodeset v(voutp)=0.9 v(voutn)=0.9` to avoid direct-Newton
            #    voltage blowup inside `sky130_fd_pr__res_xhigh_po_0p35.brbody_1` (`sqrt(-1e6)`).
            # 3) Splits `dc VSET -1.30 1.30 0.05` into two mathematically identical center-outward
            #    sweeps from `target = 0` (`0 -> +1.30` and `0 -> -1.30`), stitched into the exact
            #    ascending 53-point [-1.30, +1.30] `transfer.txt` grid.
            # 4) Runs one unconditional top-level `op` slot: when `fix_cnt == 0` (normal runs and
            #    EM `0-TT-capture`), `gmin` stays untouched at default `1e-12` and zero points are
            #    modified; ONLY when exactly one isolated servo-unlocked spurious root (`|vo| > 1.8V`
            #    or `|vid| > 10 mV`, `fix_cnt == 1`) occurs, re-solves that exact point with real
            #    ngspice `op` (`gmin=1e-11`, restored to `1e-12` immediately after). Multi-point
            #    anomalies (`fix_cnt >= 2`) remain untouched and fail closed.
            # The isolated in-rail extension below additionally requires both neighbour
            # branches and an independent operating point to agree on the same root.
            # 5) Emits `output_range_min_v`/`output_range_max_v` ONLY when the corresponding -3 dB
            #    crossing exists, otherwise emitting native `Error: measure ... out of interval`.
            old_opt = '.options klu itl2=180 filetype=ascii reltol=2e-4 abstol=1e-12 vntol=1e-10'
            new_opt = '.options klu noopiter itl2=180 filetype=ascii reltol=1e-6 abstol=1e-14 vntol=1e-12'
            if text.count(old_opt) != 1:
                raise ValueError('Unreviewed native adb33 tb_ranges.spi options structure')
            text = text.replace(old_opt, new_opt, 1)
            old_evid = 'EVID vid vss value={85u+300u*tanh((v(target)-(v(voutp)-v(voutn)))/0.03)}'
            new_evid = 'EVID vid vss value={85u+0.01*(v(target)-(v(voutp)-v(voutn)))}'
            if text.count(old_evid) != 1:
                raise ValueError('Unreviewed native adb33 tb_ranges.spi EVID structure')
            text = text.replace(old_evid, new_evid, 1)
            old_cln = 'CLN voutn vss {cl}\n'
            new_cln = 'CLN voutn vss {cl}\n.nodeset v(voutp)=0.9 v(voutn)=0.9\n'
            if text.count(old_cln) != 1:
                raise ValueError('Unreviewed native adb33 tb_ranges.spi load structure')
            text = text.replace(old_cln, new_cln, 1)
            old_ctrl = (
                'dc VSET -1.30 1.30 0.05\n'
                'let differential_output = v(voutp)-v(voutn)\n'
                'let local_gain = deriv(differential_output)/deriv(v(vid))\n'
                'let local_gain_db = db(max(local_gain, 1e-12))\n'
                'meas dc open_loop_gain_peak_db max local_gain_db\n'
                'let gain_3db_db = open_loop_gain_peak_db-3\n'
                'meas dc output_range_min_v find differential_output when local_gain_db=$&gain_3db_db rise=1\n'
                'meas dc output_range_max_v find differential_output when local_gain_db=$&gain_3db_db fall=1\n'
                'print open_loop_gain_peak_db gain_3db_db output_range_min_v output_range_max_v\n'
                'set wr_singlescale\n'
                'wrdata transfer.txt differential_output local_gain_db v(vid)'
            )
            new_ctrl = (
                'dc VSET 0 1.30 0.05\n'
                'let do_p = v(voutp)-v(voutn)\n'
                'let vid_p = v(vid)\n'
                'let vset_p = v(target)\n'
                'set wr_singlescale\n'
                'wrdata positive_sweep.txt vset_p do_p vid_p\n'
                'dc VSET 0 -1.30 -0.05\n'
                'let do_n = v(voutp)-v(voutn)\n'
                'let vid_n = v(vid)\n'
                'let vset_n = v(target)\n'
                'wrdata negative_sweep.txt vset_n do_n vid_n\n'
                'setplot new\n'
                'set stitch_plot = $curplot\n'
                'let vset_all = vector(53)\n'
                'let differential_output = vector(53)\n'
                'let vid_all = vector(53)\n'
                'let k = 0\n'
                'while k < 26\n'
                '  let idx = 26 - k\n'
                '  let vset_all[k] = dc2.vset_n[idx]\n'
                '  let differential_output[k] = dc2.do_n[idx]\n'
                '  let vid_all[k] = dc2.vid_n[idx]\n'
                '  let k = k + 1\n'
                'end\n'
                'let k = 0\n'
                'while k < 27\n'
                '  let dst = 26 + k\n'
                '  let vset_all[dst] = dc1.vset_p[k]\n'
                '  let differential_output[dst] = dc1.do_p[k]\n'
                '  let vid_all[dst] = dc1.vid_p[k]\n'
                '  let k = k + 1\n'
                'end\n'
                'let fix_idx = -1\n'
                'let fix_cnt = 0\n'
                'let k = 0\n'
                'while k < 53\n'
                '  if (abs(differential_output[k]) > 1.8) | (abs(vid_all[k]) > 0.01)\n'
                '    let fix_idx = k\n'
                '    let fix_cnt = fix_cnt + 1\n'
                '  end\n'
                '  let k = k + 1\n'
                'end\n'
                'let t_fix = 0\n'
                'if fix_cnt = 1\n'
                '  let t_fix = vset_all[fix_idx]\n'
                '  option gmin=1e-11\n'
                'end\n'
                'alter @vset[dc] = $&t_fix\n'
                'op\n'
                'set fix_op_plot = $curplot\n'
                'let op_vo = v(voutp)-v(voutn)\n'
                'let op_vid = v(vid)\n'
                'wrdata recovery_op.txt v(target) op_vo op_vid\n'
                'setplot $stitch_plot\n'
                'if fix_cnt = 1\n'
                '  option gmin=1e-12\n'
                'end\n'
                'if fix_cnt = 1\n'
                '  let differential_output[fix_idx] = {$fix_op_plot}.op_vo\n'
                '  let vid_all[fix_idx] = {$fix_op_plot}.op_vid\n'
                'end\n'
                'setscale vset_all\n'
                'let local_gain = deriv(differential_output)/deriv(vid_all)\n'
                'let local_gain_db = db(max(local_gain, 1e-12))\n'
                'let open_loop_gain_peak_db = vecmax(local_gain_db)\n'
                'let gain_3db_db = open_loop_gain_peak_db-3\n'
                'let output_range_min_v = 0\n'
                'let output_range_max_v = 0\n'
                'let found_min = 0\n'
                'let found_max = 0\n'
                'let k = 0\n'
                'while k < 52\n'
                '  let y0 = local_gain_db[k] - gain_3db_db\n'
                '  let y1 = local_gain_db[k+1] - gain_3db_db\n'
                '  if (y0 < 0) & (y1 >= 0) & (found_min = 0)\n'
                '    let output_range_min_v = differential_output[k] + (differential_output[k+1]-differential_output[k])*(-y0)/(y1-y0)\n'
                '    let found_min = 1\n'
                '  end\n'
                '  if (y0 >= 0) & (y1 < 0)\n'
                '    let output_range_max_v = differential_output[k] + (differential_output[k+1]-differential_output[k])*(-y0)/(y1-y0)\n'
                '    let found_max = 1\n'
                '  end\n'
                '  let k = k + 1\n'
                'end\n'
                'print open_loop_gain_peak_db gain_3db_db\n'
                'if found_min = 1\n'
                '  print output_range_min_v\n'
                'else\n'
                '  echo "Error: measure output_range_min_v find(AT) : out of interval"\n'
                'end\n'
                'if found_max = 1\n'
                '  print output_range_max_v\n'
                'else\n'
                '  echo "Error: measure output_range_max_v find(AT) : out of interval"\n'
                'end\n'
                'set wr_singlescale\n'
                'wrdata transfer.txt differential_output local_gain_db vid_all'
            )
            if text.count(old_ctrl) != 1:
                raise ValueError('Unreviewed native adb33 tb_ranges.spi DC sweep control structure')
            text = text.replace(old_ctrl, new_ctrl, 1)
            text = _add_adb33_isolated_range_check(text)
            text = _add_adb33_rail_refinement(text)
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
                    if name=='spice_runner.py' and task.name.split('-')[1]=='adb31':continue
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
