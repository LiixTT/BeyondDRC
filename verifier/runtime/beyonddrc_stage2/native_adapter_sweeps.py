"""Native state/load sweeps retained inside selected PVT anchors."""

import math

RECIPES = ('adb09', 'adb20', 'adb23')


def bindings(slug, spec):
    if slug == 'adb23':
        aliases = {
            'dnl_abs_lsb': ('ramp', 'dnl_lsb_max', 1), 'dnl_lsb_pvt': ('ramp', 'dnl_lsb_max', 1),
            'inl_lsb': ('ramp', 'inl_lsb_max', 1), 'inl_lsb_pvt': ('ramp', 'inl_lsb_max', 1),
            'gain_error_abs_pct': ('ramp', 'gain_error_pct', 1), 'gain_error_pct_pvt': ('ramp', 'gain_error_pct', 1),
            'offset_abs_lsb': ('ramp', 'offset_lsb', 1), 'offset_lsb_pvt': ('ramp', 'offset_lsb', 1),
            'step_exclusive_min_v': ('ramp', 'step_exclusive_min_v', 1),
            'monotonic_32_codes_pvt': ('ramp', 'monotonic_numeric', 1)}
        for alias, field, scale in (
            ('zero_code_error_mv', 'zero_code_error_v', 1e3), ('full_scale_error_mv', 'full_scale_error_v', 1e3),
            ('power_uw', 'power_avg_w', 1e6)):
            aliases[alias] = aliases[alias+'_pvt'] = ('ramp', field, scale)
        for alias, csv_alias, field, scale in (
            ('major_carry_excursion_lsb', 'major_carry_excursion_lsb_pvt', 'excursion_lsb_max', 1),
            ('major_carry_glitch_v_ns', 'major_carry_glitch_pvt', 'glitch_impulse_v_ns', 1),
            ('settling_end_error_lsb', 'settling_end_error_lsb_pvt', 'settling_end_error_lsb_max', 1),
            ('settling_time_ns', 'settling_time_pvt', 'settling_time_s', 1e9),
            ('rise_fall_time_ns', 'rise_fall_time_ns_pvt', 'rise_fall_time_s', 1e9)):
            aliases[alias] = aliases[csv_alias] = ('transition', field, scale)
        aliases['rise_fall_time_exclusive_ns'] = ('transition', 'rise_fall_time_s', 1e9)
        if spec.metric in aliases:
            group, field, scale = aliases[spec.metric]
            return {'bindings': [[group, field]], 'scale': scale}
        if spec.metric in ('output_resistance_kohm', 'output_resistance_kohm_pvt'):
            return {'bindings': [['rout', f'rout_code{code}_ohm'] for code in (0, 4, 15, 16, 28, 31)], 'scale': 1e-3}
    if slug == 'adb09':
        if spec.metric in ('power_w', 'dc_power_mw'):
            return {'bindings': [['power_w']], 'scale': 1e3 if spec.metric == 'dc_power_mw' else 1}
        field = 'duty_cycle' if spec.metric == 'duty_cycle_pct' else spec.metric
        fields = ('amp_imbalance_pct', 'c2c_jitter_pct', 'c2q_delay_ps', 'duty_cycle',
                  'minimum_cycle_swing_vpp', 'output_swing_vpp', 'phase_skew_deg', 'target_tone_vpp')
        if field in fields:
            return {'bindings': [['speeds', i, 'metrics', field] for i in range(4)],
                    'scale': 100 if spec.metric == 'duty_cycle_pct' else 1e3 if spec.unit == 'mVpp' else 1}
    if slug == 'adb20':
        fields = {'absolute_supply_current_ua': ('current', 1e6), 'pvt_supply_current': ('current', 1e6),
                  'selected_bandwidth_mhz': ('bandwidth_hz', 1e-6), 'pvt_selected_bandwidth': ('bandwidth_hz', 1e-6),
                  'selected_gain_1mhz_db': ('gain_1m', 1), 'pvt_selected_gain_1mhz': ('gain_1m', 1),
                  'selected_gain_1millihz_db': ('gain', 1), 'pvt_selected_gain': ('gain', 1),
                  'worst_unselected_gain_1mhz_db': ('xt_1m', 1), 'pvt_crosstalk_1mhz': ('xt_1m', 1),
                  'worst_unselected_gain_1millihz_db': ('xt_dc', 1), 'pvt_crosstalk_dc': ('xt_dc', 1)}
        if spec.metric in fields:
            field, scale = fields[spec.metric]
            return {'bindings': [], 'native_state_field': field, 'scale': scale}
        if spec.metric in ('channel_bandwidth_spread_percent', 'pvt_channel_bandwidth_match'):
            return {'bindings': [], 'native_group_field': 'bandwidth_spread_percent'}
    raise ValueError('Unreviewed swept binding: ' + slug + ':' + spec.key)


def run(native, corners, plan):
    if plan.get('execution_recipe') == 'adb09':
        return divider(native, corners)
    if plan.get('execution_recipe') == 'adb23':
        return dac(native, corners)
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        points = [p for p in native['POINTS'] if p[:3] == point]
        if not points:
            raise ValueError('No native mux VCM points for selected PVT')
        groups, states, observations = [], [], []
        for condition in points:
            observed = native['run_point'](condition)
            if not native['complete'](observed):
                raise ValueError('Incomplete native mux state measurements')
            group = native['characterize'](observed)
            if group is None or len(group) != 8 or {s['select'] for s in group} != set(range(8)):
                raise ValueError('Missing native mux select state')
            bandwidths = [s['bandwidth_hz'] for s in group]
            spread = (max(bandwidths) - min(bandwidths)) / max(sum(bandwidths)/len(bandwidths), 1.0)
            groups.append({'point': condition, 'bandwidth_spread_percent': spread * 100})
            states.extend(group)
            observations.append(observed)
        result[corner['name']] = {'states': states, 'groups': groups, 'observations': observations}
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def divider(native, corners):
    result = {}
    for corner in corners:
        name = corner['name'].lower()
        speeds = []
        for label, frequency in native['SPEEDS']:
            observed = native['_run_one_speed_point']((name, label, frequency))
            if observed['error']:
                raise ValueError('Native divider transient failed: ' + str(observed['error']))
            metrics = observed['metrics']
            # Native 999 values signal missing crossings, never measured slopes.
            for field in ('c2q_delay_ps', 'amp_imbalance_pct', 'phase_skew_deg', 'c2c_jitter_pct'):
                if not math.isfinite(metrics[field]) or metrics[field] == 999.0:
                    raise ValueError('Native divider observable unavailable: ' + field)
            speeds.append(observed)
        power, error = native['run_power'](name)
        if error or power is None or not math.isfinite(power):
            raise ValueError('Native divider power measurement unavailable')
        result[corner['name']] = {'speeds': speeds, 'power_w': power}
    return result, {'status': 'fail_closed', 'reason': 'Full native switching-average port-current envelope not yet bound'}


def dac(native, corners):
    original = native['analyze_ramp']
    def capture(values, case, require_power):
        row = original(values, case, require_power)
        if 'monotonic' in row:
            codes = [float(values[f'code{i}_v']) for i in range(32)]
            row.update(step_exclusive_min_v=min(b-a for a, b in zip(codes, codes[1:])),
                       monotonic_numeric=float(row['monotonic']), native_code_voltages=codes)
        return row
    native['analyze_ramp'] = capture
    result = {}
    try:
        for corner in corners:
            point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
            cases = [case for case in native['POINTS'] if case[1:4] == point]
            if len(cases) != 1:
                raise ValueError('Ambiguous native DAC case at selected anchor')
            row = {}
            for group, bench in (('ramp', 'code_ramp'), ('transition', 'major_carry'), ('rout', 'output_resistance')):
                observed = native['run_temp_batch'](bench, cases)
                if len(observed) != 1 or observed[0]['name'] != cases[0][0]:
                    raise ValueError('Incomplete native DAC batch')
                row[group] = observed[0]
            result[corner['name']] = row
    finally:
        native['analyze_ramp'] = original
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}
