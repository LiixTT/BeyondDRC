"""Native observations for adb08. Keep the original units until metric export."""

from __future__ import annotations


def run(native, corners, plan):
    tasks = []
    for corner in corners:
        cname = corner["name"]
        for job in plan["jobs_by_corner"][cname]:
            if job.startswith("sf1-"):
                rank = 0
            elif job.startswith("sf"):
                rank = 1
            else:
                rank = 2
            tasks.append((rank, cname, job))
    lpt_tasks = sorted(tasks, key=lambda item: (item[0], item[1], item[2]))
    try:
        from .sim_runtime import run_bounded_subtasks as _run_bounded
    except ImportError:
        try:
            from alb_sim_runtime import run_bounded_subtasks as _run_bounded
        except ImportError:
            _run_bounded = None

    def _make_call(job_name):
        return lambda: native["job"](job_name)

    if _run_bounded is not None and len(lpt_tasks) > 1:
        values = _run_bounded([_make_call(job) for _, _, job in lpt_tasks])
    else:
        values = [native["job"](job) for _, _, job in lpt_tasks]
    by_pair = {(cname, job): val for (_, cname, job), val in zip(lpt_tasks, values)}
    rows = {
        corner["name"]: {job: by_pair[corner["name"], job] for job in plan["jobs_by_corner"][corner["name"]]}
        for corner in corners
    }
    return (rows, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
