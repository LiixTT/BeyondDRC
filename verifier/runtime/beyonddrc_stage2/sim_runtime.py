"""Lossless ngspice simulation runtime primitives (strictly Python stdlib-only).

Provides:
- PID-reuse-safe process-group isolation and parallel mapping (`ordered_map`, `worker_env`,
  `available_cpus`, `run_isolated_subprocess`, `terminate_process_groups`).
- Solver routing and KLU -> Sparse pseudo-transient-OP fail-closed recovery.
- Circuit-aware Pruned SKY130 PDK caching with automatic fail-closed retry on full PDK.
- Minimal `install_native_hook` + `native_call` (corner-lib injection, KLU/sparse routing,
  pruned SKY130 PDK, and optional `skip_tran_only` pure `.tran` baseline copy).
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid

try:
    from .native_adapter_cases import analysis_commands, native_allows_klu, simulation_init
except ImportError:
    from alb_native_cases import analysis_commands, native_allows_klu, simulation_init

_DEFAULT_TIGHT_TOLERANCES = {
    'reltol': '1e-6',
    'abstol': '1e-15',
    'vntol': '1e-9',
}
_ALLOWED_TOLERANCE_KEYS = frozenset({
    'reltol', 'abstol', 'vntol', 'chgtol', 'gmin', 'gminsteps', 'srcsteps', 'itl1', 'itl2', 'itl4',
})
_TOL_NUMBER_RE = re.compile(
    r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?(?:meg|[tgkmunpf])?$',
    re.IGNORECASE,
)
_TOL_FINITE_RE = re.compile(
    r'^(?P<num>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)(?:meg|[tgkmunpf])?$',
    re.IGNORECASE,
)


def _validate_tolerance_map(raw):
    import math as _math
    validated = {}
    for k, v in raw.items():
        key = str(k).strip().lower()
        if key not in _ALLOWED_TOLERANCE_KEYS:
            raise ValueError(f'Unsupported SPICE tolerance option key: {k!r}')
        if isinstance(v, bool):
            raise ValueError(f'Invalid boolean value for SPICE tolerance option {key!r}')
        val = str(v).strip()
        if not val or not _TOL_NUMBER_RE.fullmatch(val):
            raise ValueError(f'Invalid numeric value for SPICE tolerance option {key!r}: {v!r}')
        m = _TOL_FINITE_RE.fullmatch(val)
        if m is None or not _math.isfinite(float(m.group('num'))):
            raise ValueError(f'Non-finite value for SPICE tolerance option {key!r}: {v!r}')
        validated[key] = val
    if not validated:
        raise ValueError('Tolerance override mapping must not be empty')
    return validated


def _parse_tolerance_override_env(env=None):
    environ = os.environ if env is None else env
    raw = str(environ.get('ALB_TOLERANCE_OVERRIDE', '') or '').strip()
    if not raw:
        return None
    if raw.lower() == 'tight':
        return dict(_DEFAULT_TIGHT_TOLERANCES)
    if raw.startswith('{'):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError('ALB_TOLERANCE_OVERRIDE JSON must decode to an object')
        return _validate_tolerance_map(parsed)
    pairs = {}
    for token in re.split(r'[\s,]+', raw):
        if not token:
            continue
        if '=' not in token:
            raise ValueError(f'Invalid ALB_TOLERANCE_OVERRIDE token: {token!r}')
        k, v = token.split('=', 1)
        pairs[k] = v
    return _validate_tolerance_map(pairs)


def _inject_tight_tolerances(source, tolerances=None):
    tol_map = dict(_DEFAULT_TIGHT_TOLERANCES) if tolerances is None else _validate_tolerance_map(tolerances)
    if not source:
        return source, False
    lines = source.splitlines(keepends=True)
    in_control = False
    replaced_keys = set()
    first_dot_opt_idx = None
    first_control_idx = None
    out = []
    for idx, ln in enumerate(lines):
        if idx == 0:
            out.append(ln)
            continue
        stripped = ln.strip()
        low = stripped.lower()
        if re.match(r'^\.control\b', low):
            in_control = True
            if first_control_idx is None:
                first_control_idx = len(out)
            out.append(ln)
            continue
        if re.match(r'^\.endc\b', low):
            in_control = False
            out.append(ln)
            continue
        if stripped.startswith(('*', ';', '$')):
            out.append(ln)
            continue
        is_dot_opt = (not in_control) and bool(re.match(r'^\.options?\b', low))
        is_ctrl_opt = in_control and bool(re.match(r'^options?\b', low))
        if is_dot_opt or is_ctrl_opt:
            updated = ln
            for key, val in tol_map.items():
                pat = re.compile(rf'\b{re.escape(key)}\s*=\s*[^\s;]+', re.IGNORECASE)
                if pat.search(updated):
                    updated = pat.sub(f'{key}={val}', updated)
                    replaced_keys.add(key)
            if is_dot_opt and first_dot_opt_idx is None:
                first_dot_opt_idx = len(out)
            out.append(updated)
            continue
        out.append(ln)
    missing = [f'{k}={v}' for k, v in tol_map.items() if k not in replaced_keys]
    if missing:
        suffix = ' '.join(missing)
        if first_dot_opt_idx is not None:
            target = out[first_dot_opt_idx]
            newline = '\r\n' if target.endswith('\r\n') else ('\n' if target.endswith('\n') else '')
            body = target[:-len(newline)] if newline else target
            out[first_dot_opt_idx] = f'{body} {suffix}{newline}'
        else:
            opt_line = f'.options {suffix}\n'
            if first_control_idx is not None:
                out.insert(first_control_idx, opt_line)
            else:
                insert_pos = 1 if out else 0
                if insert_pos == 1 and not out[0].endswith('\n'):
                    out[0] = out[0] + '\n'
                out.insert(insert_pos, opt_line)
    result = ''.join(out)
    return result, (result != source)

PDK_INIT = 'set skywaterpdk\nset ng_nomodcheck\noption noinit\nset num_threads=1\n'
THREAD_ENV = dict.fromkeys(('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'ALB_WORKERS'), '1')
DEFAULT_SIM_TIMEOUT_SEC = 600
SPICE_TIMEOUT_POLICY = 'floor_600s'
DEFAULT_HEDGE_DELAY_SEC = 45.0
DEFAULT_HEAVY_DECK_THRESHOLD = 30000
DEFAULT_MAX_SPARSE_THREADS = 4
HARD_MAX_SPARSE_THREADS = 8
_ORIGINAL_SUBPROCESS_RUN = subprocess.run


class StaleEpochPreempted(Exception):
    """Internal retry signal; a variant's solver epoch was superseded."""


class CombinedCancelEvent:
    """Cancel speculative work for either a global epoch or a local dependency retry."""

    def __init__(self, *events):
        self.events = events

    def is_set(self):
        return any(event is not None and event.is_set() for event in self.events)


_EPOCH_CANCEL_LOCAL = threading.local()


def current_epoch_cancel_event():
    return getattr(_EPOCH_CANCEL_LOCAL, 'event', None)


@contextmanager
def epoch_cancel_scope(event):
    """Bind cancellation to variant work only; None explicitly shields SB/capture work."""
    previous = current_epoch_cancel_event()
    _EPOCH_CANCEL_LOCAL.event = event
    try:
        yield
    finally:
        _EPOCH_CANCEL_LOCAL.event = previous


_SUBPROCESS_POLL_LOCAL = threading.local()


@contextmanager
def subprocess_poll_scope(callback):
    """Observe committed driver receipts in the parent while a child is running."""
    previous = getattr(_SUBPROCESS_POLL_LOCAL, 'callback', None)
    _SUBPROCESS_POLL_LOCAL.callback = callback
    try:
        yield
    finally:
        _SUBPROCESS_POLL_LOCAL.callback = previous


def _poll_subprocess_receipts():
    callback = getattr(_SUBPROCESS_POLL_LOCAL, 'callback', None)
    if callback is not None:
        callback()


def check_epoch_cancelled():
    event = current_epoch_cancel_event()
    if event is not None and event.is_set():
        raise StaleEpochPreempted('Variant solver epoch preempted')


def _wait_with_epoch_cancel(event, timeout):
    if current_epoch_cancel_event() is None:
        return event.wait(timeout=timeout)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        check_epoch_cancelled()
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return event.is_set()
        if event.wait(timeout=0.05 if remaining is None else min(0.05, remaining)):
            check_epoch_cancelled()
            return True


def reject_retired_alter_batch(alter_batch):
    """Fail fast whenever retired alter_batch=True is passed to any Python API entrypoint."""
    if alter_batch:
        raise ValueError('alter_batch has been retired; use parallel_pruned_cold (alter_batch=False)')


def resolve_sim_timeout(native_timeout=None, *, env=None):
    """Apply configurable offline sim_timeout_sec floor (default 600s) without lowering larger limits."""
    environ = os.environ if env is None else env
    raw = environ.get('ALB_SIM_TIMEOUT_SEC')
    floor = None
    if raw is not None and str(raw).strip():
        floor = int(raw)
        if floor <= 0:
            raise ValueError('ALB_SIM_TIMEOUT_SEC must be a positive integer')
    if native_timeout is None:
        return floor
    if floor is None:
        return native_timeout
    return max(int(native_timeout), floor)


def _linux_proc_identity(pid):
    stat_path = Path(f'/proc/{pid}/stat')
    if not stat_path.is_file():
        return None
    try:
        raw_stat = stat_path.read_text(errors='replace')
        rparen = raw_stat.rfind(')')
        if rparen < 0:
            return None
        fields = raw_stat[rparen + 2:].split()
        if len(fields) < 20:
            return None
        ppid = int(fields[1])
        pgid = int(fields[2])
        start_ticks = fields[19]
        cmd_raw = Path(f'/proc/{pid}/cmdline').read_bytes()
        cmdline = cmd_raw.replace(b'\x00', b' ').decode('utf-8', errors='replace').strip()
        if not cmdline:
            lparen = raw_stat.find('(')
            cmdline = raw_stat[lparen + 1:rparen] if lparen >= 0 else ''
        return {'pid': int(pid), 'ppid': ppid, 'pgid': pgid, 'start_time': f'proc:{start_ticks}', 'cmdline': cmdline}
    except (OSError, ValueError):
        return None


def _list_process_table():
    """Return {pid: {pid, ppid, pgid, start_time, cmdline}} for live processes."""
    table = {}
    if Path('/proc').is_dir() and Path('/proc/self/stat').is_file():
        for entry in Path('/proc').iterdir():
            if entry.name.isdigit():
                ident = _linux_proc_identity(int(entry.name))
                if ident is not None:
                    table[ident['pid']] = ident
        if table:
            return table
    try:
        out = subprocess.run(
            ['ps', '-eo', 'pid=,ppid=,pgid=,lstart=,command='],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=False,
        ).stdout or ''
    except (OSError, subprocess.SubprocessError):
        return table
    for line in out.splitlines():
        parts = line.strip().split(None, 8)
        if len(parts) < 9:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        start_time = ' '.join(parts[3:8])
        cmdline = parts[8]
        table[pid] = {'pid': pid, 'ppid': ppid, 'pgid': pgid, 'start_time': start_time, 'cmdline': cmdline}
    return table


def process_identity(pid):
    """Return verified {pid, ppid, pgid, start_time, cmdline} for a live PID, or None."""
    pid = int(pid)
    linux = _linux_proc_identity(pid)
    if linux is not None:
        return linux
    try:
        out = subprocess.run(
            ['ps', '-o', 'ppid=,pgid=,lstart=,command=', '-p', str(pid)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=False,
        ).stdout or ''
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        parts = line.strip().split(None, 7)
        if len(parts) < 8:
            continue
        try:
            ppid, pgid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        return {
            'pid': pid, 'ppid': ppid, 'pgid': pgid,
            'start_time': ' '.join(parts[2:7]), 'cmdline': parts[7],
        }
    return None


def register_child_process(pgid_file, pid, *, pgid=None, cmdline_marker=None, lineage=None):
    """Append a PID-reuse-safe JSONL identity entry (with scope lineage) to pgid_file."""
    if pgid_file is None:
        return None
    ident = process_identity(pid)
    if ident is None:
        return None
    if lineage is None:
        lineage = [tok for tok in os.environ.get('ALB_CHILD_PGID_LINEAGE', '').split(',') if tok]
    else:
        lineage = [str(tok) for tok in lineage if tok]
    entry = {
        'pid': int(pid),
        'pgid': int(pgid if pgid is not None else ident['pgid']),
        'start_time': ident['start_time'],
        'cmdline': str(cmdline_marker) if cmdline_marker else ident['cmdline'],
        'lineage': lineage,
    }
    path = Path(pgid_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(entry, sort_keys=True) + '\n')
        stream.flush()
    return entry


def _descendants_from_table(table, root_pid):
    children = {}
    for pid, row in table.items():
        children.setdefault(row['ppid'], []).append(pid)
    desc = set()
    stack = [root_pid]
    while stack:
        current = stack.pop()
        for child in children.get(current, ()):
            if child not in desc:
                desc.add(child)
                stack.append(child)
    return desc


def _read_recorded_entries(pgid_file, *, scope_id=None):
    """Read structured identity entries (filtered by scope_id lineage when given); ignore bare integers."""
    entries = []
    if pgid_file is None:
        return entries
    path = Path(pgid_file)
    if not path.is_file():
        return entries
    try:
        data = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return entries
    for line in data.splitlines():
        token = line.strip()
        if not token or not token.startswith('{'):
            # Refuse bare unverified integers to prevent signaling recycled PGIDs.
            continue
        try:
            row = json.loads(token)
        except ValueError:
            continue
        if (isinstance(row, dict)
                and isinstance(row.get('pid'), int) and not isinstance(row.get('pid'), bool) and row['pid'] > 1
                and isinstance(row.get('pgid'), int) and not isinstance(row.get('pgid'), bool) and row['pgid'] > 1
                and isinstance(row.get('start_time'), str) and row['start_time'].strip()):
            if scope_id is not None:
                row_lineage = row.get('lineage')
                if not isinstance(row_lineage, list) or scope_id not in row_lineage:
                    continue
            entries.append(row)
    return entries


def _cmdline_matches(recorded_marker, live_cmdline):
    if not recorded_marker:
        return True
    marker = recorded_marker.strip().lower()
    if not marker:
        return True
    live = (live_cmdline or '').lower()
    return marker in live or Path(marker.split()[0]).name in live


def _verified_targets(table, *, root_pid=None, root_start_time=None, entries=(),
                      retained=None, own_pid=None, own_pgid=None):
    """Select live verified PIDs/PGIDs and retain discovered identities across reparenting."""
    own_pid = os.getpid() if own_pid is None else own_pid
    own_pgid = os.getpgrp() if own_pgid is None else own_pgid
    verified_pids = set()
    verified_pgids = set()

    def _record_live(pid):
        row = table.get(pid)
        if row is None or pid <= 1 or pid == own_pid:
            return
        verified_pids.add(pid)
        if row['pgid'] > 1 and row['pgid'] != own_pgid:
            verified_pgids.add(row['pgid'])
        if retained is not None and pid not in retained:
            retained[pid] = {
                'pid': pid, 'pgid': row['pgid'],
                'start_time': row['start_time'], 'cmdline': row['cmdline'],
            }

    if root_pid is not None and int(root_pid) > 1 and int(root_pid) != own_pid:
        rp = int(root_pid)
        row = table.get(rp)
        if row is not None and (root_start_time is None or row['start_time'] == root_start_time):
            _record_live(rp)
            for dpid in _descendants_from_table(table, rp):
                _record_live(dpid)
    for entry in entries:
        ep = entry['pid']
        eg = entry['pgid']
        est = entry['start_time']
        ecmd = entry.get('cmdline', '')
        matched_any = False
        row = table.get(ep)
        if row is not None and ep != own_pid and row['start_time'] == est and _cmdline_matches(ecmd, row['cmdline']):
            _record_live(ep)
            if row['pgid'] == eg and eg != own_pgid:
                verified_pgids.add(eg)
            for dpid in _descendants_from_table(table, ep):
                _record_live(dpid)
            matched_any = True
        if not matched_any and eg != own_pgid:
            for pid, prow in table.items():
                if pid != own_pid and prow['pgid'] == eg and prow['start_time'] == est and _cmdline_matches(ecmd, prow['cmdline']):
                    _record_live(pid)
                    verified_pgids.add(eg)
    if retained:
        for rpid, rident in list(retained.items()):
            row = table.get(rpid)
            if row is not None and rpid != own_pid and row['start_time'] == rident['start_time']:
                verified_pids.add(rpid)
                if row['pgid'] > 1 and row['pgid'] != own_pgid:
                    verified_pgids.add(row['pgid'])
                for dpid in _descendants_from_table(table, rpid):
                    _record_live(dpid)
    return verified_pids, verified_pgids


def terminate_process_groups(root_pid=None, *, pgids=(), pgid_file=None, grace_sec=2.0,
                             root_start_time=None, scope_id=None, owned_process=None):
    """PID-reuse-safe SIGTERM -> grace -> SIGKILL retaining discovered identities across reparenting."""
    own_pgid = os.getpgrp()
    own_pid = os.getpid()
    retained = {}
    entries = _read_recorded_entries(pgid_file, scope_id=scope_id)
    table = _list_process_table()
    target_pids, target_pgids = _verified_targets(
        table, root_pid=root_pid, root_start_time=root_start_time, entries=entries,
        retained=retained, own_pid=own_pid, own_pgid=own_pgid,
    )
    # A private Popen child that has not been waited/reaped cannot have its PID
    # recycled, even where /proc and ps are unavailable. The caller owns wait();
    # do NOT poll/reap it until the entire process group has received SIGKILL.
    owned_pgid = (owned_process.pid if owned_process is not None
                  and owned_process.returncode is None and owned_process.pid == root_pid
                  and root_pid not in (own_pid, own_pgid) else None)
    if owned_pgid is not None:
        target_pgids.add(owned_pgid)
    if not target_pgids and not target_pids:
        return []
    for pgid in sorted(target_pgids):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in sorted(target_pids):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.monotonic() + max(0.0, float(grace_sec))
    while time.monotonic() < deadline:
        entries = _read_recorded_entries(pgid_file, scope_id=scope_id)
        table = _list_process_table()
        target_pids, target_pgids = _verified_targets(
            table, root_pid=root_pid, root_start_time=root_start_time, entries=entries,
            retained=retained, own_pid=own_pid, own_pgid=own_pgid,
        )
        if not target_pids and not target_pgids and owned_pgid is None:
            return []
        time.sleep(0.05)
    entries = _read_recorded_entries(pgid_file, scope_id=scope_id)
    table = _list_process_table()
    target_pids, target_pgids = _verified_targets(
        table, root_pid=root_pid, root_start_time=root_start_time, entries=entries,
        retained=retained, own_pid=own_pid, own_pgid=own_pgid,
    )
    if owned_pgid is not None:
        target_pgids.add(owned_pgid)
    for pgid in sorted(target_pgids):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in sorted(target_pids):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    kill_deadline = time.monotonic() + 0.5
    while time.monotonic() < kill_deadline:
        table = _list_process_table()
        target_pids, target_pgids = _verified_targets(
            table, root_pid=root_pid, root_start_time=root_start_time, entries=entries,
            retained=retained, own_pid=own_pid, own_pgid=own_pgid,
        )
        if not target_pids and not target_pgids:
            break
        time.sleep(0.02)
    return sorted(target_pids | target_pgids)


def run_isolated_subprocess(command, *, cwd=None, env=None, timeout=None, text=True,
                            pgid_file=None, grace_sec=2.0):
    """Run a subprocess in a new session with lineage-scoped PGID registration."""
    check_epoch_cancelled()
    run_env = dict(os.environ if env is None else env)
    if subprocess.run is not _ORIGINAL_SUBPROCESS_RUN:
        return subprocess.run(
            command, cwd=cwd, env=run_env, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=text, timeout=timeout,
        )
    inherited_pgid_file = run_env.get('ALB_CHILD_PGID_FILE')
    created_pgid_file = False
    if pgid_file is not None:
        active_pgid_file = Path(pgid_file).resolve()
        active_pgid_file.parent.mkdir(parents=True, exist_ok=True)
        run_env['ALB_CHILD_PGID_FILE'] = str(active_pgid_file)
    elif inherited_pgid_file:
        active_pgid_file = Path(inherited_pgid_file).resolve()
        active_pgid_file.parent.mkdir(parents=True, exist_ok=True)
        run_env['ALB_CHILD_PGID_FILE'] = str(active_pgid_file)
    elif cwd is not None:
        active_pgid_file = (Path(cwd) / f'.alb-pgids-{os.getpid()}-{time.monotonic_ns()}-{uuid.uuid4().hex[:8]}.txt').resolve()
        active_pgid_file.parent.mkdir(parents=True, exist_ok=True)
        run_env['ALB_CHILD_PGID_FILE'] = str(active_pgid_file)
        created_pgid_file = True
    else:
        active_pgid_file = None

    parent_lineage = [tok for tok in run_env.get('ALB_CHILD_PGID_LINEAGE', '').split(',') if tok]
    my_scope_id = uuid.uuid4().hex
    child_lineage = [*parent_lineage, my_scope_id]
    run_env['ALB_CHILD_PGID_LINEAGE'] = ','.join(child_lineage)

    proc = subprocess.Popen(
        command, cwd=cwd, env=run_env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=text, start_new_session=True,
    )
    root_ident = register_child_process(
        active_pgid_file, proc.pid, pgid=proc.pid,
        cmdline_marker=Path(str(command[0])).name if command else None,
        lineage=child_lineage,
    )
    if root_ident is None:
        root_ident = process_identity(proc.pid)
    root_start_time = root_ident['start_time'] if root_ident else None
    try:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            _poll_subprocess_receipts()
            check_epoch_cancelled()
            remaining = None if deadline is None else max(0, deadline - time.monotonic())
            poll_timeout = remaining
            if (current_epoch_cancel_event() is not None
                    or getattr(_SUBPROCESS_POLL_LOCAL, 'callback', None) is not None):
                poll_timeout = 0.05 if remaining is None else min(0.05, remaining)
            try:
                stdout, _ = proc.communicate(timeout=poll_timeout)
                _poll_subprocess_receipts()
                check_epoch_cancelled()
                break
            except subprocess.TimeoutExpired as exc:
                check_epoch_cancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    exc.timeout = timeout
                    raise
        return subprocess.CompletedProcess(command, proc.returncode, stdout, None)
    except subprocess.TimeoutExpired as exc:
        terminate_process_groups(
            proc.pid, pgid_file=active_pgid_file, grace_sec=grace_sec,
            root_start_time=root_start_time, scope_id=my_scope_id, owned_process=proc,
        )
        try:
            partial_out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                partial_out, _ = proc.communicate(timeout=2)
            except Exception:
                partial_out = exc.output
        exc.output = partial_out
        exc.stdout = partial_out
        raise
    except BaseException as exc:
        terminate_process_groups(
            proc.pid, pgid_file=active_pgid_file,
            grace_sec=min(grace_sec, 0.1) if isinstance(exc, StaleEpochPreempted) else grace_sec,
            root_start_time=root_start_time, scope_id=my_scope_id, owned_process=proc,
        )
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
        raise
    finally:
        terminate_process_groups(
            proc.pid, pgid_file=active_pgid_file, grace_sec=min(grace_sec, 0.5),
            root_start_time=root_start_time, scope_id=my_scope_id,
        )
        if created_pgid_file and active_pgid_file is not None:
            active_pgid_file.unlink(missing_ok=True)


def _effective_allows_klu(source, task_id='', preferred_solver=None):
    """Consistent KLU eligibility across solver entry and init.

    Strictly honors `SPARSE_ONLY_TASKS`, incompatible analyses, and `.option sparse`
    via `native_allows_klu(source, task_id)`: an explicit `preferred_solver='klu'`
    never overrides a validated Sparse-only task or deck policy.
    """
    if preferred_solver == 'sparse':
        return False
    return native_allows_klu(source, str(task_id or ''))


def worker_env(work, extra=None):
    merged = {**os.environ, **(extra or {}), **THREAD_ENV, 'SPICE_USERINIT_DIR': str(Path(work).resolve())}
    pool = current_sim_slot_pool()
    if pool is not None and pool.shared_file is not None and 'ALB_SLOT_POOL_FILE' not in merged:
        merged['ALB_SLOT_POOL_FILE'] = str(pool.shared_file)
    return merged


def available_cpus():
    """Affinity/cgroup-aware capacity, without a fixed machine-size ceiling."""
    limits = [os.cpu_count() or 1]
    try:
        limits.append(len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    try:
        quota, period = Path('/sys/fs/cgroup/cpu.max').read_text().split()
        if quota != 'max':
            limits.append(max(1, int(quota) // int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    for parent in ('/sys/fs/cgroup/cpu', '/sys/fs/cgroup/cpu,cpuacct'):
        try:
            quota = int((Path(parent) / 'cpu.cfs_quota_us').read_text())
            period = int((Path(parent) / 'cpu.cfs_period_us').read_text())
            if quota > 0:
                limits.append(max(1, quota // period))
        except (OSError, ValueError, ZeroDivisionError):
            pass
    return max(1, min(limits))


def resolve_cpu_budget(requested=None, *, env=None):
    """Resolve effective CPU budget respecting cpuset/cgroup, ALB_MAX_CPUS, and --workers."""
    environ = os.environ if env is None else env
    limits = [available_cpus()]
    for key in ('ALB_MAX_CPUS',):
        raw = environ.get(key)
        if raw is not None and str(raw).strip():
            val = int(str(raw).strip())
            if val < 1:
                raise ValueError(f'{key} must be a positive integer')
            limits.append(val)
    if requested is not None:
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise ValueError('requested CPU budget must be a positive integer')
        limits.append(requested)
    return max(1, min(limits))


def _pid_is_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class _SharedSlotLedger:
    """Cross-process fcntl-locked slot ledger with dead-PID pruning (never leaks on SIGKILL)."""

    def __init__(self, path, capacity):
        self.path = Path(path)
        self.capacity = int(capacity)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open('a+', encoding='utf-8') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            raw = stream.read().strip()
            if not raw:
                payload = {'capacity': self.capacity, 'holders': {}, 'waiters': 0}
                stream.seek(0)
                stream.write(json.dumps(payload, sort_keys=True))
                stream.truncate()
                stream.flush()

    @staticmethod
    def _load_pruned(stream):
        stream.seek(0)
        raw = stream.read().strip()
        if not raw:
            return {'capacity': 1, 'holders': {}, 'waiters': 0}
        try:
            data = json.loads(raw)
        except ValueError:
            return {'capacity': 1, 'holders': {}, 'waiters': 0}
        holders = data.get('holders')
        if not isinstance(holders, dict):
            holders = {}
        live = {}
        for tok, info in holders.items():
            if not isinstance(info, dict):
                continue
            pid = info.get('pid')
            slots = info.get('slots', 0)
            if isinstance(pid, int) and isinstance(slots, int) and slots > 0 and _pid_is_alive(pid):
                live[tok] = {'pid': pid, 'slots': slots}
        return {
            'capacity': max(1, int(data.get('capacity', 1))),
            'holders': live,
            'waiters': max(0, int(data.get('waiters', 0))),
        }

    @staticmethod
    def _save(stream, data):
        stream.seek(0)
        stream.write(json.dumps(data, sort_keys=True))
        stream.truncate()
        stream.flush()

    def sync_host_usage(self, token, active_slots, waiters):
        try:
            with self.path.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = self._load_pruned(stream)
                data['capacity'] = self.capacity
                data['waiters'] = max(0, int(waiters))
                if active_slots > 0:
                    data['holders'][token] = {'pid': os.getpid(), 'slots': int(active_slots)}
                else:
                    data['holders'].pop(token, None)
                self._save(stream, data)
        except OSError:
            pass

    def try_reserve_host(
        self,
        token,
        min_slots,
        max_slots,
        current_host_active,
        waiters,
        *,
        min_spare_for_boost=0,
        allow_with_waiters=False,
        adaptive=False,
        prefer_boost=False,
    ):
        """Atomically check external usage AND update host reservation under ONE exclusive flock.

        Never releases the ledger flock between reading external holders and writing the host's
        updated slot count, preventing host + child oversubscription under tight budgets.
        """
        try:
            with self.path.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = self._load_pruned(stream)
                data['capacity'] = self.capacity
                ext_used = sum(h['slots'] for tok, h in data['holders'].items() if tok != token)
                free = max(0, self.capacity - int(current_host_active) - ext_used)
                waiters_i = max(0, int(waiters))
                min_i = max(1, int(min_slots))
                max_i = max(min_i, int(max_slots))
                boost_floor = max(min_i, int(min_spare_for_boost))
                granted = 0
                if adaptive:
                    if free >= min_i:
                        if prefer_boost and max_i > min_i and waiters_i == 0 and free >= boost_floor:
                            granted = min(max_i, free)
                        else:
                            granted = min_i
                else:
                    if (allow_with_waiters or waiters_i == 0) and free >= boost_floor:
                        cand = min(max_i, free)
                        if cand >= min_i:
                            granted = cand
                new_active = int(current_host_active) + granted
                data['waiters'] = waiters_i
                if new_active > 0:
                    data['holders'][token] = {'pid': os.getpid(), 'slots': new_active}
                else:
                    data['holders'].pop(token, None)
                self._save(stream, data)
                return granted
        except OSError:
            return 0

    @classmethod
    def try_borrow(cls, path, min_slots, max_slots, *, min_spare_for_boost=0):
        """Non-blockingly reserve between min_slots and max_slots from shared file; returns (token, granted)."""
        p = Path(path)
        if not p.is_file():
            return None, 0
        token = f'{os.getpid()}:{uuid.uuid4().hex[:10]}'
        try:
            with p.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = cls._load_pruned(stream)
                if data['waiters'] > 0:
                    return None, 0
                used = sum(h['slots'] for h in data['holders'].values())
                free = max(0, data['capacity'] - used)
                if free < max(int(min_slots), int(min_spare_for_boost)):
                    return None, 0
                granted = min(int(max_slots), free)
                if granted < int(min_slots):
                    return None, 0
                data['holders'][token] = {'pid': os.getpid(), 'slots': granted}
                cls._save(stream, data)
                return token, granted
        except OSError:
            return None, 0

    @classmethod
    def release_token(cls, path, token):
        if not token:
            return
        p = Path(path)
        if not p.is_file():
            return
        try:
            with p.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = cls._load_pruned(stream)
                if token in data['holders']:
                    data['holders'].pop(token, None)
                    cls._save(stream, data)
        except OSError:
            pass

    @classmethod
    def hold_deferred(cls, path, slots=1):
        """Record an unconditional deferred slot hold token for a live un-reaped thread."""
        p = Path(path)
        if not p.is_file():
            return None
        need = max(1, int(slots))
        token = f'deferred:{os.getpid()}:{uuid.uuid4().hex[:10]}'
        try:
            with p.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = cls._load_pruned(stream)
                data['holders'][token] = {'pid': os.getpid(), 'slots': need}
                cls._save(stream, data)
                return token
        except OSError:
            return None

    @classmethod
    def external_used(cls, path, own_token):
        p = Path(path)
        if not p.is_file():
            return 0
        try:
            with p.open('r+', encoding='utf-8') as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                data = cls._load_pruned(stream)
                return sum(h['slots'] for tok, h in data['holders'].items() if tok != own_token)
        except OSError:
            return 0


class SimSlotPool:
    """FIFO weighted CPU-budget-respecting slot pool for ngspice threads & Python workers.

    Guarantees at every instant:
        sum(active_ngspice_threads) + active_python_em_workers <= cpu_budget
    Leaf-only acquisition guarantees deadlock freedom; non-blocking `try_acquire`
    and `try_acquire_up_to` support dual-solver hedging and tail-core borrowing
    without ever oversubscribing or deadlocking.
    """

    def __init__(self, capacity: int | None = None, *, respect_cpu_budget: bool = False, shared_file=None):
        if capacity is None:
            resolved = resolve_cpu_budget()
        else:
            if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 1:
                raise ValueError('SimSlotPool capacity must be a positive integer')
            resolved = int(capacity)
            if respect_cpu_budget:
                resolved = min(resolved, resolve_cpu_budget())
            else:
                raw_max = os.environ.get('ALB_MAX_CPUS')
                if raw_max is not None and str(raw_max).strip():
                    val = int(str(raw_max).strip())
                    if val < 1:
                        raise ValueError('ALB_MAX_CPUS must be a positive integer')
                    resolved = min(resolved, val)
        self.capacity = max(1, resolved)
        self._available = self.capacity
        self._active = 0
        self._peak_active = 0
        self._cond = threading.Condition()
        self._waiters = []
        self._waiter_seq = 0
        self._local = threading.local()
        self.shared_file = Path(shared_file) if shared_file is not None else None
        self._shared_token = f'host:{os.getpid()}:{uuid.uuid4().hex[:8]}'
        self._ledger = _SharedSlotLedger(self.shared_file, self.capacity) if self.shared_file is not None else None

    @property
    def cpu_budget(self) -> int:
        return self.capacity

    @property
    def peak_active(self) -> int:
        with self._cond:
            return self._peak_active

    @property
    def active(self) -> int:
        with self._cond:
            return self._active

    @property
    def available(self) -> int:
        with self._cond:
            return self._available

    @property
    def waiters(self) -> int:
        with self._cond:
            return len(self._waiters)

    def _sync_shared_locked(self):
        if self._ledger is not None:
            self._ledger.sync_host_usage(self._shared_token, self._active, len(self._waiters))

    def _effective_available_locked(self):
        avail = self._available
        if self._ledger is not None:
            ext = _SharedSlotLedger.external_used(self.shared_file, self._shared_token)
            avail = max(0, min(avail, self.capacity - self._active - ext))
        return avail

    def _enqueue_waiter_locked(self, priority: int, ticket):
        seq = self._waiter_seq
        self._waiter_seq += 1
        entry = (int(priority), seq, ticket)
        idx = len(self._waiters)
        while idx > 0 and self._waiters[idx - 1][:2] > entry[:2]:
            idx -= 1
        self._waiters.insert(idx, entry)
        return entry

    def _remove_waiter_locked(self, entry):
        try:
            self._waiters.remove(entry)
        except ValueError:
            pass

    @contextmanager
    def acquire(self, slots: int = 1, *, priority: int | None = None):
        need = max(1, min(int(slots), self.capacity))
        eff_prio = current_sim_slot_priority() if priority is None else int(priority)
        ticket = object()
        with self._cond:
            entry = self._enqueue_waiter_locked(eff_prio, ticket)
            self._sync_shared_locked()
            try:
                while True:
                    check_epoch_cancelled()
                    while self._waiters[0][2] is not ticket or self._available < need:
                        self._cond.wait(timeout=0.05 if self._ledger is not None or current_epoch_cancel_event() is not None else None)
                        check_epoch_cancelled()
                    if self._ledger is not None:
                        granted = self._ledger.try_reserve_host(
                            self._shared_token,
                            need,
                            need,
                            self._active,
                            len(self._waiters) - 1,
                            allow_with_waiters=True,
                        )
                        if granted < need:
                            self._cond.wait(timeout=0.05)
                            continue
                    self._waiters.pop(0)
                    self._available -= need
                    self._active += need
                    if self._active > self._peak_active:
                        self._peak_active = self._active
                    if self._ledger is None:
                        self._sync_shared_locked()
                    self._cond.notify_all()
                    break
            except BaseException:
                self._remove_waiter_locked(entry)
                self._sync_shared_locked()
                self._cond.notify_all()
                raise
        frame = {'remaining': need}
        leases = getattr(self._local, 'leases', None)
        if leases is None:
            leases = []
            self._local.leases = leases
        leases.append(frame)
        try:
            yield need
        finally:
            leases.pop()
            to_release = frame['remaining']
            if to_release > 0:
                with self._cond:
                    self._available += to_release
                    self._active -= to_release
                    self._sync_shared_locked()
                    self._cond.notify_all()

    def _try_acquire_lease(self, slots: int = 1):
        """Non-blocking acquisition returning `(granted, idempotent_release_fn)`."""
        need = max(1, int(slots))
        granted = 0
        with self._cond:
            if not self._waiters and need <= self._available:
                if self._ledger is not None:
                    granted = self._ledger.try_reserve_host(
                        self._shared_token, need, need, self._active, 0,
                    )
                else:
                    granted = need
                if granted:
                    self._available -= granted
                    self._active += granted
                    if self._active > self._peak_active:
                        self._peak_active = self._active
        released = False

        def _release():
            nonlocal released
            if not granted:
                return
            with self._cond:
                if released:
                    return
                released = True
                self._available += granted
                self._active -= granted
                self._sync_shared_locked()
                self._cond.notify_all()

        return granted, _release

    @contextmanager
    def try_acquire(self, slots: int = 1):
        """Non-blocking acquisition: grants `slots` only when zero waiters and budget permits, else 0."""
        granted, release = self._try_acquire_lease(slots)
        try:
            yield granted
        finally:
            release()

    def _try_acquire_up_to_lease(self, max_extra: int, *, min_spare_for_boost: int = 3, thread_cap: int = HARD_MAX_SPARSE_THREADS):
        """Non-blockingly borrow up to `max_extra` idle tail slots, returning `(granted, release_fn)`."""
        cap_extra = max(0, min(int(max_extra), max(0, int(thread_cap) - 1)))
        granted = 0
        if cap_extra > 0:
            floor = max(1, int(min_spare_for_boost))
            with self._cond:
                if not self._waiters and self._available >= floor:
                    if self._ledger is not None:
                        granted = self._ledger.try_reserve_host(
                            self._shared_token,
                            1,
                            min(cap_extra, self._available),
                            self._active,
                            0,
                            min_spare_for_boost=floor,
                        )
                    else:
                        granted = min(cap_extra, self._available)
                    if granted:
                        self._available -= granted
                        self._active += granted
                        if self._active > self._peak_active:
                            self._peak_active = self._active
        released = False

        def _release():
            nonlocal released
            if not granted:
                return
            with self._cond:
                if released:
                    return
                released = True
                self._available += granted
                self._active -= granted
                self._sync_shared_locked()
                self._cond.notify_all()

        return granted, _release

    @contextmanager
    def try_acquire_up_to(self, max_extra: int, *, min_spare_for_boost: int = 3, thread_cap: int = HARD_MAX_SPARSE_THREADS):
        """Non-blockingly borrow up to `max_extra` idle tail slots (for callers already holding 1 slot)."""
        granted, release = self._try_acquire_up_to_lease(
            max_extra, min_spare_for_boost=min_spare_for_boost, thread_cap=thread_cap,
        )
        try:
            yield granted
        finally:
            release()

    @contextmanager
    def acquire_adaptive(
        self,
        min_slots: int = 1,
        max_slots: int = 1,
        *,
        prefer_threads: bool = False,
        min_spare_for_boost: int = 4,
        thread_cap: int = HARD_MAX_SPARSE_THREADS,
        priority: int | None = None,
    ):
        """Priority-aware acquire `min_slots`, dynamically boosting up to `max_slots` in idle tail phases."""
        min_need = max(1, min(int(min_slots), self.capacity))
        max_need = max(min_need, min(int(max_slots), int(thread_cap), self.capacity))
        boost_floor = max(min_need, int(min_spare_for_boost))
        eff_prio = current_sim_slot_priority() if priority is None else int(priority)
        ticket = object()
        with self._cond:
            entry = self._enqueue_waiter_locked(eff_prio, ticket)
            self._sync_shared_locked()
            try:
                while True:
                    check_epoch_cancelled()
                    while self._waiters[0][2] is not ticket or self._available < min_need:
                        self._cond.wait(timeout=0.05 if self._ledger is not None or current_epoch_cancel_event() is not None else None)
                        check_epoch_cancelled()
                    remaining_waiters = len(self._waiters) - 1
                    want_boost = bool(prefer_threads and max_need > min_need and remaining_waiters == 0)
                    if self._ledger is not None:
                        granted = self._ledger.try_reserve_host(
                            self._shared_token,
                            min_need,
                            min(max_need, self._available) if want_boost else min_need,
                            self._active,
                            remaining_waiters,
                            min_spare_for_boost=boost_floor,
                            allow_with_waiters=True,
                            adaptive=True,
                            prefer_boost=want_boost,
                        )
                        if granted < min_need:
                            self._cond.wait(timeout=0.05)
                            continue
                    else:
                        if want_boost and self._available >= boost_floor:
                            granted = min(max_need, self._available)
                        else:
                            granted = min_need
                    self._waiters.pop(0)
                    self._available -= granted
                    self._active += granted
                    if self._active > self._peak_active:
                        self._peak_active = self._active
                    self._cond.notify_all()
                    break
            except BaseException:
                self._remove_waiter_locked(entry)
                self._sync_shared_locked()
                self._cond.notify_all()
                raise
        frame = {'remaining': granted}
        leases = getattr(self._local, 'leases', None)
        if leases is None:
            leases = []
            self._local.leases = leases
        leases.append(frame)
        try:
            yield granted
        finally:
            leases.pop()
            to_release = frame['remaining']
            if to_release > 0:
                with self._cond:
                    self._available += to_release
                    self._active -= to_release
                    self._sync_shared_locked()
                    self._cond.notify_all()

    def detach_active_slot(self, slots: int = 1):
        """Transfer ownership of `slots` held by this thread into a deferred idempotent releaser.

        Detaches from the innermost active `acquire()` / `acquire_adaptive()` lease frame so
        exiting the caller's `with` block does NOT release a still-running racer's CPU slot.
        If no thread-local frame is active, places a direct deferred hold on `_active`/`_available`
        until the returned releaser is called.
        """
        need = max(1, int(slots))
        leases = getattr(self._local, 'leases', None)
        detached = 0
        if leases:
            for frame in reversed(leases):
                rem = frame['remaining']
                if rem > 0:
                    take = min(rem, need - detached)
                    frame['remaining'] = rem - take
                    detached += take
                    if detached >= need:
                        break
        extra_hold = need - detached
        if extra_hold > 0:
            with self._cond:
                self._available -= extra_hold
                self._active += extra_hold
                if self._active > self._peak_active:
                    self._peak_active = self._active
                self._sync_shared_locked()
        released = False

        def _release():
            nonlocal released
            with self._cond:
                if released:
                    return
                released = True
                self._available += need
                self._active -= need
                self._sync_shared_locked()
                self._cond.notify_all()

        return _release


_SIM_SLOT_LOCK = threading.Lock()
_SIM_SLOT_STACK: list[SimSlotPool] = []
_SIM_SLOT_PRIORITY_LOCAL = threading.local()


def current_sim_slot_priority() -> int:
    stack = getattr(_SIM_SLOT_PRIORITY_LOCAL, 'stack', None)
    return int(stack[-1]) if stack else 0


@contextmanager
def sim_slot_priority(priority: int):
    """Set thread-local SimSlotPool scheduling priority (lower integer = higher priority; propagated in ordered_map)."""
    stack = getattr(_SIM_SLOT_PRIORITY_LOCAL, 'stack', None)
    if stack is None:
        stack = []
        _SIM_SLOT_PRIORITY_LOCAL.stack = stack
    stack.append(int(priority))
    try:
        yield
    finally:
        stack.pop()


def current_sim_slot_pool():
    with _SIM_SLOT_LOCK:
        return _SIM_SLOT_STACK[-1] if _SIM_SLOT_STACK else None


@contextmanager
def sim_slot_scope(capacity: int | None = None, *, enable_shared_file: bool = True, respect_cpu_budget: bool = True):
    shared_path = None
    if enable_shared_file:
        shared_path = Path(tempfile.gettempdir()) / f'alb-slot-pool-{os.getpid()}-{uuid.uuid4().hex[:10]}.json'
    pool = SimSlotPool(capacity, respect_cpu_budget=respect_cpu_budget, shared_file=shared_path)
    with _SIM_SLOT_LOCK:
        _SIM_SLOT_STACK.append(pool)
    try:
        yield pool
    finally:
        with _SIM_SLOT_LOCK:
            if _SIM_SLOT_STACK and _SIM_SLOT_STACK[-1] is pool:
                _SIM_SLOT_STACK.pop()
            elif pool in _SIM_SLOT_STACK:
                _SIM_SLOT_STACK.remove(pool)
        if shared_path is not None:
            shared_path.unlink(missing_ok=True)


@contextmanager
def acquire_sim_slots(slots: int = 1, *, priority: int | None = None):
    pool = current_sim_slot_pool()
    if pool is None:
        yield max(1, int(slots))
        return
    with pool.acquire(slots, priority=priority) as granted:
        yield granted


@contextmanager
def acquire_adaptive_sim_slots(
    min_slots: int = 1,
    max_slots: int = 1,
    *,
    prefer_threads: bool = False,
    min_spare_for_boost: int = 4,
    thread_cap: int = HARD_MAX_SPARSE_THREADS,
):
    """Acquire weighted slots with dynamic tail-core borrowing when spare CPU budget is idle."""
    pool = current_sim_slot_pool()
    if pool is not None:
        with pool.acquire_adaptive(
            min_slots=min_slots,
            max_slots=max_slots,
            prefer_threads=prefer_threads,
            min_spare_for_boost=min_spare_for_boost,
            thread_cap=thread_cap,
        ) as granted:
            yield granted
        return
    budget = resolve_cpu_budget()
    min_need = max(1, min(int(min_slots), budget))
    max_need = max(min_need, min(int(max_slots), int(thread_cap), budget))
    if prefer_threads and max_need > min_need and budget >= max(min_need, int(min_spare_for_boost)):
        yield max_need
    else:
        yield min_need


def _acquire_extra_slot_lease(max_extra: int = 1, *, slot_pool=None, env=None, min_spare_for_boost: int = 1):
    """Non-blockingly borrow extra slots returning `(granted, idempotent_release_fn)`."""
    pool = slot_pool if slot_pool is not None else current_sim_slot_pool()
    if pool is not None:
        if max_extra == 1 and min_spare_for_boost <= 1:
            return pool._try_acquire_lease(1)
        return pool._try_acquire_up_to_lease(max_extra, min_spare_for_boost=min_spare_for_boost)
    environ = os.environ if env is None else env
    shared_file = environ.get('ALB_SLOT_POOL_FILE')
    if shared_file:
        token, granted = _SharedSlotLedger.try_borrow(
            shared_file, 1, max(1, int(max_extra)), min_spare_for_boost=min_spare_for_boost,
        )
        released = False
        release_lock = threading.Lock()

        def _release_shared():
            nonlocal released
            if not token:
                return
            with release_lock:
                if released:
                    return
                released = True
            _SharedSlotLedger.release_token(shared_file, token)

        return granted, _release_shared
    budget = resolve_cpu_budget(env=environ)
    if budget < 1 + max(1, int(min_spare_for_boost)):
        return 0, (lambda: None)
    return min(int(max_extra), budget - 1), (lambda: None)


def _detach_or_hold_primary_slot(*, slot_pool=None, env=None):
    """Detach or reserve 1 primary CPU slot so a still-alive un-reaped racer keeps its slot until exit."""
    pool = slot_pool if slot_pool is not None else current_sim_slot_pool()
    if pool is not None:
        return pool.detach_active_slot(1)
    environ = os.environ if env is None else env
    shared_file = environ.get('ALB_SLOT_POOL_FILE') or os.environ.get('ALB_SLOT_POOL_FILE')
    if shared_file:
        token = _SharedSlotLedger.hold_deferred(shared_file, 1)
        released = False
        release_lock = threading.Lock()

        def _release_shared():
            nonlocal released
            if not token:
                return
            with release_lock:
                if released:
                    return
                released = True
            _SharedSlotLedger.release_token(shared_file, token)

        return _release_shared
    return None


@contextmanager
def _try_acquire_extra_slot_cross_process(max_extra: int = 1, *, slot_pool=None, env=None, min_spare_for_boost: int = 1):
    """Non-blockingly borrow extra slots from active in-process SimSlotPool or cross-process ALB_SLOT_POOL_FILE."""
    granted, release = _acquire_extra_slot_lease(
        max_extra, slot_pool=slot_pool, env=env, min_spare_for_boost=min_spare_for_boost,
    )
    try:
        yield granted
    finally:
        release()


def estimate_deck_complexity(source, *, cwd=None):
    """Estimate circuit size (device/instance line count & bytes) across deck and local .includes."""
    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd()
    device_lines = 0
    total_bytes = len(source.encode('utf-8', errors='replace'))

    def _count_text(text):
        count = 0
        for line in text.splitlines():
            s = line.lstrip()
            if not s or s[0] in ('*', '.', '+', ';', '$'):
                continue
            if s[0].lower() in ('x', 'm', 'r', 'c', 'l', 'd', 'q', 'b', 'v', 'i', 'e', 'g', 'f', 'h'):
                count += 1
        return count

    device_lines += _count_text(source)
    visited = set()
    queue = []
    for _q, inc in _SPICE_INCLUDE_RE.findall(source):
        p = Path(inc)
        queue.append((p if p.is_absolute() else (base_dir / p)).resolve())
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur.name.lower() == 'sky130.lib.spice' or 'alb-pruned-pdk-cache' in str(cur):
            continue
        visited.add(cur)
        if not cur.is_file():
            continue
        try:
            st = cur.stat()
            total_bytes += st.st_size
            txt = cur.read_text(errors='replace')
        except OSError:
            continue
        device_lines += _count_text(txt)
        for _q, inc in _SPICE_INCLUDE_RE.findall(txt):
            p = Path(inc)
            nxt = (p if p.is_absolute() else (cur.parent / p)).resolve()
            if nxt not in visited:
                queue.append(nxt)
    threshold = int(os.environ.get('ALB_HEAVY_DECK_THRESHOLD', str(DEFAULT_HEAVY_DECK_THRESHOLD)))
    force = str(os.environ.get('ALB_FORCE_SPARSE_THREADS', '')).strip() == '1'
    return {
        'device_lines': device_lines,
        'total_bytes': total_bytes,
        'is_heavy': bool(force or device_lines >= threshold or total_bytes >= 1_500_000),
    }


def apply_num_threads(init_text, env, num_threads):
    """Apply validated OpenMP `num_threads` consistently to `.spiceinit` text and env dict."""
    k = max(1, min(HARD_MAX_SPARSE_THREADS, int(num_threads)))
    lines = [
        line for line in (init_text or '').splitlines()
        if not re.match(r'^\s*set\s+num_threads\s*=', line, re.I)
    ]
    lines.append(f'set num_threads={k}')
    new_init = '\n'.join(lines) + '\n'
    new_env = dict(os.environ if env is None else env)
    new_env['OMP_NUM_THREADS'] = str(k)
    new_env['ALB_NGSPICE_NUM_THREADS'] = str(k)
    new_env['OPENBLAS_NUM_THREADS'] = '1'
    new_env['MKL_NUM_THREADS'] = '1'
    return new_init, new_env


_ORDERED_MAP_CONTEXT_HOOKS = []


def register_ordered_map_context_hook(capture_fn, enter_fn):
    """Register a thread-local context propagator for ordered_map() without non-stdlib imports."""
    pair = (capture_fn, enter_fn)
    if pair not in _ORDERED_MAP_CONTEXT_HOOKS:
        _ORDERED_MAP_CONTEXT_HOOKS.append(pair)


def start_context_thread(function, *, name, on_error=None):
    """Start managed work with the same resource/environment scopes as ordered_map.

    Cancellation and subprocess observers deliberately stay invocation-local.
    The owner tracks completion/errors and may join the returned non-daemon thread.
    """
    captured = [(enter, capture()) for capture, enter in list(_ORDERED_MAP_CONTEXT_HOOKS)]
    priority = current_sim_slot_priority()

    def run():
        try:
            with ExitStack() as stack:
                stack.enter_context(sim_slot_priority(priority))
                for enter, state in captured:
                    if state:
                        stack.enter_context(enter(state))
                function()
        except BaseException as exc:
            if on_error is None:
                raise
            on_error(exc)

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def ordered_map(function, jobs, workers=1):
    if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
        raise ValueError('workers must be a positive integer')
    if workers == 1:
        return [function(job) for job in jobs]
    captured = []
    caller_prio = current_sim_slot_priority()
    if caller_prio != 0:
        captured.append((sim_slot_priority, caller_prio))
    for capture_fn, enter_fn in list(_ORDERED_MAP_CONTEXT_HOOKS):
        state = capture_fn()
        if state:
            captured.append((enter_fn, state))
    cancel_event = current_epoch_cancel_event()
    if cancel_event is not None:
        captured.append((epoch_cancel_scope, cancel_event))
    if captured:
        def _wrapped(job):
            with ExitStack() as stack:
                for enter_fn, state in captured:
                    stack.enter_context(enter_fn(state))
                return function(job)
        fn = _wrapped
    else:
        fn = function
    with ThreadPoolExecutor(max_workers=min(workers, resolve_cpu_budget())) as pool:
        return list(pool.map(fn, jobs))


_KLU_SOLVER_RE = re.compile(r'(?im)^\s*Using KLU as Direct Linear Solver\b')
_KLU_PSEUDO_TRAN_OP_RE = re.compile(r'(?im)^\s*Note:\s+Transient op started\b')
_PSEUDO_TRAN_OP_OK_RE = re.compile(r'(?im)^\s*Note:\s+Transient op finished successfully\b')
_ALB_POINT_BOUNDARY_RE = re.compile(r'^\s*ALB_(?:BEGIN|END)_\d+\s*$')
_PSEUDO_TRAN_OP_FAIL_RE = re.compile(
    r'(?im)(?:'
    r'^\s*(?:Warning|Error):\s+.*(?:transient\s+op|pseudo-?tran(?:sient)?|DC\s+solution\s+failed|no\s+convergence)\b|'
    r'^\s*Note:\s+.*(?:transient\s+op|pseudo-?tran(?:sient)?)\s+(?:failed|aborted|did\s+not\s+converge)\b|'
    r'^\s*doAnalyses:\s+.*(?:no\s+convergence|failed|aborted|timestep\s+too\s+small)\b|'
    r'^\s*run\s+simulation\(s\)\s+aborted\b'
    r')'
)


_SOURCE_STEPPING_STARTED_RE = re.compile(r'(?im)^\s*Note:\s+Starting\s+source\s+stepping\b')
_SOURCE_STEPPING_COMPLETED_RE = re.compile(r'(?im)^\s*Note:\s+Source\s+stepping\s+completed\b')
_SOURCE_STEPPING_FAILED_RE = re.compile(r'(?im)^\s*(?:Warning|Error|Note):\s+.*source\s+stepping\s+failed\b')
_TRUE_GMIN_STARTED_RE = re.compile(r'(?im)^\s*Note:\s+Starting\s+true\s+gmin\s+stepping\b')
_TRUE_GMIN_COMPLETED_RE = re.compile(r'(?im)^\s*Note:\s+True\s+gmin\s+stepping\s+completed\b')


def _is_pure_tran_analyses(analyses):
    """True iff `analyses` declares strictly `.tran`-only (Guard 1: NEVER relax .op/.ac/.dc/.noise/.sp)."""
    aset = {str(a).strip().lower() for a in (analyses or ()) if a}
    return bool(aset) and aset == {'tran'}


def _pseudo_tran_op_balanced_ok(log_text):
    """True iff every `Note: Transient op started` has a matching `Note: Transient op finished successfully`."""
    if not log_text:
        return False
    has_started = bool(_KLU_PSEUDO_TRAN_OP_RE.search(log_text))
    has_finished = bool(_PSEUDO_TRAN_OP_OK_RE.search(log_text))
    if not (has_started or has_finished):
        return False
    pending = False
    for line in log_text.splitlines():
        if _ALB_POINT_BOUNDARY_RE.match(line):
            if pending:
                return False
            continue
        if _KLU_PSEUDO_TRAN_OP_RE.match(line):
            if pending:
                return False
            pending = True
        elif _PSEUDO_TRAN_OP_OK_RE.match(line):
            if not pending:
                return False
            pending = False
    return not pending


def _klu_pure_tran_homotopy_ok(log_text, analyses=()):
    """Verify Guards 1 & 2 for pure `.tran`-only KLU homotopy convergence.

    Requires:
      - Guard 1: strictly pure `.tran`-only deck (`set(analyses) == {'tran'}`).
      - Guard 2: ZERO `_PSEUDO_TRAN_OP_FAIL_RE` / abort / timestep-too-small diagnostics,
        AND verified clean homotopy completion (`Source stepping completed`, `True gmin stepping completed`,
        or balanced `Transient op finished successfully`).
    """
    if not log_text or not _is_pure_tran_analyses(analyses):
        return False
    if not _KLU_SOLVER_RE.search(log_text):
        return False
    if _PSEUDO_TRAN_OP_FAIL_RE.search(log_text):
        return False
    has_ptran = bool(_KLU_PSEUDO_TRAN_OP_RE.search(log_text) or _PSEUDO_TRAN_OP_OK_RE.search(log_text))
    if has_ptran:
        return _pseudo_tran_op_balanced_ok(log_text)
    if _SOURCE_STEPPING_COMPLETED_RE.search(log_text):
        # Reject if an unrecovered source stepping failure occurred after completion
        last_ok = max(m.start() for m in _SOURCE_STEPPING_COMPLETED_RE.finditer(log_text))
        if any(m.start() > last_ok for m in _SOURCE_STEPPING_FAILED_RE.finditer(log_text)):
            return False
        if len(_SOURCE_STEPPING_STARTED_RE.findall(log_text)) > len(_SOURCE_STEPPING_COMPLETED_RE.findall(log_text)):
            return False
        return True
    if _TRUE_GMIN_COMPLETED_RE.search(log_text):
        if len(_TRUE_GMIN_STARTED_RE.findall(log_text)) > len(_TRUE_GMIN_COMPLETED_RE.findall(log_text)):
            return False
        return True
    return False


def _klu_degraded_to_pseudo_tran_op(log_text, analyses=()):
    """True when KLU fell back to ngspice CKTop pseudo-transient DC OP (`Note: Transient op started`).

    Pure `.tran`-only decks that complete pseudo-transient OP cleanly (Guards 1 & 2) are allowed to
    remain on KLU under strict same-solver symmetry & zero-identity (Guard 3). Non-`.tran` decks
    (`.op`, `.ac`, `.noise`, `.dc`, `.sp`, or mixed) ALWAYS escalate to Sparse.
    """
    if not log_text:
        return False
    if not (_KLU_SOLVER_RE.search(log_text) and _KLU_PSEUDO_TRAN_OP_RE.search(log_text)):
        return False
    if _klu_pure_tran_homotopy_ok(log_text, analyses):
        return False
    return True


def _sparse_pseudo_tran_op_degraded(log_text):
    """True when a Sparse recovery run failed, was KLU-contaminated, or had unconfirmed pseudo-transient OP."""
    if not log_text:
        return False
    if _KLU_SOLVER_RE.search(log_text) or _PSEUDO_TRAN_OP_FAIL_RE.search(log_text):
        return True
    has_started = bool(_KLU_PSEUDO_TRAN_OP_RE.search(log_text))
    has_finished = bool(_PSEUDO_TRAN_OP_OK_RE.search(log_text))
    if not (has_started or has_finished):
        return False
    pending = False
    for line in log_text.splitlines():
        if _ALB_POINT_BOUNDARY_RE.match(line):
            if pending:
                return True
            continue
        if _KLU_PSEUDO_TRAN_OP_RE.match(line):
            if pending:
                return True
            pending = True
        elif _PSEUDO_TRAN_OP_OK_RE.match(line):
            if not pending:
                return True
            pending = False
    return pending


_SKY130_LIB_RE = re.compile(
    r'(?im)^([ \t]*\.lib[ \t]+)(["\']?)([^\s"\']*sky130\.lib\.spice)\2([ \t]+)([A-Za-z0-9_]+)([ \t]*(?:[*;$].*)?)$'
)
_SPICE_INCLUDE_RE = re.compile(
    r'(?im)^[ \t]*\.inc(?:lude)?[ \t]+(["\']?)([^\s"\']+)\1(?:[ \t]*(?:[*;$].*)?)?$'
)
_ALB_CORNER_LIB_RE = re.compile(
    r'(?m)^[ \t]*\*[ \t]*alb_corner_lib[ \t]+"([^"\n]+)"[ \t]*$'
)


def _collect_alb_corner_libs(source, *, cwd=None):
    """Collect ordered unique `* alb_corner_lib "<abs_path>"` directives from deck and local .includes."""
    found = []
    seen_libs = set()
    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd()
    queue = []
    visited = set()

    def _scan_text(text):
        for raw_lib in _ALB_CORNER_LIB_RE.findall(text):
            if raw_lib not in seen_libs:
                seen_libs.add(raw_lib)
                found.append(raw_lib)

    _scan_text(source)
    for _q, inc in _SPICE_INCLUDE_RE.findall(source):
        path = Path(inc)
        resolved = (path if path.is_absolute() else (base_dir / path)).resolve()
        queue.append(resolved)
    while queue:
        current = queue.pop(0)
        if current in visited or current.name.lower() == 'sky130.lib.spice':
            continue
        visited.add(current)
        if not current.is_file():
            continue
        try:
            text = current.read_text(errors='replace')
        except OSError:
            continue
        _scan_text(text)
        for _q, inc in _SPICE_INCLUDE_RE.findall(text):
            path = Path(inc)
            resolved = (path if path.is_absolute() else (current.parent / path)).resolve()
            if resolved not in visited:
                queue.append(resolved)
    return found


def _inject_alb_corner_libs(source, *, cwd=None):
    """Attach `.lib "<alb_corner_lib>" <corner>` beside every `.lib "...sky130.lib.spice" <corner>`."""
    corner_libs = _collect_alb_corner_libs(source, cwd=cwd)
    if not corner_libs:
        return source, False
    if not _SKY130_LIB_RE.search(source):
        return source, False
    lib_sections = {}
    for raw_lib in corner_libs:
        p = Path(raw_lib)
        if not p.is_absolute() or not p.is_file():
            raise ValueError('Invalid or missing alb_corner_lib path: ' + raw_lib)
        lib_text = p.read_text(errors='replace')
        lib_sections[raw_lib] = {
            m.group(1).lower()
            for m in re.finditer(r'(?im)^\s*\.lib\s+([A-Za-z0-9_]+)\s*$', lib_text)
        }
    applied = False

    def _replace(match):
        nonlocal applied
        corner = match.group(5)
        corner_l = corner.lower()
        extra = []
        for raw_lib in corner_libs:
            if corner_l not in lib_sections[raw_lib]:
                raise ValueError(f'Missing .{corner_l} section in alb_corner_lib: {raw_lib}')
            directive = f'.lib "{raw_lib}" {corner_l}'
            if directive not in source:
                extra.append(directive)
        if not extra:
            return match.group(0)
        applied = True
        return match.group(0) + '\n' + '\n'.join(extra)

    rewritten = _SKY130_LIB_RE.sub(_replace, source)
    return (rewritten, True) if applied else (source, False)


_SKY130_MODEL_RE = re.compile(r'\bsky130_fd_pr__[A-Za-z0-9_]+\b', re.I)
_STANDARD_SKY130_MODEL_RE = re.compile(
    r'^sky130_fd_pr__(?:(?:n|p)fet_|res_|cap_|pnp_|npn_|diode_|model__)', re.I
)
_PRUNED_PDK_FAIL_RE = re.compile(
    r'(?i)(?:unknown\s+subckt|unable\s+to\s+find\s+definition|could\s+not\s+find\s+include|\bfatal\b)'
)
_PDK_LOAD_ERROR_HINT_RE = re.compile(
    r"(?i)(?:unknown\s+(?:subckt|model|device|parameter|param)"
    r"|unable\s+to\s+find\s+definition"
    r"|could\s+not\s+find"
    r"|can't\s+find"
    r"|no\s+such\s+(?:file|model|subckt|parameter|device)"
    r"|no\s+model\s+available"
    r"|undefined\s+(?:parameter|model|subckt|symbol)"
    r"|syntax\s+error"
    r"|unresolved\s+parameter"
    r"|\bfatal\b)"
)
_POST_SETUP_PROGRESS_RE = re.compile(
    r'(?im)(?:^\s*Initial\s+Transient\s+Solution\b'
    r'|^\s*Reference\s+value\s*:'
    r'|^\s*Note:\s+Starting\s+(?:dynamic\s+gmin|true\s+gmin|source)\s+stepping\b'
    r'|^\s*Note:\s+Transient\s+op\s+started\b'
    r'|^\s*No\.\s+of\s+Data\s+Rows\s*:)'
)
_EXPLICIT_NUMERICAL_FAILURE_RE = re.compile(
    r'(?i)(?:\b(?:timestep\s+too\s+small|no\s+convergence|iteration\s+limit\s+reached|singular\s+matrix)\b'
    r'|(?:transient\s+op|dc\s+solution|operating\s+point|source\s+stepping)\s+failed'
    r'|(?:the\s+)?operating\s+point\s+could\s+not\s+be\s+simulated(?:\s+successfully)?'
    r'|\bout\s+of\s+range\s+for\b)'
)
_ANY_ERROR_LINE_RE = re.compile(r'(?im)^\s*error\b[^\n]*')
_ALLOWED_NUMERICAL_ERROR_LINE_RE = re.compile(
    r'(?i)^\s*error\s*:(?:'
    r'[^\n]*(?:\b(?:timestep\s+too\s+small|no\s+convergence|iteration\s+limit\s+reached|singular\s+matrix)\b'
    r'|(?:transient\s+op|dc\s+solution|operating\s+point|(?:gmin|source)\s+stepping)\s+failed'
    r'|(?:the\s+)?operating\s+point\s+could\s+not\s+be\s+simulated(?:\s+successfully)?'
    r'|\bout\s+of\s+range\s+for\b)'
    r'|\s*measure\b[^\n]*out\s+of\s+interval)'
)


def _decode_text(value):
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', errors='replace')
    return str(value)


def _read_ledger_rows_for_ids(ledger_path, attempt_ids, *, work_fd=None):
    """Return ledger rows whose attempt_id is in attempt_ids."""
    if not attempt_ids:
        return []
    rows = []
    try:
        if work_fd is not None:
            with _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDONLY, 'r') as fh:
                raw_lines = fh.read().splitlines()
        else:
            if not ledger_path or not ledger_path.is_file():
                return []
            raw_lines = ledger_path.read_text(errors='replace').splitlines()
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if row.get('attempt_id') in attempt_ids:
                rows.append(row)
    except OSError:
        return []
    return rows


def _has_unrecognized_error_line(text):
    """True if text contains any `Error:` line outside the strict numerical-failure allowlist."""
    for match in _ANY_ERROR_LINE_RE.finditer(text):
        if not _ALLOWED_NUMERICAL_ERROR_LINE_RE.match(match.group(0)):
            return True
    return False


def _should_retry_full_pdk(
    returncode, out_text, err_text='', *, work=None, ledger_path=None, attempt_ids=None, work_fd=None,
):
    """Decide whether a pruned-PDK run must retry with the untouched full sky130.lib.spice."""
    texts = []
    if out_text:
        texts.append(out_text)
    if err_text:
        texts.append(err_text)
    rows = (
        _read_ledger_rows_for_ids(ledger_path, attempt_ids, work_fd=work_fd)
        if ((work_fd is not None or ledger_path) and attempt_ids)
        else []
    )
    row_logs = {}
    for row in rows:
        reason = row.get('failure_reason')
        if isinstance(reason, str) and reason:
            texts.append(reason)
    if (work_fd is not None or work is not None) and attempt_ids:
        for aid in sorted(attempt_ids):
            try:
                if work_fd is not None:
                    with _open_file_in_dir_fd(work_fd, ('solver_logs', f'{aid}.log'), os.O_RDONLY, 'r') as fh:
                        log_txt = fh.read()
                else:
                    log_p = work / 'solver_logs' / f'{aid}.log'
                    if not log_p.is_file():
                        continue
                    log_txt = log_p.read_text(errors='replace')
                row_logs[aid] = log_txt
                texts.append(log_txt)
            except OSError:
                pass
    combined = '\n'.join(texts)
    if _PRUNED_PDK_FAIL_RE.search(combined) or _PDK_LOAD_ERROR_HINT_RE.search(combined):
        return True
    if returncode == 0:
        winning_rows = [r for r in rows if r.get('returncode', 0) == 0 and not r.get('failure_reason')]
        if winning_rows:
            win_texts = [t for t in (out_text, err_text) if t]
            for wr in winning_rows:
                wlog = row_logs.get(wr.get('attempt_id'), '')
                if wlog:
                    win_texts.append(wlog)
            if _has_unrecognized_error_line('\n'.join(win_texts)):
                return True
            return False
        return _has_unrecognized_error_line(combined)
    if _has_unrecognized_error_line(combined):
        return True
    if rows:
        failed_rows = [r for r in rows if r.get('returncode', 0) != 0 or r.get('failure_reason')]
        if not failed_rows:
            return True
        for row in failed_rows:
            aid = row.get('attempt_id')
            attempt_log = row_logs.get(aid, '')
            reason_str = str(row.get('failure_reason') or '')
            if not _POST_SETUP_PROGRESS_RE.search(attempt_log):
                return True
            is_timeout = reason_str.strip().lower() == 'timeout'
            is_num_fail = bool(
                _EXPLICIT_NUMERICAL_FAILURE_RE.search(reason_str)
                or _EXPLICIT_NUMERICAL_FAILURE_RE.search(attempt_log)
            )
            if not (is_timeout or is_num_fail):
                return True
        return False
    if _POST_SETUP_PROGRESS_RE.search(combined) and _EXPLICIT_NUMERICAL_FAILURE_RE.search(combined):
        return False
    return True


def _pdk_pruning_disabled(env=None):
    if env is not None and 'ALB_DISABLE_PDK_PRUNING' in env:
        return str(env.get('ALB_DISABLE_PDK_PRUNING', '')).strip() == '1'
    return str(os.environ.get('ALB_DISABLE_PDK_PRUNING', '')).strip() == '1'


def _expand_sky130_model_tokens(text):
    """Extract normalized sky130_fd_pr__* identifiers, stripping private clone suffixes."""
    found = set()
    for match in _SKY130_MODEL_RE.findall(text):
        token = match.lower()
        found.add(token)
        stripped = re.sub(r'__alb_[a-z0-9_]+$', '', token)
        if stripped != token:
            found.add(stripped)
        if '__' in stripped[len('sky130_fd_pr__'):]:
            base = 'sky130_fd_pr__' + stripped[len('sky130_fd_pr__'):].split('__', 1)[0]
            found.add(base)
    return found


def _collect_deck_sky130_models(source, *, cwd=None):
    """Recursively scan deck and local .include files for sky130_fd_pr__* models."""
    models = _expand_sky130_model_tokens(source)
    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd()
    queue = []
    visited = set()
    for _q, inc in _SPICE_INCLUDE_RE.findall(source):
        path = Path(inc)
        resolved = (path if path.is_absolute() else (base_dir / path)).resolve()
        queue.append(resolved)
    while queue:
        current = queue.pop(0)
        if current in visited or current.name.lower() == 'sky130.lib.spice':
            continue
        visited.add(current)
        if not current.is_file():
            continue
        try:
            text = current.read_text(errors='replace')
        except OSError:
            continue
        models.update(_expand_sky130_model_tokens(text))
        for _q, inc in _SPICE_INCLUDE_RE.findall(text):
            path = Path(inc)
            resolved = (path if path.is_absolute() else (current.parent / path)).resolve()
            if resolved not in visited:
                queue.append(resolved)
    return models


def _sky130_family_parents(models):
    """Compute passive/BJT/diode parent prefixes so shared sub-model files are always kept."""
    parents = set()
    for m in models:
        if m.startswith('sky130_fd_pr__res_'):
            parents.add(re.sub(r'_(?:w\d+p\d+.*|\d+p\d+)$', '', m))
        elif m.startswith('sky130_fd_pr__cap_mim_'):
            parents.add('sky130_fd_pr__cap_mim')
        elif m.startswith('sky130_fd_pr__cap_vpp_'):
            parents.add('sky130_fd_pr__cap_vpp')
            parents.add(re.sub(r'_(?:l\d+p\d+.*|\d+p\d+.*)$', '', m))
        elif m.startswith('sky130_fd_pr__pnp_'):
            parents.add('sky130_fd_pr__pnp')
            parents.add(re.sub(r'_w\d+p\d+.*$', '', m))
        elif m.startswith('sky130_fd_pr__npn_'):
            parents.add('sky130_fd_pr__npn')
            parents.add(re.sub(r'_w\d+p\d+.*$', '', m))
        elif m.startswith('sky130_fd_pr__diode_'):
            parents.add('sky130_fd_pr__diode')
            parents.add(re.sub(r'_(?:w\d+p\d+.*|\d+p\d+)$', '', m))
    return {p for p in parents if p and p != 'sky130_fd_pr__'}


def _needs_specialized_cells(models):
    for m in models:
        if 'special' in m or 'sram' in m or not _STANDARD_SKY130_MODEL_RE.match(m):
            return True
    return False


def _sky130_device_file_matches(filename_lower, active_models, family_parents):
    stem = filename_lower[:-6] if filename_lower.endswith('.spice') else filename_lower
    for m in active_models:
        if stem == m or filename_lower.startswith(m + '.') or filename_lower.startswith(m + '__'):
            return True
    for p in family_parents:
        if (stem == p or filename_lower.startswith(p + '.')
                or filename_lower.startswith(p + '__') or filename_lower.startswith(p + '_')):
            return True
    return False


def _scan_transitive_sky130_models(path, scanned_paths):
    """Scan a kept device file and its relative .include tree for transitive model tokens."""
    found = set()
    queue = [path]
    while queue:
        cur = queue.pop(0)
        if cur in scanned_paths or not cur.is_file():
            continue
        scanned_paths.add(cur)
        try:
            text = cur.read_text(errors='replace')
        except OSError:
            continue
        found.update(_expand_sky130_model_tokens(text))
        for _q, inc in _SPICE_INCLUDE_RE.findall(text):
            p = Path(inc)
            target = (p if p.is_absolute() else (cur.parent / p)).resolve()
            if target not in scanned_paths:
                queue.append(target)
    return found


def _extract_lib_corner_lines(lib_path, corner):
    """Extract lines strictly inside the unique `.lib <corner> ... .endl` block."""
    target = corner.lower()
    sections = []
    in_block = False
    current = []
    for raw in lib_path.read_text(errors='replace').splitlines():
        stripped = raw.strip()
        low = stripped.lower()
        if not in_block:
            if low.startswith('.lib'):
                parts = stripped.split()
                if (len(parts) >= 2 and parts[0].lower() == '.lib'
                        and parts[1].lower() == target
                        and (len(parts) == 2 or parts[2].startswith(('*', ';', '$')))):
                    in_block = True
                    current = []
        else:
            if low.startswith('.endl'):
                sections.append(current)
                in_block = False
                current = []
            else:
                current.append(raw)
    if in_block or len(sections) != 1:
        return None
    return sections[0]


def _flatten_corner_entries(lines, base_dir, visited_containers, depth=0):
    """Flatten aggregator includes into ordered ('line', text) and ('include', Path) entries."""
    if depth > 8:
        return None
    entries = []
    for raw in lines:
        inc_match = _SPICE_INCLUDE_RE.match(raw)
        if not inc_match:
            lib_match = re.match(
                r'(?i)^([ \t]*\.lib[ \t]+)(["\']?)([^\s"\']+)\2([ \t]+\S+.*)$', raw
            )
            if lib_match:
                p = Path(lib_match.group(3))
                resolved = (p if p.is_absolute() else (base_dir / p)).resolve()
                entries.append(('line', f'{lib_match.group(1)}"{resolved}"{lib_match.group(4)}'))
            else:
                entries.append(('line', raw))
            continue
        p = Path(inc_match.group(2))
        resolved = (p if p.is_absolute() else (base_dir / p)).resolve()
        if not resolved.is_file():
            return None
        fname = resolved.name.lower()
        if ('sky130_fd_pr__' in fname or 'parasitic' in fname
                or fname == 'specialized_cells.spice' or resolved in visited_containers):
            entries.append(('include', resolved))
            continue
        try:
            text = resolved.read_text(errors='replace')
        except OSError:
            return None
        has_inc = bool(_SPICE_INCLUDE_RE.search(text))
        has_def = bool(re.search(r'(?im)^\s*\.(?:subckt|model)\b', text))
        if has_inc and not has_def:
            visited_containers.add(resolved)
            nested = _flatten_corner_entries(
                text.splitlines(), resolved.parent, visited_containers, depth + 1
            )
            if nested is None:
                return None
            entries.extend(nested)
        else:
            entries.append(('include', resolved))
    return entries


def prepare_pruned_sky130_lib(lib_path, corner, used_models, *, cache_dir=None):
    """Build or reuse an atomically cached, circuit-aware pruned sky130.lib.spice."""
    lib_path = Path(lib_path).resolve()
    if not lib_path.is_file() or not corner or not re.fullmatch(r'[A-Za-z0-9_]+', str(corner)):
        return None
    normalized_models = sorted(_expand_sky130_model_tokens(' '.join(str(m) for m in used_models if m)))
    if not normalized_models:
        return None
    try:
        lib_stat = lib_path.stat()
    except OSError:
        return None
    cache_root = (
        Path(cache_dir) if cache_dir is not None
        else Path(os.environ.get('ALB_PRUNED_PDK_CACHE_DIR') or (Path(tempfile.gettempdir()) / 'alb-pruned-pdk-cache'))
    )
    key_payload = json.dumps({
        'v': 1,
        'lib': str(lib_path),
        'mtime_ns': lib_stat.st_mtime_ns,
        'size': lib_stat.st_size,
        'corner': corner.lower(),
        'models': normalized_models,
    }, sort_keys=True)
    cache_key = hashlib.sha256(key_payload.encode()).hexdigest()[:32]
    target = cache_root / f'sky130_{corner.lower()}_{cache_key}.lib.spice'
    if target.is_file():
        return target
    corner_lines = _extract_lib_corner_lines(lib_path, corner)
    if corner_lines is None:
        return None
    entries = _flatten_corner_entries(corner_lines, lib_path.parent, set())
    if entries is None:
        return None

    active_models = set(normalized_models)
    family_parents = _sky130_family_parents(active_models)
    keep_flags = [False] * len(entries)
    device_indices = []
    scanned_paths = set()
    newly_kept = []

    for idx, (kind, payload) in enumerate(entries):
        if kind == 'line':
            keep_flags[idx] = True
            continue
        fname = payload.name.lower()
        if fname == 'specialized_cells.spice':
            device_indices.append(idx)
        elif 'sky130_fd_pr__' not in fname or 'sky130_fd_pr__model__' in fname or 'parasitic' in fname:
            keep_flags[idx] = True
        else:
            device_indices.append(idx)

    changed = True
    while changed:
        changed = False
        need_spec = _needs_specialized_cells(active_models)
        for idx in device_indices:
            if keep_flags[idx]:
                continue
            path = entries[idx][1]
            fname = path.name.lower()
            if fname == 'specialized_cells.spice':
                matched = need_spec
            else:
                matched = _sky130_device_file_matches(fname, active_models, family_parents)
            if matched:
                keep_flags[idx] = True
                newly_kept.append(path)
                changed = True
        if newly_kept:
            discovered = set()
            for path in newly_kept:
                discovered.update(_scan_transitive_sky130_models(path, scanned_paths))
            newly_kept.clear()
            if not discovered.issubset(active_models):
                active_models.update(discovered)
                family_parents = _sky130_family_parents(active_models)
                changed = True

    out_lines = [f'.lib {corner}']
    for keep, (kind, payload) in zip(keep_flags, entries):
        if not keep:
            continue
        if kind == 'line':
            out_lines.append(payload)
        else:
            out_lines.append(f'.include "{payload}"')
    out_lines.append(f'.endl {corner}')
    content = '\n'.join(out_lines) + '\n'
    try:
        cache_root.mkdir(parents=True, exist_ok=True)
        tmp = cache_root / f'.{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp'
        tmp.write_text(content)
        os.replace(tmp, target)
    except OSError:
        return None
    return target


def _rewrite_deck_with_pruned_pdk(source, *, cwd=None, env=None, cache_dir=None):
    """Rewrite `.lib "<path>/sky130.lib.spice" <corner>` lines to a pruned cached lib."""
    if _pdk_pruning_disabled(env):
        return source, False
    if not _SKY130_LIB_RE.search(source):
        return source, False
    used_models = _collect_deck_sky130_models(source, cwd=cwd)
    if not used_models:
        return source, False
    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd()
    applied = False

    def _replace(match):
        nonlocal applied
        prefix, quote, raw_path, sep, corner, suffix = match.groups()
        p = Path(raw_path)
        resolved = (p if p.is_absolute() else (base_dir / p)).resolve()
        pruned = prepare_pruned_sky130_lib(resolved, corner, used_models, cache_dir=cache_dir)
        if pruned is None:
            return match.group(0)
        applied = True
        q = quote or '"'
        return f'{prefix}{q}{pruned}{q}{sep}{corner}{suffix}'

    rewritten = _SKY130_LIB_RE.sub(_replace, source)
    return (rewritten, True) if applied else (source, False)


def _read_ledger_attempt_ids(ledger_path, *, work_fd=None):
    """Return set of attempt_id strings currently recorded in a solver attempts.jsonl ledger."""
    ids = set()
    try:
        if work_fd is not None:
            with _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDONLY, 'r') as fh:
                raw_lines = fh.read().splitlines()
        else:
            if not ledger_path.is_file():
                return set()
            raw_lines = ledger_path.read_text(errors='replace').splitlines()
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                row = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            aid = row.get('attempt_id')
            if isinstance(aid, str) and aid:
                ids.add(aid)
    except OSError:
        return set()
    return ids


def _link_pruned_pdk_fallback_ledger(ledger_path, pruned_ids, retry_ids, *, work_fd=None):
    """Link full-PDK retry attempts into the same solver attempt group as the failed pruned attempt."""
    if not pruned_ids or not retry_ids:
        return
    try:
        if work_fd is not None:
            cm = _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDWR, 'r+')
        else:
            if not ledger_path.is_file():
                return
            cm = ledger_path.open('r+')
        with cm as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            lines = stream.read().splitlines()
            updated = []
            changed = False
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    updated.append(line + '\n')
                    continue
                aid = row.get('attempt_id')
                if aid in pruned_ids:
                    row['pruned_pdk_attempt'] = True
                    changed = True
                elif aid in retry_ids:
                    row['is_fallback'] = True
                    row['fallback_origin'] = 'pruned_pdk_retry'
                    changed = True
                updated.append(json.dumps(row, sort_keys=True) + '\n')
            if changed:
                stream.seek(0)
                stream.writelines(updated)
                stream.truncate()
                stream.flush()
    except OSError:
        pass


def _link_sparse_recovery_ledger(ledger_path, klu_ids, retry_ids, *, sparse_failure_reason=None, work_fd=None):
    """Link Sparse pseudo-transient-OP recovery attempts into the degraded KLU attempt group."""
    if not klu_ids:
        return
    try:
        if work_fd is not None:
            cm = _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDWR, 'r+')
        else:
            if not ledger_path.is_file():
                return
            cm = ledger_path.open('r+')
        with cm as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            lines = stream.read().splitlines()
            updated = []
            changed = False
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    updated.append(line + '\n')
                    continue
                aid = row.get('attempt_id')
                if aid in klu_ids:
                    if retry_ids or sparse_failure_reason is None:
                        row['klu_pseudo_tran_op_degraded'] = True
                        if row.get('failure_reason') is None:
                            row['failure_reason'] = 'klu_pseudo_tran_op_degraded'
                    else:
                        if row.get('failure_reason') is None:
                            row['failure_reason'] = sparse_failure_reason
                    changed = True
                elif retry_ids and aid in retry_ids:
                    row['is_fallback'] = True
                    row['fallback_origin'] = 'klu_pseudo_tran_op_sparse_retry'
                    if sparse_failure_reason and row.get('failure_reason') is None:
                        row['failure_reason'] = sparse_failure_reason
                    changed = True
                updated.append(json.dumps(row, sort_keys=True) + '\n')
            if changed:
                stream.seek(0)
                stream.writelines(updated)
                stream.truncate()
                stream.flush()
    except OSError:
        pass


def _update_sparse_recovery_ledgers(work, klu_ids, retry_ids, *, sparse_failure_reason=None, work_fd=None):
    ledger = work / 'solver_logs' / 'attempts.jsonl'
    _link_sparse_recovery_ledger(
        ledger, klu_ids, retry_ids, sparse_failure_reason=sparse_failure_reason, work_fd=work_fd,
    )
    verifier_ledger = Path('/logs/verifier/solver-attempts.jsonl')
    if verifier_ledger.is_file() and os.access(verifier_ledger, os.W_OK):
        _link_sparse_recovery_ledger(verifier_ledger, klu_ids, retry_ids, sparse_failure_reason=sparse_failure_reason)


def _open_work_root_fd(work):
    """Open work directory once strictly via O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC."""
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    dir_flag = getattr(os, 'O_DIRECTORY', 0)
    nofollow_flag = getattr(os, 'O_NOFOLLOW', 0)
    return os.open(work, os.O_RDONLY | dir_flag | nofollow_flag | cloexec)


def _open_rel_dir_nofollow(root_fd, rel_parts):
    """Open a directory relative to pinned root_fd strictly via O_DIRECTORY | O_NOFOLLOW.

    Never resolves the root path by string again (eliminating root rename/symlink swap races).
    For rel_parts == (), opens '.' relative to root_fd for an independent directory stream
    pinned to the exact same inode. Holds at most two walking FDs at any depth (<=3 with root_fd).
    Caller owns the returned file descriptor and must os.close() it.
    """
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    dir_flag = getattr(os, 'O_DIRECTORY', 0)
    nofollow_flag = getattr(os, 'O_NOFOLLOW', 0)
    if not rel_parts:
        return os.open('.', os.O_RDONLY | dir_flag | cloexec, dir_fd=root_fd)
    fd = os.open(rel_parts[0], os.O_RDONLY | dir_flag | nofollow_flag | cloexec, dir_fd=root_fd)
    for part in rel_parts[1:]:
        try:
            next_fd = os.open(part, os.O_RDONLY | dir_flag | nofollow_flag | cloexec, dir_fd=fd)
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
        fd = next_fd
    return fd


def _verify_work_root_identity(work, root_fd, exec_cwd=None):
    """Verify that `work` (via O_NOFOLLOW) and optional `exec_cwd` resolve to pinned root_fd inode."""
    pin_st = os.fstat(root_fd)
    cur_fd = _open_work_root_fd(work)
    try:
        cur_st = os.fstat(cur_fd)
    finally:
        os.close(cur_fd)
    if (cur_st.st_dev, cur_st.st_ino) != (pin_st.st_dev, pin_st.st_ino):
        raise OSError(f'work directory identity changed: {work}')
    if exec_cwd is not None:
        cloexec = getattr(os, 'O_CLOEXEC', 0)
        dir_flag = getattr(os, 'O_DIRECTORY', 0)
        cwd_fd = os.open(exec_cwd, os.O_RDONLY | dir_flag | cloexec)
        try:
            cwd_st = os.fstat(cwd_fd)
        finally:
            os.close(cwd_fd)
        if (cwd_st.st_dev, cwd_st.st_ino) != (pin_st.st_dev, pin_st.st_ino):
            raise OSError(f'execution cwd identity changed: {exec_cwd}')


def _open_file_in_dir_fd(root_fd, rel_parts, flags, mode):
    """Open an existing regular file under pinned root_fd strictly via O_NOFOLLOW | O_NONBLOCK."""
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    nofollow_flag = getattr(os, 'O_NOFOLLOW', 0)
    nonblock_flag = getattr(os, 'O_NONBLOCK', 0)
    parent_fd = _open_rel_dir_nofollow(root_fd, rel_parts[:-1])
    try:
        fd = os.open(rel_parts[-1], flags | nofollow_flag | nonblock_flag | cloexec, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f'not a regular file: {"/".join(rel_parts)}')
        if nonblock_flag:
            fl = fcntl.fcntl(fd, fcntl.F_GETFL)
            if fl & nonblock_flag:
                fcntl.fcntl(fd, fcntl.F_SETFL, fl & ~nonblock_flag)
        return os.fdopen(fd, mode, encoding='utf-8', errors='replace')
    except BaseException:
        os.close(fd)
        raise


def _read_text_in_dir_fd(root_fd, rel_parts):
    """Read UTF-8 text from rel_parts under pinned root_fd strictly via O_NOFOLLOW | O_NONBLOCK."""
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    nofollow_flag = getattr(os, 'O_NOFOLLOW', 0)
    nonblock_flag = getattr(os, 'O_NONBLOCK', 0)
    parent_fd = _open_rel_dir_nofollow(root_fd, rel_parts[:-1])
    try:
        fd = os.open(rel_parts[-1], os.O_RDONLY | nofollow_flag | nonblock_flag | cloexec, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f'not a regular file: {"/".join(rel_parts)}')
        fh = os.fdopen(fd, 'rb')
    except BaseException:
        os.close(fd)
        raise
    with fh:
        return fh.read().decode('utf-8')


def _deck_rel_parts(deck, work):
    """Return relative path tuple of `deck` inside `work`, or None if outside `work`."""
    work_p = Path(work)
    deck_p = Path(deck)
    for cand in (deck_p,):
        try:
            parts = cand.relative_to(work_p).parts
            if parts:
                return parts
        except ValueError:
            pass
    try:
        parts = deck_p.resolve().relative_to(work_p.resolve()).parts
        if parts:
            return parts
    except (OSError, ValueError):
        pass
    return None


def _write_text_in_dir_fd(root_fd, rel_parts, text):
    """Write UTF-8 text to rel_parts under pinned root_fd strictly via O_NOFOLLOW | O_NONBLOCK."""
    cloexec = getattr(os, 'O_CLOEXEC', 0)
    nofollow_flag = getattr(os, 'O_NOFOLLOW', 0)
    nonblock_flag = getattr(os, 'O_NONBLOCK', 0)
    parent_fd = _open_rel_dir_nofollow(root_fd, rel_parts[:-1])
    try:
        fd = os.open(
            rel_parts[-1],
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow_flag | nonblock_flag | cloexec,
            0o666,
            dir_fd=parent_fd,
        )
    finally:
        os.close(parent_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f'not a regular file: {"/".join(rel_parts)}')
        fh = os.fdopen(fd, 'wb')
    except BaseException:
        os.close(fd)
        raise
    with fh:
        fh.write(text.encode('utf-8'))


def _walk_work_tree_strict(root_fd):
    """Iteratively traverse pinned root_fd using dir_fd + O_NOFOLLOW + os.lstat (no recursion).

    Excludes top-level solver_logs, never follows symlinks, has no recursion depth limit,
    and propagates every OSError (open/listdir/lstat) fail-closed.
    Returns top-down list of (rel_parts, dirs, nondirs).
    """
    entries = []
    stack = [()]
    while stack:
        rel_parts = stack.pop()
        dirs = []
        nondirs = []
        fd = _open_rel_dir_nofollow(root_fd, rel_parts)
        try:
            names = os.listdir(fd)
            for name in names:
                if not rel_parts and name == 'solver_logs':
                    continue
                st = os.lstat(name, dir_fd=fd)
                if stat.S_ISDIR(st.st_mode):
                    dirs.append(name)
                else:
                    nondirs.append(name)
        finally:
            os.close(fd)
        entries.append((rel_parts, dirs, nondirs))
        for name in reversed(dirs):
            stack.append(rel_parts + (name,))
    return entries


def _snapshot_work_tree(work):
    """Snapshot all pre-existing relative paths under work (path or pinned root_fd, excluding solver_logs)."""
    own_fd = not isinstance(work, int)
    root_fd = _open_work_root_fd(work) if own_fd else work
    try:
        keep_paths = {'.spiceinit', 'solver_logs'}
        for rel_parts, dirs, nondirs in _walk_work_tree_strict(root_fd):
            for name in dirs:
                keep_paths.add('/'.join(rel_parts + (name,)))
            for name in nondirs:
                keep_paths.add('/'.join(rel_parts + (name,)))
        return keep_paths
    finally:
        if own_fd:
            os.close(root_fd)


def _cleanup_stale_work_files(work, keep_names):
    """Strictly remove all files, symlinks, and subdirectories created by a discarded attempt.

    Pins work (path or caller-owned root_fd) to a single O_NOFOLLOW directory FD across both
    discovery and bottom-up dir_fd-relative os.unlink()/os.rmdir(), preserving solver_logs and
    pre-existing relative paths. Any root/child symlink-replacement race, scan, entry-classification,
    or removal error propagates fail-closed so a retry never executes with leftover artifacts or
    touches anything outside the pinned work directory inode.
    """
    preserved = set(keep_names) | {'solver_logs'}
    own_fd = not isinstance(work, int)
    root_fd = _open_work_root_fd(work) if own_fd else work
    try:
        entries = _walk_work_tree_strict(root_fd)
        for rel_parts, _dirs, _nondirs in reversed(entries):
            fd = _open_rel_dir_nofollow(root_fd, rel_parts)
            try:
                names = os.listdir(fd)
                for name in names:
                    if not rel_parts and name == 'solver_logs':
                        continue
                    rel = '/'.join(rel_parts + (name,))
                    if rel in preserved:
                        continue
                    st = os.lstat(name, dir_fd=fd)
                    if stat.S_ISDIR(st.st_mode):
                        os.rmdir(name, dir_fd=fd)
                    else:
                        os.unlink(name, dir_fd=fd)
            finally:
                os.close(fd)
    finally:
        if own_fd:
            os.close(root_fd)


def _read_caller_output(res, caller_stdout, stdout_pos, work, attempt_ids, *, work_fd=None):
    """Read simulation log from CompletedProcess.stdout, redirected stdout stream, or solver_logs."""
    text = _decode_text(getattr(res, 'stdout', None))
    if text:
        return text
    if stdout_pos is not None and caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
        if hasattr(caller_stdout, 'name'):
            try:
                caller_stdout.flush()
                with open(caller_stdout.name, 'rb') as fh:
                    fh.seek(stdout_pos)
                    text = fh.read().decode('utf-8', errors='replace')
            except OSError:
                text = ''
        elif hasattr(caller_stdout, 'getvalue'):
            try:
                val = caller_stdout.getvalue()
                if isinstance(val, bytes):
                    text = val[stdout_pos:].decode('utf-8', errors='replace')
                else:
                    text = val[stdout_pos:]
            except (TypeError, ValueError):
                text = ''
    if text:
        return text
    if attempt_ids and (work_fd is not None or work is not None):
        chunks = []
        for aid in sorted(attempt_ids):
            try:
                if work_fd is not None:
                    with _open_file_in_dir_fd(work_fd, ('solver_logs', f'{aid}.log'), os.O_RDONLY, 'r') as fh:
                        chunks.append(fh.read())
                else:
                    log_p = work / 'solver_logs' / f'{aid}.log'
                    if log_p.is_file():
                        chunks.append(log_p.read_text(errors='replace'))
            except OSError:
                pass
        if chunks:
            return '\n'.join(chunks)
    return ''


def _maybe_retry_sparse_on_klu_pseudo_tran_op(
    original, args, kwargs, source, work, res, *, klu_ids=None, keep_names=None, stdout_pos=None, work_fd=None,
):
    """If a KLU run degraded to pseudo-transient OP, retry once with Sparse (fail-closed)."""
    if getattr(res, 'returncode', 0) != 0 or kwargs.get('preferred_solver') == 'sparse':
        return res
    caller_stdout = kwargs.get('stdout', subprocess.PIPE)
    out_text = _read_caller_output(res, caller_stdout, stdout_pos, work, klu_ids, work_fd=work_fd)
    if not _klu_degraded_to_pseudo_tran_op(out_text, analysis_commands(source)):
        return res
    ledger = work / 'solver_logs' / 'attempts.jsonl'
    before_retry_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd)
    if keep_names is not None:
        _cleanup_stale_work_files(work_fd if work_fd is not None else work, keep_names)
    if stdout_pos is not None and caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
        if hasattr(caller_stdout, 'seek') and hasattr(caller_stdout, 'truncate'):
            try:
                caller_stdout.seek(stdout_pos)
                caller_stdout.truncate(stdout_pos)
            except (OSError, ValueError):
                pass
    sparse_kwargs = {**kwargs, 'preferred_solver': 'sparse'}
    if 'cwd' in sparse_kwargs:
        sparse_kwargs['cwd'] = str(work)
    if sparse_kwargs.get('check'):
        sparse_kwargs['check'] = False
    if work_fd is not None:
        _verify_work_root_identity(work, work_fd, exec_cwd=sparse_kwargs.get('cwd'))
    try:
        sparse_res = original(args, **sparse_kwargs)
    except (subprocess.TimeoutExpired, OSError):
        if work_fd is not None:
            _verify_work_root_identity(work, work_fd, exec_cwd=sparse_kwargs.get('cwd'))
        retry_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd) - before_retry_ids
        _update_sparse_recovery_ledgers(
            work, klu_ids or set(), retry_ids, sparse_failure_reason='sparse_retry_exception', work_fd=work_fd,
        )
        raise
    if work_fd is not None:
        _verify_work_root_identity(work, work_fd, exec_cwd=sparse_kwargs.get('cwd'))
    retry_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd) - before_retry_ids
    sparse_out = _read_caller_output(sparse_res, caller_stdout, stdout_pos, work, retry_ids, work_fd=work_fd)
    if work_fd is not None:
        _verify_work_root_identity(work, work_fd, exec_cwd=sparse_kwargs.get('cwd'))
    if getattr(sparse_res, 'returncode', 0) != 0:
        _update_sparse_recovery_ledgers(work, klu_ids or set(), retry_ids, work_fd=work_fd)
        if kwargs.get('check'):
            raise subprocess.CalledProcessError(
                sparse_res.returncode, args, output=sparse_out, stderr=getattr(sparse_res, 'stderr', None),
            )
        return sparse_res
    if _sparse_pseudo_tran_op_degraded(sparse_out):
        _update_sparse_recovery_ledgers(
            work, klu_ids or set(), retry_ids, sparse_failure_reason='sparse_pseudo_tran_op_degraded', work_fd=work_fd,
        )
        failed_out = sparse_out + '\nError: Sparse recovery also degraded to pseudo-transient OP\n'
        failed_res = subprocess.CompletedProcess(
            args, 1, failed_out if caller_stdout == subprocess.PIPE else None,
        )
        if kwargs.get('check'):
            raise subprocess.CalledProcessError(1, args, output=failed_out)
        return failed_res
    _update_sparse_recovery_ledgers(work, klu_ids or set(), retry_ids, work_fd=work_fd)
    return sparse_res


def _run_original_with_pruned_pdk(original, args, kwargs, deck, source, work, *, work_fd=None):
    """Run `original` with pruned sky130.lib.spice, failing closed to full lib on any error."""
    ledger = work / 'solver_logs' / 'attempts.jsonl'
    own_fd = work_fd is None
    pinned_fd = _open_work_root_fd(work) if own_fd else work_fd
    try:
        exec_kwargs = {**kwargs, 'cwd': str(work)} if 'cwd' in kwargs else kwargs
        deck_rel = _deck_rel_parts(deck, work)
        deck_keep = {'/'.join(deck_rel)} if deck_rel is not None else {deck.name}
        keep_names = _snapshot_work_tree(pinned_fd) | deck_keep | {'.spiceinit', 'solver_logs'}
        caller_stdout = exec_kwargs.get('stdout', subprocess.PIPE)
        stdout_pos = None
        if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL) and hasattr(caller_stdout, 'tell'):
            try:
                stdout_pos = caller_stdout.tell()
            except (OSError, ValueError):
                stdout_pos = None
        pruned_source, applied = _rewrite_deck_with_pruned_pdk(source, cwd=work, env=exec_kwargs.get('env'))
        if not applied:
            before_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd)
            _verify_work_root_identity(work, pinned_fd, exec_cwd=exec_kwargs.get('cwd'))
            res = original(args, **exec_kwargs)
            _verify_work_root_identity(work, pinned_fd, exec_cwd=exec_kwargs.get('cwd'))
            klu_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd) - before_ids
            return _maybe_retry_sparse_on_klu_pseudo_tran_op(
                original, args, exec_kwargs, source, work, res,
                klu_ids=klu_ids, keep_names=keep_names, stdout_pos=stdout_pos, work_fd=pinned_fd,
            )
        before_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd)
        pruned_kwargs = {**exec_kwargs, 'check': False} if exec_kwargs.get('check') else exec_kwargs
        pruned_exc = None
        res = None
        if deck_rel is not None:
            _write_text_in_dir_fd(pinned_fd, deck_rel, pruned_source)
        else:
            deck.write_text(pruned_source)
        try:
            _verify_work_root_identity(work, pinned_fd, exec_cwd=pruned_kwargs.get('cwd'))
            try:
                res = original(args, **pruned_kwargs)
            except (subprocess.TimeoutExpired, OSError) as exc:
                pruned_exc = exc
        finally:
            if deck_rel is not None:
                _write_text_in_dir_fd(pinned_fd, deck_rel, source)
            else:
                deck.write_text(source)
        _verify_work_root_identity(work, pinned_fd, exec_cwd=pruned_kwargs.get('cwd'))
        after_pruned_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd)
        pruned_ids = after_pruned_ids - before_ids
        if pruned_exc is not None:
            should_retry = True
        else:
            out_text = _read_caller_output(res, caller_stdout, stdout_pos, work, pruned_ids, work_fd=pinned_fd)
            err_text = _decode_text(getattr(res, 'stderr', None))
            should_retry = _should_retry_full_pdk(
                getattr(res, 'returncode', 0),
                out_text,
                err_text,
                work=work,
                ledger_path=ledger,
                attempt_ids=pruned_ids,
                work_fd=pinned_fd,
            )
        if should_retry:
            _cleanup_stale_work_files(pinned_fd, keep_names)
            if stdout_pos is not None and hasattr(caller_stdout, 'seek') and hasattr(caller_stdout, 'truncate'):
                try:
                    caller_stdout.seek(stdout_pos)
                    caller_stdout.truncate(stdout_pos)
                except (OSError, ValueError):
                    pass
            _verify_work_root_identity(work, pinned_fd, exec_cwd=exec_kwargs.get('cwd'))
            try:
                res = original(args, **exec_kwargs)
            finally:
                _verify_work_root_identity(work, pinned_fd, exec_cwd=exec_kwargs.get('cwd'))
                retry_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd) - after_pruned_ids
                if pruned_ids and retry_ids:
                    _link_pruned_pdk_fallback_ledger(ledger, pruned_ids, retry_ids, work_fd=pinned_fd)
                    verifier_ledger = Path('/logs/verifier/solver-attempts.jsonl')
                    if verifier_ledger.is_file() and os.access(verifier_ledger, os.W_OK):
                        _link_pruned_pdk_fallback_ledger(verifier_ledger, pruned_ids, retry_ids)
            klu_ids = _read_ledger_attempt_ids(ledger, work_fd=pinned_fd) - after_pruned_ids
            return _maybe_retry_sparse_on_klu_pseudo_tran_op(
                original, args, exec_kwargs, source, work, res,
                klu_ids=klu_ids, keep_names=keep_names, stdout_pos=stdout_pos, work_fd=pinned_fd,
            )
        if exec_kwargs.get('check') and getattr(res, 'returncode', 0) != 0:
            raise subprocess.CalledProcessError(
                res.returncode, args, output=getattr(res, 'stdout', None), stderr=getattr(res, 'stderr', None),
            )
        _verify_work_root_identity(work, pinned_fd, exec_cwd=exec_kwargs.get('cwd'))
        klu_ids = pruned_ids
        return _maybe_retry_sparse_on_klu_pseudo_tran_op(
            original, args, exec_kwargs, source, work, res,
            klu_ids=klu_ids, keep_names=keep_names, stdout_pos=stdout_pos, work_fd=pinned_fd,
        )
    finally:
        if own_fd:
            os.close(pinned_fd)


def _snapshot_work_files(work):
    """Return relative paths of regular files currently inside work (excluding runner metadata)."""
    found = set()
    for path in work.rglob('*'):
        if not path.is_file():
            continue
        rel = path.relative_to(work)
        if rel.parts and (rel.parts[0] in ('solver_logs',) or rel.name.startswith('.')):
            continue
        found.add(rel)
    return found


_ADB33_TRAN_FINAL_BIAS_SPECS = (
    (
        '.save v(vocm) v(voutn) v(voutp) v(vinp) v(vinn) v(reset)',
        '.save v(vocm) v(voutn) v(voutp) v(vinp) v(vinn) v(reset) v(vdd) v(vss) i(vdd)',
        (
            'echo alb_final_bias_begin tran-zero $curplot $curplotname\n'
            'print v(vss)[0]\n'
            'print v(vdd)[0]\n'
            'print v(voutp)[0]\n'
            'print v(voutn)[0]\n'
            'print i(vdd)[0]\n'
            'print time[0]\n'
            'echo alb_final_bias_end\n'
        ),
    ),
    (
        '.save v(routn) v(routp) v(vocm) v(voutn) v(voutp)',
        '.save v(routn) v(routp) v(vocm) v(voutn) v(voutp) v(vdd) v(vss) i(vdd)',
        (
            'echo alb_final_bias_begin tran-zero $curplot $curplotname\n'
            'print v(vss)[0]\n'
            'print v(vdd)[0]\n'
            'print v(voutp)[0]\n'
            'print v(voutn)[0]\n'
            'print i(vdd)[0]\n'
            'print v(routp)[0]\n'
            'print v(routn)[0]\n'
            'print time[0]\n'
            'echo alb_final_bias_end\n'
        ),
    ),
)
_ADB33_NODESET_BLOCK_RE = re.compile(
    r'(?:^\.nodeset v\([a-z0-9_$.:-]+\)=[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?\n)+(?=\.control\n)',
    re.MULTILINE | re.ASCII,
)


def _strip_adb33_tran_bias_instrumentation(source):
    """Canonicalize exact `native_adb33_bias`-injected `.nodeset`/readout lines on pure-`.tran` decks.

    Strips ONLY the exact instrumentation emitted by `native_adb33_bias.add_nodes` +
    `native_adb33_final_bias.final_readout` for `adb33` pure-`.tran` benches (`reset`,
    `cmfb_recovery`), leaving all netlist elements, parameters, options, stimuli, and
    non-`adb33` `.nodeset` directives untouched.
    """
    for orig_save, patched_save, readout_block in _ADB33_TRAN_FINAL_BIAS_SPECS:
        if source.count(readout_block) == 1 and source.count(patched_save) == 1:
            cleaned = source.replace(readout_block, '', 1).replace(patched_save, orig_save, 1)
            cleaned = _ADB33_NODESET_BLOCK_RE.sub('', cleaned, count=1)
            return cleaned
    return source


def _bench_replay_identity(source, dut):
    """Stable bench-only identity key for pure-.tran baseline copy under skip_tran_benches."""
    normalized = _strip_adb33_tran_bias_instrumentation(source).replace(dut, 'ALB_DUT_PLACEHOLDER')
    if normalized.lstrip().lower().startswith('* expanded deck of '):
        bench_lines = []
        inserted = False
        for idx, line in enumerate(normalized.splitlines()):
            if idx == 0:
                bench_lines.append(line)
                continue
            st = line.strip()
            if (re.match(r'(?i)^[a-z]\.x[a-z0-9_]+\.', st)
                    or re.match(r'(?i)^\.model\s', st)
                    or re.match(r'(?i)^\.options?\s+scale=', st)):
                if not inserted:
                    bench_lines.append('ALB_EXPANDED_DUT_PLACEHOLDER')
                    inserted = True
                continue
            bench_lines.append(line)
        return '\n'.join(bench_lines)
    return normalized


def _shared_tran_replay_key(source, initial, kwargs, dut):
    # The containing directory is immutable per corner/epoch. Solver identity
    # is verified from real receipts at the nominal barrier, not from a default
    # preferred_solver option (unset on warm SB, explicit on its variants).
    identity = _bench_replay_identity(source, dut)
    options = json.dumps(kwargs.get('sparse_options'), sort_keys=True)
    return hashlib.sha256((identity + initial + options).encode()).hexdigest()


def _copy_pure_tran_baseline(original, args, kwargs, argv, work, cache, index):
    """Copy baseline outputs for pure-.tran benches when op_ac_dc scope skips perturbed transient runs."""
    copy_meta = cache / 'tran-baseline-copy.json'
    artifacts_dir = cache / 'tran-baseline-artifacts'
    caller_stdout = kwargs.get('stdout', subprocess.PIPE)
    caller_stderr = kwargs.get('stderr', None)
    text_mode = kwargs.get('text', True)
    stdout_file_rel = None
    if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL) and hasattr(caller_stdout, 'name'):
        try:
            sp = Path(caller_stdout.name).resolve()
            if sp.is_relative_to(work):
                stdout_file_rel = sp.relative_to(work)
        except (TypeError, OSError, ValueError):
            pass
    raw_arg_rel = None
    for i, tok in enumerate(argv[:-1]):
        if tok == '-r' and i + 1 < len(argv):
            rp = Path(argv[i + 1])
            rp_abs = rp.resolve() if rp.is_absolute() else (work / rp).resolve()
            if rp_abs.is_relative_to(work):
                raw_arg_rel = rp_abs.relative_to(work)
            break
    if not copy_meta.exists():
        if index != 0:
            return None
        before = _snapshot_work_files(work)
        call_kwargs = dict(kwargs)
        if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
            call_kwargs['stdout'] = subprocess.PIPE
            call_kwargs['text'] = True
        res = original(args, **call_kwargs)
        out_text = _decode_text(getattr(res, 'stdout', None))
        err_text = _decode_text(getattr(res, 'stderr', None))
        if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
            caller_stdout.write(out_text if text_mode else out_text.encode('utf-8'))
            caller_stdout.flush()
            res.stdout = None
        if res.returncode != 0:
            return res
        after = _snapshot_work_files(work)
        new_files = sorted(rel for rel in (after - before) if rel != stdout_file_rel)
        if raw_arg_rel is not None and raw_arg_rel != stdout_file_rel and (work / raw_arg_rel).is_file() and raw_arg_rel not in new_files:
            new_files.append(raw_arg_rel)
        cache.mkdir(parents=True, exist_ok=True)
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        saved_rel = []
        for rel in new_files:
            dst = artifacts_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(work / rel, dst)
            saved_rel.append(str(rel))
        tmp = copy_meta.with_name(f'.{copy_meta.name}.{os.getpid()}.tmp')
        tmp.write_text(json.dumps({
            'returncode': int(res.returncode),
            'stdout': out_text,
            'stderr': err_text,
            'files': saved_rel,
        }, allow_nan=False))
        os.replace(tmp, copy_meta)
        return res
    saved = json.loads(copy_meta.read_text())
    for rel_str in saved.get('files', []):
        src = artifacts_dir / rel_str
        dst = work / rel_str
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
    out_text = saved.get('stdout', '')
    err_text = saved.get('stderr', '')
    ret_stdout = out_text
    if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
        caller_stdout.write(out_text if text_mode else out_text.encode('utf-8'))
        caller_stdout.flush()
        ret_stdout = None
    elif caller_stdout == subprocess.DEVNULL:
        ret_stdout = None
    elif not text_mode:
        ret_stdout = out_text.encode('utf-8')
    ret_stderr = None
    if caller_stderr == subprocess.PIPE or kwargs.get('capture_output'):
        ret_stderr = err_text if text_mode else err_text.encode('utf-8')
    return subprocess.CompletedProcess(argv, int(saved.get('returncode', 0)), ret_stdout, ret_stderr)


_NODESET_DIRECTIVE_RE = re.compile(r'(?i)^([ \t]*)\.nodeset\b(.*)$')


def _split_spice_inline_comment(text):
    """Split trailing SPICE inline comment (`;` or `$`) only outside quotes, braces, and parens."""
    n = len(text)
    brace = 0
    paren = 0
    quote = None
    for idx, ch in enumerate(text):
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == '{':
            brace += 1
        elif ch == '}' and brace > 0:
            brace -= 1
        elif ch == '(':
            paren += 1
        elif ch == ')' and paren > 0:
            paren -= 1
        elif ch in (';', '$') and brace == 0 and paren == 0:
            if idx == 0 or text[idx - 1] in (' ', '\t'):
                # Include preceding whitespace in comment suffix so formatting stays clean.
                cstart = idx
                while cstart > 0 and text[cstart - 1] in (' ', '\t'):
                    cstart -= 1
                return text[:cstart], text[cstart:]
    return text, ''


def _scan_nodeset_expr(text, start):
    """Scan one SPICE expression RHS respecting `{...}`, `(...)`, `'...'`, and `\"...\"`."""
    n = len(text)
    brace = 0
    paren = 0
    quote = None
    idx = start
    while idx < n:
        ch = text[idx]
        if quote is not None:
            if ch == quote:
                quote = None
            idx += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            continue
        if ch == '{':
            brace += 1
        elif ch == '}' and brace > 0:
            brace -= 1
        elif ch == '(':
            paren += 1
        elif ch == ')' and paren > 0:
            paren -= 1
        elif ch in (' ', '\t') and brace == 0 and paren == 0:
            break
        idx += 1
    if quote is not None or brace != 0 or paren != 0:
        return None
    return idx


def _tokenize_nodeset_assignments(body):
    """Tokenize `.nodeset` body into `[(target_node, raw_assignment_text), ...]` or None on syntax error."""
    n = len(body)
    idx = 0
    tokens = []
    while idx < n:
        while idx < n and body[idx] in (' ', '\t'):
            idx += 1
        if idx >= n:
            break
        assign_start = idx
        if idx + 1 < n and body[idx].lower() == 'v' and body[idx + 1] == '(':
            # Scan balanced v(...) target node
            depth = 0
            quote = None
            j = idx + 1
            while j < n:
                ch = body[j]
                if quote is not None:
                    if ch == quote:
                        quote = None
                elif ch in ("'", '"'):
                    quote = ch
                elif ch == '(':
                    depth += 1
                elif ch == ')':
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= n or depth != 0:
                return None
            target_node = body[idx + 2:j].strip()
            idx = j + 1
        else:
            # Bare node name up to '=' or whitespace
            j = idx
            while j < n and body[j] not in ('=', ' ', '\t', '(', ')', '{', '}', "'", '"'):
                j += 1
            if j == idx:
                return None
            target_node = body[idx:j].strip()
            idx = j
        while idx < n and body[idx] in (' ', '\t'):
            idx += 1
        if idx >= n or body[idx] != '=':
            return None
        idx += 1
        while idx < n and body[idx] in (' ', '\t'):
            idx += 1
        if idx >= n:
            return None
        rhs_end = _scan_nodeset_expr(body, idx)
        if rhs_end is None or rhs_end == idx:
            return None
        tokens.append((target_node, body[assign_start:rhs_end]))
        idx = rhs_end
    return tokens


def strip_alb_native_nodesets(source):
    """Strip `.nodeset` entries targeting adapter-injected `alb_native_*` nodes (Pillar 6a).

    Uses a quote-, brace-, and paren-aware tokenizer over joined `+` continuation lines so
    expressions with spaces (e.g. `.nodeset v(out)={vdd / 2}`, `'vdd / 2'`, `"1.8 * 0.5"`,
    and multi-line `{vdd\\n+ / 2}`) are preserved verbatim while stripping ONLY synthetic
    `alb_native_*` assignments.
    """
    if not source or 'alb_native_' not in source.lower() or '.nodeset' not in source.lower():
        return source, False
    lines = source.splitlines(keepends=True)
    out = []
    changed = False
    idx = 0
    n = len(lines)
    while idx < n:
        line = lines[idx]
        m = _NODESET_DIRECTIVE_RE.match(line.rstrip('\r\n'))
        if not m:
            out.append(line)
            idx += 1
            continue
        indent = m.group(1)
        body_parts = [m.group(2).strip()]
        raw_block = [line]
        idx += 1
        while idx < n and lines[idx].lstrip().startswith('+'):
            cont = lines[idx]
            raw_block.append(cont)
            body_parts.append(cont.lstrip()[1:].strip())
            idx += 1
        combined_body = ' '.join(p for p in body_parts if p)
        if 'alb_native_' not in combined_body.lower():
            out.extend(raw_block)
            continue
        body_no_comment, comment = _split_spice_inline_comment(combined_body)
        parsed = _tokenize_nodeset_assignments(body_no_comment)
        if not parsed:
            out.extend(raw_block)
            continue
        kept_tokens = []
        stripped_any = False
        for target_node, raw_assign in parsed:
            if target_node and 'alb_native_' in target_node.lower():
                stripped_any = True
            else:
                kept_tokens.append(raw_assign)
        if not stripped_any:
            out.extend(raw_block)
            continue
        changed = True
        if kept_tokens:
            eol = '\r\n' if raw_block[-1].endswith('\r\n') else ('\n' if raw_block[-1].endswith('\n') else '')
            out.append(f'{indent}.nodeset ' + ' '.join(kept_tokens) + comment + eol)
    return (''.join(out), True) if changed else (source, False)


_strip_alb_native_nodesets = strip_alb_native_nodesets


_SPARSE_SOLVER_RE = re.compile(r'(?im)^\s*Using SPARSE\b')
_CLEAN_DYNAMIC_GMIN_STARTED_RE = re.compile(
    r'(?im)^\s*Note:\s*Starting\s+dynamic\s+gmin\s+stepping\b'
)
_CLEAN_DYNAMIC_GMIN_COMPLETED_RE = re.compile(
    r'(?im)^\s*Note:\s*Dynamic\s+gmin\s+stepping\s+completed\b'
)
_DEGRADED_GMIN_RE = re.compile(
    r'(?im)^\s*(?:'
    r'(?:Warning:\s*)?.*(?:dynamic\s+gmin|true\s+gmin|gmin|source)\s+stepping\s+failed'
    r'|(?:Note:\s*)?(?:Starting\s+)?(?:true\s+gmin|source)\s+stepping'
    r'|(?:Note:\s*)?(?:True\s+gmin|Source)\s+stepping\s+completed'
    r'|(?:Note:\s*|Warning:\s*)?.*pseudo[- ]?transient(?:\s+operating\s+point|\s+stepping|\s+op|\s+completed|\s+failed)?'
    r'|(?:Note:\s*|Warning:\s*|Error:\s*)?.*transient\s+op\s+(?:started|finished|failed|aborted|did\s+not\s+converge)'
    r')\b'
)
_DYNAMIC_GMIN_USED_RE = re.compile(
    r'(?im)^\s*(?:Note:\s*(?:Starting\s+(?:dynamic\s+gmin|true\s+gmin|source)\s+stepping|'
    r'(?:Dynamic\s+gmin|True\s+gmin|Source)\s+stepping\s+completed)|'
    r'(?:Warning:\s*)?.*(?:dynamic\s+gmin|true\s+gmin|gmin|source)\s+stepping\s+failed|'
    r'(?:Note:\s*|Warning:\s*)?.*pseudo[- ]?transient|'
    r'(?:Note:\s*|Warning:\s*|Error:\s*)?.*transient\s+op\s+(?:started|finished|failed|aborted|did\s+not\s+converge))\b'
)
_SOLVER_OPTION_LINE_RE = re.compile(r'(?i)^(\s*\.?options?\s+)(.*)$')


def _normalize_solver_name(value):
    s = str(value or '').strip().lower()
    if s not in ('klu', 'sparse'):
        raise ValueError(f'Invalid pinned solver value: {value!r} (expected "klu" or "sparse")')
    return s


def load_pinned_solver_map(pinned_map=None, *, env=None):
    """Load `ALB_PINNED_SOLVER_MAP` from dict, inline JSON, or JSON file path."""
    raw = pinned_map
    if raw is None:
        environ = os.environ if env is None else env
        env_val = environ.get('ALB_PINNED_SOLVER_MAP')
        if not env_val or not str(env_val).strip():
            return {}
        text = str(env_val).strip()
        if text.startswith('{'):
            raw = json.loads(text)
        else:
            p = Path(text)
            if not p.is_file():
                return {}
            raw = json.loads(p.read_text(encoding='utf-8'))
    elif isinstance(raw, (str, os.PathLike)):
        p = Path(raw)
        if not p.is_file():
            return {}
        raw = json.loads(p.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('ALB_PINNED_SOLVER_MAP must decode to a JSON object/dict')
    normalized = {}
    for k, v in raw.items():
        solver = _normalize_solver_name(v)
        if isinstance(k, (tuple, list)) and len(k) == 2:
            c, d = str(k[0]).strip().upper(), str(k[1]).strip()
            normalized[f'{c}:{d}'] = solver
        else:
            ks = str(k).strip()
            if ':' in ks:
                c, d = ks.split(':', 1)
                normalized[f'{c.strip().upper()}:{d.strip()}'] = solver
            elif '/' in ks:
                c, d = ks.split('/', 1)
                normalized[f'{c.strip().upper()}:{d.strip()}'] = solver
            else:
                normalized[ks] = solver
    return normalized


_MKDTEMP_WORK_PREFIX_RE = re.compile(r'^(.+)-[A-Za-z0-9_]{8}$')


def _bench_key_for_deck(deck, *, work=None, source=None):
    """Return deterministic bench-scoped stem, disambiguating generic `run_deck.spi` / `deck.spi` across benches."""
    stem = Path(str(deck)).stem
    low_stem = stem.lower()
    if low_stem not in ('run_deck', 'deck') or work is None:
        return stem
    wname = Path(work).name
    m = _MKDTEMP_WORK_PREFIX_RE.fullmatch(wname)
    if low_stem == 'run_deck':
        if not m:
            return stem
        prefix = m.group(1)
    else:
        # Generic `deck.spi` inside deterministic bench subdirs (e.g. adb33 `pvt/tt/{ranges,noise,loop,...}/deck.spi`).
        prefix = m.group(1) if m else wname
        if not prefix or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,48}', prefix):
            return stem
    if source:
        analyses = analysis_commands(source)
        if 'noise' in analyses and 'noise' not in prefix.lower():
            return f'{stem}@{prefix}:noise'
    return f'{stem}@{prefix}'


def resolve_pinned_solver(deck_stem, *, corner=None, pinned_map=None, env=None, work=None, source=None, task_id=''):
    """Resolve pinned solver ("klu" | "sparse" | None) for (corner, bench_key) or (corner, deck_stem)."""
    mapping = load_pinned_solver_map(pinned_map, env=env)
    # adb41's canonical Miller70 decks use Sparse for every layout and baseline.
    # No external pin-map environment is required.
    defaults = {prefix + name: 'sparse'
                for name in ('miller70-op_ac', 'miller70-psrr', 'miller70-cmrr')
                for prefix in ('', 'run_deck@', 'deck@')}
    # adb15 (unregulated charge pump) exhibits KLU ripple glitches under WPE/gradient
    # perturbations; pin all adb15 charge-pump decks to Sparse by default.
    for name in (
        'tb_charge_pump',
        'tb_charge_pump_pd',
        'charge-pump-unregulated-enabled',
        'charge-pump-unregulated-disabled',
    ):
        for prefix in ('', 'run_deck@', 'deck@'):
            defaults[prefix + name] = 'sparse'
    for cp_mode in ('en', 'pd'):
        for cp_corner in ('tt', 'ss', 'ff', 'sf', 'fs'):
            for prefix in ('run_deck@', 'deck@'):
                defaults[f'{prefix}cp-{cp_mode}-{cp_corner}'] = 'sparse'
    # adb33 (sampled-feedback CMFB OTA) exhibits KLU multi-root/OP instability on its
    # OP/DC/AC benches (`loop`, `ranges`, `cmrr_psrr`) and KLU behavioral-resistor OP
    # overflow on `cmfb_recovery` (`brbody`/`brhrpoly_5p73`), while `reset`
    # (`tb_settling.spi`) stays unpinned so KLU remains eligible with normal fallback.
    eff_task = str(task_id or (env if env is not None else os.environ).get('ALB_NATIVE_TASK_ID', '') or '')
    task_slug = next((part for part in eff_task.split('-') if part.startswith('adb')), eff_task)
    if task_slug == 'adb33':
        for name in ('loop', 'ranges', 'cmrr_psrr', 'cmfb_recovery'):
            for prefix in ('deck@', 'tb_'):
                defaults[prefix + name] = 'sparse'
    stem = Path(str(deck_stem)).stem
    raw_name = Path(str(deck_stem)).name
    bench_stem = _bench_key_for_deck(deck_stem, work=work, source=source)
    if task_slug == 'adb15':
        for key in (bench_stem, stem, raw_name):
            defaults[key] = 'sparse'
    mapping = {**defaults, **mapping}
    candidates = []
    if corner:
        cu = str(corner).strip().upper()
        if bench_stem != stem:
            candidates.append(f'{cu}:{bench_stem}')
        candidates.extend((f'{cu}:{stem}', f'{cu}:{raw_name}'))
    if bench_stem != stem:
        candidates.append(bench_stem)
    candidates.extend((stem, raw_name))
    for key in candidates:
        if key in mapping:
            return mapping[key]
    if '*' in mapping:
        return mapping['*']
    return None


def _detect_deck_corner(source, *, env=None):
    environ = os.environ if env is None else env
    explicit = environ.get('ALB_CURRENT_CORNER')
    if explicit and str(explicit).strip():
        return str(explicit).strip().upper()
    m = _SKY130_LIB_RE.search(source or '')
    if m:
        return m.group(5).strip().upper()
    return None


def _detect_gmin_convergence(log_text):
    """Classify ngspice DC OP homotopy into `(dynamic_gmin_used, degraded_gmin, clean_dynamic_gmin_completed)`.

    Architecture PM Option A guardrails:
      - Clean converged `Note: Dynamic gmin stepping completed` with ZERO `failed`, ZERO `True gmin` /
        `Source stepping` / `Pseudo-transient` fallback, and `started <= completed` sets
        `dynamic_gmin_used=True`, `degraded_gmin=False`, `clean_dynamic_gmin_completed=True`.
      - ANY `Dynamic gmin stepping failed`, `True gmin stepping`, `Source stepping`, `Pseudo-transient`,
        or uncompleted `Starting dynamic gmin stepping` (`started > completed`) sets `degraded_gmin=True`.
    """
    text = log_text or ''
    started = len(_CLEAN_DYNAMIC_GMIN_STARTED_RE.findall(text))
    completed = len(_CLEAN_DYNAMIC_GMIN_COMPLETED_RE.findall(text))
    degraded = bool(_DEGRADED_GMIN_RE.search(text)) or (started > completed)
    dynamic_gmin = bool(degraded or started > 0 or completed > 0 or _DYNAMIC_GMIN_USED_RE.search(text))
    clean_completed_only = bool(dynamic_gmin and not degraded and completed > 0)
    return dynamic_gmin, degraded, clean_completed_only


def _detect_solver_and_gmin_status(log_text, default_solver=None):
    """Detect `(winning_solver, dynamic_gmin_used, degraded_gmin, clean_dynamic_gmin_completed)`."""
    text = log_text or ''
    dynamic_gmin, degraded_gmin, clean_completed = _detect_gmin_convergence(text)
    if _SPARSE_SOLVER_RE.search(text) and not _KLU_SOLVER_RE.search(text):
        return 'sparse', dynamic_gmin, degraded_gmin, clean_completed
    if _KLU_SOLVER_RE.search(text) and not _SPARSE_SOLVER_RE.search(text):
        return 'klu', dynamic_gmin, degraded_gmin, clean_completed
    if _SPARSE_SOLVER_RE.search(text) and _KLU_SOLVER_RE.search(text):
        last_klu = max(m.start() for m in _KLU_SOLVER_RE.finditer(text))
        last_sp = max(m.start() for m in _SPARSE_SOLVER_RE.finditer(text))
        return ('sparse' if last_sp > last_klu else 'klu'), dynamic_gmin, degraded_gmin, clean_completed
    fallback = str(default_solver or 'klu').strip().lower()
    return ('sparse' if fallback == 'sparse' else 'klu'), dynamic_gmin, degraded_gmin, clean_completed


def _detect_solver_and_gmin(log_text, default_solver=None):
    """Detect winning solver ("klu" | "sparse") and whether dynamic/true gmin or source stepping ran."""
    solver, dynamic_gmin, _degraded, _clean = _detect_solver_and_gmin_status(log_text, default_solver=default_solver)
    return solver, dynamic_gmin


def _solver_agnostic_deck_sha256(source):
    """Hash deck content after normalizing solver-selection tokens (`klu`/`sparse`) on option lines."""
    norm_lines = []
    for line in (source or '').splitlines():
        m = _SOLVER_OPTION_LINE_RE.match(line)
        if m:
            rest = re.sub(r'\b(?:klu|sparse)\b', '', m.group(2), flags=re.I)
            rest = ' '.join(rest.split())
            if not rest:
                continue
            norm_lines.append(m.group(1).strip().lower() + ' ' + rest)
        else:
            norm_lines.append(line)
    return hashlib.sha256('\n'.join(norm_lines).encode('utf-8', errors='replace')).hexdigest()


_SPICE_LIB_FILE_RE = re.compile(
    r'(?im)^[ \t]*\.lib[ \t]+(["\']?)([^\s"\']+)\1[ \t]+(?![*;$])\S+'
)
_SPICE_INCLUDE_ANY_RE = re.compile(
    r'(?im)^[ \t]*\.(?:include|inc)\b[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';*]+))(?:[ \t]*(?:[*;$].*)?)?$'
)
_SPICE_LIB_ANY_RE = re.compile(
    r'(?im)^[ \t]*\.lib\b[ \t]+(?:"([^"\n]+)"|\'([^\'\n]+)\'|([^\s"\';*]+))[ \t]+(?![*;$])\S+'
)
_NG_SCRIPT_HEADER_RE = re.compile(r'^[ \t]*\*ng_script', re.IGNORECASE)
_CONTROL_DIR_CHANGE_RE = re.compile(
    r'(?i)^(?:(?:cd|chdir)\b|set(?:cs)?\b.*\b(?:sourcepath|inputdir|outputdir|ngspice_input_dir)\b)'
)
_IMPLICIT_CONTROL_LINE_RE = re.compile(r'^[ \t]*\*#[ \t]*(.*)$')
_NETLIST_FILE_HASH_MEMO = {}
_NETLIST_FILE_HASH_LOCK = threading.Lock()


def _normalize_implicit_control_line(line):
    """If `line` is an ngspice `*#` implicit control line, return `(True, body)`; else `(False, line)`."""
    m = _IMPLICIT_CONTROL_LINE_RE.match(line or '')
    if m:
        return True, m.group(1)
    return False, (line or '')


def _extract_spice_dependency_refs(text):
    """Extract typed `(kind, target)` dependency entries from SPICE text.

    Kinds:
      - `'include'`: `.include`, `.inc`, or `* alb_corner_lib`
      - `'lib'`: `.lib <file> <section>`
      - `'source_unsupported'`: ANY `.control` or `*#` `source` directive (unconditionally unresolved)
      - `'dir_change'`: ANY `.control` or `*#` `cd` / `chdir` / `set[cs] sourcepath|inputdir|outputdir|ngspice_input_dir`
      - `'pre_cmd_unsupported'`: ANY `.control` or `*#` `pre_*` command prefix (unconditionally unresolved)
      - `'unresolved'`: `*ng_script*` mode script (unconditionally unresolved)

    Malformed/unparseable lines emit synthetic dynamic markers (`$unparseable_*`) so every
    downstream consumer treats them as unresolved.
    """
    lines = (text or '').splitlines()
    for raw_line in lines:
        stripped_bom = raw_line.lstrip('\ufeff')
        if not stripped_bom.strip():
            continue
        if _NG_SCRIPT_HEADER_RE.match(stripped_bom):
            return (('unresolved', '$ng_script_mode'),)
        break
    refs = []
    in_control = False
    for raw_line in lines:
        is_implicit_ctrl, norm_line = _normalize_implicit_control_line(raw_line)
        st = norm_line.strip()
        if not st:
            continue
        if is_implicit_ctrl:
            for cmd in st.split(';'):
                c = cmd.strip()
                if not c or c.startswith(('*', '$')):
                    continue
                if re.match(r'(?i)^pre_', c):
                    refs.append(('pre_cmd_unsupported', '$pre_cmd'))
                elif _CONTROL_DIR_CHANGE_RE.match(c):
                    refs.append(('dir_change', '$dir_change'))
                elif re.match(r'(?i)^source\b', c):
                    refs.append(('source_unsupported', '$source_directive'))
            continue
        low = st.lower()
        if re.match(r'^\.control', low):
            in_control = True
            continue
        if re.match(r'^\.endc', low):
            in_control = False
            continue
        if re.match(r'^\.(?:include|inc)\b', low):
            m = _SPICE_INCLUDE_ANY_RE.match(raw_line)
            if m:
                ref = m.group(1) or m.group(2) or m.group(3)
                if ref:
                    refs.append(('include', ref))
                else:
                    refs.append(('include', f'$unparseable_include:{st}'))
            else:
                refs.append(('include', f'$unparseable_include:{st}'))
            continue
        if re.match(r'^\.lib\b', low):
            m = _SPICE_LIB_ANY_RE.match(raw_line)
            if m:
                ref = m.group(1) or m.group(2) or m.group(3)
                if ref:
                    refs.append(('lib', ref))
                else:
                    refs.append(('lib', f'$unparseable_lib:{st}'))
            else:
                rest = st[4:].strip()
                if rest and rest[0] in ('"', "'"):
                    refs.append(('lib', f'$unparseable_lib:{st}'))
            continue
        if in_control and not st.startswith(('*', '$')):
            for cmd in st.split(';'):
                c = cmd.strip()
                if not c or c.startswith(('*', '$')):
                    continue
                if re.match(r'(?i)^pre_', c):
                    refs.append(('pre_cmd_unsupported', '$pre_cmd'))
                elif _CONTROL_DIR_CHANGE_RE.match(c):
                    refs.append(('dir_change', '$dir_change'))
                elif re.match(r'(?i)^source\b', c):
                    refs.append(('source_unsupported', '$source_directive'))
    for corner_lib in _ALB_CORNER_LIB_RE.findall(text or ''):
        if corner_lib:
            refs.append(('include', corner_lib))
    return tuple(refs)


def _hash_spice_file_cached(path):
    """Hash a SPICE dependency file and extract child refs using an mtime-safe in-memory memo cache."""
    p = Path(path)
    try:
        if not p.is_file():
            return None
        st = p.stat()
    except OSError:
        return None
    can_memo = abs(time.time_ns() - st.st_mtime_ns) >= 2_000_000_000
    memo_key = (str(p), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    if can_memo:
        with _NETLIST_FILE_HASH_LOCK:
            cached = _NETLIST_FILE_HASH_MEMO.get(memo_key)
        if cached is not None:
            return cached
    try:
        data = p.read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(data).hexdigest()
    child_refs = _extract_spice_dependency_refs(data.decode('utf-8', errors='replace'))
    result = (digest, child_refs)
    if can_memo:
        with _NETLIST_FILE_HASH_LOCK:
            _NETLIST_FILE_HASH_MEMO[memo_key] = result
    return result


def _included_netlists_sha256(source, *, cwd=None):
    """Hash the COMPLETE recursive `.include`/`.inc`/`.lib`/`* alb_corner_lib` closure referenced by `source`.

    Unconditionally marks the closure unresolved (`'unresolved:...'`) if ANY `source` directive,
    `*ng_script` mode script, `cd`/`chdir`/`sourcepath`/`inputdir`/`outputdir`/`ngspice_input_dir`
    directive, or dynamic/missing/unreadable dependency appears anywhere in the closure.
    """
    runtime_cwd = Path(cwd).resolve() if cwd is not None else None
    root_include_dir = runtime_cwd if runtime_cwd is not None else Path.cwd().resolve()
    queue = []
    visited = set()
    files = {}
    unresolved = []

    def _enqueue_refs(refs, ref_dir):
        for kind, raw_ref in refs:
            if kind in ('unresolved', 'source', 'source_unsupported', 'dir_change', 'pre_cmd_unsupported'):
                unresolved.append(f'{kind}:{raw_ref}')
                continue
            if '$' in raw_ref or '`' in raw_ref:
                unresolved.append(f'dynamic:{kind}:{raw_ref}')
                continue
            p = Path(raw_ref)
            # kind in ('include', 'lib')
            if p.is_absolute():
                nxt = p.resolve()
            else:
                cand = (ref_dir / p).resolve()
                if cand.is_file():
                    nxt = cand
                elif runtime_cwd is not None and (runtime_cwd / p).resolve().is_file():
                    nxt = (runtime_cwd / p).resolve()
                else:
                    nxt = cand
            if nxt not in visited:
                queue.append(nxt)

    _enqueue_refs(_extract_spice_dependency_refs(source), root_include_dir)
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        hashed = _hash_spice_file_cached(cur)
        if hashed is None:
            unresolved.append(str(cur))
            continue
        digest, child_refs = hashed
        files[str(cur)] = digest
        _enqueue_refs(child_refs, cur.parent)

    payload = json.dumps(
        {'files': sorted(files.items()), 'unresolved': sorted(set(unresolved))},
        separators=(',', ':'),
    )
    digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
    if unresolved:
        return f'unresolved:{digest}'
    return digest


def _has_prior_sparse_timeout(work, source, *, work_fd=None, canonical_deck_sha=None, netlist_sha=None):
    """True iff `attempts.jsonl` in `work` ALREADY logged a Sparse timeout for this EXACT deck AND included closure.

    Requires BOTH outer deck hash (canonical or raw) AND full resolved included dependency closure
    (`netlist_sha256`) to be present and match — never matches when any dependency is unresolved.
    """
    ledger = Path(work) / 'solver_logs' / 'attempts.jsonl'
    try:
        if work_fd is not None:
            with _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDONLY, 'r') as fh:
                raw_lines = fh.read().splitlines()
        else:
            if not ledger.is_file():
                return False
            raw_lines = ledger.read_text(errors='replace').splitlines()
    except OSError:
        return False
    cur_deck_sha = canonical_deck_sha or _solver_agnostic_deck_sha256(source)
    cur_net_sha = netlist_sha or _included_netlists_sha256(source, cwd=work)
    if not cur_net_sha or str(cur_net_sha).startswith('unresolved:'):
        return False
    raw_source_sha = hashlib.sha256((source or '').encode('utf-8', errors='replace')).hexdigest()
    for line in raw_lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if str(row.get('solver', '')).lower() != 'sparse':
            continue
        reason = str(row.get('failure_reason') or '').strip().lower()
        rc = row.get('returncode')
        is_timeout = (reason == 'timeout') or (rc == -9 and ('timeout' in reason or reason in ('', 'exit_-9')))
        if not is_timeout:
            continue
        row_canon = row.get('canonical_deck_sha256') or row.get('deck_sha256')
        row_net = row.get('netlist_sha256')
        if not row_net or str(row_net).startswith('unresolved:') or row_net != cur_net_sha:
            continue
        if (row_canon and row_canon == cur_deck_sha) or (row.get('source_sha256') == raw_source_sha):
            return True
    return False


def _annotate_ledger_rows(
    ledger_path,
    attempt_ids,
    *,
    winning_solver=None,
    dynamic_gmin_used=None,
    canonical_deck_sha256=None,
    netlist_sha256=None,
    hedged=None,
    loser_solver=None,
    work_fd=None,
):
    """Annotate matching attempts.jsonl rows with solver provenance and canonical hashes."""
    if not attempt_ids:
        return
    try:
        if work_fd is not None:
            cm = _open_file_in_dir_fd(work_fd, ('solver_logs', 'attempts.jsonl'), os.O_RDWR, 'r+')
        else:
            if not Path(ledger_path).is_file():
                return
            cm = Path(ledger_path).open('r+', encoding='utf-8')
        with cm as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            lines = stream.read().splitlines()
            updated = []
            changed = False
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except json.JSONDecodeError:
                    updated.append(line + '\n')
                    continue
                if row.get('attempt_id') in attempt_ids:
                    if canonical_deck_sha256 is not None:
                        row['canonical_deck_sha256'] = canonical_deck_sha256
                    if netlist_sha256 is not None:
                        row['netlist_sha256'] = netlist_sha256
                    if winning_solver is not None:
                        row['winning_solver'] = winning_solver
                    if dynamic_gmin_used is not None:
                        row['dynamic_gmin_used'] = bool(dynamic_gmin_used)
                    if hedged is not None:
                        row['hedged'] = bool(hedged)
                    if loser_solver is not None:
                        row['loser_solver'] = loser_solver
                    changed = True
                updated.append(json.dumps(row, sort_keys=True) + '\n')
            if changed:
                stream.seek(0)
                stream.writelines(updated)
                stream.truncate()
                stream.flush()
    except OSError:
        pass


def read_solver_receipt(path):
    """Read solver-receipt JSON written via `ALB_SOLVER_RECEIPT_PATH`."""
    p = Path(path)
    if not p.is_file():
        return {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
    return json.loads(p.read_text(encoding='utf-8'))


def _receipt_record_key(rec):
    corner = str(rec.get('corner') or '').strip().upper()
    deck_stem = str(rec.get('deck_stem') or '').strip()
    if not deck_stem and rec.get('deck'):
        deck_stem = Path(str(rec['deck'])).stem
    return f'{corner}:{deck_stem}' if corner else deck_stem


def summarize_solver_receipt(receipt):
    """Inspect ALL immutable per-invocation records in a solver receipt file or dict.

    Returns dict with:
      - `record_count`: total invocation records observed
      - `any_sparse_fallback`: True if ANY invocation fell back to Sparse
      - `any_degraded_gmin`: True if ANY invocation triggered dynamic/true gmin or source stepping
      - `solvers_by_key`: `{map_key: set_of_all_observed_solvers}`
      - `any_sparse`: True if ANY invocation ran Sparse (pinned or fallback)
    """
    data = read_solver_receipt(receipt) if isinstance(receipt, (str, os.PathLike)) else (receipt or {})
    records = [r for r in (data.get('records') or []) if isinstance(r, dict)]
    solvers_by_key = {}
    any_sparse_fallback = False
    any_degraded_gmin = False
    for rec in records:
        key = _receipt_record_key(rec)
        sol = str(rec.get('solver') or rec.get('winning_solver') or '').strip().lower()
        if sol in ('klu', 'sparse') and key:
            solvers_by_key.setdefault(key, set()).add(sol)
        pref = rec.get('preferred_solver')
        pref_norm = str(pref).strip().lower() if pref is not None and str(pref).strip() else None
        fb = rec.get('fallback_occurred')
        if fb is True or (fb is None and sol == 'sparse' and pref_norm != 'sparse'):
            any_sparse_fallback = True
        if rec.get('degraded_gmin') if 'degraded_gmin' in rec else rec.get('dynamic_gmin_used'):
            any_degraded_gmin = True
    if not records:
        for key, entry in (data.get('by_key') or {}).items():
            if not isinstance(entry, dict):
                continue
            obs = set()
            for s in (entry.get('observed_solvers') or ()):
                sl = str(s).strip().lower()
                if sl in ('klu', 'sparse'):
                    obs.add(sl)
            ws = str(entry.get('solver') or entry.get('winning_solver') or '').strip().lower()
            if ws in ('klu', 'sparse'):
                obs.add(ws)
            if obs:
                solvers_by_key.setdefault(str(key), set()).update(obs)
            if entry.get('fallback_occurred'):
                any_sparse_fallback = True
            if entry.get('degraded_gmin') if 'degraded_gmin' in entry else entry.get('dynamic_gmin_used'):
                any_degraded_gmin = True
    return {
        'record_count': len(records),
        'any_sparse_fallback': any_sparse_fallback,
        'any_degraded_gmin': any_degraded_gmin,
        'solvers_by_key': solvers_by_key,
        'any_sparse': any('sparse' in s for s in solvers_by_key.values()),
    }


def build_pinned_solver_map_from_receipt(receipt):
    """Build a `(corner:deck_stem) -> winning_solver` map from a solver receipt dict or path.

    Inspects ALL immutable `records` as well as `by_key` so an earlier Sparse run for a key
    is NEVER downgraded back to KLU by a subsequent KLU invocation.
    """
    data = read_solver_receipt(receipt) if isinstance(receipt, (str, os.PathLike)) else (receipt or {})
    summary = summarize_solver_receipt(data)
    out = {}
    for key, solvers in summary['solvers_by_key'].items():
        if 'sparse' in solvers:
            out[str(key)] = 'sparse'
        elif 'klu' in solvers:
            out[str(key)] = 'klu'
    for key, entry in (data.get('by_key') or {}).items():
        if not isinstance(entry, dict):
            continue
        ws = str(entry.get('solver') or entry.get('winning_solver') or '').strip().lower()
        if ws not in ('klu', 'sparse'):
            continue
        if out.get(str(key)) == 'sparse':
            continue
        out[str(key)] = ws
    return out


def _record_solver_outcome(
    work,
    deck,
    corner,
    winning_solver,
    dynamic_gmin_used,
    *,
    degraded_gmin=None,
    clean_dynamic_gmin_completed=False,
    pure_tran_homotopy_ok=False,
    returncode=0,
    hedged=False,
    loser_solver=None,
    canonical_deck_sha256=None,
    netlist_sha256=None,
    attempt_ids=None,
    work_fd=None,
    env=None,
    preferred_solver=None,
    fallback_occurred=None,
    valid_output=None,
    invocation_id=None,
    timestamp=None,
    source=None,
):
    """Update attempts.jsonl and optional ALB_SOLVER_RECEIPT_PATH for Module D parity tracking."""
    ledger = Path(work) / 'solver_logs' / 'attempts.jsonl'
    if attempt_ids:
        _annotate_ledger_rows(
            ledger,
            attempt_ids,
            winning_solver=winning_solver,
            dynamic_gmin_used=dynamic_gmin_used,
            canonical_deck_sha256=canonical_deck_sha256,
            netlist_sha256=netlist_sha256,
            hedged=hedged,
            loser_solver=loser_solver,
            work_fd=work_fd,
        )
    environ = os.environ if env is None else env
    receipt_raw = environ.get('ALB_SOLVER_RECEIPT_PATH') or os.environ.get('ALB_SOLVER_RECEIPT_PATH')
    if not receipt_raw or not str(receipt_raw).strip():
        return
    receipt_path = Path(str(receipt_raw).strip())
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = receipt_path.with_name(receipt_path.name + '.lock')
    deck_p = Path(deck)
    bench_stem = _bench_key_for_deck(deck_p, work=work, source=source)
    corner_key = str(corner).strip().upper() if corner else ''
    map_key = f'{corner_key}:{bench_stem}' if corner_key else bench_stem
    win_sol = 'sparse' if str(winning_solver).strip().lower() == 'sparse' else 'klu'
    pref_norm = (
        str(preferred_solver).strip().lower()
        if preferred_solver is not None and str(preferred_solver).strip()
        else None
    )
    if fallback_occurred is None:
        fb_flag = bool((win_sol == 'sparse' and pref_norm != 'sparse') or (bool(hedged) and win_sol == 'sparse'))
    else:
        fb_flag = bool(fallback_occurred)
    gmin_flag = bool(dynamic_gmin_used)
    deg_flag = gmin_flag if degraded_gmin is None else bool(degraded_gmin)
    clean_gmin_flag = bool(clean_dynamic_gmin_completed and gmin_flag and not deg_flag)
    valid_flag = bool(int(returncode) == 0) if valid_output is None else bool(valid_output)
    inv_id = str(invocation_id) if invocation_id else uuid.uuid4().hex
    ts_val = float(time.time() if timestamp is None else timestamp)
    record = {
        'corner': corner_key or None,
        'deck': deck_p.name,
        'deck_stem': bench_stem,
        'solver': win_sol,
        'winning_solver': win_sol,
        'preferred_solver': pref_norm,
        'fallback_occurred': fb_flag,
        'degraded_gmin': deg_flag,
        'dynamic_gmin_used': gmin_flag,
        'clean_dynamic_gmin_completed': clean_gmin_flag,
        **({'pure_tran_homotopy_ok': True} if pure_tran_homotopy_ok else {}),
        'returncode': int(returncode),
        'valid_output': valid_flag,
        'invocation_id': inv_id,
        'timestamp': ts_val,
        'hedged': bool(hedged),
        'loser_solver': loser_solver,
        'work': str(Path(work).resolve()),
    }
    try:
        with lock_path.open('a+', encoding='utf-8') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if receipt_path.is_file():
                try:
                    data = json.loads(receipt_path.read_text(encoding='utf-8'))
                except (OSError, ValueError):
                    data = {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
            else:
                data = {'schema': 'alb-solver-receipt-v1', 'records': [], 'by_key': {}}
            data.setdefault('schema', 'alb-solver-receipt-v1')
            data.setdefault('records', []).append(record)
            by_key = data.setdefault('by_key', {})
            prev = by_key.get(map_key) if isinstance(by_key.get(map_key), dict) else None
            observed = set()
            if prev:
                for s in (prev.get('observed_solvers') or ()):
                    sl = str(s).strip().lower()
                    if sl in ('klu', 'sparse'):
                        observed.add(sl)
                pws = str(prev.get('solver') or prev.get('winning_solver') or '').strip().lower()
                if pws in ('klu', 'sparse'):
                    observed.add(pws)
            observed.add(win_sol)
            merged_solver = 'sparse' if 'sparse' in observed else win_sol
            prev_deg = bool(prev['degraded_gmin']) if (prev and 'degraded_gmin' in prev) else bool(prev and prev.get('dynamic_gmin_used'))
            merged_deg = deg_flag or prev_deg
            merged_gmin = gmin_flag or merged_deg or bool(prev and prev.get('dynamic_gmin_used'))
            merged_clean_gmin = bool(merged_gmin and not merged_deg and (clean_gmin_flag or bool(prev and prev.get('clean_dynamic_gmin_completed'))))
            merged_fb = fb_flag or bool(prev and prev.get('fallback_occurred'))
            by_key[map_key] = {
                'winning_solver': merged_solver,
                'solver': merged_solver,
                'observed_solvers': sorted(observed),
                'dynamic_gmin_used': merged_gmin,
                'degraded_gmin': merged_deg,
                'clean_dynamic_gmin_completed': merged_clean_gmin,
                'fallback_occurred': merged_fb,
                'returncode': int(returncode),
                'valid_output': valid_flag,
                'hedged': bool(hedged) or bool(prev and prev.get('hedged')),
                'record_count': (int(prev.get('record_count', 1)) + 1) if prev else 1,
            }
            tmp = receipt_path.with_name(f'.{receipt_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            os.replace(tmp, receipt_path)
    except OSError:
        pass


def _rewrite_relative_includes_to_abs(source, work_dir):
    """Resolve relative `.include` and `.lib` paths against `work_dir` for isolated hedge subdirs."""
    base = Path(work_dir).resolve()

    def _sub_path(m):
        line = m.group(0)
        raw = m.group(2)
        p = Path(raw)
        if p.is_absolute():
            return line
        resolved = (base / p).resolve()
        if not resolved.exists():
            return line
        return line.replace(raw, str(resolved), 1)

    rewritten = _SPICE_INCLUDE_RE.sub(_sub_path, source)
    rewritten = _SPICE_LIB_FILE_RE.sub(_sub_path, rewritten)
    return rewritten


_HEDGE_SHELL_CMD_RE = re.compile(r'(?i)^(?:shell|system|os|codemodel)\b')
_HEDGE_CONTROL_ALIAS_RE = re.compile(r'(?i)^(?:alias|eval)\b')
_HEDGE_DIR_SETTING_RE = re.compile(r'(?i)^set(?:cs)?\b.*\b(?:sourcepath|inputdir|outputdir|ngspice_input_dir|rawfile)\b')
_HEDGE_OUTPUT_CMD_RE = re.compile(r'(?i)^(write|wrdata|wrs2p|gnuplot|hardcopy|asciiplot)\b(.*)$')
_HEDGE_REDIR_RE = re.compile(r'(?<![<>=!])(?:>>|>)(?!=)')
_HEDGE_CTRL_EXPR_CMD_RE = re.compile(r'(?i)^(?:if|elseif|while|dowhile|let)\b')
_HEDGE_PRINT_CMD_RE = re.compile(r'(?i)^(?:echo|print|listing|show|showmod|display)\b')
_HEDGE_SCAN_MEMO = {}
_HEDGE_SCAN_LOCK = threading.Lock()


def _is_external_or_dynamic_output_path(raw_target, work_dir):
    tok = str(raw_target or '').strip().strip('"\'')
    if not tok or '$' in tok or '`' in tok or tok.startswith('~'):
        return True
    if '/' in tok or '\\' in tok or tok in ('.', '..'):
        return True
    p = Path(tok)
    if p.is_absolute() or p.parent != Path('.'):
        return True
    try:
        base = Path(work_dir).resolve()
        resolved = (base / p).resolve()
        return not resolved.is_relative_to(base)
    except (OSError, ValueError):
        return True


_CAPTURE_OP_REDIR_RE = re.compile(r'(?i)^op\s+>>\s+(\S+)$')
_CAPTURE_HELPER_SCRIPTS = frozenset({'native_current_capture.py', 'alb_current_capture.py'})


def _resolve_capture_hedge_dir(environ):
    """Return validated resolved private capture dir when capture-safe hedging is explicitly enabled."""
    raw_cap = str((environ or {}).get('ALB_CAPTURE_HEDGE_DIR', '') or '').strip()
    raw_root = str((environ or {}).get('ALB_NATIVE_CAPTURE_DIRECTORY', '') or '').strip()
    if not raw_cap or not raw_root:
        return None
    try:
        cap_p = Path(raw_cap).resolve()
        root_p = Path(raw_root).resolve()
    except (OSError, ValueError):
        return None
    if not cap_p.is_dir() or cap_p == root_p or not cap_p.is_relative_to(root_p):
        return None
    return cap_p


def _is_direct_child_path(raw_target, parent_dir, *, prefix=None):
    tok = str(raw_target or '').strip().strip('"\'')
    if not tok or '$' in tok or '`' in tok or tok.startswith('~'):
        return False
    try:
        parent_res = Path(parent_dir).resolve()
        target_p = Path(tok)
        resolved = target_p.resolve() if target_p.is_absolute() else (parent_res / target_p).resolve()
    except (OSError, ValueError):
        return False
    if resolved.parent != parent_res:
        return False
    if prefix is not None and not resolved.name.startswith(prefix):
        return False
    return True


def _is_capture_safe_shell_cmd(cmd_text, work_dir, capture_dir):
    """Allow ONLY our own `native_current_capture.py` / `alb_current_capture.py` helper invocations."""
    if capture_dir is None or '$' in cmd_text or '`' in cmd_text:
        return False
    m = re.match(r'(?i)^shell\s+(.+)$', cmd_text.strip())
    if not m:
        return False
    try:
        toks = shlex.split(m.group(1))
    except ValueError:
        return False
    if len(toks) < 4 or Path(toks[1]).name not in _CAPTURE_HELPER_SCRIPTS:
        return False
    mode = toks[2]
    if mode == '--native-ascii' and len(toks) == 4:
        target = toks[3]
        return (
            _is_direct_child_path(target, work_dir)
            or _is_direct_child_path(target, capture_dir, prefix='alb_')
        )
    if mode == '--split-run-plots':
        paths = toks[4:] if (len(toks) == 7 and toks[3] == '--append') else (toks[3:] if len(toks) == 6 else None)
        if not paths:
            return False
        return all(_is_direct_child_path(p, capture_dir, prefix='alb_') for p in paths)
    return False


def _scan_hedge_text(text, work_dir, *, is_root, capture_dir=None):
    """Inspect a single SPICE deck or included file for any unisolatable directive.

    Normalizes ngspice `*#` implicit control lines as active control-block commands
    even outside `.control ... .endc`, and unconditionally rejects `*ng_script` files.
    When `is_root` and `capture_dir` is provided (from validated `ALB_CAPTURE_HEDGE_DIR`),
    strictly permits only capture-injected `write`/`op >>` targeting direct children of
    `capture_dir` (or `work_dir` for native raw outputs) and our own `native_current_capture`
    helper `shell` commands, failing closed on all other external paths or shell directives.
    Returns `(safe_bool, reason_or_None)`.
    """
    lines = (text or '').splitlines()
    for raw_line in lines:
        stripped_bom = raw_line.lstrip('\ufeff')
        if not stripped_bom.strip():
            continue
        if _NG_SCRIPT_HEADER_RE.match(stripped_bom):
            return False, 'ng_script_mode'
        break
    in_control = False
    for raw_line in lines:
        is_implicit_ctrl, norm_line = _normalize_implicit_control_line(raw_line)
        stripped = norm_line.strip()
        if not stripped:
            continue
        if is_implicit_ctrl:
            if not is_root:
                return False, 'included_implicit_control_directive'
            line_in_control = True
        else:
            if stripped.startswith(('*', ';', '$')):
                continue
            low = stripped.lower()
            if re.match(r'^\.control', low):
                in_control = True
                if not is_root:
                    return False, 'included_control_block'
                continue
            if re.match(r'^\.endc', low):
                in_control = False
                continue
            if low.startswith('.'):
                # Directives like .include / .lib / .op / .options are handled by dependency closure.
                if '`' in stripped:
                    return False, 'shell_backtick_directive'
                continue
            line_in_control = in_control
        for cmd in stripped.split(';'):
            c = cmd.strip()
            if not c or c.startswith(('*', '$')):
                continue
            if '`' in c:
                return False, 'shell_backtick_directive'
            if _HEDGE_SHELL_CMD_RE.match(c):
                if is_root and capture_dir is not None and _is_capture_safe_shell_cmd(c, work_dir, capture_dir):
                    continue
                return False, 'shell_or_system_directive'
            if line_in_control and _HEDGE_CONTROL_ALIAS_RE.match(c):
                return False, 'control_indirection_directive'
            if _HEDGE_DIR_SETTING_RE.match(c):
                return False, 'directory_setting_directive'
            toks = c.split()
            head = toks[0].lower() if toks else ''
            if line_in_control and (head.startswith('pre_') or re.match(r'(?i)^pre_', c)):
                return False, 'pre_command_unsupported'
            if head == 'chdir':
                return False, 'directory_change_directive'
            if head == 'cd':
                # Inside .control / `*#` any `cd` changes cwd; outside .control distinguish SPICE capacitor
                # `cd n1 n2 value` (>= 4 tokens with plain node names) from `cd` / `cd /dir`.
                if line_in_control or len(toks) < 4 or toks[1].startswith(('/', '~', '.', '$', '"', "'")):
                    return False, 'directory_change_directive'
            if head == 'source':
                # Inside .control / `*#` any `source` executes external scripts; outside .control distinguish
                # SPICE V-switch `source n+ n- nc+ nc- model` (>= 6 tokens) from `source file`.
                if line_in_control or len(toks) < 6:
                    return False, 'source_directive'
            m_out = _HEDGE_OUTPUT_CMD_RE.match(c)
            if m_out:
                out_cmd = m_out.group(1).lower()
                if not is_root:
                    return False, f'included_output_directive:{out_cmd}'
                rest = m_out.group(2).strip()
                if not rest:
                    return False, 'unparseable_output_directive'
                if '$' in rest or '`' in rest:
                    return False, f'dynamic_output_directive:{out_cmd}'
                if rest[0] in ('"', "'"):
                    q = rest[0]
                    end_q = rest.find(q, 1)
                    if end_q < 0:
                        return False, 'unparseable_output_directive'
                    target = rest[1:end_q]
                else:
                    target = rest.split()[0]
                if _is_external_or_dynamic_output_path(target, work_dir):
                    allowed_capture_write = (
                        capture_dir is not None
                        and out_cmd == 'write'
                        and (
                            _is_direct_child_path(target, capture_dir, prefix='alb_')
                            or _is_direct_child_path(target, work_dir)
                        )
                    )
                    if not allowed_capture_write:
                        return False, f'external_output_path:{out_cmd}'
            if line_in_control:
                if not _HEDGE_CTRL_EXPR_CMD_RE.match(c) and _HEDGE_REDIR_RE.search(c):
                    m_op_redir = _CAPTURE_OP_REDIR_RE.match(c) if (is_root and capture_dir is not None) else None
                    if not (m_op_redir and _is_direct_child_path(m_op_redir.group(1), capture_dir, prefix='alb_')):
                        return False, 'control_redirection'
            elif _HEDGE_PRINT_CMD_RE.match(c) and _HEDGE_REDIR_RE.search(c):
                return False, 'redirection_directive'
    return True, None


def _scan_included_file_for_hedge(path, work_dir):
    """Scan an included/lib SPICE file with mtime-safe memoization; returns `(ok, reason, child_refs)`."""
    p = Path(path)
    try:
        if not p.is_file():
            return False, f'unresolved_dependency:{p.name}', ()
        st = p.stat()
    except OSError:
        return False, f'unresolved_dependency:{p.name}', ()
    can_memo = abs(time.time_ns() - st.st_mtime_ns) >= 2_000_000_000
    memo_key = (str(p), st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
    if can_memo:
        with _HEDGE_SCAN_LOCK:
            cached = _HEDGE_SCAN_MEMO.get(memo_key)
        if cached is not None:
            return cached
    try:
        text = p.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return False, f'unresolved_dependency:{p.name}', ()
    ok, reason = _scan_hedge_text(text, work_dir, is_root=False)
    refs = _extract_spice_dependency_refs(text)
    result = (ok, reason, refs)
    if can_memo:
        with _HEDGE_SCAN_LOCK:
            _HEDGE_SCAN_MEMO[memo_key] = result
    return result


def _can_safely_hedge_deck(source, work_dir, *, env=None):
    """Return `(can_hedge, reason)` — disables hedge unless the ENTIRE recursive closure is statically proven isolated."""
    environ = os.environ if env is None else {**os.environ, **env}
    cap_hedge_dir = None
    if environ.get('ALB_NATIVE_CAPTURE_DIRECTORY') or environ.get('ALB_CAPTURE_DUT_INTERFACE'):
        cap_hedge_dir = _resolve_capture_hedge_dir(environ)
        if cap_hedge_dir is None:
            return False, 'capture_active'
    ok, reason = _scan_hedge_text(source, work_dir, is_root=True, capture_dir=cap_hedge_dir)
    if not ok:
        return False, reason
    base_dir = Path(work_dir).resolve()
    queue = []
    visited = set()

    def _enqueue(refs, ref_dir):
        for kind, raw_ref in refs:
            if kind == 'unresolved':
                return False, f'unresolved_directive:{raw_ref}'
            if kind == 'pre_cmd_unsupported':
                return False, 'pre_command_unsupported'
            if kind == 'dir_change':
                return False, 'directory_change_directive'
            if kind in ('source', 'source_unsupported'):
                return False, 'source_directive'
            if '$' in raw_ref or '`' in raw_ref:
                return False, f'dynamic_dependency:{raw_ref}'
            rp = Path(raw_ref)
            if rp.is_absolute():
                nxt = rp.resolve()
            else:
                cand = (ref_dir / rp).resolve()
                nxt = cand if cand.is_file() else (base_dir / rp).resolve()
            if not nxt.is_file():
                return False, f'unresolved_dependency:{raw_ref}'
            if nxt not in visited:
                queue.append(nxt)
        return True, None

    enq_ok, enq_reason = _enqueue(_extract_spice_dependency_refs(source), base_dir)
    if not enq_ok:
        return False, enq_reason
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        f_ok, f_reason, child_refs = _scan_included_file_for_hedge(cur, base_dir)
        if not f_ok:
            return False, f_reason
        enq_ok, enq_reason = _enqueue(child_refs, cur.parent)
        if not enq_ok:
            return False, enq_reason
    return True, None


def _spawn_deferred_racer_cleanup(
    thread,
    pgid_file,
    *,
    cleanup_dir=None,
    extra_cleanup_dirs=(),
    unlink_pgid_file=False,
    release_slot=None,
):
    """Keep a stubborn loser's slot lease and temp dir intact until `thread.join()` confirms exit."""
    def _wait_and_cleanup():
        try:
            while thread is not None and thread.is_alive():
                if pgid_file is not None:
                    terminate_process_groups(pgid_file=pgid_file, grace_sec=0.05)
                thread.join(timeout=0.2)
            if pgid_file is not None:
                terminate_process_groups(pgid_file=pgid_file, grace_sec=0.0)
        finally:
            if cleanup_dir is not None:
                shutil.rmtree(cleanup_dir, ignore_errors=True)
            for extra_dir in extra_cleanup_dirs or ():
                if extra_dir is not None:
                    shutil.rmtree(extra_dir, ignore_errors=True)
            if unlink_pgid_file and pgid_file is not None:
                Path(pgid_file).unlink(missing_ok=True)
            if release_slot is not None:
                release_slot()

    waiter = threading.Thread(target=_wait_and_cleanup, daemon=True)
    waiter.start()
    return waiter


def _cancel_and_reap_racer(thread, pgid_file, *, grace_sec=1.0, max_wait_sec=10.0):
    """Terminate a hedge racer's process group(s) and wait until its thread has completely exited.

    Escalates SIGTERM -> SIGKILL in a bounded loop until `not thread.is_alive()` so no loser
    process or thread can survive when slots are released, winner artifacts are published,
    or temp directories are cleaned up.
    """
    if thread is None:
        if pgid_file is not None:
            terminate_process_groups(pgid_file=pgid_file, grace_sec=grace_sec)
        return True
    deadline = time.monotonic() + max(0.5, float(max_wait_sec))
    attempt = 0
    while thread.is_alive():
        cur_grace = grace_sec if attempt == 0 else 0.05
        if pgid_file is not None:
            terminate_process_groups(pgid_file=pgid_file, grace_sec=cur_grace)
        thread.join(timeout=0.1 if attempt == 0 else 0.15)
        if not thread.is_alive():
            break
        attempt += 1
        if time.monotonic() >= deadline:
            break
    if pgid_file is not None:
        terminate_process_groups(pgid_file=pgid_file, grace_sec=0.0)
    return not thread.is_alive()


def _atomic_copyfile(src, dst):
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f'.{dst.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _resolve_hedge_delay_sec(hedge_delay_sec=None, *, env=None):
    environ = os.environ if env is None else {**os.environ, **env}
    if str(environ.get('ALB_DISABLE_SOLVER_HEDGE', '')).strip() == '1':
        return 0.0
    if hedge_delay_sec is not None:
        return max(0.0, float(hedge_delay_sec))
    raw = environ.get('ALB_HEDGE_DELAY_SEC')
    if raw is None or not str(raw).strip():
        return DEFAULT_HEDGE_DELAY_SEC
    return max(0.0, float(str(raw).strip()))


def _copy_hedge_winner_artifacts(hedge_dir, work, hedge_deck_name, raw_redir_map, *, work_fd=None):
    """Atomically publish winning Sparse artifacts and solver logs from isolated hedge_dir into work."""
    hedge_dir = Path(hedge_dir).resolve()
    work = Path(work).resolve()
    skip_top = {hedge_deck_name, '.spiceinit', '.ngspice.lock', 'solver_logs', '_alb_capture'}
    for path in sorted(hedge_dir.rglob('*')):
        if not path.is_file():
            continue
        if path in raw_redir_map:
            _atomic_copyfile(path, raw_redir_map[path])
            continue
        rel = path.relative_to(hedge_dir)
        if rel.parts[0] in skip_top or rel.name.startswith('.alb-pgids-') or rel.name.startswith('.alb-hedge-'):
            continue
        _atomic_copyfile(path, work / rel)
    # Merge Sparse solver_logs into work/solver_logs so accepted_native_logs sees complete evidence.
    src_logs = hedge_dir / 'solver_logs'
    if src_logs.is_dir():
        dst_logs = work / 'solver_logs'
        dst_logs.mkdir(parents=True, exist_ok=True)
        for log_file in sorted(src_logs.glob('*.log')):
            _atomic_copyfile(log_file, dst_logs / log_file.name)
        src_ledger = src_logs / 'attempts.jsonl'
        if src_ledger.is_file():
            dst_ledger = dst_logs / 'attempts.jsonl'
            has_existing_group = False
            if dst_ledger.is_file():
                for line in dst_ledger.read_text(errors='replace').splitlines():
                    st = line.strip()
                    if not st:
                        continue
                    try:
                        existing = json.loads(st)
                    except json.JSONDecodeError:
                        continue
                    if not existing.get('is_fallback'):
                        has_existing_group = True
                        break
            sparse_rows = []
            for idx, line in enumerate(src_ledger.read_text(errors='replace').splitlines()):
                st = line.strip()
                if not st:
                    continue
                try:
                    row = json.loads(st)
                except json.JSONDecodeError:
                    continue
                row['is_fallback'] = bool(has_existing_group or idx > 0)
                row['fallback_origin'] = 'dual_solver_hedge'
                row['hedged'] = True
                row['winning_solver'] = 'sparse'
                sparse_rows.append(json.dumps(row, sort_keys=True) + '\n')
            if sparse_rows:
                with dst_ledger.open('a', encoding='utf-8') as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    stream.writelines(sparse_rows)
                    stream.flush()


def run_dual_solver_hedge(
    original,
    args,
    kwargs,
    deck,
    source,
    work,
    *,
    hedge_delay_sec=None,
    work_fd=None,
    keep_names=None,
    stdout_pos=None,
    slot_pool=None,
):
    """Run KLU primary with parallel Sparse hedge after `hedge_delay_sec` (default 45s).

    - Automatically disables hedge whenever a deck cannot be 100% output-isolated (e.g.
      external/absolute `write`/`wrdata`/redirections, `shell`/`system` directives, or
      active capture hooks).
    - If KLU finishes cleanly before `hedge_delay_sec`, zero overhead (Sparse never spawns).
    - If KLU is still running at `hedge_delay_sec` AND a spare slot is available in SimSlotPool
      (NEVER oversubscribing cpu_budget), spawns Sparse in an isolated sibling directory with
      `ALB_HEDGE_SLOT_GRANTED=1` so the hardened runner's `_SLOTS` semaphore does not block it.
    - First solver to finish with valid, non-degraded rc==0 wins; loser process group AND
      racer thread are completely terminated and reaped BEFORE publishing winner artifacts,
      cleaning up temp dirs, or releasing SimSlotPool leases.
    - Keeps `_klu_degraded_to_pseudo_tran_op` active so collapsed-rail pseudo-tran OP NEVER wins.
    Returns `(CompletedProcess, meta_dict)`.
    """
    check_epoch_cancelled()
    cancel_event = current_epoch_cancel_event()
    call_env = kwargs.get('env')
    eff_environ = os.environ if call_env is None else {**os.environ, **call_env}
    cap_hedge_dir = _resolve_capture_hedge_dir(eff_environ)
    raw_cap_hedge_str = str(eff_environ.get('ALB_CAPTURE_HEDGE_DIR', '') or '').strip() if cap_hedge_dir is not None else ''
    delay = _resolve_hedge_delay_sec(hedge_delay_sec, env=call_env)
    raw_work_str = str(work).strip()
    work = Path(work).resolve()
    can_hedge, disable_reason = _can_safely_hedge_deck(source, work, env=call_env)
    if delay <= 0.0 or kwargs.get('preferred_solver') == 'sparse' or not can_hedge:
        res = original(args, **kwargs)
        meta = {'hedged': False, 'loser_solver': None, 'winning_solver': None}
        if not can_hedge:
            meta['hedge_disabled_reason'] = disable_reason
        return res, meta

    deck = Path(deck)
    argv = [str(a) for a in args]
    caller_stdout = kwargs.get('stdout', subprocess.PIPE)
    text_mode = kwargs.get('text', True)
    analyses = analysis_commands(source)
    single_solver_ok = bool(getattr(original, '_alb_single_solver_supported', False))
    ledger = work / 'solver_logs' / 'attempts.jsonl'
    before_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd)

    klu_pgid_file = work.parent / f'.alb-hedge-klu-pgids-{os.getpid()}-{uuid.uuid4().hex[:8]}.jsonl'
    klu_env = dict(os.environ if call_env is None else call_env)
    klu_env['ALB_CHILD_PGID_FILE'] = str(klu_pgid_file)
    klu_env.pop('ALB_FORCE_IS_FALLBACK', None)
    if single_solver_ok:
        klu_env['ALB_SINGLE_SOLVER_ONLY'] = '1'
    klu_kwargs = {**kwargs, 'env': klu_env, 'check': False}

    any_done = threading.Event()
    klu_done = threading.Event()
    sparse_done = threading.Event()
    klu_cancel = threading.Event()
    klu_box = {'res': None, 'exc': None}
    sparse_box = {'res': None, 'exc': None}

    def _run_klu():
        try:
            if not klu_cancel.is_set():
                with epoch_cancel_scope(cancel_event):
                    check_epoch_cancelled()
                    klu_box['res'] = original(argv, **klu_kwargs)
        except BaseException as exc:
            klu_box['exc'] = exc
        finally:
            klu_done.set()
            any_done.set()

    klu_thread = threading.Thread(target=_run_klu, daemon=True)
    klu_thread.start()

    klu_deferred = False
    reap_error_raised = False
    try:
        # Fast path: wait up to `delay` for KLU alone (zero overhead when KLU is fast).
        if _wait_with_epoch_cancel(klu_done, delay):
            klu_thread.join(timeout=5.0)
            if klu_box['exc'] is not None:
                raise klu_box['exc']
            res = klu_box['res']
            if single_solver_ok and getattr(res, 'returncode', 0) != 0:
                if keep_names is not None:
                    _cleanup_stale_work_files(work_fd if work_fd is not None else work, keep_names)
                if stdout_pos is not None and caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
                    if hasattr(caller_stdout, 'seek') and hasattr(caller_stdout, 'truncate'):
                        try:
                            caller_stdout.seek(stdout_pos)
                            caller_stdout.truncate(stdout_pos)
                        except (OSError, ValueError):
                            pass
                sp_env = dict(os.environ if call_env is None else call_env)
                sp_env.pop('ALB_SINGLE_SOLVER_ONLY', None)
                sp_env['ALB_FORCE_IS_FALLBACK'] = '1'
                sp_kwargs = {**kwargs, 'env': sp_env, 'preferred_solver': 'sparse'}
                sp_res = original(argv, **sp_kwargs)
                return sp_res, {'hedged': False, 'loser_solver': 'klu', 'winning_solver': 'sparse'}
            if kwargs.get('check') and getattr(res, 'returncode', 0) != 0:
                raise subprocess.CalledProcessError(
                    res.returncode, argv, output=getattr(res, 'stdout', None), stderr=getattr(res, 'stderr', None),
                )
            return res, {'hedged': False, 'loser_solver': None, 'winning_solver': None}

        # Hedge path: KLU exceeded `delay`. Wait/try for 1 spare slot without oversubscribing!
        poll_interval = min(1.0, max(0.02, delay * 0.25))
        while not klu_done.is_set():
            check_epoch_cancelled()
            granted, release_extra_slot = _acquire_extra_slot_lease(
                1, slot_pool=slot_pool, env=call_env, min_spare_for_boost=1,
            )
            if not granted:
                _wait_with_epoch_cancel(klu_done, poll_interval)
                continue
            slot_transferred = False
            hedge_dir = None
            hedge_cap_dir = None
            sparse_pgid_file = None
            sparse_cancel = threading.Event()
            sparse_thread = None
            sparse_deferred = False
            try:
                if klu_done.is_set():
                    break
                # Launch parallel Sparse racer in isolated sibling directory!
                hedge_dir = Path(tempfile.mkdtemp(prefix='alb-hedge-sparse-', dir=str(work.parent)))
                sparse_pgid_file = hedge_dir / '.alb-hedge-sparse-pgids.jsonl'
                hedge_deck = hedge_dir / deck.name
                hedge_source = _rewrite_relative_includes_to_abs(source, work)
                hedge_argv = list(argv)
                hedge_argv[-1] = str(hedge_deck)
                raw_redir_map = {}
                i = 0
                while i < len(hedge_argv) - 1:
                    tok = hedge_argv[i]
                    if tok in ('-r', '-o') and i + 1 < len(hedge_argv) - 1:
                        orig_out = Path(hedge_argv[i + 1])
                        orig_abs = orig_out if orig_out.is_absolute() else (work / orig_out)
                        h_out = hedge_dir / f'.alb-redir-{i}-{orig_abs.name}'
                        hedge_argv[i + 1] = str(h_out)
                        raw_redir_map[h_out.resolve()] = orig_abs.resolve()
                        if cap_hedge_dir is not None:
                            for raw_cand in dict.fromkeys((str(orig_abs), str(orig_abs.resolve()))):
                                if raw_cand:
                                    hedge_source = hedge_source.replace(raw_cand, str(h_out.resolve()))
                        i += 2
                        continue
                    i += 1
                if cap_hedge_dir is not None:
                    # Place isolated Sparse capture dir strictly inside cap_hedge_dir (hence
                    # inside ALB_NATIVE_CAPTURE_DIRECTORY) with strictly lowercase name so
                    # clear_attempt_captures() and lowercase `op >>` redirects stay valid.
                    hedge_cap_dir = (cap_hedge_dir / f'_alb_hedge_{uuid.uuid4().hex[:8]}').resolve()
                    hedge_cap_dir.mkdir(parents=True, exist_ok=True)
                    cap_cands = [c for c in dict.fromkeys((str(cap_hedge_dir), raw_cap_hedge_str)) if c]
                    # Rewrite ONLY `.control ... .endc` output paths (`write`, `op >>`, `shell`),
                    # NEVER `.include`/`.inc`/`.lib` lines (such as `rshunt-compensated-dut-1.spice`).
                    # Also redirect `write <work>/<file>` and `--native-ascii`/`--split-run-plots`
                    # output args under `work` into `hedge_dir` without mutating helper script paths.
                    work_prefixes = [p.rstrip('/') + '/' for p in dict.fromkeys((str(work), raw_work_str)) if p]
                    hedge_prefix = str(hedge_dir.resolve()) + '/'
                    rewritten_ctrl_lines = []
                    in_ctrl_rw = False
                    for hl in hedge_source.splitlines():
                        hl_low = hl.strip().lower()
                        if hl_low.startswith('.control'):
                            in_ctrl_rw = True
                        elif hl_low.startswith('.endc'):
                            in_ctrl_rw = False
                        if in_ctrl_rw and not re.match(r'(?i)^\s*\.(?:inc|include|lib)\b', hl):
                            cap_rewritten = False
                            for cap_cand in cap_cands:
                                if cap_cand in hl:
                                    hl = hl.replace(cap_cand, str(hedge_cap_dir))
                                    cap_rewritten = True
                            if not cap_rewritten:
                                for wp in work_prefixes:
                                    if wp in hl:
                                        if re.match(r'(?i)^\s*write\b', hl):
                                            hl = hl.replace(wp, hedge_prefix)
                                        elif re.match(r'(?i)^\s*shell\b', hl):
                                            hl = re.sub(
                                                r'((?:--native-ascii|--split-run-plots)\s+["\']?)' + re.escape(wp),
                                                lambda m: m.group(1) + hedge_prefix,
                                                hl,
                                            )
                                        break
                        rewritten_ctrl_lines.append(hl)
                    hedge_source = '\n'.join(rewritten_ctrl_lines) + ('\n' if hedge_source.endswith('\n') else '')
                hedge_deck.write_text(hedge_source, encoding='utf-8')
                src_init = work / '.spiceinit'
                if src_init.is_file():
                    init_txt = re.sub(
                        r'(?im)^\s*option\s+(?:klu|sparse)\s*$',
                        'option sparse',
                        src_init.read_text(errors='replace'),
                    )
                    (hedge_dir / '.spiceinit').write_text(init_txt, encoding='utf-8')
                sparse_env = dict(os.environ if call_env is None else call_env)
                sparse_env['ALB_CHILD_PGID_FILE'] = str(sparse_pgid_file)
                sparse_env['SPICE_USERINIT_DIR'] = str(hedge_dir)
                sparse_env['ALB_HEDGE_SLOT_GRANTED'] = '1'
                if hedge_cap_dir is not None:
                    sparse_env['ALB_CAPTURE_HEDGE_DIR'] = str(hedge_cap_dir)
                sparse_env.pop('ALB_SINGLE_SOLVER_ONLY', None)
                sparse_env.pop('ALB_FORCE_IS_FALLBACK', None)
                sparse_kwargs = {
                    **kwargs,
                    'cwd': str(hedge_dir),
                    'env': sparse_env,
                    'preferred_solver': 'sparse',
                    'stdout': subprocess.PIPE,
                    'check': False,
                }

                def _run_sparse():
                    try:
                        if not sparse_cancel.is_set():
                            with epoch_cancel_scope(cancel_event):
                                check_epoch_cancelled()
                                sparse_box['res'] = original(hedge_argv, **sparse_kwargs)
                    except BaseException as exc:
                        sparse_box['exc'] = exc
                    finally:
                        sparse_done.set()
                        any_done.set()

                sparse_thread = threading.Thread(target=_run_sparse, daemon=True)
                sparse_thread.start()

                klu_checked = False
                sparse_checked = False
                while True:
                    _wait_with_epoch_cancel(any_done, 0.05)
                    any_done.clear()
                    # Evaluate KLU if finished
                    if klu_done.is_set() and not klu_checked:
                        klu_checked = True
                        kres = klu_box['res']
                        if klu_box['exc'] is None and kres is not None and getattr(kres, 'returncode', 1) == 0:
                            k_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd) - before_ids
                            k_out = _read_caller_output(kres, caller_stdout, stdout_pos, work, k_ids, work_fd=work_fd)
                            if not _klu_degraded_to_pseudo_tran_op(k_out, analyses):
                                # KLU wins cleanly -> terminate & reap Sparse completely BEFORE returning!
                                sparse_cancel.set()
                                if not _cancel_and_reap_racer(sparse_thread, sparse_pgid_file, grace_sec=1.0):
                                    sparse_deferred = True
                                    slot_transferred = True
                                    reap_error_raised = True
                                    _spawn_deferred_racer_cleanup(
                                        sparse_thread,
                                        sparse_pgid_file,
                                        cleanup_dir=hedge_dir,
                                        extra_cleanup_dirs=(hedge_cap_dir,) if hedge_cap_dir is not None else (),
                                        release_slot=release_extra_slot,
                                    )
                                    raise RuntimeError('hedge_loser_reap_failed: sparse loser thread still alive')
                                klu_thread.join(timeout=5.0)
                                return kres, {'hedged': True, 'loser_solver': 'sparse', 'winning_solver': 'klu'}
                    # Evaluate Sparse if finished
                    if sparse_done.is_set() and not sparse_checked:
                        sparse_checked = True
                        sres = sparse_box['res']
                        if sparse_box['exc'] is None and sres is not None and getattr(sres, 'returncode', 1) == 0:
                            s_out = _decode_text(getattr(sres, 'stdout', None))
                            if not _sparse_pseudo_tran_op_degraded(s_out):
                                # Sparse wins cleanly -> terminate & reap KLU completely BEFORE publishing!
                                klu_cancel.set()
                                if not _cancel_and_reap_racer(klu_thread, klu_pgid_file, grace_sec=1.0):
                                    klu_deferred = True
                                    slot_transferred = True
                                    reap_error_raised = True
                                    _spawn_deferred_racer_cleanup(
                                        klu_thread,
                                        klu_pgid_file,
                                        unlink_pgid_file=True,
                                        release_slot=release_extra_slot,
                                    )
                                    raise RuntimeError('hedge_loser_reap_failed: klu loser thread still alive')
                                sparse_thread.join(timeout=5.0)
                                if cap_hedge_dir is not None and hedge_cap_dir is not None and hedge_cap_dir.is_dir():
                                    # KLU is completely reaped; remove any partial KLU capture files in
                                    # cap_hedge_dir and atomically publish Sparse's winning captures.
                                    for stale_cap in sorted(cap_hedge_dir.glob('alb_*')):
                                        if stale_cap.is_file():
                                            stale_cap.unlink(missing_ok=True)
                                    for cap_src in sorted(hedge_cap_dir.iterdir()):
                                        if cap_src.is_file():
                                            _atomic_copyfile(cap_src, cap_hedge_dir / cap_src.name)
                                    shutil.rmtree(hedge_cap_dir, ignore_errors=True)
                                if keep_names is not None:
                                    _cleanup_stale_work_files(work_fd if work_fd is not None else work, keep_names)
                                _copy_hedge_winner_artifacts(hedge_dir, work, hedge_deck.name, raw_redir_map, work_fd=work_fd)
                                ret_stdout = s_out
                                if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
                                    if stdout_pos is not None and hasattr(caller_stdout, 'seek') and hasattr(caller_stdout, 'truncate'):
                                        try:
                                            caller_stdout.seek(stdout_pos)
                                            caller_stdout.truncate(stdout_pos)
                                        except (OSError, ValueError):
                                            pass
                                    caller_stdout.write(s_out if text_mode else s_out.encode('utf-8'))
                                    caller_stdout.flush()
                                    ret_stdout = None
                                elif caller_stdout == subprocess.DEVNULL:
                                    ret_stdout = None
                                elif not text_mode:
                                    ret_stdout = s_out.encode('utf-8')
                                win_res = subprocess.CompletedProcess(
                                    argv, 0, ret_stdout, getattr(sres, 'stderr', None),
                                )
                                return win_res, {'hedged': True, 'loser_solver': 'klu', 'winning_solver': 'sparse'}
                    if klu_done.is_set() and sparse_done.is_set():
                        break

                klu_thread.join(timeout=5.0)
                sparse_thread.join(timeout=5.0)
                if sparse_box['exc'] is not None:
                    raise sparse_box['exc']
                if klu_box['exc'] is not None:
                    raise klu_box['exc']
                final_res = sparse_box['res'] if sparse_box['res'] is not None else klu_box['res']
                if final_res is not None and getattr(final_res, 'returncode', 0) == 0:
                    degraded_out = _decode_text(getattr(final_res, 'stdout', None)) + '\nError: dual-solver hedge failed closed (degraded OP)\n'
                    final_res = subprocess.CompletedProcess(
                        argv, 1, degraded_out if caller_stdout == subprocess.PIPE else None,
                    )
                if kwargs.get('check') and getattr(final_res, 'returncode', 0) != 0:
                    raise subprocess.CalledProcessError(
                        final_res.returncode, argv,
                        output=getattr(final_res, 'stdout', None),
                        stderr=getattr(final_res, 'stderr', None),
                    )
                return final_res, {'hedged': True, 'loser_solver': 'klu', 'winning_solver': 'sparse'}
            finally:
                # Wait until Sparse racer process group AND thread are completely dead BEFORE
                # removing hedge_dir or releasing the SimSlotPool lease!
                sparse_cancel.set()
                if not sparse_deferred:
                    if not _cancel_and_reap_racer(sparse_thread, sparse_pgid_file, grace_sec=0.5):
                        sparse_deferred = True
                        deferred_release = None if slot_transferred else release_extra_slot
                        slot_transferred = True
                        _spawn_deferred_racer_cleanup(
                            sparse_thread,
                            sparse_pgid_file,
                            cleanup_dir=hedge_dir,
                            extra_cleanup_dirs=(hedge_cap_dir,) if hedge_cap_dir is not None else (),
                            release_slot=deferred_release,
                        )
                        if not reap_error_raised:
                            reap_error_raised = True
                            raise RuntimeError('hedge_loser_reap_failed: sparse racer thread still alive during cleanup')
                    else:
                        if hedge_dir is not None:
                            shutil.rmtree(hedge_dir, ignore_errors=True)
                        if hedge_cap_dir is not None:
                            shutil.rmtree(hedge_cap_dir, ignore_errors=True)
                if not slot_transferred:
                    release_extra_slot()

        # KLU finished while waiting for a spare slot!
        klu_thread.join(timeout=5.0)
        if klu_box['exc'] is not None:
            raise klu_box['exc']
        res = klu_box['res']
        if single_solver_ok and getattr(res, 'returncode', 0) != 0:
            if keep_names is not None:
                _cleanup_stale_work_files(work_fd if work_fd is not None else work, keep_names)
            if stdout_pos is not None and caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
                if hasattr(caller_stdout, 'seek') and hasattr(caller_stdout, 'truncate'):
                    try:
                        caller_stdout.seek(stdout_pos)
                        caller_stdout.truncate(stdout_pos)
                    except (OSError, ValueError):
                        pass
            sp_env = dict(os.environ if call_env is None else call_env)
            sp_env.pop('ALB_SINGLE_SOLVER_ONLY', None)
            sp_env['ALB_FORCE_IS_FALLBACK'] = '1'
            sp_kwargs = {**kwargs, 'env': sp_env, 'preferred_solver': 'sparse'}
            sp_res = original(argv, **sp_kwargs)
            return sp_res, {'hedged': False, 'loser_solver': 'klu', 'winning_solver': 'sparse'}
        if kwargs.get('check') and getattr(res, 'returncode', 0) != 0:
            raise subprocess.CalledProcessError(
                res.returncode, argv, output=getattr(res, 'stdout', None), stderr=getattr(res, 'stderr', None),
            )
        return res, {'hedged': False, 'loser_solver': None, 'winning_solver': None}
    finally:
        # Ensure primary KLU racer process group & thread are completely terminated/reaped
        # on all return and exception paths before unlinking its PGID file.
        klu_cancel.set()
        if not klu_deferred:
            if not _cancel_and_reap_racer(klu_thread, klu_pgid_file, grace_sec=0.5):
                klu_deferred = True
                primary_release = _detach_or_hold_primary_slot(slot_pool=slot_pool, env=call_env)
                _spawn_deferred_racer_cleanup(
                    klu_thread,
                    klu_pgid_file,
                    unlink_pgid_file=True,
                    release_slot=primary_release,
                )
                if not reap_error_raised:
                    reap_error_raised = True
                    raise RuntimeError('hedge_loser_reap_failed: klu racer thread still alive during cleanup')
            else:
                klu_pgid_file.unlink(missing_ok=True)


def _copy_runtime_sidecars(driver):
    """Copy standalone `alb_sim_runtime.py` and `alb_solver_guards.py` beside `driver`."""
    shutil.copyfile(__file__, driver.with_name('alb_sim_runtime.py'))
    guards_src = Path(__file__).with_name('solver_guards.py')
    if not guards_src.is_file():
        guards_src = Path(__file__).with_name('alb_solver_guards.py')
    if guards_src.is_file():
        shutil.copyfile(guards_src, driver.with_name('alb_solver_guards.py'))


def install_native_hook(driver):
    """Install lossless solver/pruned-PDK/receipt hook into a fresh private characterization copy.

    Supports both shared `spice_runner.py` (`run_ngspice`) drivers and embedded
    `_execute_ngspice(command, work, deck)` drivers (e.g. `adb31`) without adding
    a duplicate top-level `def _execute_ngspice` AST node so `install_runner_capture`
    composes cleanly outside `native_call`.
    """
    driver = Path(driver)
    runner = driver.with_name('spice_runner.py')
    if runner.exists() and 'def run_ngspice(' in runner.read_text():
        runner_src = runner.read_text()
        if '_alb_unbatched_run = run_ngspice' not in runner_src:
            runner.write_text(runner_src + '''\n
_alb_unbatched_run = run_ngspice

def run_ngspice(*args, **kwargs):
    from alb_sim_runtime import native_call
    return native_call(_alb_unbatched_run, *args, **kwargs)
''')
        _copy_runtime_sidecars(driver)
        return True
    if not driver.is_file():
        return False
    import ast
    source = driver.read_text()
    if '# ALB_NATIVE_EXECUTE_HOOK_BEGIN' in source:
        _copy_runtime_sidecars(driver)
        return True
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False
    definitions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_execute_ngspice']
    if len(definitions) != 1 or [a.arg for a in definitions[0].args.args] != ['command', 'work', 'deck']:
        return False
    marker = definitions[0].end_lineno
    hook = '''
# ALB_NATIVE_EXECUTE_HOOK_BEGIN
def _alb_make_native_execute_ngspice(_alb_orig_exec):
    def _alb_wrapped(command, work, deck):
        from alb_sim_runtime import native_call
        _attempt_n = [0]
        def _original(args, **kwargs):
            _attempt_n[0] += 1
            if _attempt_n[0] > 1:
                _ev = Path(OUTPUT) / 'ngspice-runs' / Path(work).name
                if _ev.exists():
                    _ev.rename(_ev.with_name(f'{Path(work).name}-pruned-retry-{_attempt_n[0] - 1}'))
            return _alb_orig_exec(args, work, deck)
        return native_call(_original, command, cwd=work, preferred_solver='sparse')
    return _alb_wrapped
_execute_ngspice = _alb_make_native_execute_ngspice(_execute_ngspice)
# ALB_NATIVE_EXECUTE_HOOK_END
'''
    lines = source.splitlines(keepends=True)
    lines[marker:marker] = [hook]
    driver.write_text(''.join(lines))
    _copy_runtime_sidecars(driver)
    return True


def native_call(original, args, **kwargs):
    """Execute one ngspice deck with corner-lib injection, `.nodeset` sanitization, solver pinning,
    dual-solver hedge, dynamic tail-core threading, double-Sparse fast-fail, and Pruned SKY130 PDK.

    Optionally copies pure-`.tran` baseline outputs when `skip_tran_benches` is enabled in
    `ALB_ALTER_CONFIG`. Never generates, reads, or writes `batch-config.json` or `replay.json`.
    """
    shared_seed_active = kwargs.pop('_alb_shared_tran_seed_active', False)
    config_path = os.environ.get('ALB_ALTER_CONFIG')
    config = json.loads(Path(config_path).read_text()) if config_path else {}
    raw_cwd = kwargs['cwd']
    work = Path(raw_cwd).resolve()
    argv = [str(a) for a in args]
    deck_arg = Path(argv[-1])
    deck = deck_arg if deck_arg.is_absolute() else work / deck_arg
    work_fd = _open_work_root_fd(work)
    try:
        _verify_work_root_identity(work, work_fd, exec_cwd=raw_cwd)
        kwargs = {**kwargs, 'cwd': str(work)}
        deck_rel = _deck_rel_parts(deck, work)
        if deck_rel is not None:
            canonical_deck = work.joinpath(*deck_rel)
            if deck_arg.is_absolute() and deck_arg != canonical_deck:
                argv[-1] = str(canonical_deck)
                args = argv
            deck = canonical_deck
            orig_source = _read_text_in_dir_fd(work_fd, deck_rel)
        else:
            orig_source = deck.read_text()
        call_env = kwargs.get('env')
        effective_env = {**os.environ, **(call_env or {})}
        source, corner_libs_applied = _inject_alb_corner_libs(orig_source, cwd=work)
        source, nodesets_stripped = strip_alb_native_nodesets(source)
        tol_override = _parse_tolerance_override_env(effective_env)
        tol_applied = False
        if tol_override:
            source, tol_applied = _inject_tight_tolerances(source, tol_override)
        deck_modified = corner_libs_applied or nodesets_stripped or tol_applied
        if deck_modified:
            if deck_rel is not None:
                _write_text_in_dir_fd(work_fd, deck_rel, source)
            else:
                deck.write_text(source)
        try:
            task_id = config.get('task_id', os.environ.get('ALB_NATIVE_TASK_ID', ''))
            corner = _detect_deck_corner(source, env=effective_env)
            pinned = resolve_pinned_solver(
                deck.stem, corner=corner, env=effective_env, work=work, source=source, task_id=task_id,
            )
            capture_prefer_sparse = str(effective_env.get('ALB_CAPTURE_PREFER_SPARSE', '')).strip() == '1'
            capture_sparse_match = False
            if effective_env.get('ALB_NATIVE_CAPTURE_DIRECTORY'):
                raw_sparse_decks = str(effective_env.get('ALB_CAPTURE_SPARSE_DECKS', '') or '').strip()
                if raw_sparse_decks:
                    want_decks = {tok.strip() for tok in raw_sparse_decks.split(',') if tok.strip()}
                    bench_stem = _bench_key_for_deck(deck, work=work, source=source)
                    cand_keys = {deck.stem, deck.name, bench_stem}
                    if corner:
                        cu = str(corner).strip().upper()
                        cand_keys.update({f'{cu}:{deck.stem}', f'{cu}:{deck.name}', f'{cu}:{bench_stem}'})
                    capture_sparse_match = bool(want_decks.intersection(cand_keys))
                if not capture_sparse_match and str(effective_env.get('ALB_CAPTURE_SPARSE_DC_ONLY', '')).strip() == '1':
                    deck_cmds = set(analysis_commands(source))
                    if deck_cmds.intersection({'dc', 'op'}) and 'tran' not in deck_cmds:
                        capture_sparse_match = True
            if (capture_prefer_sparse or capture_sparse_match) and effective_env.get('ALB_NATIVE_CAPTURE_DIRECTORY'):
                kwargs = {**kwargs, 'preferred_solver': 'sparse'}
            elif pinned == 'sparse':
                kwargs = {**kwargs, 'preferred_solver': 'sparse'}
            elif pinned == 'klu' and _effective_allows_klu(source, task_id, 'klu'):
                kwargs = {**kwargs, 'preferred_solver': 'klu'}
            elif not _effective_allows_klu(source, task_id, kwargs.get('preferred_solver')):
                kwargs = {**kwargs, 'preferred_solver': 'sparse'}

            canon_deck_sha = _solver_agnostic_deck_sha256(source)
            netlist_sha = _included_netlists_sha256(source, cwd=work)

            # Pillar 2b: Double-Sparse Timeout Fast-Fail (e.g. adb50 characterize.py:1149).
            if kwargs.get('preferred_solver') == 'sparse' and _has_prior_sparse_timeout(
                work, source, work_fd=work_fd, canonical_deck_sha=canon_deck_sha, netlist_sha=netlist_sha,
            ):
                msg = (
                    f'Error: fast-fail duplicate Sparse attempt for {deck.name} after prior Sparse timeout '
                    f'on identical deck ({canon_deck_sha[:12]}) and netlist ({netlist_sha[:12]})\n'
                )
                logs_dir = work / 'solver_logs'
                logs_dir.mkdir(parents=True, exist_ok=True)
                aid = uuid.uuid4().hex
                (logs_dir / f'{aid}.log').write_text(msg, encoding='utf-8')
                with (logs_dir / 'attempts.jsonl').open('a', encoding='utf-8') as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    stream.write(json.dumps({
                        'attempt_id': aid,
                        'deck': deck.name,
                        'work': str(work),
                        'solver': 'sparse',
                        'route_reason': 'duplicate_sparse_timeout_fast_fail',
                        'is_fallback': True,
                        'elapsed_sec': 0.0,
                        'returncode': -9,
                        'failure_reason': 'duplicate_sparse_timeout_fast_fail',
                        'canonical_deck_sha256': canon_deck_sha,
                        'netlist_sha256': netlist_sha,
                        'source_sha256': hashlib.sha256(source.encode('utf-8', errors='replace')).hexdigest(),
                    }, sort_keys=True) + '\n')
                    stream.flush()
                caller_stdout = kwargs.get('stdout', subprocess.PIPE)
                text_mode = kwargs.get('text', True)
                ret_out = msg
                if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL):
                    caller_stdout.write(msg if text_mode else msg.encode('utf-8'))
                    caller_stdout.flush()
                    ret_out = None
                elif caller_stdout == subprocess.DEVNULL:
                    ret_out = None
                elif not text_mode:
                    ret_out = msg.encode('utf-8')
                if kwargs.get('check'):
                    raise subprocess.CalledProcessError(-9, argv, output=msg)
                return subprocess.CompletedProcess(argv, -9, ret_out, None)

            capture_active = bool(effective_env.get('ALB_NATIVE_CAPTURE_DIRECTORY'))
            if (effective_env.get('ALB_SEED_SHARED_TRAN_CACHE') == '1' and not shared_seed_active
                    and not capture_active and set(analysis_commands(source)) == {'tran'}):
                initial = (work / '.spiceinit').read_text() if (work / '.spiceinit').exists() else ''
                key = _shared_tran_replay_key(source, initial, kwargs, effective_env['ALB_SHARED_TRAN_DUT'])
                cache = Path(effective_env['ALB_SHARED_TRAN_CACHE']) / key

                def seed_shared_tran(a, **kw):
                    # Execute the unchanged solver/hedge/provenance path exactly
                    # once, then retain the same artifacts as legacy tran replay.
                    return native_call(original, a, _alb_shared_tran_seed_active=True, **kw)

                cache.parent.mkdir(parents=True, exist_ok=True)
                with cache.with_suffix('.lock').open('a+') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if (cache / 'tran-baseline-copy.json').is_file():
                        # Seeding is observational: repeated SB calls still run
                        # and write their own real provenance, never a cache hit.
                        return seed_shared_tran(args, **kwargs)
                    return _copy_pure_tran_baseline(seed_shared_tran, args, kwargs, argv, work, cache, 0)
            if config_path and config.get('skip_tran_benches') and not capture_active:
                deck_analyses = analysis_commands(source)
                if set(deck_analyses) == {'tran'}:
                    index = int(os.environ['ALB_ALTER_INDEX'])
                    dut = os.environ['ALB_ALTER_DUT']
                    initial = (work / '.spiceinit').read_text() if (work / '.spiceinit').exists() else ''
                    solver_meta = json.dumps(
                        {k: kwargs.get(k) for k in ('sparse_options', 'preferred_solver')},
                        sort_keys=True,
                    )
                    replay_normalized = _bench_replay_identity(source, dut)
                    replay_key = hashlib.sha256((replay_normalized + initial + solver_meta).encode()).hexdigest()
                    if config.get('shared_baseline_cache'):
                        replay_key = _shared_tran_replay_key(source, initial, kwargs, dut)
                    replay_cache = Path(config['cache']) / replay_key
                    if config.get('shared_baseline_cache') and not (replay_cache / 'tran-baseline-copy.json').is_file():
                        # Do not hold a simulator slot waiting for the shared SB.
                        # The parent cancels this speculative batch, waits outside
                        # slots, then retries with the verified same-epoch artifacts.
                        pending = effective_env.get('ALB_SHARED_TRAN_PENDING_PATH')
                        if pending:
                            marker = Path(pending)
                            marker.parent.mkdir(parents=True, exist_ok=True)
                            marker.write_text(str(replay_cache))
                        raise RuntimeError('Shared baseline transient artifacts are not ready')

                    def _pruned_cold_tran(a, **kw):
                        return _run_original_with_pruned_pdk(original, a, kw, deck, source, work, work_fd=work_fd)

                    copied = _copy_pure_tran_baseline(_pruned_cold_tran, args, kwargs, argv, work, replay_cache, index)
                    if copied is not None:
                        return copied
                    raise RuntimeError(
                        f'Pure-tran baseline replay cache miss under skip_tran_benches (index={index}, deck={deck.name}); '
                        'refusing silent perturbed transient execution'
                    )

            # Pillar 2c & 8: Dynamic tail-core OpenMP threads for heavy Sparse decks (never oversubscribes).
            use_sparse = kwargs.get('preferred_solver') == 'sparse'
            max_sparse_threads = max(
                1,
                min(
                    HARD_MAX_SPARSE_THREADS,
                    int(os.environ.get('ALB_MAX_SPARSE_THREADS', str(DEFAULT_MAX_SPARSE_THREADS))),
                ),
            )
            has_sim_analysis = bool(analysis_commands(source))
            borrow_cm = (
                _try_acquire_extra_slot_cross_process(
                    max_sparse_threads - 1, env=effective_env, min_spare_for_boost=3,
                )
                if (
                    use_sparse
                    and max_sparse_threads > 1
                    and has_sim_analysis
                    and estimate_deck_complexity(source, cwd=work)['is_heavy']
                )
                else _null_zero_slot()
            )
            ledger = work / 'solver_logs' / 'attempts.jsonl'
            before_all_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd)
            caller_stdout = kwargs.get('stdout', subprocess.PIPE)
            stdout_pos = None
            if caller_stdout not in (None, subprocess.PIPE, subprocess.DEVNULL) and hasattr(caller_stdout, 'tell'):
                try:
                    stdout_pos = caller_stdout.tell()
                except (OSError, ValueError):
                    stdout_pos = None

            hedge_meta = {'hedged': False, 'loser_solver': None, 'winning_solver': None}
            with borrow_cm as extra_threads:
                run_kwargs = kwargs
                init_path = work / '.spiceinit'
                orig_init = None
                if extra_threads > 0:
                    num_threads = 1 + extra_threads
                    if init_path.is_file():
                        orig_init = init_path.read_text(errors='replace')
                    # Mirror spice_runner.py's default `.spiceinit` (`set ngbehavior=hsa`) when
                    # none exists yet; never substitute PDK_INIT here because PDK_INIT omits
                    # `set ngbehavior=hsa` (breaking SKY130 binned model resolution) and injects
                    # `option noinit` (which `listing r` emits into adb36 expanded DUT decks).
                    new_init, new_env = apply_num_threads(
                        orig_init if orig_init is not None else 'set ngbehavior=hsa\n',
                        run_kwargs.get('env'),
                        num_threads,
                    )
                    init_path.write_text(new_init, encoding='utf-8')
                    run_kwargs = {**run_kwargs, 'env': new_env}
                try:
                    def _hedged_or_direct(a, **kw):
                        nonlocal hedge_meta
                        if kw.get('preferred_solver') != 'sparse':
                            cur_src = deck.read_text(errors='replace') if deck.is_file() else source
                            r, meta = run_dual_solver_hedge(
                                original, a, kw, deck, cur_src, work,
                                work_fd=work_fd,
                                keep_names=_snapshot_work_tree(work_fd) | {'.spiceinit', 'solver_logs'},
                                stdout_pos=stdout_pos,
                            )
                            hedge_meta = meta
                            return r
                        return original(a, **kw)

                    res = _run_original_with_pruned_pdk(_hedged_or_direct, args, run_kwargs, deck, source, work, work_fd=work_fd)
                except subprocess.TimeoutExpired:
                    after_exc_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd) - before_all_ids
                    if after_exc_ids:
                        _annotate_ledger_rows(
                            ledger,
                            after_exc_ids,
                            canonical_deck_sha256=canon_deck_sha,
                            netlist_sha256=netlist_sha,
                            work_fd=work_fd,
                        )
                    else:
                        # Direct timeout without spice_runner ledger row: record timeout so duplicate Sparse fast-fails.
                        logs_dir = work / 'solver_logs'
                        logs_dir.mkdir(parents=True, exist_ok=True)
                        aid = uuid.uuid4().hex
                        (logs_dir / f'{aid}.log').write_text('timeout\n', encoding='utf-8')
                        with (logs_dir / 'attempts.jsonl').open('a', encoding='utf-8') as stream:
                            fcntl.flock(stream, fcntl.LOCK_EX)
                            stream.write(json.dumps({
                                'attempt_id': aid,
                                'deck': deck.name,
                                'work': str(work),
                                'solver': 'sparse' if run_kwargs.get('preferred_solver') == 'sparse' else 'klu',
                                'is_fallback': False,
                                'returncode': -9,
                                'failure_reason': 'timeout',
                                'canonical_deck_sha256': canon_deck_sha,
                                'netlist_sha256': netlist_sha,
                                'source_sha256': hashlib.sha256(source.encode('utf-8', errors='replace')).hexdigest(),
                            }, sort_keys=True) + '\n')
                            stream.flush()
                    raise
                finally:
                    if extra_threads > 0:
                        if orig_init is not None:
                            init_path.write_text(orig_init, encoding='utf-8')
                        elif init_path.is_file():
                            init_path.unlink(missing_ok=True)
            after_all_ids = _read_ledger_attempt_ids(ledger, work_fd=work_fd) - before_all_ids
            out_txt = _read_caller_output(res, caller_stdout, stdout_pos, work, after_all_ids, work_fd=work_fd)
            default_sol = hedge_meta.get('winning_solver') or ('sparse' if kwargs.get('preferred_solver') == 'sparse' else 'klu')
            win_solver, dyn_gmin, deg_gmin, clean_gmin = _detect_solver_and_gmin_status(out_txt, default_solver=default_sol)
            attempt_rows = _read_ledger_rows_for_ids(ledger, after_all_ids, work_fd=work_fd)
            pref_sol = kwargs.get('preferred_solver')
            fb_occurred = bool(
                any(r.get('is_fallback') for r in attempt_rows)
                or (bool(hedge_meta.get('hedged')) and win_solver == 'sparse')
                or (pref_sol != 'sparse' and win_solver == 'sparse')
            )
            rc_val = int(getattr(res, 'returncode', 0))
            valid_out = bool(rc_val == 0 and bool(out_txt and out_txt.strip()))
            deck_analyses = analysis_commands(source)
            pure_tran_ok = bool(
                rc_val == 0
                and valid_out
                and win_solver == 'klu'
                and _klu_pure_tran_homotopy_ok(out_txt, deck_analyses)
            )
            _record_solver_outcome(
                work,
                deck,
                corner,
                win_solver,
                dyn_gmin,
                degraded_gmin=deg_gmin,
                clean_dynamic_gmin_completed=clean_gmin,
                pure_tran_homotopy_ok=pure_tran_ok,
                returncode=rc_val,
                hedged=bool(hedge_meta.get('hedged')),
                loser_solver=hedge_meta.get('loser_solver'),
                canonical_deck_sha256=canon_deck_sha,
                netlist_sha256=netlist_sha,
                attempt_ids=after_all_ids,
                work_fd=work_fd,
                env=effective_env,
                preferred_solver=pref_sol,
                fallback_occurred=fb_occurred,
                valid_output=valid_out,
                source=source,
            )
            return res
        finally:
            if deck_modified:
                if deck_rel is not None:
                    _write_text_in_dir_fd(work_fd, deck_rel, orig_source)
                else:
                    deck.write_text(orig_source)
    finally:
        os.close(work_fd)


@contextmanager
def _null_zero_slot():
    yield 0


_SUBDECK_SLOT_ENV_LOCK = threading.Lock()
_SUBDECK_SLOT_REFCOUNT = 0
_SUBDECK_SLOT_PREV_VALUE: str | None = None


@contextmanager
def _subdeck_slot_env_guard(enabled: bool):
    """Set ALB_SUBDECK_SLOT_GRANTED=1 refcounted while bounded parallel sub-decks execute."""
    global _SUBDECK_SLOT_REFCOUNT, _SUBDECK_SLOT_PREV_VALUE
    if not enabled:
        yield
        return
    with _SUBDECK_SLOT_ENV_LOCK:
        if _SUBDECK_SLOT_REFCOUNT == 0:
            _SUBDECK_SLOT_PREV_VALUE = os.environ.get('ALB_SUBDECK_SLOT_GRANTED')
            os.environ['ALB_SUBDECK_SLOT_GRANTED'] = '1'
        _SUBDECK_SLOT_REFCOUNT += 1
    try:
        yield
    finally:
        with _SUBDECK_SLOT_ENV_LOCK:
            _SUBDECK_SLOT_REFCOUNT = max(0, _SUBDECK_SLOT_REFCOUNT - 1)
            if _SUBDECK_SLOT_REFCOUNT == 0:
                if _SUBDECK_SLOT_PREV_VALUE is None:
                    os.environ.pop('ALB_SUBDECK_SLOT_GRANTED', None)
                else:
                    os.environ['ALB_SUBDECK_SLOT_GRANTED'] = _SUBDECK_SLOT_PREV_VALUE
                _SUBDECK_SLOT_PREV_VALUE = None


def run_bounded_subtasks(tasks, *, max_workers=None, env=None, slot_pool=None):
    """Execute independent callables concurrently within the active SimSlotPool CPU budget.

    Assumes the caller already holds 1 primary CPU slot and non-blockingly borrows up to
    `min(len(tasks) - 1, budget - 1)` extra slots from `slot_pool` / `current_sim_slot_pool()` /
    `ALB_SLOT_POOL_FILE` via `_acquire_extra_slot_lease`. Never oversubscribes the host budget
    and preserves exact input order in the returned list.
    """
    task_list = list(tasks)
    if not task_list:
        return []
    if len(task_list) == 1:
        return [task_list[0]()]
    environ = os.environ if env is None else env
    budget = resolve_cpu_budget(max_workers, env=environ)
    cap = min(len(task_list), max(1, int(budget)))
    if cap <= 1:
        return [fn() for fn in task_list]

    extra_granted, release_extra = _acquire_extra_slot_lease(
        cap - 1, slot_pool=slot_pool, env=environ, min_spare_for_boost=1,
    )
    workers = 1 + max(0, int(extra_granted))
    try:
        if workers <= 1:
            return [fn() for fn in task_list]
        with _subdeck_slot_env_guard(True):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(fn) for fn in task_list]
                results = []
                try:
                    for fut in futures:
                        results.append(fut.result())
                except BaseException:
                    for fut in futures:
                        fut.cancel()
                    raise
                return results
    finally:
        release_extra()
