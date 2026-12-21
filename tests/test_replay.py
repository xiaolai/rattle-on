import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from rattle_server import replay


class ReplayTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rows = [[0, 0, 0], [1, 1, 0]]
        self.program = self.root / "policy.py"
        self.program.write_text("print('[[0,0,0],[1,1,0]]')")
        self.mutation = dict(id="flip", old="1,1,0", new="1,0,0", case=1)

    def check(self, *mutants, language="python", bits=True):
        config = dict(language=language, source=self.program.name, mutants=mutants, output_bits=bits)
        (self.root / "adapter.json").write_text(json.dumps(config))
        return replay.run(self.root, self.rows)

    def test_independent_mutations(self):
        other = dict(self.mutation, id="second", new="1,1,1")
        self.assertEqual(self.check(self.mutation, other), ["flip", "second"])

    def test_overlapping_mutation_sites_are_ambiguous(self):
        self.program.write_text("print([[0,0,0],[1,int('aaa' == 'a'*3),0]])")
        with self.assertRaisesRegex(ValueError, "invalid mutation site"):
            self.check(dict(self.mutation, old="aa", new="ba"))

    def test_missing_site_never_executes_a_mutant(self):
        with patch.object(replay, "capture", wraps=replay.capture) as capture:
            with self.assertRaisesRegex(ValueError, "invalid mutation site"):
                self.check(dict(self.mutation, old="absent"))
            self.assertEqual([call.args[-1] for call in capture.call_args_list], ["baseline"])

    def test_output_cap(self):
        self.program.write_text("import os;os.write(1, b'x' * (9 << 20))")
        with self.assertRaisesRegex(ValueError, "output too large"):
            self.check(self.mutation)

    def test_wrong_baseline(self):
        self.program.write_text("print('[[0,1,0],[1,1,0]]')")
        with self.assertRaisesRegex(ValueError, "case 0 expected"):
            self.check(self.mutation)

    def test_invalid_inventory(self):
        for entries in ([], [self.mutation]*2, [dict(self.mutation, id="")]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.check(*entries)

    def test_not_kills(self):
        for change in (dict(case=0), dict(case=True), dict(old="0"),
                       dict(new="2,0,0"), dict(new="1,false,0"),
                       dict(new="1,2,0"), dict(new="1,0"),
                       dict(old=",[1,1,0]", new=""),
                       dict(old="print", new="raise SystemExit(1) #")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.check(dict(self.mutation, **change))

    def test_nested_executable(self):
        self.rows = [[{"id": [True, None]}, {"values": [1, "ok", 2.5]}]]
        self.program = self.root / "runner"
        self.program.write_text("#!/usr/bin/env python3\nimport json,sys\n"
                                "print(json.dumps([[v, {'values':[1,'ok',2.5]}] "
                                "for v in json.load(sys.stdin)]))")
        mutation = dict(id="nested", old="1,'ok'", new="2,'ok'", case=0)
        self.assertEqual(self.check(mutation, language="executable", bits=False), ["nested"])
        for new in ("True,'bad'", "1.0,'bad'", "1", "1,'bad',None", "float('nan'),'bad'"):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.check(dict(mutation, new=new), language="executable", bits=False)

    def test_nested_input_type(self):
        self.rows = [[[True], "ok"]]
        self.program.write_text("print('[[[1], \"ok\"]]')")
        with self.assertRaisesRegex(ValueError, "baseline invalid row"):
            self.check(dict(id="change", old="ok", new="bad", case=0), bits=False)

    def check_audit(self, *mutants, language="python", bits=True, max_counterexamples=16):
        config = dict(language=language, source=self.program.name, mutants=mutants, output_bits=bits)
        (self.root / "adapter.json").write_text(json.dumps(config))
        return replay.audit(self.root, self.rows, max_counterexamples=max_counterexamples)

    def test_audit_clean_and_deterministic_regression_lock(self):
        other = dict(self.mutation, id="second", new="1,1,1")
        report = self.check_audit(self.mutation, other)
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["mismatch_count"], 0)
        self.assertEqual(report["counterexamples"], [])
        self.assertEqual(report["killed"], ["flip", "second"])
        self.assertEqual(report["survived"], [])
        self.assertEqual(report["surviving_witnesses"], {})
        self.assertEqual(report["mutation_witnesses"]["flip"]["total_differences"], 1)
        self.assertEqual(report["regression_lock"]["cases"], [1])
        self.assertEqual(report["regression_lock"]["count"], 1)
        self.assertEqual(len(report["regression_lock"]["regression_vectors_sha256"]), 64)
        self.assertEqual(report["regression_lock"], self.check_audit(self.mutation, other)["regression_lock"])

    def test_audit_baseline_mismatch_collects_bounded_counterexamples(self):
        self.rows = [[i, i & 1] for i in range(20)]
        self.program.write_text(
            "import json, sys\n"
            "xs = json.load(sys.stdin)\n"
            "print(json.dumps([[x, (x & 1) ^ 1] for x in xs]))\n"
        )
        mutant = dict(id="flip0", old="(x & 1) ^ 1", new="x & 1", case=0)
        report = self.check_audit(mutant, max_counterexamples=5)
        self.assertTrue(report["baseline_ran"])
        self.assertFalse(report["baseline_matched"])
        self.assertEqual(report["mismatch_count"], 20)
        self.assertEqual(len(report["counterexamples"]), 5)
        self.assertEqual(report["counterexamples"][0], {"case": 0, "input": 0, "expected": [0, 0], "observed": [0, 1]})
        self.assertEqual(report["regression_lock"]["count"], 20)
        self.assertEqual(report["regression_lock"]["cases"], list(range(20)))

    def test_audit_splits_killed_and_survived_mutants(self):
        surviving = dict(id="noop", old="0,0,0", new="0,1,0", case=1)
        report = self.check_audit(self.mutation, surviving)
        self.assertTrue(report["baseline_ran"])
        self.assertTrue(report["baseline_matched"])
        self.assertEqual(report["killed"], ["flip"])
        self.assertEqual(report["survived"], ["noop"])
        self.assertIn("flip", report["mutation_witnesses"])
        self.assertIn("noop", report["surviving_witnesses"])
        self.assertEqual(report["surviving_witnesses"]["noop"]["case"], 1)
        self.assertEqual(report["surviving_witnesses"]["noop"]["total_differences"], 1)

    def test_audit_baseline_execution_error_is_structured(self):
        self.program.write_text("raise SystemExit(2)")
        report = self.check_audit(self.mutation)
        self.assertFalse(report["baseline_ran"])
        self.assertFalse(report["baseline_matched"])
        self.assertEqual(report["killed"], [])
        self.assertEqual(report["survived"], [])
        self.assertIn("error", report)
        self.assertEqual(report["regression_lock"]["count"], 0)
