"""Native observations for adb37. Keep the original units until metric export."""

from pathlib import Path
from alb_native_cases import case_init, simulation_init, native_allows_klu


def run(native, corners, plan):
    return nested_miller(native, corners)


def nested_miller(native, corners):
    result = {}
    benches = Path(native["HERE"])
    if (benches / "benches").is_dir():
        benches /= "benches"
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        row = {}
        for index, group in enumerate(native["GROUPS"]):
            with native["tempfile"].TemporaryDirectory(prefix="alb-nmc-" + group + "-") as directory:
                folder = Path(directory)
                (folder / ".spiceinit").write_text(case_init(native, benches, group))
                observed, error = native["run_case"](
                    (group, point), index, Path(native["DESIGN"]), Path(native["MODEL"]), folder
                )
            if error or observed is None or observed["point"] != point or observed["group"] != group:
                raise ValueError("Native nested-Miller observation failed: " + str(error))
            row[group] = observed
        if point in native["REPRESENTATIVE_POINTS"]:
            source = native["instantiate"](
                (benches / "tb_cmrr_psrr_noise.spi").read_text(),
                Path(native["MODEL"]),
                Path(native["DESIGN"]),
                point,
            )
            with native["tempfile"].TemporaryDirectory(prefix="alb-nmc-cpn-") as folder:
                response = native["_run_source"](
                    source,
                    folder,
                    preferred_solver="klu" if native_allows_klu(source) else "sparse",
                    init=simulation_init(source),
                )
            if response.returncode:
                raise ValueError("Native nested-Miller CMRR/PSRR/noise execution failed")
            row["cpn"] = native["parse_measures"](response.stdout)
        result[corner["name"]] = row
    return result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"}
