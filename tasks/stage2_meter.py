"""Container PID 1. Preserve kernel memory counters even if a solver child dies."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

base = Path('/sys/fs/cgroup')
v2 = (base / 'memory.events').is_file()
if not v2:
    base /= 'memory'
peak_file = 'memory.peak' if v2 else 'memory.max_usage_in_bytes'
current_file = 'memory.current' if v2 else 'memory.usage_in_bytes'
events_file = 'memory.events' if v2 else 'memory.oom_control'
limit_file = 'memory.max' if v2 else 'memory.limit_in_bytes'
out = Path('/meter/kernel.json')

def read(name):
    try:
        return (base / name).read_text().strip()
    except OSError:
        return ''

def counter():
    values = dict(x.split() for x in read(events_file).splitlines() if len(x.split()) == 2)
    return int(values.get('oom_kill', 0))

def main():
    start = time.monotonic()
    initial = counter()
    limit = read(limit_file)
    data = dict(kernel_limit=limit, cpu_max=read('cpu.max'), cgroup=2 if v2 else 1,
                source=peak_file if read(peak_file) else 'sampled', peak_bytes=0, oom_kills=0)
    reserve = int(os.environ.get('RESERVE_BYTES', '0'))

    def snapshot(final=False):
        free = min(shutil.disk_usage(p).free for p in ('/tmp', '/output'))
        data['disk_min_bytes'] = min(data.get('disk_min_bytes', free), free)
        data['disk_low'] = free <= reserve
        current = int(read(peak_file) or read(current_file) or 0)
        kills = max(0, counter() - initial)
        data.update(peak_bytes=max(current,data['peak_bytes']),oom_kills=kills,
                    final=final, elapsed_sec=round(time.monotonic()-start, 3))
        tmp = out.with_suffix('.tmp')
        tmp.write_text(json.dumps(data))
        tmp.replace(out)
    snapshot()
    if data['disk_low']:
        print('Insufficient output or Docker scratch disk space', file=sys.stderr)
        return 1
    requested = int(os.environ.get('EXPECTED_MEMORY', '0'))
    if not data['peak_bytes'] or (requested and (not limit.isdigit() or int(limit) != requested)):
        print('Missing cgroup memory accounting or incorrect Docker memory limit', file=sys.stderr)
        return 125
    child = subprocess.Popen(sys.argv[1:], start_new_session=True)
    while True:
        try:
            code = child.wait(timeout=0.25 if time.monotonic()-start < 10 else 1)
            break
        except subprocess.TimeoutExpired:
            snapshot()
            if data['disk_low']:
                print('Output disk below reserve. Stopping Stage 2.', file=sys.stderr)
                return 1
            if data['oom_kills']:
                # Exiting PID 1 terminates remaining processes in this isolated container.
                print('Kernel recorded an OOM kill in the verifier cgroup', file=sys.stderr, flush=True)
                return 137
    snapshot(True)
    if data['oom_kills']:
        return 137
    return code if code >= 0 else 128-code

if __name__ == '__main__':
    sys.exit(main())
