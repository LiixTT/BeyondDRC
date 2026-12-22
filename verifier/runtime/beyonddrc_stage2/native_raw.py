"""Read retained ngspice real ASCII/binary raw plots and integrate exact windows."""
import bisect
import math
import os
from pathlib import Path
import re
import struct

_DEFAULT_CHUNK_BYTES = 16 * 1024 * 1024


def _try_numpy():
    try:
        import numpy as np
        return np
    except ImportError:
        return None


def iter_raw(path, *, variables=None, chunk_bytes=_DEFAULT_CHUNK_BYTES):
    """Stream real ASCII/binary raw plots in bounded chunks, skipping complex plots."""
    if chunk_bytes <= 0:
        raise ValueError('chunk_bytes must be positive')
    wanted = {name.casefold() for name in variables} if variables is not None else None
    np_mod = _try_numpy()
    with Path(path).open('rb') as stream:
        file_size = os.fstat(stream.fileno()).st_size

        def read_line():
            raw = stream.readline()
            if not raw:
                return None
            return raw.decode('ascii').strip()

        while stream.tell() < file_size:
            header = {}
            text = read_line()
            while text == '':
                text = read_line()
            if text is None:
                break
            if not text.startswith('Title:'):
                raise ValueError('Malformed native raw plot header')
            while text != 'Variables:':
                if ':' in text:
                    key, value = text.split(':', 1)
                    header[key] = value.strip()
                text = read_line()
                if text is None:
                    raise ValueError('Truncated raw header')
            nv, np_points = int(header['No. Variables']), int(header['No. Points'])
            if nv <= 0 or np_points <= 0:
                raise ValueError('Empty native raw plot')
            var_names = []
            for index in range(nv):
                var_line = read_line()
                if var_line is None:
                    raise ValueError('Truncated raw header')
                tokens = var_line.split()
                if len(tokens) < 3 or int(tokens[0]) != index:
                    raise ValueError('Invalid raw variable index')
                var_names.append(tokens[1].casefold())
            if len(set(var_names)) != nv:
                raise ValueError('Duplicate raw variable')
            mode = read_line()
            if mode is None:
                raise ValueError('Truncated raw header')
            complex_plot = 'complex' in header['Flags'].split()
            width = 2 if complex_plot else 1
            selected = [i for i, name in enumerate(var_names) if wanted is None or name in wanted]
            if mode == 'Binary:':
                size = 8 * nv * np_points * width
                if file_size - stream.tell() < size:
                    raise ValueError('Truncated binary native raw')
                if complex_plot:
                    # EM/OP acquisition requires real plots; skip complex binary payload by direct byte offset.
                    stream.seek(size, os.SEEK_CUR)
                    continue
                vectors = {var_names[i]: [] for i in selected}
                row_bytes = 8 * nv
                pts_per_chunk = max(1, min(np_points, chunk_bytes // row_bytes))
                remaining = np_points
                while remaining > 0:
                    take = min(remaining, pts_per_chunk)
                    raw_chunk = stream.read(take * row_bytes)
                    if len(raw_chunk) != take * row_bytes:
                        raise ValueError('Truncated binary native raw')
                    if np_mod is not None:
                        arr = np_mod.frombuffer(raw_chunk, dtype=np_mod.dtype('=f8')).reshape(take, nv)
                        if not np_mod.isfinite(arr).all():
                            raise ValueError('Nonfinite native raw response')
                        for i in selected:
                            vectors[var_names[i]].extend(arr[:, i].tolist())
                    else:
                        values = struct.unpack('=' + str(take * nv) + 'd', raw_chunk)
                        if not all(math.isfinite(v) for v in values):
                            raise ValueError('Nonfinite native raw response')
                        for i in selected:
                            vectors[var_names[i]].extend(values[i::nv])
                    remaining -= take
            elif mode == 'Values:':
                vectors = None if complex_plot else {var_names[i]: [] for i in selected}
                selected_set = set(selected)
                for index in range(np_points):
                    point_line = read_line()
                    while point_line == '':
                        point_line = read_line()
                    if point_line is None:
                        raise ValueError('Truncated ASCII native raw')
                    tokens = point_line.split()
                    if len(tokens) != 2 or int(tokens[0]) != index:
                        raise ValueError('Invalid raw point index')
                    first_cell = tokens[1]
                    if complex_plot:
                        for _ in range(nv - 1):
                            cell_line = read_line()
                            while cell_line == '':
                                cell_line = read_line()
                            if cell_line is None:
                                raise ValueError('Truncated ASCII native raw')
                        continue
                    v0 = float(first_cell)
                    if not math.isfinite(v0):
                        raise ValueError('Nonfinite native raw response')
                    if 0 in selected_set:
                        vectors[var_names[0]].append(v0)
                    for var_index in range(1, nv):
                        cell_line = read_line()
                        while cell_line == '':
                            cell_line = read_line()
                        if cell_line is None:
                            raise ValueError('Truncated ASCII native raw')
                        val = float(cell_line)
                        if not math.isfinite(val):
                            raise ValueError('Nonfinite native raw response')
                        if var_index in selected_set:
                            vectors[var_names[var_index]].append(val)
                if complex_plot:
                    continue
            else:
                raise ValueError('Unknown raw encoding')
            yield {
                'name': header.get('Plotname', ''),
                'vectors': vectors,
                'scale': var_names[0],
                'point_count': np_points,
            }


def read_raw(path, *, variables=None, chunk_bytes=_DEFAULT_CHUNK_BYTES):
    return list(iter_raw(path, variables=variables, chunk_bytes=chunk_bytes))


def validate_auxiliary_op(log, plots):
    """Added OP commands cannot contaminate native row-count validators."""
    text = Path(log).read_text()
    if re.search(r'(?i)\b(fatal|error)\b|no convergence|operating point failed', text):
        raise ValueError('Auxiliary OP failed')
    counts = re.findall(r'(?im)^\s*No\. of Data Rows\s*:\s*(\d+)\s*$', text)
    # ngspice 47 prints row counts through C stdout, bypassing redirected
    # cp_out. An empty existing log is valid only with real one-point OPs.
    if (not plots or any(p['point_count'] != 1 or 'operating point' not in p.get('name', '').lower() for p in plots)
            or (text.strip() and counts != ['1'] * len(plots))):
        raise ValueError('Auxiliary OP log/raw count mismatch')


def window_average(time, values, start, stop, *, absolute=False):
    """Piecewise-linear integration, including exact zero crossings for |I|."""
    np_mod = _try_numpy()
    if np_mod is not None:
        t = np_mod.asarray(time, dtype=float)
        v = np_mod.asarray(values, dtype=float)
        if (t.ndim != 1 or v.ndim != 1 or len(t) != len(v) or len(t) < 2
                or not (math.isfinite(start) and math.isfinite(stop))
                or not (np_mod.isfinite(t).all() and np_mod.isfinite(v).all())):
            raise ValueError('Finite complete native time/current vectors required')
        if np_mod.any(np_mod.diff(t) <= 0) or not (float(t[0]) <= start < stop <= float(t[-1])):
            raise ValueError('Native averaging window outside strictly increasing trace')
        lo_idx = int(np_mod.searchsorted(t, start, side='right'))
        hi_idx = int(np_mod.searchsorted(t, stop, side='left'))
        i0 = lo_idx - 1
        v_start = float(v[i0]) if i0 == len(t) - 1 else float(v[i0] + (v[i0 + 1] - v[i0]) * (start - t[i0]) / (t[i0 + 1] - t[i0]))
        i1 = int(np_mod.searchsorted(t, stop, side='right')) - 1
        v_stop = float(v[i1]) if i1 == len(t) - 1 else float(v[i1] + (v[i1 + 1] - v[i1]) * (stop - t[i1]) / (t[i1 + 1] - t[i1]))
        mid_t = t[lo_idx:hi_idx]
        mid_v = v[lo_idx:hi_idx]
        pts_t = np_mod.empty(len(mid_t) + 2, dtype=float)
        pts_v = np_mod.empty(len(mid_v) + 2, dtype=float)
        pts_t[0], pts_t[-1] = start, stop
        pts_v[0], pts_v[-1] = v_start, v_stop
        if len(mid_t):
            pts_t[1:-1] = mid_t
            pts_v[1:-1] = mid_v
        dt = pts_t[1:] - pts_t[:-1]
        a = pts_v[:-1]
        b = pts_v[1:]
        if absolute:
            cross = (a * b) < 0
            seg = np_mod.empty_like(dt)
            if np_mod.any(cross):
                ac, bc = a[cross], b[cross]
                seg[cross] = dt[cross] * (ac * ac + bc * bc) / (2.0 * (np_mod.abs(ac) + np_mod.abs(bc)))
            nocross = ~cross
            if np_mod.any(nocross):
                seg[nocross] = dt[nocross] * (np_mod.abs(a[nocross]) + np_mod.abs(b[nocross])) * 0.5
            area = float(np_mod.sum(seg))
        else:
            area = float(np_mod.sum(dt * (a + b) * 0.5))
        return area / (stop - start)
    if len(time) != len(values) or len(time) < 2 or not all(math.isfinite(x) for x in (*time, *values, start, stop)):
        raise ValueError('Finite complete native time/current vectors required')
    if any(b <= a for a, b in zip(time, time[1:])) or not time[0] <= start < stop <= time[-1]:
        raise ValueError('Native averaging window outside strictly increasing trace')
    def at(t):
        i = bisect.bisect_right(time, t) - 1
        if i == len(time) - 1:
            return values[i]
        return values[i] + (values[i + 1] - values[i]) * (t - time[i]) / (time[i + 1] - time[i])
    points = [(start, at(start))] + [(t, v) for t, v in zip(time, values) if start < t < stop] + [(stop, at(stop))]
    area = 0.0
    for (left, a), (right, b) in zip(points, points[1:]):
        if absolute and a * b < 0:
            area += (right - left) * (a * a + b * b) / (2 * (abs(a) + abs(b)))
        else:
            area += (right - left) * ((abs(a) + abs(b)) if absolute else (a + b)) / 2
    return area / (stop - start)
