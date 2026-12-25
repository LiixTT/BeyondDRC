"""Host-side resource policy and isolated attempts for the Stage 2 Docker runner."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

MIB = 1 << 20
GIB = 1 << 30
WORK_DIRS = ("candidate_work", "reference_work")
OUTPUTS = (*WORK_DIRS, "reference_stage2_result.json",
           "stage2_summary.json", "stage2_result.json")
METER = Path(__file__).resolve().with_name("stage2_meter.py")


def memory(text):
    match = re.fullmatch(r"([1-9][0-9]*)(?:([gm])(?:i?b)?)?", text.lower())
    if not match:
        raise argparse.ArgumentTypeError("Use integer GiB or MiB, e.g. 32g or 512m")
    value = int(match[1]) * (1 if match[2] == "m" else 1024)
    if value < 64:
        raise argparse.ArgumentTypeError("Memory must be at least 64 MiB")
    return value


def add_options(parser):
    parser.add_argument("--cpus", type=float, default=8, help="CPU quota (default 8)")
    parser.add_argument("--workers", type=int, help="Worker ceiling (default: CPU quota)")
    parser.add_argument("--memory", "--memory-gib", type=memory, help="Initial limit (default 32g)")
    parser.add_argument("--retry-memory", "--retry-memory-gib", type=memory,
                        help="Higher limit for one confirmed OOM retry (default 64g)")
    parser.add_argument("--no-oom-retry", action="store_true")
    parser.add_argument("--unlimited", action="store_true",
                        help="No container CPU/memory limits or retry. Still size the worker pool.")
    parser.add_argument("--min-free-gib", type=int, default=2,
                        help="Stop if output storage falls below this reserve (default 2 GiB)")


def validate(parser, a):
    if not math.isfinite(a.cpus) or a.cpus < 0.01 or (a.workers is not None and a.workers < 1):
        parser.error("CPU quota must be >= 0.01 and workers must be positive")
    if a.min_free_gib < 0 or a.timeout < 60:
        parser.error("Disk reserve must be nonnegative and timeout at least 60 seconds")
    if a.unlimited and (a.memory or a.retry_memory):
        parser.error("--unlimited cannot be combined with memory limits")
    if a.retry_memory and (a.no_oom_retry or a.retry_memory <= (a.memory or 32768)):
        parser.error("Retry memory must be enabled and higher than the initial limit")


def plans(a, cores, capacity_mib):
    """Reserve Docker host headroom. Use fewer workers on small VMs."""
    if cores < 1 or capacity_mib < 128:
        raise ValueError("Invalid or insufficient Docker host capacity")
    available = capacity_mib - min(1024, capacity_mib // 8)
    cpus = min(a.cpus, cores)
    wanted = min(a.workers or cores, max(1, int(cpus)))
    first = min(a.memory or 32768, available)
    limit = available if a.unlimited else first
    workers = min(wanted, max(1, limit // 4096))
    yield (None if a.unlimited else cpus, None if a.unlimited else first, workers)
    if a.unlimited or a.no_oom_retry or (a.memory or 32768) >= (a.retry_memory or 65536):
        return
    second = max(first, min(a.retry_memory or 65536, available))
    reduced = max(1, workers // 2)
    if second > first or reduced < workers:
        yield (cpus, second, reduced)


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30)


def write_json(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(value, tmp, indent=2)
        tmp.write("\n")
    Path(tmp.name).replace(path)


def fingerprints(inputs):
    for src, _ in inputs:
        files = sorted(src.rglob("*")) if src.is_dir() else [src]
        for path in files:
            if path.is_file():
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(MIB), b""):
                        digest.update(chunk)
                yield path, digest.digest()


def classify(timeout, oom, meter, code, inspected):
    if timeout:
        return "timeout"
    if meter.get("disk_low"):
        return "disk_low"
    if oom or meter.get("oom_kills"):
        return "oom"
    if code or not inspected or not meter.get("final") or not meter.get("peak_bytes"):
        return "error"
    return "finished"


def attempt(a, plan, path, mounts, bind, entry, argv):
    cpus, limit, workers = plan
    name = "beyonddrc-s2-" + uuid.uuid4().hex
    output, stats = path / "output", path / "meter"
    for directory in (output, stats):
        directory.mkdir()
    cmd = ["docker", "run", "--name", name, "--network", "none",
           "--cgroupns=private", "--entrypoint", "python3",
           "-e", "HOME=/tmp/verifier-home", "-e", "PYTHONNOUSERSITE=1",
           "-e", "PYTHONPATH=/opt/analog-env", "-e", f"EXPECTED_MEMORY={(limit or 0)*MIB}",
           "-e", f"RESERVE_BYTES={a.min_free_gib * GIB}"]
    for spec in [*mounts, bind(METER, "/meter.py"), bind(stats, "/meter", readonly=False),
                 bind(output, "/output", readonly=False)]:
        cmd.extend(["--mount", spec])
    if limit:
        cmd.extend(["--cpus", str(cpus), "--memory", f"{limit}m", "--memory-swap", f"{limit}m"])
    cmd.extend([a.image, "-I", "-B", "/meter.py", "/bin/sh", "-ec", entry,
                "--", *argv, "--workers", str(workers)])
    start = time.monotonic()
    timeout = False
    # Keep the per-layout measurements out of the run-level score display.
    if getattr(a, "run", None):
        with (path / "stdout.log").open("x") as log:
            proc = subprocess.Popen(cmd, stdout=log)
    else:
        proc = subprocess.Popen(cmd)
    try:
        try:
            proc.wait(timeout=a.timeout)
        except subprocess.TimeoutExpired:
            timeout = True
            docker("kill", name)
        inspect = docker("inspect", "--format", "{{.State.OOMKilled}}", name)
    finally:
        try:
            removed = docker("rm", "-f", name)
            if removed.returncode and "No such container" not in removed.stderr:
                raise RuntimeError(f"Could not remove {name}: {removed.stderr.strip()}")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    kernel = stats / "kernel.json"
    data = json.loads(kernel.read_bytes()) if kernel.exists() else {}
    oom = inspect.stdout.strip() == "true"
    code = 124 if timeout else proc.returncode
    status = classify(timeout, oom, data, code, inspect.returncode == 0)
    peak = data.get("peak_bytes") or None
    return dict(status=status, cpus=cpus, workers=workers, memory_mib=limit,
                exit_code=code, docker_oom=oom, oom_kills=data.get("oom_kills", 0),
                elapsed_sec=round(time.monotonic()-start, 3), peak_bytes=peak,
                peak_mib=round(peak/MIB, 2) if peak else None, peak_source=data.get("source"),
                final_read=data.get("final", False), disk_min_bytes=data.get("disk_min_bytes"),
                kernel_limit=data.get("kernel_limit"), cpu_max=data.get("cpu_max"))


def warn_for_task(inputs, initial_mib):
    if initial_mib >= 32 * 1024:
        return
    for src, dst in inputs:
        if dst != "/task-input":
            continue
        contract = src / "contract.json"
        try:
            data = json.loads(contract.read_bytes())
        except (OSError, ValueError):
            # The verifier is responsible for validating malformed task inputs.
            continue
        if isinstance(data, dict) and str(data.get("task_id")).startswith("sky130-adb20-"):
            print("Warning: ADB20 can require substantial memory and scratch storage. "
                  "The AMD64 reference run completed with --memory 32g --workers 4. "
                  "Continuing with the configured limits.", file=sys.stderr)


def run(a, out, inputs, bind, entry, argv):
    info = docker("info", "--format", "{{.NCPU}} {{.MemTotal}}")
    if info.returncode:
        raise RuntimeError(f"Docker info failed: {info.stderr.strip()}")
    cores, capacity = map(int, info.stdout.split())
    settings = list(plans(a, cores, capacity // MIB))
    out.mkdir(parents=True, exist_ok=True)
    report = out / "stage2_resources.json"
    if any((out / f).exists() or (out / f).is_symlink() for f in (*OUTPUTS, report.name)) or any(
            out.glob("attempt-*-*_work")) or any(out.glob("stage2-attempt-*.log")):
        raise ValueError("Output already contains a Stage 2 run. Use a fresh directory.")
    print(f"Docker: {cores} CPUs, {capacity/GIB:.1f} GiB. Output disk free: "
          f"{shutil.disk_usage(out).free/GIB:.1f} GiB.", file=sys.stderr)
    if not a.unlimited and (a.cpus > cores or (a.memory or 32768) > settings[0][1]):
        print("Warning: reducing limits to fit Docker host capacity.", file=sys.stderr)
    if settings[0][2] < (a.workers or math.ceil(a.cpus)):
        print("Warning: lowering worker count for CPU/memory headroom.", file=sys.stderr)
    warn_for_task(inputs, settings[0][1] or capacity // MIB)
    mounts = [bind(src, dst) for src, dst in inputs]
    original = list(fingerprints(inputs)) if len(settings) > 1 else []
    history = []
    for number, plan in enumerate(settings, 1):
        if shutil.disk_usage(out).free <= a.min_free_gib * GIB:
            raise ValueError("Output disk below reserve. Free space or use another output volume.")
        active = dict(attempt=number, cpus=plan[0], memory_mib=plan[1], workers=plan[2])
        if number == 1:
            # Reserve this destination atomically, even if two jobs start together.
            with report.open("x") as stream:
                json.dump(dict(status="running", image=a.image, attempts=[], active=active), stream)
        else:
            if list(fingerprints(inputs)) != original:
                raise ValueError("Inputs changed before the retry.")
            write_json(report, dict(summary, status="running", active=active))
        print(f"Attempt {number}: CPUs={plan[0]}, memory MiB={plan[1]}, workers={plan[2]}",
              file=sys.stderr, flush=True)
        with tempfile.TemporaryDirectory(prefix=".stage2-", dir=out) as tmp:
            path = Path(tmp)
            result = None
            try:
                result = attempt(a, plan, path, mounts, bind, entry, argv)
            except (Exception, KeyboardInterrupt):
                write_json(report, dict(status="interrupted", attempts=history, image=a.image))
                raise
            finally:
                if (path / "stdout.log").exists():
                    (path / "stdout.log").replace(out / f"stage2-attempt-{number}.log")
                # A failed --keep-work run can leave root-owned solver directories.
                # Move them as a unit so an unprivileged host can retry or exit.
                if not result or result["status"] != "finished":
                    for name in WORK_DIRS:
                        src = path / "output" / name
                        if src.is_dir():
                            src.rename(out / f"attempt-{number}-{name}")
            result["attempt"] = number
            history.append(result)
            status = result["status"]
            peak = max((x["peak_mib"] for x in history if x["peak_mib"]), default=None)
            quality = "kernel" if all(x["final_read"] and x["peak_source"] != "sampled"
                                      for x in history) else "lower_bound"
            summary = dict(status=status, attempts=history, image=a.image,
                           docker_memory_bytes=capacity, docker_cpus=cores,
                           total_elapsed_sec=round(sum(x["elapsed_sec"] for x in history), 3),
                           peak_mib=peak, peak_quality=quality,
                           oom_count=sum(x["status"] == "oom" for x in history))
            write_json(report, summary)
            print(f"{status}: {result['elapsed_sec']} s, peak {result['peak_mib']} MiB",
                  file=sys.stderr, flush=True)
            if status == "oom" and number < len(settings):
                print("Confirmed OOM. Retrying once with adjusted resources.", file=sys.stderr)
                continue
            # Exit 1 with a final reading preserves the verifier's error diagnostics.
            # Never publish files from a killed container or a failed inspection.
            if status == "finished" or (status == "error" and result["exit_code"] == 1
                                        and result["final_read"]):
                for name in OUTPUTS:
                    src = path / "output" / name
                    if src.exists():
                        src.rename(out / name)
            return 0 if status == "finished" else result["exit_code"] or 1
