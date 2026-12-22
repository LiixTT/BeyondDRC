"""Native observations for adb20. Keep the original units until metric export."""


def run(native, corners, plan):
    result = {}
    for corner in corners:
        point = (corner["name"].lower(), corner["voltage_v"], int(corner["temperature_c"]))
        points = [p for p in native["POINTS"] if p[:3] == point]
        if not points:
            raise ValueError("No native mux VCM points for selected PVT")
        groups, states, observations = ([], [], [])
        for condition in points:
            observed = native["run_point"](condition)
            if not native["complete"](observed):
                raise ValueError("Incomplete native mux state measurements")
            group = native["characterize"](observed)
            if group is None or len(group) != 8 or {s["select"] for s in group} != set(range(8)):
                raise ValueError("Missing native mux select state")
            bandwidths = [s["bandwidth_hz"] for s in group]
            spread = (max(bandwidths) - min(bandwidths)) / max(sum(bandwidths) / len(bandwidths), 1.0)
            groups.append({"point": condition, "bandwidth_spread_percent": spread * 100})
            states.extend(group)
            observations.append(observed)
        result[corner["name"]] = {"states": states, "groups": groups, "observations": observations}
    return (result, {"status": "fail_closed", "reason": "Full native port-current envelope not yet bound"})
