"""Automatic physical-member construction helpers on proven native RC extraction."""
from __future__ import annotations

from pathlib import Path
import re


def extraction_inputs(context):
    from beyonddrc_stage2.runtime_helpers import extract_rcx
    source = context.get('source', {})
    nested = source.get('source', {})
    evidence = {**nested, **source}
    if not all(evidence.get(key) for key in ('ext_path', 'res_ext_path', 'ext_sha256', 'res_ext_sha256')):
        folder = context['out'] / 'binding-extraction'
        folder.mkdir()
        rcx, evidence = extract_rcx(context['task'], context['gds'], folder)
    else:
        rcx = context['rcx']
    return rcx, Path(evidence['ext_path']), Path(evidence['res_ext_path']), evidence


def official_passive_sources(bindings, pdk_root):
    """Load literal official subcircuit closures used by sheet/C-density clones."""
    base = Path(pdk_root) / 'libs.ref/sky130_fd_pr/spice'
    sources = {}
    pending = {b['model'] for b in bindings.values() if b['kind'] in ('res', 'cap')}
    while pending:
        model = pending.pop()
        if model in sources:
            continue
        matches = []
        for path in sorted(base.glob(model + '*.spice')):
            text = path.read_text()
            if re.search(r'(?im)^\s*\.subckt\s+' + re.escape(model) + r'(?:\s|$)', text):
                matches.append(text)
        unique = set(matches)
        if len(unique) != 1:
            raise ValueError('Unique official passive model source required: ' + model)
        source = unique.pop()
        sources[model] = source
        if '__res_' in model:
            for line in source.splitlines():
                if line.lstrip().lower().startswith('x'):
                    pending.update(
                        t for t in line.split()[1:]
                        if t.startswith('sky130_fd_pr__res_') and t not in sources
                    )
    return sources


def automatic_execution_inputs(context, bound_path, native, bindings, substrate_fields):
    """Produce extraction-proven EM branch geometry and terminal binding maps."""
    from beyonddrc_stage2.protocol_v1_1_acquisition import branch_geometry_context, em_extraction_context
    from beyonddrc_stage2.native_perturbation_adapter import digest

    geometry_context = branch_geometry_context(context, {}, context['rcx'])
    source = context.get('source', {})
    if context.get('em_extraction') or any(source.get(k) for k in ('ext_path', 'res_ext_path')):
        geometry_context['em_extraction'] = em_extraction_context(context, {}, bound_path)
        geometry_context['terminal_binding_provenance'] = {
            'status': 'extraction_verified',
            **geometry_context['em_extraction']['hashes'],
        }
    out = {
        'pex_branch_geometry': geometry_context.get('pex_branch_geometry', {}),
        'pex_branch_geometry_rcx_sha256': digest(bound_path),
        'branch_geometry_provenance': geometry_context['branch_geometry_provenance'],
    }
    for key in ('em_extraction', 'terminal_binding_provenance'):
        if key in geometry_context:
            out[key] = geometry_context[key]
    if geometry_context.get('terminal_binding_provenance', {}).get('status') == 'fail_closed':
        raise ValueError(geometry_context['terminal_binding_provenance']['reason'])
    if geometry_context['branch_geometry_provenance']['status'] == 'fail_closed':
        raise ValueError(geometry_context['branch_geometry_provenance']['reason'])
    return out
