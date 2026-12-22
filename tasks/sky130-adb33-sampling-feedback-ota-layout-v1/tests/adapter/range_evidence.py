"""Reconcile the two native DC sweeps, operating point and stitched transfer output."""
from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path


# The prepared TT template uses a literal /app/circuit.spi placeholder. All executable
# controls, circuit elements, sweep grids, solver tolerances and output directives are bound.
_RECORDED_TEMPLATE_SHA256 = 'd6f46710565266289696738c5f6d14a8f810f8723386e387be96623375ffe8a4'
_NEIGHBOR_TEMPLATE_SHA256 = 'ef6a09c69064fe6300f26a6938604d4dbc971e683ac40b5f9c39b04d76d1bdc2'
_FINE_TEMPLATE_SHA256 = '8a22e90631c7378e11a341a3f267eaf8bd92ce94844d2eaaa0cc6f49c406f9ad'
_NEIGHBOR_FILES = ('recovery_from_lower.txt', 'recovery_from_upper.txt')
_OUTPUT_ROWS = {'positive_sweep.txt': 27, 'negative_sweep.txt': 27, 'recovery_op.txt': 1, 'transfer.txt': 53}


def _numeric_rows(path, count, columns=4):
    if path.is_symlink() or not path.is_file():
        raise ValueError('Missing or linked native range evidence')
    rows = [tuple(map(float, line.split())) for line in path.read_text().splitlines()]
    if len(rows) != count or any(len(r) != columns or not all(map(math.isfinite, r)) for r in rows):
        raise ValueError('Invalid native range evidence dimensions')
    if columns == 8:
        for _, _, vo, _, vp, vn, supply, ground in rows:
            if abs(vo - (vp - vn)) > 1e-11 or abs(supply - 1.8) > 1e-11 or abs(ground) > 1e-11:
                raise ValueError('Inconsistent native output or supply voltages')
    return rows


def _valid_bias(vo, vid):
    return abs(vo) <= 1.8 and abs(vid) <= 0.01


def _increasing(left, right):
    return left[1] < right[1] and left[2] < right[2]


def _isolated_reversal(curve):
    """Return the unique interior point whose removal restores both orderings."""
    edges = [i for i in range(len(curve)-1) if not _increasing(curve[i], curve[i+1])]
    if not edges:
        return None
    if len(edges) == 1 and edges[0] in (0, len(curve)-2):
        raise ValueError('Range reversal also admits an endpoint explanation')
    candidates = [i for i in (edges[0], edges[0]+1)
                  if 0 < i < len(curve)-1 and all(e in (i-1, i) for e in edges)
                  and _increasing(curve[i-1], curve[i+1])]
    if len(candidates) != 1:
        raise ValueError('Range reversal cannot be attributed to a unique internal point')
    return candidates[0]


def _same_bias(a, b):
    # The native deck has 1e-6 reltol on a 1 V scale and a 0.01 V/V feedback gain.
    return abs(a[1] - b[1]) <= 1e-6 and abs(a[2] - b[2]) <= 1e-8


def _servo_locked(sample):
    target, vo, vid = sample
    return _valid_bias(vo, vid) and abs(vid - (85e-6 + .01 * (target - vo))) <= 1e-11


def _in_rail(row):
    vp, vn, supply, ground = row[4:]
    return ground <= vp <= supply and ground <= vn <= supply


def _agree(samples):
    return all(_same_bias(a, b) for i, a in enumerate(samples) for b in samples[:i])


def _confirm_recovery(work, original, index, op, columns):
    """Validate the raw branch evidence, returning the exact executed DC table sizes."""
    expected_files = {}
    if not _servo_locked(op[1:4]) or (columns == 8 and not _in_rail(op)):
        raise ValueError('Invalid independent operating point')

    def sweep(direction, factor):
        side = 'lower' if direction == 1 else 'upper'
        name = f'recovery_from_{side}.txt' if factor == 1 else f'recovery_fine_{side}_{factor}.txt'
        count = 2 * factor + 1
        expected_files[work / name] = count
        rows = _numeric_rows(work / name, count, columns)
        neighbor = original[index - direction]
        if not _same_bias(rows[0][1:4], neighbor[1:4]):
            raise ValueError('Recovery started on a different branch')
        for j, row in enumerate(rows):
            expected = neighbor[1] + j * direction * 0.05 / factor
            if (row[0] != row[1] or abs(row[1] - expected) > 8 * math.ulp(1.0)
                    or not _servo_locked(row[1:4])):
                raise ValueError('Invalid recovery sweep grid or feedback')
            if columns == 8 and (factor > 1 or j != factor) and not _in_rail(row):
                raise ValueError('Out-of-rail recovery sweep')
        return rows[factor]

    centers = [sweep(1, 1), sweep(-1, 1)]
    if _agree([op[1:4], *(c[1:4] for c in centers)]):
        if columns == 8 and not all(_in_rail(c) for c in centers):
            raise ValueError('Recovered output out of rail')
        return expected_files
    if columns != 8 or _in_rail(original[index]):
        raise ValueError('Inconsistent native branches')
    physical = [c for c in centers if _in_rail(c)]
    if len(physical) != 1 or not _same_bias(physical[0][1:4], op[1:4]):
        raise ValueError('No unique in-rail continuation matching the independent OP')
    fine = [sweep(direction, factor)[1:4] for factor in (4, 8) for direction in (1, -1)]
    if not _agree([op[1:4], *fine]):
        raise ValueError('Two-resolution directional recovery disagrees')
    return expected_files


def _matches_native_gain(curve):
    # ngspice's quadratic deriv() uses centered differences on this uniform DC grid
    # and one-sided endpoint derivatives. The shared 2*step cancels in their ratio.
    for i, row in enumerate(curve):
        if i == 0:
            samples, weights = curve[:3], (-3, 4, -1)
        elif i == len(curve) - 1:
            samples, weights = curve[-3:], (1, -4, 3)
        else:
            samples, weights = curve[i-1:i+2], (-1, 0, 1)
        dvo = sum(w * s[1] for w, s in zip(weights, samples))
        dvid = sum(w * s[3] for w, s in zip(weights, samples))
        if dvid == 0.0:
            return False
        gain_db = 20 * math.log10(max(dvo / dvid, 1e-12))
        if not math.isclose(row[2], gain_db, rel_tol=0.0, abs_tol=1e-8):
            return False
    return True


def _matches_reported_crossings(curve, log):
    peak = max(row[2] for row in curve)
    target = peak - 3
    surviving = {'open_loop_gain_peak_db': peak, 'gain_3db_db': target}
    for a, b in zip(curve, curve[1:]):
        if a[2] < target <= b[2] and 'output_range_min_v' not in surviving:
            surviving['output_range_min_v'] = a[1] + (b[1] - a[1]) * (target - a[2]) / (b[2] - a[2])
        if a[2] >= target > b[2]:
            surviving['output_range_max_v'] = a[1] + (b[1] - a[1]) * (target - a[2]) / (b[2] - a[2])
    names = {'output_range_min_v', 'output_range_max_v', 'gain_3db_db', 'open_loop_gain_peak_db'}
    missing = names - surviving.keys()
    reported_missing = re.findall(r'(?m)^Error: measure (\w+) find\(AT\) : out of interval\s*$', log)
    if sorted(missing) != sorted(reported_missing):
        return False
    for name in names:
        result = re.findall(rf'(?m)^{name}\s*=\s*([^\s]+)\s*$', log)
        if name in missing:
            if result:
                return False
        elif len(result) != 1 or not math.isclose(float(result[0]), surviving[name], rel_tol=1e-11, abs_tol=1e-12):
            return False
    return True


def recorded_sweep_outputs(deck, root, work, row, analyses, log, wrdata, log_analyses):
    """Return file-to-row bindings only on positive proof of the exact native program and observations."""
    from beyonddrc_stage2 import sim_runtime

    if not row or row.get('returncode') != 0 or row.get('failure_reason') is not None:
        return None
    dut = root.resolve() / 'perturbed.spice'
    include = f'.include "{dut}"'
    if deck.count(include) != 1 or dut.is_symlink() or not dut.is_file():
        return None
    template = deck.replace(include, '.include "/app/circuit.spi"')
    digest = hashlib.sha256(template.encode()).hexdigest()
    fine_supported = digest == _FINE_TEMPLATE_SHA256
    neighbors_supported = fine_supported or digest == _NEIGHBOR_TEMPLATE_SHA256
    if not neighbors_supported and digest != _RECORDED_TEMPLATE_SHA256:
        return None
    declared = ['dc', 'dc', 'dc', 'dc', 'op'] if neighbors_supported else ['dc', 'dc', 'op']
    if fine_supported:
        declared += ['dc'] * 4
    if (analyses != declared or not re.search(r'(?m)^ngspice-\d+ done\s*$', log)
            or row.get('work') != str(work) or row.get('deck') != 'deck.spi'):
        return None
    paths = {work / name: count for name, count in _OUTPUT_ROWS.items()}
    optional = {work / name: 3 for name in _NEIGHBOR_FILES} if neighbors_supported else {}
    if fine_supported:
        optional.update({work / f'recovery_fine_{side}_{factor}.txt': 2 * factor + 1
                         for factor in (4, 8) for side in ('lower', 'upper')})
    if set(wrdata) != paths.keys() | optional.keys() or any(p.is_symlink() for p in wrdata):
        return None
    # Both hashes are from the accepted native solver invocation. Include closure also
    # binds the PDK and the exact perturbed DUT, independently of the directory label.
    if (sim_runtime._solver_agnostic_deck_sha256(deck) != row.get('canonical_deck_sha256')
            or sim_runtime._included_netlists_sha256(deck, cwd=work) != row.get('netlist_sha256')
            or not re.fullmatch(r'[0-9a-f]{64}', str(row.get('netlist_sha256')))):
        return None
    try:
        columns = 8 if fine_supported else 4
        positive, negative, op_rows, curve = [
            _numeric_rows(work / name, count, 4 if name == 'transfer.txt' else columns)
            for name, count in _OUTPUT_ROWS.items()
        ]
        # DC file columns are the native scale, target, differential output, and input difference.
        # Both independent scans start at zero; the positive scan supplies the stitched center.
        for direction, samples in ((1, positive), (-1, negative)):
            if any(row[0] != row[1] or abs(row[1] - direction * i * 0.05) > 1e-12 for i, row in enumerate(samples)):
                return None
        original = list(reversed(negative[1:])) + positive
        joined = [r[1:4] for r in original]
        invalid = [i for i, (_, vo, vid) in enumerate(joined) if not _valid_bias(vo, vid)]
        if len(invalid) > 1:
            return None
        target, op_vo, op_vid = op_rows[0][1:4]
        reversal = _isolated_reversal(joined) if neighbors_supported and not invalid else None
        index = invalid[0] if invalid else reversal
        requested = joined[index][0] if index is not None else 0.0
        if abs(target - requested) > 8 * math.ulp(max(abs(requested), 1.0)) or not _valid_bias(op_vo, op_vid):
            return None
        counts = [27, 27, 1]
        executed = ['dc', 'dc', 'op']
        if reversal is not None:
            recovery = _confirm_recovery(work, original, reversal, op_rows[0], columns)
            paths.update(recovery)
            counts = [27, 27, 3, 3, 1] + list(recovery.values())[2:]
            executed = ['dc', 'dc', 'dc', 'dc', 'op'] + ['dc'] * (len(recovery) - 2)
        if any(p.exists() for p in optional if p not in paths):
            return None
        if ([n for _, n in log_analyses] != counts
                or any(actual not in (None, kind) for (actual, _), kind in zip(log_analyses, executed))):
            return None
        if index is not None:
            joined[index] = (requested, op_vo, op_vid)
        if any((r[0], r[1], r[3]) != v for r, v in zip(curve, joined)):
            return None
        if any(a[1] >= b[1] or a[3] >= b[3] for a, b in zip(curve, curve[1:])):
            return None
        if not _matches_native_gain(curve) or not _matches_reported_crossings(curve, log):
            return None
    except (OSError, ValueError, OverflowError):
        return None
    return paths, executed


def missing_measurements(cleaned):
    return set(re.findall(
        r'(?m)^Error: measure (output_range_(?:min|max)_v) find\(AT\) : out of interval\s*$', cleaned,
    ))


def valid_failure(exc_type, exc_msg, verified_range_missing):
    import ast
    cmfb_prefix = 'Incomplete native CMFB observation: '
    if verified_range_missing and (exc_type != 'ValueError' or not exc_msg.startswith(cmfb_prefix)):
        return False
    if verified_range_missing is not None and exc_msg.startswith(cmfb_prefix):
        try:
            missing = ast.literal_eval(exc_msg[len(cmfb_prefix):])
        except (SyntaxError, ValueError):
            return False
        if not isinstance(missing, dict) or set(missing) != {'tt'} or not isinstance(missing['tt'], list):
            return False
        if not all(isinstance(name, str) for name in missing['tt']):
            return False
        if verified_range_missing and sorted(missing['tt']) != sorted(verified_range_missing):
            return False
        if not verified_range_missing and any(n in ('output_range_min_v', 'output_range_max_v') for n in missing['tt']):
            return False

    return True
