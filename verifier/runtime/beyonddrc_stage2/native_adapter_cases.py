"""Explicit case-group adapters for native raw-vector OTA benches."""
from pathlib import Path
import os
import re

RECIPES = ('adb33', 'adb36', 'adb37', 'adb50')


ANALYSES = frozenset({'op', 'dc', 'ac', 'tran', 'noise', 'pz', 'sens', 'disto', 'tf', 'sp'})
SPARSE_ANALYSES = frozenset({'noise', 'pz', 'sens', 'disto', 'tf', 'sp'})


def analysis_commands(source):
    """Read dot analyses and control commands, excluding title/device comments."""
    control = False
    result = []
    for line in source.splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith(('*', '$', ';')):
            continue
        for part in line.split(';'):
            token = part.strip().split()[0].lower() if part.strip() else ''
            if token == '.control': control = True
            elif token == '.endc': control = False
            elif token.startswith('.') and token[1:] in ANALYSES:
                result.append(token[1:])
            elif control and token in ANALYSES:
                result.append(token)
    return tuple(result)


def has_noise_analysis(source):
    """Ignore title/comments; inspect both dot cards and control commands."""
    return 'noise' in analysis_commands(source)


# Frozen task-specific compatibility routes asserted by scripts/tasks/test_spice_runner.py;
# adb31 has an explicit Sparse-only transient executor, and adb03/adb04 hang in KLU
# transient before falling back (`doAnalyses: TRAN: Timestep too small`).
# Note: adb33 pins ONLY its OP/DC/AC benches (`loop`, `ranges`, `cmrr_psrr`) to Sparse in
# sim_runtime.resolve_pinned_solver so its heavy 70ps transient benches (`cmfb_recovery`,
# `reset`) stay fast on KLU and do not time out on large RCX layouts.
SPARSE_ONLY_TASKS = frozenset({'adb02', 'adb03', 'adb04', 'adb21', 'adb31'})


def native_allows_klu(source, task_id=''):
    """Default native route; validated task/bench Sparse policies take priority."""
    slug = next((part for part in task_id.split('-') if part.startswith('adb')), task_id)
    settings = [line for line in source.splitlines()[1:] if re.match(r'^\s*\.?options?\s', line, re.I)]
    return (slug not in SPARSE_ONLY_TASKS and not SPARSE_ANALYSES.intersection(analysis_commands(source))
            and not any(re.search(r'\bsparse\b', line, re.I) for line in settings))


def simulation_init(source, *, solver=None, task_id=""):
    """Unsupported KLU analyses lock Sparse; native runners retain error fallback."""
    selected = 'klu' if native_allows_klu(source, task_id) and solver != 'sparse' else 'sparse'
    return ('set ngbehavior=hsa\nset skywaterpdk\nset ng_nomodcheck\nset num_threads=1\n'
            'set numdgt=17\noption noinit\noption '+selected+'\n')


def case_init(native, benches, group, case=None):
    path = (case or {}).get('bench') or native.get('GROUP_BENCHES', {}).get(group) or native.get('BENCHES', {}).get(group)
    # Unknown/generated decks must keep the compatible solver until the native
    # runner inspects their actual emitted source.
    if path is None or not (benches/Path(path)).is_file():
        return simulation_init('* unknown native deck', solver='sparse')
    return simulation_init((benches/Path(path)).read_text())


def bindings(slug, spec):
    metric = spec.metric
    if slug == 'adb33':
        return cmfb_bindings(spec)
    if slug == 'adb37':
        return nested_miller_bindings(spec)
    if metric == 'complete_signoff':
        return {'bindings': [], 'measurement_setting': {'native_expected_runs': spec.lower,
            'reason': 'Frozen L1 full-matrix execution-count gate; retained, not fabricated for selected L2 anchors'}}
    aliases = {'pvt_phase_margin': ('phase_margin_deg', 1), 'pvt_power': ('power_w', 1e3),
               'pvt_output_bias': ('output_common_mode_error_v', 1e3),
               'pvt_input_noise': ('input_noise_vrms', 1e6),
               'closed_loop_range': ('closed_loop_range_vpp', 1),
               'tracking_error_v': ('closed_loop_tracking_error_v_max', 1)}
    field, scale = aliases.get(metric, (metric, 1))
    pvt = 'pvt' if slug == 'adb36' else 'op_ac'
    swing = 'swing' if slug == 'adb36' else 'range'
    cpn = 'cmrr_psrr_noise' if slug == 'adb36' else 'cmrr_psrr'
    groups = {pvt: ('dc_gain_db', 'ugb_hz', 'phase_margin_deg', 'output_common_mode_error_v',
                    'power_w', 'vos_diff_v', 'obe_1mhz_db'),
              swing: ('closed_loop_range_vpp', 'closed_loop_tracking_error_v_max'),
              cpn: ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1khz_db', 'cmrr_rsig_1mhz_db',
                    'psrr_1khz_db', 'psrr_1mhz_db'),
              'cm_recovery': ('cm_recovery_time_s', 'cm_recovery_final_error_v'),
              'settling': ('settling_time_s', 'settling_static_error_v', 'settling_error_fraction', 'slew_asym_ratio')}
    if slug == 'adb36':
        groups['cmrr_psrr_noise'] += ('input_noise_vrms',)
    else:
        groups['noise'] = ('input_noise_vrms',)
    for group, fields in groups.items():
        if field not in fields:
            continue
        fields_to_read = [field]
        if slug == 'adb50' and group == 'settling':
            fields_to_read = {'settling_time_s': ['settling_rise_time_s', 'settling_fall_time_s'],
                              'settling_static_error_v': ['rise_static_error_v', 'fall_static_error_v'],
                              'settling_error_fraction': ['settling_static_error_fraction']}.get(field, [field])
        return {'bindings': [[group, name] for name in fields_to_read], 'scale': scale,
                'native_group': group, 'nominal_only': group != pvt}
    raise ValueError('Unreviewed case-group binding: '+slug+':'+spec.key)


def run(native, corners, plan):
    slug = plan['task_id'].split('-')[1]
    if slug == 'adb33':
        return cmfb(native, corners)
    if slug == 'adb37':
        return nested_miller(native, corners)
    result = {}
    cases = native['build_cases']()
    benches = Path(native['HERE'])
    if (benches/'benches').is_dir():
        benches /= 'benches'
    index = 0
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        groups = ['pvt' if slug == 'adb36' else 'op_ac']
        if point == native['NOMINAL']:
            groups += ['swing', 'settling', 'cm_recovery', 'cmrr_psrr_noise'] if slug == 'adb36' else [
                'settling', 'noise', 'cmrr_psrr', 'range']
        row = {}
        for group in groups:
            matching = [case for case in cases if case['group'] == group and native['point_key'](case) == point]
            if len(matching) != 1:
                raise ValueError('Ambiguous native case-group observation')
            folder = Path(native['OUTPUT'])/'native-cases'/f'{index:03d}-{group}'
            folder.mkdir(parents=True, exist_ok=False)
            (folder/'.spiceinit').write_text(case_init(native, benches, group, matching[0]))
            environment = {**os.environ, 'SPICE_USERINIT_DIR': str(folder), 'OMP_NUM_THREADS': '1',
                           'OPENBLAS_NUM_THREADS': '1', 'MKL_NUM_THREADS': '1'}
            if slug == 'adb50' and group == 'cmrr_psrr':
                if str(native['MODEL']) != native['CANONICAL_MODEL']:
                    raise ValueError('Native rejection solver binds the canonical model path')
                observed = {**matching[0], **native['rejection_metrics'](folder, Path(native['DESIGN']))}
                error = None
            else:
                observed, error = native['run_case'](index, matching[0], Path(native['DESIGN']),
                    Path(native['MODEL']), benches, folder, environment)
            if error:
                raise ValueError('Native case failed: '+str(error))
            if native['point_key'](observed) != point or observed['group'] != group:
                raise ValueError('Native case response identity mismatch')
            row[group] = observed
            index += 1
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def nested_miller_bindings(spec):
    field = spec.metric
    if field == 'closed_loop_tracking_error_v':
        return {'bindings': [], 'measurement_setting': {'value_si': .02,
            'reason': 'Native tracking band defining the contiguous output-range measurement'}}
    if field == 'input_bias_current_a':
        return {'bindings': [['input_bias', f'input_bias_{port}_a'] for port in ('vinp', 'vinn')]}
    if field == 'slew_rate_v_per_us':
        return {'bindings': [['slew', f'slew_{edge}_v_per_us'] for edge in ('rise', 'fall')]}
    if field == 'closed_loop_output_range_vpp':
        field = 'closed_loop_range_vpp'
    groups = {'pvt': ('dc_gain_db', 'ugb_hz', 'phase_margin_deg', 'drive_fom_khz_pf_per_uw',
                      'output_common_mode_error_v', 'power_w'),
              'swing': ('closed_loop_range_vpp',),
              'settling': ('settling_time_s', 'settling_error_fraction'),
              'slew': ('slew_rise_v_per_us', 'slew_fall_v_per_us', 'slew_asym_ratio'),
              'cpn': ('cmrr_1khz_db', 'cmrr_100khz_db', 'cmrr_rsig_100khz_db',
                      'psrr_1khz_db', 'psrr_100khz_db', 'input_noise_vrms')}
    for group, fields in groups.items():
        if field in fields:
            rule = {'bindings': [[group, field]]}
            if group == 'cpn':
                rule['native_scope_axis'] = 'REPRESENTATIVE_POINTS'
            return rule
    raise ValueError('Unreviewed nested-Miller observation: '+spec.key)


def nested_miller(native, corners):
    result = {}
    benches = Path(native['HERE'])
    if (benches/'benches').is_dir():
        benches /= 'benches'
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        row = {}
        for index, group in enumerate(native['GROUPS']):
            with native['tempfile'].TemporaryDirectory(prefix='alb-nmc-'+group+'-') as directory:
                folder = Path(directory)
                (folder/'.spiceinit').write_text(case_init(native, benches, group))
                observed, error = native['run_case']((group, point), index, Path(native['DESIGN']), Path(native['MODEL']), folder)
            if error or observed is None or observed['point'] != point or observed['group'] != group:
                raise ValueError('Native nested-Miller observation failed: '+str(error))
            row[group] = observed
        if point in native['REPRESENTATIVE_POINTS']:
            source = native['instantiate']((benches/'tb_cmrr_psrr_noise.spi').read_text(),
                                            Path(native['MODEL']), Path(native['DESIGN']), point)
            with native['tempfile'].TemporaryDirectory(prefix='alb-nmc-cpn-') as folder:
                response = native['_run_source'](source, folder,
                    preferred_solver='klu' if native_allows_klu(source) else 'sparse', init=simulation_init(source))
            if response.returncode:
                raise ValueError('Native nested-Miller CMRR/PSRR/noise execution failed')
            row['cpn'] = native['parse_measures'](response.stdout)
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def cmfb_bindings(spec):
    aliases = {'cmfb_deviation_v': ('cmfb_max_deviation_v', 1), 'cmrr_5k_db': ('cmrr_5k_min_db', 1),
               'cmrr_db': ('cmrr_min_db', 1), 'psrr_minus_db': ('psrr_minus_min_db', 1),
               'psrr_plus_db': ('psrr_plus_min_db', 1), 'dc_common_mode_error_mv': ('output_common_mode_error_v', 1e3)}
    field, scale = aliases.get(spec.metric, (spec.metric, {'mV': 1e3, 'mW': 1e3, 'uVrms': 1e6}.get(spec.unit, 1)))
    if field == 'settling_ns':
        return {'bindings': [['metrics', f'{edge}_settling_time_s'] for edge in ('rise', 'fall')]}
    fields = ('cmfb_max_deviation_v', 'cmfb_residual_100ns_v', 'cmfb_residual_20ns_v', 'cmrr_5k_min_db',
              'cmrr_min_db', 'psrr_minus_min_db', 'psrr_plus_min_db', 'output_common_mode_error_v',
              'dynamic_error_pct', 'obe_1mhz_db', 'output_noise_vrms', 'output_range_v', 'phase_margin_deg',
              'power_w', 'slew_asym_ratio', 'static_error_pct', 'rise_settling_time_s', 'fall_settling_time_s')
    if field not in fields:
        raise ValueError('Unreviewed CMFB observation: '+spec.key)
    # The source explicitly computes *_settling_time_s in ns, despite the name.
    rule = {'bindings': [['metrics', field]], 'scale': scale}
    if field == 'output_range_v':
        rule['nominal_only'] = True
    if field.startswith(('cmfb_', 'cmrr_', 'psrr_')):
        rule['native_processes'] = ['TT', 'SS', 'FF']
    return rule


def cmfb(native, corners):
    native['_alb_selected_names'] = {corner['name'].lower() for corner in corners}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        benches = ['cmfb_recovery', 'reset', 'noise', 'loop']
        if point[0] == 'tt':
            benches += ['ranges']
        if point[0] in ('tt', 'ff', 'ss'):
            benches += ['cmrr_psrr']
        for bench in benches:
            native['run']((point, bench))
    captured = native['score'](Path(native['OUTPUT']))
    if any(captured['missing'].values()):
        raise ValueError('Incomplete native CMFB observation: '+str(captured['missing']))
    rows = {corner['name']: {'metrics': captured['totals'][corner['name'].lower()],
                             'native_results': captured['results'][corner['name'].lower()]} for corner in corners}
    return rows, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}
