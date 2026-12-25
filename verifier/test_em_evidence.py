"""Check that bounded-memory EM exports retain every AC and operating record."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "runtime"))
from beyonddrc_stage2.native_current_capture import _write_binary_plot
from beyonddrc_stage2.native_current_envelope import PackedACDiagnostic, collect
from beyonddrc_stage2.runtime_helpers import write_json


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.op, self.ac, self.bias = (self.root / n for n in ("op.raw", "ac.raw", "bias.raw"))
        self.write_raw(self.op, 1)
        self.write_raw(self.bias, 2)
        self.write_raw(self.ac, 2, ac=True)
        self.capture = {
            "full_native_schedule_passed": True,
            "decks": [{
                "directory": str(self.root),
                "current_instrumentation": {
                    "captures": [str(self.op)], "ac_captures": [str(self.ac)],
                    "ac_bias_captures": {str(self.ac): str(self.bias)},
                    "sensors": [{"source": "vprobe", "port": "out", "dut_instance": "x1"}],
                },
            }],
        }
        self.source = self.root / "original-deck.spi"
        self.source.write_text("Fixture\nV1 out 0 AC 1\n.end\n")

    @staticmethod
    def write_raw(path, plots, ac=False):
        with path.open("wb") as stream:
            for i in range(plots):
                vectors = ({"frequency": [1e-3, 1.0, 1e9],
                            "vprobe#branch": [3-4j, complex(i, 1e-9), 0j]}
                           if ac else {"v(out)": [1.8], "vprobe#branch": [-1e-4 * (i+1)]})
                _write_binary_plot(stream, {"name": "AC Analysis" if ac else "Operating Point",
                                            "complex": ac, "point_count": 3 if ac else 1,
                                            "vectors": vectors})

    def test_preserve_both_kinds_of_ac_evidence(self):
        for physical in (False, True):
            if physical:
                self.source.write_text("Fixture\n* ALB_PHYSICAL_AC_PEAK: V1\nV1 out 0 AC 1\n.end\n")
            expected = collect(self.capture, max_workers=1)
            key = ("physical_amplitude_ac_diagnostic" if physical
                   else "transfer_function_unit_ac_diagnostic")
            self.assertEqual(len(expected[key]), 6)
            for workers in (1, 3):
                with self.subTest(physical=physical, workers=workers):
                    actual = collect(self.capture, max_workers=workers, pack_ac=True)
                    self.assertEqual(expected["max_abs_current_a"], actual["max_abs_current_a"])
                    self.assertTrue(all(isinstance(v, PackedACDiagnostic) for v in actual[key].values()))
                    out = self.root / "evidence.json"
                    write_json(out, actual, overwrite=True, stream_default=PackedACDiagnostic.decode)
                    self.assertEqual(out.read_bytes(), (json.dumps(expected, indent=2, allow_nan=False)
                                                        + "\n").encode())

    def test_bias_plot_count_is_exact(self):
        for count in (1, 3):
            self.write_raw(self.bias, count)
            with self.assertRaisesRegex(ValueError, "AC/bias plot count mismatch"):
                collect(self.capture, pack_ac=True)

    def test_truncated_or_empty_capture_rejected(self):
        self.ac.write_bytes(self.ac.read_bytes()[:-1])
        with self.assertRaisesRegex(ValueError, "Truncated"):
            collect(self.capture, pack_ac=True)
        self.ac.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "No real"):
            collect(self.capture, pack_ac=True)

    def test_atomic_export_and_strict_numbers(self):
        with self.assertRaises(ValueError):
            PackedACDiagnostic({"bad": float("nan")})
        target = self.root / "currents.json"
        target.write_text("previous")
        record = PackedACDiagnostic({"v": [-0.0, 1.0e-99, "µA"]})
        for bad in (object(), float("inf")):
            with self.assertRaises((ValueError, TypeError)):
                write_json(target, [record, bad], overwrite=True, stream_default=PackedACDiagnostic.decode)
            self.assertEqual(target.read_text(), "previous")
            self.assertFalse(list(self.root.glob("*.tmp")))


if __name__ == "__main__":
    unittest.main()
