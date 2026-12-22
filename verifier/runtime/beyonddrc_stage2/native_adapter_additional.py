"""Explicit frozen-driver bindings for switching and swept measurements.

This stdlib module is also copied beside the private native entry point.
Derived expressions reproduce the source's native calculation before formatting.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import math
import re


RECIPES = ('adb06', 'adb14', 'adb15', 'adb22', 'adb24', 'adb42', 'adb45')


def bindings(slug, spec):
    metric = spec.metric
    if slug == 'adb06':
        fields = ('gain_pos_vv', 'gain_bipolar_vv', 'zero_input_residual_mv',
                  'static_error_pct', 'cm_error_mv', 'power_uw', 'settling_time_ns',
                  'ripple_mv', 'cmrr_sc_db', 'psrr_sc_db')
        if metric in fields:
            return {'bindings': [['derived', metric]]}
    if slug == 'adb14':
        fields = {'pvt_frequency_nominal': ('frequency', 1e-6),
                  'pvt_frequency_all': ('frequency', 1e-6),
                  'pvt_duty_cycle': ('duty_cycle', 100),
                  'pvt_output_swing': ('swing_fraction', 1),
                  'pvt_startup_time': ('startup_time_s', 1e6),
                  'pvt_output_trise': ('trise_s', 1e9),
                  'pvt_output_tfall': ('tfall_s', 1e9),
                  'pvt_c2c_jitter': ('c2c_jitter_pct', 1),
                  'nominal_power': ('power', 1e6), 'supply_pushing': ('supply_pushing', 1)}
        if metric in fields:
            field, scale = fields[metric]
            return {'bindings': [['derived', field]], 'scale': scale}
    if slug == 'adb15':
        fields = {'vout_en_avg': 'vout_en_avg', 'ripple': 'ripple',
                  'i_avdd_en_avg': 'enabled_current', 'i_avdd_pd_avg': 'disabled_current',
                  'power_efficiency': 'power_efficiency', 'rout_ohm': 'rout_ohm',
                  'startup_t90_s': 'startup_t90_s', 'startup_overshoot_v': 'startup_overshoot_v',
                  'clock_feedthrough_db': 'clock_feedthrough_db'}
        if metric in fields:
            return {'bindings': [['derived', fields[metric]]]}
    if slug == 'adb22':
        aliases = {'midtrack_vgs_ratio': 'minimum_midtrack_vgs_ratio', 'nominal_screen_sdr_db': 'sdr_db'}
        field = aliases.get(metric, metric)
        groups = {'fft': ('sdr_db', 'minimum_midtrack_vgs_ratio', 'average_power_w'),
                  'static': ('positive_retained_gain', 'negative_retained_gain', 'vgs_droop_v',
                             'pedestal_error_v', 'diff_pedestal_mismatch_v', 'hold_feedthrough_db')}
        for group, fields in groups.items():
            if field in fields:
                return {'bindings': [[group, field]]}
    if slug == 'adb42':
        fields = {'input_offset_mv': 'comp_vos_abs_mv', 'input_offset_abs_mv': 'comp_vos_abs_mv',
                  'kickback_noise_mv': 'kickback_pp_mv', 'kickback_pp_mv': 'kickback_pp_mv',
                  'memory_neg_diff_v': 'mem_neg_v', 'memory_pos_diff_v': 'mem_pos_v',
                  'power_uw': 'comp_power_uw', 'dynamic_power_uw': 'comp_power_uw',
                  'precharge_residual_mv': 'precharge_res_mv', 'regeneration_delay_ps': 'comp_tpd_ps',
                  'vos_cm_drift_mv': 'vos_cm_drift_mv', 'vos_ps_drift_mv': 'vos_ps_drift_mv'}
        if metric in fields:
            return {'bindings': [['derived', fields[metric]]]}
    if slug == 'adb24':
        fields = {
            'pvt_frequency_0p9v': ('f_0p9_hz', 1e-6), 'frequency_0p9v_mhz': ('f_0p9_hz', 1e-6),
            'pvt_frequency_1p2v': ('f_1p2_hz', 1e-6), 'frequency_1p2v_mhz': ('f_1p2_hz', 1e-6),
            'pvt_tuning_ratio': ('tuning_ratio', 1), 'tuning_ratio': ('tuning_ratio', 1),
            'pvt_kvco_min': ('kvco_min_hz_per_v', 1e-6), 'kvco_mhz_per_v': ('kvco_min_hz_per_v', 1e-6),
            'pvt_kvco_linearity_ratio': ('kvco_linearity_ratio', 1), 'kvco_linearity_ratio': ('kvco_linearity_ratio', 1),
            'pvt_frequency_settling': ('frequency_settling_drift', 1), 'frequency_settling_drift_ratio': ('frequency_settling_drift', 1),
            'pvt_duty_cycle': ('duty_cycle', 1), 'duty_cycle': ('duty_cycle', 1),
            'pvt_startup': ('startup_time_s', 1e9), 'startup_time_ns': ('startup_time_s', 1e9),
            'pvt_output_low': ('output_low_fraction', 1), 'output_low_vdd_fraction': ('output_low_fraction', 1),
            'pvt_output_high': ('output_high_fraction', 1), 'output_high_vdd_fraction': ('output_high_fraction', 1),
            'pvt_c2c_jitter': ('c2c_jitter_pct', 1), 'c2c_jitter_pct': ('c2c_jitter_pct', 1),
            'pvt_power': ('power_w', 1e6), 'power_uw': ('power_w', 1e6),
            'output_rise_time_ps': ('trise_s', 1e12), 'output_fall_time_ps': ('tfall_s', 1e12)}
        if metric in fields:
            field, scale = fields[metric]
            return {'bindings': [['tune', field]], 'scale': scale}
        if metric == 'pvt_output_slew':
            return {'bindings': [['tune', 'trise_s'], ['tune', 'tfall_s']], 'scale': 1e12}
        for voltage in ('0p9', '1p0', '1p1', '1p2'):
            if metric == f'period_window_end_{voltage}v_us':
                return {'bindings': [['tune', f'{prefix}_end_{voltage}_s'] for prefix in ('period', 'late')], 'scale': 1e6}
        push = {'supply_pushing': 'supply_pushing_pct_per_v', 'supply_pushing_pct_per_v': 'supply_pushing_pct_per_v',
                'supply_ripple_mod': 'ripple_period_mod_pct', 'supply_ripple_period_mod_pct': 'ripple_period_mod_pct'}
        if metric in push:
            return {'bindings': [['push', push[metric]]]}
    if slug == 'adb45':
        direct = {'active_power_uw': ('div', 'power_w', 1e6),
                  'async_reset_low_delay_ps': ('rst', 'reset_low_delay_s', 1e12),
                  'divide_ratio': ('div', 'divide_ratio', 1)}
        if metric in direct:
            group, field, scale = direct[metric]
            return {'bindings': [[group, field]], 'scale': scale}
        fields = ('input_frequency_hz', 'input_frequency_ghz', 'output_frequency_ghz',
                  'c2q_skew_ps', 'edge_asymmetry_ps')
        if metric in fields:
            return {'bindings': [['derived', metric]]}
        arrays = {'duty_cycle_pct': 6, 'clock_to_output_delay_ps': 7,
                  'output_trise_ps': 3, 'output_tfall_ps': 3, 'output_period_s': 4,
                  'output_high_v': 4, 'output_low_v': 4}
        if metric in arrays:
            return {'bindings': [['derived', metric, i] for i in range(arrays[metric])]}
    raise ValueError('Unreviewed additional binding: '+slug+':'+spec.key)


def run(native, corners, plan):
    """Execute only the selected anchors and disclosed measurement dependencies."""
    slug = plan['task_id'].split('-')[1]
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        if slug == 'adb06':
            row = ring_amplifier(native)
        elif slug == 'adb14':
            row = oscillator(native, point)
        elif slug == 'adb15':
            observed = _run_charge_pump_point(native, (point[0], point[2]))
            # Native checks adds raw, unrounded derived values in-place.
            native['checks']([observed], {(point[0], point[2])})
            row = {'derived': observed}
        elif slug == 'adb22':
            case = next(c for c in native['CASES'] if tuple(c[1:4]) == point)
            row = {group: native['run_bench']((group, case)) for group in ('static', 'fft')}
        elif slug == 'adb42':
            row = comparator(native, point)
        elif slug == 'adb24':
            row = {'tune': native['run_tune'](point), 'push': native['run_push'](point[0])}
        elif slug == 'adb45':
            row = divider(native, point)
        else:
            raise ValueError('Unknown native recipe')
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def ring_amplifier(native):
    # Preserve exact RCX/instrumented instance names and netlist ordering
    # (calling canonicalize_design_netlist renames X/C/R to X0..Xn/C0..Cn and
    # re-sorts X cards when zero-V V_alb perturbation sources rename nodes).
    design = Path(native['DESIGN']).resolve()
    repl = {'.include "/app/circuit.spi"': f'.include "{design}"',
            '.include "/app/schematic.spice"': f'.include "{design}"',
            '/opt/sky130/continuous/sky130.lib.spice': str(native['MODEL']),
            '/foss/pdks/sky130A/libs.tech/ngspice/sky130.lib.spice': str(native['MODEL'])}
    def _run_one(item):
        label, filename = item
        with native['tempfile'].TemporaryDirectory(prefix='ring-'+label+'-') as work:
            return label, native['run_spice'](native['HERE']/filename, work, repl)
    avail = int(native['available_cpus']()) if 'available_cpus' in native else 1
    workers = max(1, min(len(native['BENCHES']), avail))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = dict(executor.map(_run_one, native['BENCHES'].items()))
    a, b, c, d = (results[key] for key in ('A', 'B', 'C', 'D'))
    gain = (a['vd_a'] - d['vd_d']) / .04
    derived = {'gain_pos_vv': (a['vd_a'] - b['vd_b']) / .01,
               'gain_bipolar_vv': gain, 'zero_input_residual_mv': abs(c['vd_c'])*1000,
               'static_error_pct': max(a['static_error_a'], d['static_error_d'])*100,
               'cm_error_mv': max(a['vout_cm_a'], d['vout_cm_d'])*1000,
               'power_uw': max(a['power_a'], d['power_d'])*1e6,
               'settling_time_ns': (max(a['settle_a'], d['settle_d']) - 1.05e-6)*1e9,
               'ripple_mv': max(a['ripple_a'], d['ripple_d'])*1000}
    for name, group, field in (('cmrr_sc_db', 'CMRR', 'vd_cm'), ('psrr_sc_db', 'PSRR', 'vd_ps')):
        derived[name] = 20*math.log10(max(abs(gain), 1e-12)/max(abs(results[group][field])/.1, 1e-12))
    return {'derived': derived, 'native': results}


def _rewrite_oscillator_deck_high_precision(source: str, supply: float) -> str:
    """Convert dot-card .tran + .measure tran into .control with set numdgt=15.

    ngspice batch `.measure` hardcodes 6-digit scientific formatting (`%.6e`),
    quantizing ~10us edge timestamps to 0.1ns steps (creating ~0.2% artificial
    rise/fall jump on zero-perturbation checks). Running the exact same `tran`
    and `meas` commands inside `.control` with `set numdgt=15` preserves full
    double-precision timestamps.
    """
    if re.search(r'(?im)^\s*\.control\b', source):
        return source
    body = []
    ctrl = ['set numdgt=15']
    names = []
    saw_tran = False
    for raw in source.splitlines():
        st = raw.strip()
        low = st.lower()
        if low.startswith('.tran '):
            saw_tran = True
            ctrl.append(st[1:])
        elif low.startswith('.measure tran '):
            rest = st[len('.measure '):]
            rest = (
                rest.replace('{supply/2}', f'{supply / 2.0:.17g}')
                    .replace('{0.1*supply}', f'{0.1 * supply:.17g}')
                    .replace('{0.9*supply}', f'{0.9 * supply:.17g}')
            )
            m = re.match(r'tran\s+([A-Za-z_]\w*)\s+', rest, re.I)
            if m:
                names.append(m.group(1))
            ctrl.append('meas ' + rest)
        elif low == '.end':
            continue
        else:
            body.append(raw)
    if not saw_tran or not names:
        return source
    for name in names:
        ctrl.append(f'print {name}')
    ctrl.append('quit')
    return '\n'.join(body) + '\n.control\n' + '\n'.join(ctrl) + '\n.endc\n.end\n'


def _run_oscillator_point(native, point):
    """Execute adb14 tb_osc.spi with 15-digit .control meas precision when available."""
    here = native.get('HERE')
    run_source = native.get('_run_source')
    parse_measures = native.get('parse_measures')
    tempfile_mod = native.get('tempfile')
    if here is None or run_source is None or parse_measures is None or tempfile_mod is None:
        return native['run_point'](point)
    benches = Path(here) / 'benches' if (Path(here) / 'benches').is_dir() else Path(here)
    deck_path = benches / 'tb_osc.spi'
    if not deck_path.is_file():
        return native['run_point'](point)
    corner, supply, temperature = point
    default_model = native['DEFAULT_MODEL']
    model = native['MODEL']
    default_design = native['DEFAULT_DESIGN']
    design = native['DESIGN']
    replacements = {
        f'.lib "{default_model}" tt': f'.lib "{model}" {corner}',
        f'.lib "{default_model}" ff': f'.lib "{model}" {corner}',
        f'.include "{default_design}"': f'.include "{design}"',
        '.param supply=1.80': f'.param supply={supply}',
        '.param supply=1.62': f'.param supply={supply}',
        '.param temperature=27': f'.param temperature={temperature}',
        '.temp 27': f'.temp {temperature}',
        '.temp 85': f'.temp {temperature}',
    }
    source = deck_path.read_text()
    for old, new in replacements.items():
        source = source.replace(old, str(new))
    source = _rewrite_oscillator_deck_high_precision(source, float(supply))
    with tempfile_mod.TemporaryDirectory(prefix='osc-2m-') as work:
        result = run_source(source, work, timeout=120, init='set ngbehavior=hsa\nset num_threads=1\n')
        values = parse_measures(result.stdout) if result.returncode == 0 else {}
    return {
        'point': point,
        'name': f'{corner}/{supply:.2f}V/{temperature:+d}C',
        'values': values,
    }


def oscillator(native, point):
    raw = _run_oscillator_point(native, point)
    derived = native['characterize'](raw)
    if derived is None:
        raise ValueError('Incomplete native oscillator observations')
    derived['swing_fraction'] = derived['swing']/point[1]
    dependencies = {}
    if point[0] == 'ff':
        for name, dependency in (('low', ('ff', 1.62, 27)), ('high', native['PUSH_HIGH'])):
            dependencies[name] = _run_oscillator_point(native, dependency)
        low, high = (10/dependencies[name]['values']['period_10'] for name in ('low', 'high'))
        derived['supply_pushing'] = 100*abs(high-low)/(.5*(low+high)*(1.98-1.62))
    return {'derived': derived, 'native': raw, 'measurement_dependencies': dependencies}


def _rewrite_charge_pump_deck_gear(source: str) -> str:
    """Enforce Gear integration, reltol=1e-4, and 15-digit .control precision on adb15 enabled deck.

    `tb_charge_pump.spi` drives 1 ps clock edges into a 2.43 V flying-cap pump with
    steady-state ripple ~2.02 mV. Under `reltol=0.001` (LTE ~2.43 mV > physical ripple)
    and default trapezoidal integration, single-step numerical ringing injects +1.5..2.3 mV
    non-monotonic ripple/overshoot spikes across 0x/1x/2x sweeps. Switching both baseline
    and perturbed L2 runs to `method=gear reltol=1e-4` + `set numdgt=15` converges within
    9 uV of explicit sub-ns tmax references without touching the frozen task package.
    """
    lines = source.splitlines()
    has_numdgt = any(re.match(r'^\s*set\s+numdgt\s*=', ln, re.I) for ln in lines)
    out = []
    in_control = False
    for ln in lines:
        st = ln.strip()
        low = st.lower()
        if low == '.control':
            in_control = True
            out.append(ln)
            continue
        if low == '.endc':
            in_control = False
            out.append(ln)
            continue
        if not in_control and re.match(r'^\.options?\b', low) and 'reltol=' in low:
            updated = re.sub(r'\breltol\s*=\s*[^\s]+', 'reltol=1e-4', ln, flags=re.I)
            if not re.search(r'\bmethod\s*=', updated, re.I):
                updated = re.sub(r'^(\s*\.options?\s+)', r'\1method=gear ', updated, count=1, flags=re.I)
            out.append(updated)
            continue
        out.append(ln)
        if in_control and not has_numdgt and low == 'set noaskquit':
            out.append('set numdgt=15')
            has_numdgt = True
    return '\n'.join(out) + '\n'


def _rewrite_charge_pump_deck_numdgt_only(source: str) -> str:
    """Ensure 15-digit .control precision on adb15 disabled deck while keeping native reltol.

    `tb_charge_pump_pd.spi` triggers `Timestep too small` around t=0.24..0.28 ps under
    forced Gear + `reltol=1e-4`, so it retains its native `.options` line (`reltol=0.001`).
    """
    lines = source.splitlines()
    if any(re.match(r'^\s*set\s+numdgt\s*=', ln, re.I) for ln in lines):
        return source
    out = []
    in_control = False
    inserted = False
    for ln in lines:
        low = ln.strip().lower()
        if low == '.control':
            in_control = True
        elif low == '.endc':
            in_control = False
        out.append(ln)
        if in_control and not inserted and low == 'set noaskquit':
            out.append('set numdgt=15')
            inserted = True
    return '\n'.join(out) + '\n'


def _run_charge_pump_point(native, point):
    """Execute adb15 enabled deck with Gear + reltol=1e-4 and disabled deck with native reltol."""
    here = native.get('HERE')
    run_spice = native.get('run_spice')
    point_name = native.get('point_name')
    tempfile_mod = native.get('tempfile')
    required_globals = ('DEFAULT_MODEL', 'MODEL', 'DEFAULT_DESIGN', 'DESIGN')
    if (here is None or run_spice is None or point_name is None or tempfile_mod is None
            or any(k not in native for k in required_globals)):
        return native['run_point'](point)
    bdir = Path(here) / 'benches' if (Path(here) / 'benches').is_dir() else Path(here)
    en_deck = bdir / 'tb_charge_pump.spi'
    pd_deck = bdir / 'tb_charge_pump_pd.spi'
    if not en_deck.is_file() or not pd_deck.is_file():
        return native['run_point'](point)
    corner, temperature = point
    default_model = native['DEFAULT_MODEL']
    model = native['MODEL']
    default_design = native['DEFAULT_DESIGN']
    design = native['DESIGN']

    def _exec_deck(deck_path: Path, prefix: str, *, use_gear: bool):
        raw_text = deck_path.read_text()
        rewritten = (
            _rewrite_charge_pump_deck_gear(raw_text)
            if use_gear
            else _rewrite_charge_pump_deck_numdgt_only(raw_text)
        )
        replacements = {
            raw_text: rewritten,
            f'.lib "{default_model}" ff': f'.lib "{model}" {corner}',
            f'.include "{default_design}"': f'.include "{design}"',
            '.temp 40': f'.temp {temperature}',
        }
        with tempfile_mod.TemporaryDirectory(prefix=prefix) as work:
            return run_spice(deck_path, work, replacements)

    enabled = _exec_deck(en_deck, 'charge-pump-unregulated-enabled-', use_gear=True)
    disabled = _exec_deck(pd_deck, 'charge-pump-unregulated-disabled-', use_gear=False)
    return {'point': point, 'name': point_name(point), **enabled, **disabled}


def comparator(native, point):
    case = next(c for c in native['CORNERS'] if (c[1], c[2], c[4]) == point)
    raw = native['run_corner'](case)
    derived, dependencies = dict(raw), {}
    if point[0] == 'tt':
        dependencies = {c[0]: native['run_corner'](c) for c in native['DRIFT_CASES']}
        derived['vos_cm_drift_mv'] = abs(dependencies['tt_1p80v_vcm1p00v_27c']['comp_vos_mv']-raw['comp_vos_mv'])
        derived['vos_ps_drift_mv'] = abs(dependencies['tt_1p62v_vcm0p81v_27c']['comp_vos_mv']-raw['comp_vos_mv'])
    return {'derived': derived, 'native': raw, 'measurement_dependencies': dependencies}


def divider(native, point):
    raw = native['run_corner'](point[0])
    d, r = raw['div'], raw['rst']
    derived = {'input_frequency_hz': 1/d['input_period_s'],
               'input_frequency_ghz': 1e-9/d['input_period_s'],
               'output_frequency_ghz': 1e-9/d['output_period_s'],
               'output_period_s': [d['output_period_s']]+[d[f'output_period_{i}_s'] for i in range(1, 4)],
               'output_low_v': [d['low_sample_v'], d['low_sample_2_v'], r['asserted_window_max_v'], r['release_hold_max_v']],
               'output_high_v': [d['high_sample_v'], d['high_sample_2_v'], r['pre_assert_v'], r['next_edge_v']],
               'duty_cycle_pct': [100*d[f'{edge}_width_{i}_s']/d[f'output_period_{i}_s']
                                  for edge in ('high', 'low') for i in range(1, 4)],
               'clock_to_output_delay_ps': [1e12*d[f'clk_to_out_{i}_s'] for i in range(1, 5)]
                                          +[1e12*d[f'clk_to_out_f{i}_s'] for i in range(1, 4)],
               'c2q_skew_ps': 1e12*max(abs(d[f'clk_to_out_{i}_s']-d[f'clk_to_out_f{i}_s']) for i in range(1, 4)),
               'edge_asymmetry_ps': 1e12*max(abs(d[f'trise_{i}_s']-d[f'tfall_{i}_s']) for i in range(1, 4))}
    for edge in ('trise', 'tfall'):
        derived[f'output_{edge}_ps'] = [1e12*d[f'{edge}_{i}_s'] for i in range(1, 4)]
    return {**raw, 'derived': derived}
