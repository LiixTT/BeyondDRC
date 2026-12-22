"""Native load-envelope and regulation observation adapters."""

from pathlib import Path
from types import SimpleNamespace

RECIPES = ('adb07', 'adb29')


def bindings(slug, spec):
    if slug == 'adb07':
        return ldo_bindings(spec)
    field = spec.metric
    if field in ('gain_10hz_db', 'ugb_hz', 'offset_v', 'power_w'):
        return {'bindings': [['light', field]]}
    if field == 'phase_margin_deg':
        return {'bindings': [[group, field] for group in ('light', 'heavy', 'guard')]}
    if field == 'ugb_recross_count':
        return {'bindings': [['derived', 'ugb_recross_count']]}
    pairs = {'settle_err_v': ('err_rise_end_v', 'err_fall_end_v'),
             'settle_s': ('settle_rise_s', 'settle_fall_s'),
             'slew_v_per_us': ('slew_rise_v_per_us', 'slew_fall_v_per_us')}
    if field in pairs:
        return {'bindings': [['step', name] for name in pairs[field]]}
    if field in sum(pairs.values(), ()):
        return {'bindings': [['step', field]]}
    if field in ('cmrr_1khz_db', 'cmrr_1mhz_db', 'cmrr_rsig_1mhz_db',
                 'psrr_1khz_db', 'psrr_1mhz_db', 'input_noise_vrms'):
        return {'bindings': [['cpn', field]], 'native_scope_axis': 'REPRESENTATIVE'}
    raise ValueError('Unreviewed load adapter observation: '+spec.key)


def run(native, corners, plan):
    if plan.get('task_id', 'sky130-adb29-test').split('-')[1] == 'adb07':
        return run_ldo(native, corners, plan)
    result = {}
    for corner in corners:
        point = (corner['name'].lower(), corner['voltage_v'], int(corner['temperature_c']))
        index = native['SUPPLIES'].index(point[1]) * len(native['TEMPERATURES']) + native['TEMPERATURES'].index(point[2])
        row = {}
        for group, bench, fields in (('light', 'tb_ac_light.spi', 'LIGHT_METRICS'),
                                      ('heavy', 'tb_ac_heavy.spi', 'HEAVY_METRICS'),
                                      ('step', 'tb_step.spi', 'STEP_METRICS')):
            observed = native['run_batch'](bench, native[fields], point[0], (index,))
            if len(observed) != 1 or observed[0]['name'] != native['point_name'](point[0], index):
                raise ValueError('Native load batch identity mismatch')
            row[group] = observed[0]
        row['guard'] = native['run_guard'](point[0])
        row['derived'] = {'ugb_recross_count': sum(int(row[group]['returns_above_0db'])
            for group in ('light', 'heavy', 'guard'))}
        if point in native['REPRESENTATIVE']:
            row['cpn'] = native['run_cpn'](point)
        result[corner['name']] = row
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}


def ldo_bindings(spec):
    field = spec.metric
    aliases = {'dropout_v_at_30ma': 'dropout_v'}
    field = aliases.get(field, field)
    if field == 'quiescent_current_a':
        return {'bindings': [], 'native_job_prefix': 'pvt_dc',
                'native_fields': ['quiescent_current_min_a', 'quiescent_current_max_a']}
    groups = {'pvt_dc': ('output_error_max_v', 'line_regulation_v_per_v', 'load_regulation_v_per_a'),
              'dropout': ('dropout_v',), 'loop': ('dc_loop_gain_db', 'phase_margin_deg', 'loop_ugb_hz'),
              'psrr': ('psrr_100hz_db', 'psrr_1khz_db', 'psrr_100khz_db', 'psrr_1mhz_db'),
              'noise': ('output_noise_rms_v',),
              'zout': ('zout_1khz_ohm', 'zout_100khz_ohm', 'zout_peak_ohm'),
              'startup': ('startup_t90_s', 'startup_settling_after_ramp_s', 'startup_overshoot_v')}
    if field in ('excursion_v', 'settling_time_s'):
        group = spec.scope.removeprefix('all_')
        if group not in ('load_tran', 'line_tran'):
            raise ValueError('Unreviewed LDO transient scope')
    else:
        group = next((g for g, fields in groups.items() if field in fields), None)
    if group is None:
        raise ValueError('Unreviewed LDO observation: '+spec.key)
    return {'bindings': [], 'native_job_prefix': group, 'native_fields': [field]}


def selected_ldo_jobs(jobs, corner):
    # DC, dropout and line-step decks contain intrinsic VIN sweeps. Their job
    # VIN is a deck-construction placeholder, not an independent anchor.
    return [dict(job) for job in jobs
            if job['corner'].upper() == corner['name'] and job['temp'] == corner['temperature_c']
            and (job['vin'] == corner['voltage_v'] or job['group'] in ('pvt_dc', 'dropout_pvt')
                 or job['group'].startswith('line_tran'))]


def run_ldo(native, corners, plan):
    args = SimpleNamespace(design=Path(native['DESIGN']), model=Path(native.get('MODEL') or
        '/foss/pdks/sky130A/libs.tech/ngspice/sky130.lib.spice'),
        benches=Path(native['__file__']).parent, ngspice='ngspice')
    jobs = native['jobs'](native['SPEC'], False)
    result = {}
    for corner in corners:
        selected = selected_ldo_jobs(jobs, corner)
        if selected != plan['jobs_by_corner'][corner['name']]:
            raise ValueError('Native LDO schedule changed')
        rows = []
        for job in selected:
            row = native['run_one'](job, args, native['SPEC'])
            if row.get('returncode') != 0:
                raise ValueError('Native LDO simulation failed: '+str(row.get('diagnostic')))
            rows.append(row)
        result[corner['name']] = {'jobs': rows}
    return result, {'status': 'fail_closed', 'reason': 'Full native port-current envelope not yet bound'}
