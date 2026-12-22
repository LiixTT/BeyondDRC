"""Native observations for adb07. Keep the original units until metric export."""

from pathlib import Path
from types import SimpleNamespace


def run(native, corners, plan):
    return run_ldo(native, corners, plan)


def selected_ldo_jobs(jobs, corner):
    # DC, dropout and line-step decks contain intrinsic VIN sweeps. Their job
    # VIN is a deck-construction placeholder, not an independent anchor.
    return [
        dict(job)
        for job in jobs
        if job["corner"].upper() == corner["name"]
        and job["temp"] == corner["temperature_c"]
        and (
            job["vin"] == corner["voltage_v"]
            or job["group"] in ("pvt_dc", "dropout_pvt")
            or job["group"].startswith("line_tran")
        )
    ]


def run_ldo(native, corners, plan):
    args = SimpleNamespace(
        design=Path(native["DESIGN"]),
        model=Path(native.get("MODEL") or "/foss/pdks/sky130A/libs.tech/ngspice/sky130.lib.spice"),
        benches=Path(native["__file__"]).parent,
        ngspice="ngspice",
    )
    jobs = native["jobs"](native["SPEC"], False)
    result = {}
    for corner in corners:
        selected = selected_ldo_jobs(jobs, corner)
        if selected != plan["jobs_by_corner"][corner["name"]]:
            raise ValueError("Native LDO schedule changed")
        rows = []
        for job in selected:
            row = native["run_one"](job, args, native["SPEC"])
            if row.get("returncode") != 0:
                raise ValueError("Native LDO simulation failed: " + str(row.get("diagnostic")))
            rows.append(row)
        result[corner["name"]] = {"jobs": rows}
    return result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"}
