"""Tests for versioned report evidence binding and required-scenario validation (WI-003)."""
from __future__ import annotations

import copy
import unittest

from client import report as project_report


def _sample_run_result() -> dict:
    return {
        "module": "example.test/mod",
        "entry_package": "cmd/replay",
        "business_packages": ["engine"],
        "mutable_files": ["engine/core.go"],
        "product_files": [{"path": "engine/core.go", "sha256": "1" * 64}, {"path": "go.mod", "sha256": "2" * 64}],
        "product_digest": "a" * 64,
        "entry_files": [{"path": "main.go", "sha256": "3" * 64}],
        "entry_digest": "b" * 64,
        "original_repo_unchanged": True,
        "build": {
            "go_version": "go1.27.4",
            "goos": "darwin",
            "goarch": "arm64",
            "tags": [],
            "cgo_enabled": False,
            "mod_mode": "readonly",
            "gowork": "off",
            "gotoolchain": "local",
            "goproxy": "off",
            "go_mod_sha256": "2" * 64,
            "go_sum_sha256": None,
            "dependencies": [],
            "dependencies_digest": "c" * 64,
            "compiled_files": ["cmd/replay/main.go", "engine/core.go"],
            "loaded_business_packages": ["engine"],
            "binary_module_path": "example.test/mod",
            "binary_module_verified": True,
            "binary_deps": [],
        },
        "observations": {
            "resolved_module": "example.test/mod",
            "resolved_files_match": True,
            "baseline_ran": True,
            "baseline_matched": True,
            "baseline_build_failed": False,
            "baseline_stage": "passed",
            "baseline_reason": None,
            "scoring_stopped": False,
            "cases": 3,
            "mismatch_count": 0,
            "counterexamples": [],
            "baseline_rows": [
                [{"id": "C0"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
                [{"id": "C1"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
                [{"id": "I01"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
            ],
            "registered_mutants": ["m1"],
            "registered_count": 1,
            "kill_rate": 1.0,
            "killed": ["m1"],
            "survived": [],
            "build_failed": [],
            "inconclusive": [],
            "not_run": [],
            "mutation_witnesses": {
                "m1": {
                    "case": 2,
                    "expected": [{"id": "I01"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
                    "observed": [{"id": "I01"}, {"id": "int64:9007199254740992", "tags": "empty_slice"}],
                    "total_differences": 1,
                    "reason": "target_diverged",
                }
            },
            "surviving_witnesses": {},
            "build_failed_witnesses": {},
            "inconclusive_witnesses": {},
            "not_run_witnesses": {},
            "regression_lock": {"cases": [2], "count": 1, "regression_vectors_sha256": "d" * 64},
        },
        "timings_ms": {"total_wall_ms": 12.3},
        "cache_hit": False,
        "stray_processes": 0,
    }


def _sample_scenarios() -> tuple[list[dict], list[dict]]:
    required = [
        {
            "id": "C0",
            "input_type": "raw_message_object",
            "access_action": "passthrough",
            "writes": False,
            "reuses_input": False,
            "compare_fields": ["id", "tags"],
        },
        {
            "id": "C1",
            "input_type": "raw_message_object",
            "access_action": "read_sibling:model",
            "writes": False,
            "reuses_input": False,
            "compare_fields": ["id", "tags"],
        },
        {
            "id": "I01",
            "input_type": "raw_message_object",
            "access_action": "read_nested:extra.ok",
            "writes": False,
            "reuses_input": False,
            "compare_fields": ["id", "tags"],
        },
    ]
    cases = [
        {
            "case": 0,
            "case_id": "C0",
            "input_type": "raw_message_object",
            "access_action": "passthrough",
            "writes": False,
            "reuses_input": False,
            "compared_fields": ["id", "tags"],
        },
        {
            "case": 1,
            "case_id": "C1",
            "input_type": "raw_message_object",
            "access_action": "read_sibling:model",
            "writes": False,
            "reuses_input": False,
            "compared_fields": ["id", "tags"],
        },
        {
            "case": 2,
            "case_id": "I01",
            "input_type": "raw_message_object",
            "access_action": "read_nested:extra.ok",
            "writes": False,
            "reuses_input": False,
            "compared_fields": ["id", "tags"],
        },
    ]
    return required, cases


class ProjectEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.vectors = [
            [{"id": "C0"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
            [{"id": "C1"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
            [{"id": "I01"}, {"id": "int64:9007199254740993", "tags": "nil_slice"}],
        ]
        self.mutants = [{"id": "m1", "source": "engine/core.go", "old": "a", "new": "b", "case": 2}]
        self.required, self.cases = _sample_scenarios()

    def _build(self, run_result=None, *, proof_status="diagnostic_only", cases=None):
        return project_report.build_report(
            run_result or _sample_run_result(),
            git_sha="deadbeef" * 5,
            vectors=self.vectors,
            mutants=self.mutants,
            proof_status=proof_status,
            required_scenarios=self.required,
            case_descriptors=self.cases if cases is None else cases,
        )

    def test_valid_diagnostic_vs_verified_and_deterministic_design_digest(self):
        diag = self._build(proof_status="diagnostic_only")
        self.assertEqual(diag["run"]["status"], "DIAGNOSTIC_PASS")
        self.assertEqual(project_report.check_report_invariants(diag), [])
        self.assertEqual(
            project_report.verify_report_binding(
                diag,
                expected_git_sha="deadbeef" * 5,
                expected_product_digest="a" * 64,
                expected_module="example.test/mod",
                expected_go_version="go1.27.4",
                expected_goos="darwin",
                expected_goarch="arm64",
            ),
            [],
        )

        # Changing wall-clock time / cache_hit must NOT alter design_digest.
        other = _sample_run_result()
        other["timings_ms"]["total_wall_ms"] = 9999.9
        other["cache_hit"] = True
        diag2 = self._build(other, proof_status="diagnostic_only")
        self.assertEqual(diag["design"]["design_digest"], diag2["design"]["design_digest"])
        self.assertNotEqual(diag["run"]["elapsed_ms"], diag2["run"]["elapsed_ms"])

        # Only proof_status='proved' allows VERIFIED.
        proved = self._build(proof_status="proved")
        self.assertEqual(proved["run"]["status"], "VERIFIED")
        self.assertEqual(project_report.check_report_invariants(proved), [])

    def test_rejects_replacing_extra_ok_with_second_model_read_keeping_label_and_count(self):
        spoofed = copy.deepcopy(self.cases)
        spoofed[2]["access_action"] = "read_sibling:model"
        # Still 3 cases, still labeled "I01".
        self.assertEqual(len(spoofed), 3)
        self.assertEqual(spoofed[2]["case_id"], "I01")
        rep = self._build(cases=spoofed)
        self.assertEqual(rep["observations"]["missing_scenarios"], ["I01"])
        self.assertEqual(rep["run"]["status"], "INVALID_EVIDENCE")
        self.assertEqual(rep["run"]["status_reason"], "missing_required_scenarios")
        self.assertTrue(any("access_action mismatch" in e for e in rep["observations"]["scenario_errors"]))

    def test_rejects_duplicate_case_ids(self):
        dup = copy.deepcopy(self.cases)
        dup[1]["case_id"] = "C0"
        rep = self._build(cases=dup)
        self.assertEqual(rep["run"]["status"], "INVALID_EVIDENCE")
        self.assertTrue(any("duplicate case_id" in e for e in rep["observations"]["scenario_errors"]))

    def test_rejects_swapped_file_wrong_module_toolchain_drift_missing_witness_and_stale_report(self):
        rep = self._build(proof_status="proved")
        # Swapped file on same SHA / stale report reused on new source.
        errs = project_report.verify_report_binding(
            rep,
            expected_git_sha="deadbeef" * 5,
            expected_product_digest="f" * 64,
            expected_module="example.test/mod",
            expected_go_version="go1.27.4",
            expected_goos="darwin",
            expected_goarch="arm64",
        )
        self.assertTrue(any("product_digest mismatch" in e for e in errs))

        # Wrong module.
        errs = project_report.verify_report_binding(
            rep,
            expected_git_sha="deadbeef" * 5,
            expected_product_digest="a" * 64,
            expected_module="example.test/wrong",
            expected_go_version="go1.27.4",
            expected_goos="darwin",
            expected_goarch="arm64",
        )
        self.assertTrue(any("module mismatch" in e for e in errs))

        # Toolchain drift.
        errs = project_report.verify_report_binding(
            rep,
            expected_git_sha="deadbeef" * 5,
            expected_product_digest="a" * 64,
            expected_module="example.test/mod",
            expected_go_version="go1.26.0",
            expected_goos="darwin",
            expected_goarch="arm64",
        )
        self.assertTrue(any("go_version drift" in e for e in errs))

        # Missing witness.
        no_w = copy.deepcopy(rep)
        no_w["observations"]["mutation_witnesses"] = {}
        errs = project_report.verify_report_binding(
            no_w,
            expected_git_sha="deadbeef" * 5,
            expected_product_digest="a" * 64,
            expected_module="example.test/mod",
            expected_go_version="go1.27.4",
            expected_goos="darwin",
            expected_goarch="arm64",
        )
        self.assertTrue(any("mutation_witnesses" in e for e in errs))
        self.assertTrue(any("witness_digest" in e for e in errs))

        # Cannot fake VERIFIED with diagnostic_only.
        fake_v = copy.deepcopy(self._build(proof_status="diagnostic_only"))
        fake_v["run"]["status"] = "VERIFIED"
        self.assertTrue(any("proof_status" in e for e in project_report.check_report_invariants(fake_v)))

        # Cannot keep absolute path in compiled_files.
        abs_p = copy.deepcopy(rep)
        abs_p["build"]["compiled_files"].append("/tmp/leak/main.go")
        self.assertTrue(any("non-relative path" in e for e in project_report.check_report_invariants(abs_p)))
