#!/usr/bin/env python3
"""Execute the verifier and retain stage wall-clock timings."""
import json
import time
from pathlib import Path
import utils

started = time.monotonic()
timing = {"stage0_sec": None, "sim_sec": 0.0}
original = utils.electrical_checks

def measured_electrical(*args, **kwargs):
    sim_started = time.monotonic()
    timing["stage0_sec"] = sim_started - started
    try:
        return original(*args, **kwargs)
    finally:
        timing["sim_sec"] = time.monotonic() - sim_started

if __name__ == "__main__":
    utils.electrical_checks = measured_electrical
    try:
        raise SystemExit(utils.main())
    finally:
        timing["verify_sec"] = time.monotonic() - started
        if timing["stage0_sec"] is None:
            timing["stage0_sec"] = timing["verify_sec"]
        timing["post_sec"] = timing["verify_sec"] - timing["stage0_sec"] - timing["sim_sec"]
        output = Path("/logs/verifier")
        output.mkdir(parents=True, exist_ok=True)
        (output / "benchmark-timing.json").write_text(json.dumps(timing, indent=2) + "\n")
