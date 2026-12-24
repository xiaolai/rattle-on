"""A passing neighbor must not hide a missing or empty required suite."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from verification.run_tests import REQUIRED
from verification.check import run_suite


EXPECTED = {
    "server": "auth candidate docker go_module identifiers install project_evidence project_runner replay service smoke_worker spool upstream verification",
    "mcp": "bridge http pools",
}


class DiscoveryTests(unittest.TestCase):
    def test_missing_empty_and_skipped_modules(self):
        runner = Path(__file__).resolve().parents[1] / "verification/run_tests.py"
        example = "import unittest\nclass Example(unittest.TestCase):\n    def test_ok(self): pass\n"
        self.assertEqual(REQUIRED, EXPECTED)
        for environment, inventory in EXPECTED.items():
            names = inventory.split()
            with tempfile.TemporaryDirectory() as folder:
                tests = Path(folder) / "tests"
                tests.mkdir()
                for name in names:
                    (tests / f"test_{name}.py").write_text(example)
                def invoke():
                    return subprocess.run([sys.executable, "-B", runner, environment, Path(folder) / "completed"], cwd=folder,
                                          capture_output=True, text=True, timeout=10)
                self.assertEqual(invoke().returncode, 0)
                for name in names:
                    module = tests / f"test_{name}.py"
                    module.unlink()
                    skipped_class = example.replace("    def test_ok", (
                        "    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('unavailable')\n"
                        "    def test_ok"))
                    skipped_method = example.replace("pass", "self.skipTest('unavailable')")
                    expected = example.replace("    def test_ok(self): pass",
                                               "    @unittest.expectedFailure\n    def test_ok(self): self.fail()")
                    other = next(n for n in names if n != name)
                    imported = f"from test_{other} import Example\n"
                    for code in (None, "", imported, skipped_class, skipped_method, expected):
                        with self.subTest(module=name, code=code):
                            if code is not None:
                                module.write_text(code)
                            result = invoke()
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("No passing tests in required modules: " + module.name, result.stderr)
                    module.write_text(example)

    def test_partial_loss_failures_and_early_exit(self):
        # Capture the intentionally failing child suites, but execute them for real.
        invoke = subprocess.run
        capture = patch("verification.check.subprocess.run",
                        side_effect=lambda *args, **kwargs: invoke(*args, capture_output=True, **kwargs))
        capture.start()
        self.addCleanup(capture.stop)
        example = "import unittest\nclass Example(unittest.TestCase):\n    def test_ok(self): pass\n"
        with tempfile.TemporaryDirectory() as folder:
            tests = Path(folder) / "tests"
            tests.mkdir()
            for name in EXPECTED["server"].split():
                (tests / f"test_{name}.py").write_text(example)
            (tests / "test_auth.py").write_text(
                example + "class First(Example):\n    def test_ok(self): pass\nclass Second(First): pass\n")
            run_suite(folder, "server", [sys.executable])
            cases = (
                "def tearDownModule(): raise RuntimeError('after successful tests')",
                "def test_reject(): raise AssertionError",
                "async def test_reject(): raise AssertionError",
                "class First(Example): pass\n@unittest.skip('lost')\nclass Second(Example): pass",
                "class First(Example): pass\nclass Second(Example): pass\n"
                "def load_tests(loader, tests, pattern): return loader.loadTestsFromTestCase(First)",
                "    def test_reject(self): self.fail()",
                "    def test_reject(self): self.skipTest('skipped')",
                "    def test_reject(self): pass\n    test_reject = None",
                "    def test_ok(self): pass",
                "    async def test_reject(self): pass\n    def test_reject(self): pass",
                "class Example(unittest.TestCase):\n    def test_ok(self): pass",
            )
            for extra in cases:
                with self.subTest(extra=extra):
                    (tests / "test_auth.py").write_text(example + extra)
                    with self.assertRaises(subprocess.CalledProcessError):
                        run_suite(folder, "server", [sys.executable])
            (tests / "test_auth.py").write_text(example + "def setUpModule(): raise SystemExit(0)\n")
            with self.assertRaisesRegex(RuntimeError, "exited before completing"):
                run_suite(folder, "server", [sys.executable])

    def test_audit_policy_matches_frozen_vectors_and_rejects_out_of_range(self):
        import json
        from adapters.audit.policy import decide
        vectors = json.loads((Path(__file__).resolve().parents[1] / "verification/audit/vectors.json").read_text())
        self.assertEqual(len(vectors), 64)
        self.assertEqual([[m, *decide(m)] for m in range(64)], vectors)
        for bad in (-1, 64, True, False, "63", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                decide(bad)
