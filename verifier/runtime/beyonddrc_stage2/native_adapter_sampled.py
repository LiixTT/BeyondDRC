"""Private native sampled-waveform observation adapters."""

from dataclasses import asdict
import math

RECIPES = ('adb30', 'adb31')


def bindings(slug, spec):
    if slug == 'adb30':
        return mixer_bindings(spec)
    metric = spec.metric
    if metric in ('nominal_acquisition_error_v', 'bipolar_acquisition_5mv'):
        return {'bindings': [['acquisition', i, 'error_v'] for i in range(2)],
                'scale': 1e3 if metric == 'bipolar_acquisition_5mv' else 1, 'nominal_only': True}
    if metric in ('hold_error_v', 'hold_isolation_and_reacquisition_7p5mv'):
        return {'bindings': [['hold', f] for f in ('positive_capture_error_v', 'hold_isolation_shift_v',
                                                   'negative_reacquisition_error_v')],
                'scale': 1e3 if metric == 'hold_isolation_and_reacquisition_7p5mv' else 1,
                'native_scope_axis': 'HOLD_POINTS'}
    fields = {'gain_error_pct': ('gain_error', 100), 'representative_gain_error_0p75pct': ('gain_error', 100),
              'stored_common_mode_error_v': ('stored_common_mode_error_v', 1),
              'representative_stored_common_mode_15mv': ('stored_common_mode_error_v', 1e3),
              'total_source_power_w': ('total_source_power_w', 1),
              'representative_total_source_power_0p7mw': ('total_source_power_w', 1e3),
              'clock_power_uw': ('clock_source_power_w', 1e6),
              'representative_clock_power_2p5uw': ('clock_source_power_w', 1e3),
              'pedestal_offset_mv': ('pedestal_offset_v', 1e3),
              'representative_pedestal_offset_0p75mv': ('pedestal_offset_v', 1e3),
              'sfdr_db': ('sfdr_db', 1), 'representative_sfdr_70db': ('sfdr_db', 1),
              'thd_db': ('thd_db', 1), 'representative_thd_70db': ('thd_db', 1)}
    if metric in fields:
        field, scale = fields[metric]
        return {'bindings': [['fft', field]], 'scale': scale, 'native_scope_axis': 'FFT_PVT'}
    raise ValueError('Unreviewed sampled observable: '+spec.key)


def run(native, corners, plan):
    if plan.get('execution_recipe') == 'adb30':
        return mixer(native, corners)
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        row = {}
        if point == native['NOMINAL']:
            acquisition = []
            for target in (.8, -.8):
                values, error, elapsed = native['run_measured']('tb_static.spi', point, target)
                if error:
                    raise ValueError('Native acquisition failed: '+str(error))
                acquisition.append({'target_v': target, 'values': values,
                    'error_v': abs(values['stored_differential_v']-target), 'elapsed_s': elapsed})
            row['acquisition'] = acquisition
        if point in native['HOLD_POINTS']:
            values, error, _ = native['run_measured']('tb_hold.spi', point)
            if error:
                raise ValueError('Native hold measurement failed: '+str(error))
            row['hold'] = values
        if point in native['FFT_PVT']:
            vectors, error, _ = native['run_raw']('tb_fft.spi', point)
            if error or vectors is None:
                raise ValueError('Native FFT waveform unavailable: '+str(error))
            row['fft'] = native['analyze_fft'](vectors, point[1])
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def mixer_bindings(spec):
    aliases = {'conversion_gain': ('conversion_gain_db', 1), 'lo_if_isolation': ('lo_if_isolation_db', 1),
               'rf_if_feedthrough': ('rf_if_feedthrough_db', 1), 'lo_rf_isolation': ('lo_rf_isolation_db', 1),
               'if_branch_imbalance': ('if_amp_imbalance_db', 1), 'output_dc_offset': ('output_dc_balance_v', 1e3),
               'output_dc_offset_mv': ('output_dc_balance_v', 1e3), 'output_common_mode': ('output_common_mode_v', 1),
               'output_headroom': ('output_headroom_to_vdd_v', 1), 'two_tone_iip3': ('iip3_dbm', 1),
               'two_tone_gain_diff': ('two_tone_gain_difference_db', 1), 'large_signal_linearity': ('compression_db', 1),
               'if_spectral_purity': ('spur_dbc', 1), 'average_power': ('power_w', 1e3)}
    field, scale = aliases.get(spec.metric, (spec.metric, 1))
    linearity = ('iip3_dbm', 'two_tone_gain_difference_db', 'compression_db', 'fundamental_slope', 'im3_slope')
    rf = ('conversion_gain_db', 'lo_if_isolation_db', 'rf_if_feedthrough_db', 'lo_rf_isolation_db',
          'if_amp_imbalance_db', 'output_dc_balance_v', 'output_common_mode_v', 'output_headroom_to_vdd_v',
          'spur_dbc', 'power_w')
    if field not in linearity + rf:
        raise ValueError('Unreviewed mixer metric: '+spec.key)
    return {'bindings': [['linearity' if field in linearity else 'rf', field]], 'scale': scale,
            'native_scope_axis': 'LINEARITY_POINTS' if field in linearity else 'RF_POINTS'}


def mixer(native, corners):
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        row = {}
        for group, axis in (('rf', 'RF_POINTS'), ('linearity', 'LINEARITY_POINTS')):
            points = [p for p in native[axis] if (p.section, p.supply, p.temperature) == point]
            if not points:
                continue
            if len(points) != 1:
                raise ValueError('Ambiguous native RF frequency/imbalance schedule')
            values = native['run_bench'](group, native[group+'_substitutions'](points[0]))
            if not native['finite'](values, native['RF_METRICS' if group == 'rf' else 'LINEARITY_METRICS']):
                raise ValueError('Incomplete native mixer observations')
            row[group] = mixer_linearity(values, native['db_ratio']) if group == 'linearity' else values
            row[group+'_schedule'] = asdict(points[0])
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def mixer_linearity(row, db_ratio):
    fundamental = {level: (row[level+'_fundamental_one_v'] + row[level+'_fundamental_two_v'])/2 for level in ('low', 'high')}
    im3 = {level: max(row[level+'_im3_lower_v'], row[level+'_im3_upper_v']) for level in ('low', 'high')}
    inputs = {level: (row[level+'_input_one_v'] + row[level+'_input_two_v'])/2 for level in ('low', 'high')}
    step = db_ratio(inputs['high'], inputs['low'])
    if not math.isfinite(step) or step == 0:
        raise ValueError('Invalid native two-tone input step')
    return {**row,
        'iip3_dbm': min(db_ratio(inputs[level], 1) + db_ratio(fundamental[level], im3[level])/2
                        for level in ('low', 'high')) + 10*math.log10(1/(2*100*1e-3)),
        'two_tone_gain_difference_db': max(abs(db_ratio(row[level+'_fundamental_one_v'], row[level+'_fundamental_two_v'])) for level in ('low', 'high')),
        'fundamental_slope': db_ratio(fundamental['high'], fundamental['low'])/step,
        'im3_slope': db_ratio(im3['high'], im3['low'])/step,
        'compression_db': row['small_conversion_gain_db']-row['large_conversion_gain_db']}
