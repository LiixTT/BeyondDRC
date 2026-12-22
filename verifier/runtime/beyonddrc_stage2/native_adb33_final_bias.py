"""Read and check the original native analyses' measured operating points after a conditional retry."""
import hashlib
import json
import math
from pathlib import Path
import re

RAILS = ('v(vss)', 'v(vdd)', 'v(voutp)', 'v(voutn)', 'i(vdd)')
LOOP = RAILS + ('v(vinp)', 'v(vinn)', 'v(vocm)', 'i(vss)', 'i(vinp)', 'i(vinn)', 'i(vocm)')
CMFB = RAILS + ('v(routp)', 'v(routn)', 'time')
RESET = RAILS + ('time',)
EXPECTED = {'loop': {'dc-power','ac-loop'}, 'cmfb_recovery': {'tran-zero'},
            'cmrr_psrr': {'dm_0.001','cm_0.001','psrrp','psrrn','dm_5000','cm_5000'},
            'reset': {'tran-zero'}}
NUMBER = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'


def taps(label, vectors, plot, *, transient=False):
    # The AC command already produced a real OP under keepopinfo. Restore the exact
    # AC plot before the driver's measurements or waveform writes.
    readout = (['set alb_signed_ac = $curplot', 'setplot previous'] if plot == 'AC Operating Point' else [])
    readout.append('echo alb_final_bias_begin ' + label + ' $curplot $curplotname')
    readout += ['print ' + name + ('[0]' if transient else '') for name in vectors]
    readout.append('echo alb_final_bias_end')
    if plot == 'AC Operating Point':
        readout.append('setplot $alb_signed_ac')
    return '\n'.join(readout)+'\n'


def _once(source, anchor, updated):
    if source.count(anchor) != 1:
        raise ValueError('Unreviewed native bias readout anchor: ' + anchor[:65])
    return source.replace(anchor,updated,1)


def final_readout(source, bench):
    if bench in ('cmrr_psrr','loop'):
        source=_once(source,'.control\n','.options keepopinfo\n.control\n')
    if bench == 'loop':
        source=_once(source,'\nop\nlet output_common_mode_error_v',
                     '\nop\n'+taps('dc-power',LOOP,'Operating Point')+'let output_common_mode_error_v')
        anchor='ac dec 30 10 100G\n'
        return _once(source,anchor,anchor+taps('ac-loop',LOOP,'AC Operating Point'))
    if bench == 'cmfb_recovery':
        save='.save v(routn) v(routp) v(vocm) v(voutn) v(voutp)'
        source=_once(source,save,save+' v(vdd) v(vss) i(vdd)')
        anchor='tran 70p 150n 0 70p\n'
        return _once(source,anchor,anchor+taps('tran-zero',CMFB,'Transient Analysis',transient=True))
    if bench == 'reset':
        save='.save v(vocm) v(voutn) v(voutp) v(vinp) v(vinn) v(reset)'
        source=_once(source,save,save+' v(vdd) v(vss) i(vdd)')
        anchor='tran 70p 185n 0 70p\n'
        return _once(source,anchor,anchor+taps('tran-zero',RESET,'Transient Analysis',transient=True))
    if bench == 'cmrr_psrr':
        save='.save v(voutp) v(voutn) v(dm) v(cm) v(vdd) v(vss)'
        source=_once(source,save,save+' i(vdd)')
        pattern=r'(?m)^([ \t]*ac dec 1 1k 1Meg\n)([ \t]*let resp = v\(voutp\)-v\(voutn\)\n[ \t]*wrdata (dm_\{\$rs\}|cm_\{\$rs\}|psrrp|psrrn)\.dat )'
        def insert(m):
            return m[1]+taps(m[3],RAILS,'AC Operating Point')+m[2]
        source,n=re.subn(pattern,insert,source)
        if n!=4: raise ValueError('Incomplete native rejection readout coverage')
        return source
    raise ValueError('Unsupported signed bias bench')


def final_observations(log, bench):
    expected=EXPECTED[bench]
    vectors=LOOP if bench=='loop' else (CMFB if bench=='cmfb_recovery' else (RESET if bench=='reset' else RAILS))
    is_tran=bench in ('cmfb_recovery', 'reset')
    opening='alb_final_bias_begin '
    closing='alb_final_bias_end'
    groups={}
    plot_ids=set()
    frame=None
    for line in log.splitlines():
        line=line.strip()
        if line.startswith(opening):
            if frame is not None: raise ValueError('Nested native bias record')
            key, plotid, kind=line[len(opening):].split(' ',2)
            expected_kind='Transient Analysis' if is_tran else ('Operating Point' if key=='dc-power' else 'AC Operating Point')
            plot_prefix='tran' if is_tran else 'op'
            if (key not in expected or key in groups or kind!=expected_kind
                    or plotid in plot_ids or not re.fullmatch(plot_prefix+r'[1-9]\d*',plotid)):
                raise ValueError('Unexpected native operating point identity: '+line)
            plot_ids.add(plotid)
            frame={}
        elif line==closing:
            if frame is None or set(frame)!=set(vectors): raise ValueError('Incomplete native bias record')
            groups[key]=frame
            frame=None
        elif frame is not None and line:
            m=re.fullmatch(r'([^\s=]+)\s*=\s*('+NUMBER+r')',line)
            if not m: raise ValueError('Malformed native bias readout: '+line[:120])
            name=m[1]
            if is_tran:
                if not name.endswith('[0]'): raise ValueError('Transient bias must be sample zero')
                name=name[:-3]
            value=float(m[2])
            if name not in vectors or name in frame or not math.isfinite(value): raise ValueError('Invalid native bias value')
            frame[name]=value
    if frame is not None or set(groups)!=expected: raise ValueError('Missing scored native bias observations')
    return groups


def verify_final(output, decisions, receipt, corner, state_fn):
    output=Path(output)
    report={}
    for row in decisions:
        if not row['triggered']: continue
        name=row['bench']
        folder=output/'pvt'/corner.name.lower()/name
        bench=json.loads((folder/'result.json').read_text())
        actual=receipt['by_key'][corner.name+':deck@'+name]
        if (type(bench.get('exit')) is not int or bench['exit']!=0 or bench.get('complete') is not True
                or actual.get('winning_solver')!=row['solver'] or actual.get('observed_solvers')!=[row['solver']]
                or type(actual.get('returncode')) is not int or actual['returncode']!=0
                or actual.get('valid_output') is not True):
            raise ValueError('Incomplete or solver-mismatched scored native bias: '+name)
        bound=[r for r in receipt.get('records',[]) if isinstance(r,dict)
               and r.get('corner')==corner.name and r.get('deck_stem')=='deck@'+name]
        if (len(bound)!=1 or bound[0].get('work')!=str(folder.resolve())
                or bound[0].get('deck')!='deck.spi' or bound[0].get('winning_solver')!=row['solver']
                or type(bound[0].get('returncode')) is not int or bound[0]['returncode']!=0
                or bound[0].get('valid_output') is not True):
            raise ValueError('Native bias belongs to a different or incomplete execution: '+name)
        source=(folder/'deck.spi').read_text()
        vntol=float(re.search(r'\bvntol=([0-9.eE+-]+)',source).group(1))
        abstol=float(re.search(r'\babstol=([0-9.eE+-]+)',source).group(1))
        groups=final_observations((folder/'run.log').read_text(), name)
        for label,values in groups.items():
            status=state_fn(name,values,corner.voltage_v,vntol,abstol)
            if (status['outside_rails'] or not status['powered'] or ('time' in values and values['time']!=0.)):
                raise ValueError('Recovered branch is invalid in the scored native analysis: '+name+'/'+label)
        report[name]={'groups':groups,'deck_sha256':hashlib.sha256((folder/'deck.spi').read_bytes()).hexdigest(),
                      'log_sha256':hashlib.sha256((folder/'run.log').read_bytes()).hexdigest(),
                      'native_invocation_id':bound[0].get('invocation_id')}
    return report
