"""Standalone runner tests. Set BEYONDDRC_TEST_DOCKER=1 for real cgroup tests."""
import argparse
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tasks"))
import run_stage2
import stage2_resources as policy


def options(*flags):
    parser = argparse.ArgumentParser()
    parser.set_defaults(timeout=60, image=run_stage2.DEFAULT_IMAGE)
    policy.add_options(parser)
    args = parser.parse_args(flags)
    policy.validate(parser, args)
    return args


class ResourcePolicy(unittest.TestCase):
    def test_defaults_and_custom_limits(self):
        def server(*flags):
            return list(policy.plans(options(*flags), 48, 192 * 1024))
        self.assertEqual(server(), [(8, 32768, 8), (8, 65536, 4)])
        self.assertEqual(server("--cpus", "16", "--memory", "64GiB"), [(16, 65536, 16)])
        self.assertEqual(server("--cpus", "2", "--memory-gib", "12", "--workers", "8",
                                "--retry-memory", "16g"), [(2, 12288, 2), (2, 16384, 1)])
        self.assertEqual(server("--unlimited"), [(None, None, 8)])
        self.assertEqual(server("--no-oom-retry", "--workers", "3"), [(8, 32768, 3)])

    def test_small_docker_hosts(self):
        self.assertEqual(list(policy.plans(options(), 18, 7931)), [(8, 6940, 1)])
        self.assertEqual(list(policy.plans(options(), 4, 16384)), [(4, 15360, 3), (4, 15360, 1)])
        self.assertEqual(list(policy.plans(options("--memory", "512m"), 2, 8192)),
                         [(2, 512, 1), (2, 7168, 1)])
        with self.assertRaises(ValueError):
            list(policy.plans(options(), 0, 0))

    def test_adb20_warning_is_advisory(self):
        tasks = Path(__file__).resolve().parents[1] / "tasks"
        inputs = [(next(tasks.glob("sky130-adb20-*/tests")), "/task-input")]
        log = io.StringIO()
        with redirect_stderr(log):
            policy.warn_for_task(inputs, 8192)
            policy.warn_for_task(inputs, 32767)
            policy.warn_for_task(inputs, 32768)
            policy.warn_for_task(inputs, 65536)
            policy.warn_for_task(inputs, 163840)
            policy.warn_for_task([(next(tasks.glob("sky130-adb45-*/tests")), "/task-input")], 32768)
        self.assertEqual(log.getvalue().count("Warning: ADB20"), 2)

    def test_invalid_options(self):
        for flags in ("--workers 0", "--cpus nan", "--memory -1", "--memory 16m",
                      "--retry-memory 8g", "--no-oom-retry --retry-memory 48g",
                      "--min-free-gib -1", "--memory 16g --unlimited"):
            with self.subTest(flags=flags), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                options(*flags.split())

    def test_failure_classification(self):
        classify = policy.classify
        self.assertEqual(classify(False, False, {}, 137, True), "error")
        self.assertEqual(classify(False, True, {}, 137, True), "oom")
        self.assertEqual(classify(False, False, {"oom_kills": 1}, 0, True), "oom")
        self.assertEqual(classify(True, True, {}, 137, True), "timeout")
        self.assertEqual(classify(False, False, {"disk_low": True}, 1, True), "disk_low")
        self.assertEqual(classify(False, False, {"peak_bytes": 128}, 0, True), "error")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "run"

    def invoke(self, args, entry, inputs=()):
        with redirect_stderr(io.StringIO()):
            return policy.run(args, self.out, inputs, run_stage2._bind_mount_arg, entry, [])

    @patch.object(policy, "docker", return_value=SimpleNamespace(returncode=0, stdout=f"16 {96<<30}"))
    def test_isolated_attempts(self, docker):
        def simulate(args, plan, path, *rest):
            output = path / "output"
            output.mkdir()
            (output / "candidate_work").mkdir()
            self.assertFalse((self.out / "stage2_result.json").exists())
            running = json.loads((self.out / "stage2_resources.json").read_text())
            self.assertEqual(running["status"], "running")
            self.assertEqual(running["active"]["memory_mib"], plan[1])
            first = plan[1] == 32768
            name = "stale" if first else "reference_stage2_result.json"
            (output / name).write_text("{}")
            (output / "stage2_result.json").write_text(str(plan[1]))
            return dict(status="oom" if first else "finished", exit_code=137 if first else 0,
                        peak_mib=90 if first else 70, elapsed_sec=2, final_read=not first,
                        peak_source="memory.peak")
        with patch.object(policy, "attempt", side_effect=simulate) as run:
            self.assertEqual(self.invoke(options(), ""), 0)
            self.assertEqual(run.call_count, 2)
            self.assertEqual((self.out / "stage2_result.json").read_text(), "65536")
            self.assertTrue((self.out / "reference_stage2_result.json").exists())
            self.assertFalse((self.out / "stale").exists())
            report = json.loads((self.out / "stage2_resources.json").read_text())
            self.assertEqual((report["oom_count"], report["peak_mib"], report["total_elapsed_sec"]),
                             (1, 90, 4))
            self.assertEqual(report["peak_quality"], "lower_bound")
            with self.assertRaisesRegex(ValueError, "fresh directory"):
                self.invoke(options(), "")

    @patch.object(policy, "docker", return_value=SimpleNamespace(returncode=0, stdout=f"16 {96<<30}"))
    def test_existing_attempt_log_is_preserved(self, docker):
        self.out.mkdir()
        log = self.out / "stage2-attempt-1.log"
        log.write_text("original")
        with patch.object(policy, "attempt") as run:
            with self.assertRaisesRegex(ValueError, "fresh directory"):
                self.invoke(options(), "")
            run.assert_not_called()
        self.assertEqual(log.read_text(), "original")

    @patch.object(policy, "docker", return_value=SimpleNamespace(returncode=0, stdout=f"16 {96<<30}"))
    def test_disk_and_input_guard(self, docker):
        with self.assertRaisesRegex(ValueError, "disk below reserve"):
            self.invoke(options("--min-free-gib", "999999999"), "")
        task = self.root / "tests"
        task.mkdir()
        (task / "contract.json").write_text('{"task_id": "example"}')

        def change(*args):
            (task / "contract.json").write_text("changed")
            return dict(status="oom", exit_code=137, peak_mib=90, elapsed_sec=2, final_read=False)
        with patch.object(policy, "attempt", side_effect=change) as run:
            with self.assertRaisesRegex(ValueError, "Inputs changed"):
                self.invoke(options(), "", [(task, "/task-input")])
            self.assertEqual(run.call_count, 1)

    @unittest.skipUnless(os.environ.get("BEYONDDRC_TEST_DOCKER") == "1", "requires Docker")
    def test_live_oom_and_non_oom(self):
        cmd = "exec python3 -c 'x = bytearray(160*1024*1024)'"
        for name, entry, flags, expected in (
            ("retry", cmd, ["--retry-memory", "384m"], ["oom", "finished"]),
            ("disabled", cmd, ["--no-oom-retry"], ["oom"]),
            ("unconfirmed", "exit 137", [], ["error"]),
        ):
            with self.subTest(name=name):
                self.out = self.root / name
                code = self.invoke(options("--memory", "96m", "--cpus", "1", *flags), entry)
                report = json.loads((self.out / "stage2_resources.json").read_text())
                self.assertEqual([v["status"] for v in report["attempts"]], expected)
                self.assertEqual(code == 0, expected[-1] == "finished")


if __name__ == "__main__":
    unittest.main()
