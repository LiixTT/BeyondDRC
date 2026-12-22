"""Native observations for adb50. Keep the original units until metric export."""

from pathlib import Path
import os
from alb_native_cases import case_init


def run(native, corners, plan):
    result = {}
    cases = native["build_cases"]()
    benches = Path(native["HERE"])
    if (benches / "benches").is_dir():
        benches /= "benches"
    index = 0
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        groups = ["op_ac"]
        if point == native["NOMINAL"]:
            groups += ["settling", "noise", "cmrr_psrr", "range"]
        row = {}
        for group in groups:
            matching = [
                case for case in cases if case["group"] == group and native["point_key"](case) == point
            ]
            if len(matching) != 1:
                raise ValueError("Ambiguous native case-group observation")
            folder = Path(native["OUTPUT"]) / "native-cases" / f"{index:03d}-{group}"
            folder.mkdir(parents=True, exist_ok=False)
            (folder / ".spiceinit").write_text(case_init(native, benches, group, matching[0]))
            environment = {
                **os.environ,
                "SPICE_USERINIT_DIR": str(folder),
                "OMP_NUM_THREADS": "1",
                "OPENBLAS_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
            }
            if group == "cmrr_psrr":
                if str(native["MODEL"]) != native["CANONICAL_MODEL"]:
                    raise ValueError("Native rejection solver binds the canonical model path")
                observed = {**matching[0], **native["rejection_metrics"](folder, Path(native["DESIGN"]))}
                error = None
            else:
                observed, error = native["run_case"](
                    index,
                    matching[0],
                    Path(native["DESIGN"]),
                    Path(native["MODEL"]),
                    benches,
                    folder,
                    environment,
                )
            if error:
                raise ValueError("Native case failed: " + str(error))
            if native["point_key"](observed) != point or observed["group"] != group:
                raise ValueError("Native case response identity mismatch")
            row[group] = observed
            index += 1
        result[corner["name"]] = row
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
