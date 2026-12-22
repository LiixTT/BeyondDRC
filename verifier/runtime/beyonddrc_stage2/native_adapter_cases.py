"""Explicit case-group adapters for native raw-vector OTA benches."""
from pathlib import Path
import os
import re

try:
    from .task_policy import policy
except ImportError:
    from alb_task_policy import policy

FORCE_SPARSE = False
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


def native_allows_klu(source, task_id=''):
    """Default native route; validated task/bench Sparse policies take priority."""
    slug = next((part for part in task_id.split('-') if part.startswith('adb')), task_id)
    settings = [line for line in source.splitlines()[1:] if re.match(r'^\s*\.?options?\s', line, re.I)]
    sparse_only = slug.startswith('adb') and policy(slug)['sparse_only']
    return (not sparse_only and not SPARSE_ANALYSES.intersection(analysis_commands(source))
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
