"""Self-tests for the verification harness. No real engine or shared output path."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "diagnostics"))
from stability import read, run, task, verify
from stability_worker import BASELINE, validate_ids


class StabilityRunnerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def launch(self, case):
        return run({"probe": task("selfcheck", case=case, timeout=1 if case == "timeout" else 20)},
                   "selfcheck", self.root)

    def test_baseline_missing_duplicate_and_extra(self):
        baseline = BASELINE.read_text(encoding="utf-8").splitlines()
        self.assertEqual(validate_ids(baseline + ["test_extra.C.test_case"], True), 1)
        with self.assertRaisesRegex(ValueError, "Missing"):
            validate_ids(baseline[:-1], True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            validate_ids(baseline + baseline[:1], True)

    def test_failure_interruption_timeout_and_missing_evidence_fail_closed(self):
        for case, expected in (("failure", "failed"), ("interrupt", "failed"),
                               ("timeout", "timeout"), ("missing", "failed")):
            with self.subTest(case=case):
                folder, passed = self.launch(case)
                self.assertFalse(passed)
                self.assertEqual(read(folder / "probe/status.json")["state"], expected)
                with self.assertRaises(ValueError):
                    verify(folder)

    def test_concurrent_runs_and_later_verification(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(self.launch, ["success", "success"]))
        self.assertTrue(all(ok for _, ok in runs))
        first, second = [path for path, _ in runs]
        self.assertNotEqual(first, second)
        self.assertEqual(verify(first), 1)
        self.assertEqual(verify(second), 1)
        (first / "probe/console.log").unlink()
        with self.assertRaisesRegex(ValueError, "evidence"):
            verify(first)
        self.assertEqual(verify(second), 1)


if __name__ == "__main__":
    unittest.main()
