"""Generic integration tests for client.runner + go-module project workflow (WI-004)."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from client import project as project_cfg
from client import report as project_report
from client import runner as project_runner
from rattle_server import go_module


def _build_generic_engine(root: Path, *, buggy_nested: bool) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text("module example.test/hostengine\n\ngo 1.22\n", encoding="utf-8")
    (root / "engine").mkdir()
    corrupt_branch = (
        'if action == "nested" {\n\t\tidOut = "int64:9007199254740992"\n\t\ttagsOut = "empty_slice"\n\t}'
        if buggy_nested
        else 'if action == "nested" {\n\t\tidOut = id\n\t\ttagsOut = tags\n\t}'
    )
    (root / "engine/eval.go").write_text(
        f"""package engine

func Eval(action, id, tags string) (string, string) {{
\tidOut, tagsOut := id, tags
\t{corrupt_branch}
\treturn idOut, tagsOut
}}
""",
        encoding="utf-8",
    )


def _write_clean_driver(driver_dir: Path, *, read_expected: bool = False) -> None:
    driver_dir.mkdir(parents=True, exist_ok=True)
    forbidden = '\t_ = "vectors.json"\n' if read_expected else ""
    (driver_dir / "main.go").write_text(
        f"""package main

import (
\t"encoding/json"
\t"os"
\t"example.test/hostengine/engine"
)

type Input struct {{
\tCase   string `json:"case"`
\tAction string `json:"action"`
\tID     string `json:"id"`
\tTags   string `json:"tags"`
}}

type Output struct {{
\tID   string `json:"id"`
\tTags string `json:"tags"`
}}

func main() {{
{forbidden}\tvar inputs []Input
\tif err := json.NewDecoder(os.Stdin).Decode(&inputs); err != nil {{
\t\tpanic(err)
\t}}
\trows := make([][]any, 0, len(inputs))
\tfor _, in := range inputs {{
\t\tidOut, tagsOut := engine.Eval(in.Action, in.ID, in.Tags)
\t\trows = append(rows, []any{{in, Output{{ID: idOut, Tags: tagsOut}}}})
\t}}
\tif err := json.NewEncoder(os.Stdout).Encode(rows); err != nil {{
\t\tpanic(err)
\t}}
}}
""",
        encoding="utf-8",
    )


class ProjectRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.gocache = None
        self.vectors = [
            [
                {"case": "C0", "action": "pass", "id": "int64:9007199254740993", "tags": "nil_slice"},
                {"id": "int64:9007199254740993", "tags": "nil_slice"},
            ],
            [
                {"case": "C1", "action": "model", "id": "int64:9007199254740993", "tags": "nil_slice"},
                {"id": "int64:9007199254740993", "tags": "nil_slice"},
            ],
            [
                {"case": "I01", "action": "nested", "id": "int64:9007199254740993", "tags": "nil_slice"},
                {"id": "int64:9007199254740993", "tags": "nil_slice"},
            ],
        ]
        self.required_scenarios = [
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
        self.case_descriptors = [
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

    def _config(self, *, proof_status="diagnostic_only"):
        return project_cfg.ProjectConfig.from_dict({
            "schema_version": 1,
            "mode": "go-module",
            "module": "example.test/hostengine",
            "entry_package": "cmd/replay",
            "business_packages": ["engine"],
            "mutable_files": ["engine/eval.go"],
            "design": {"proof_status": proof_status},
        })

    def test_distinguishes_clean_and_buggy_nested_read_with_overlay_driver(self):
        driver = self.tmp / "driver"
        _write_clean_driver(driver)

        # Buggy engine: C0/C1 pass, I01 fails on id and tags, scoring stops (killed=[], not_run=[m]).
        buggy = self.tmp / "buggy"
        _build_generic_engine(buggy, buggy_nested=True)
        bug_mutants = [{
            "id": "drop-nested-check",
            "source": "engine/eval.go",
            "old": 'idOut = "int64:9007199254740992"',
            "new": "idOut = id",
            "case": 2,
            "field": "id",
            "assertion": "I01.id",
        }]
        bug_rep = project_runner.run_project_from_config(
            buggy,
            self._config(),
            vectors=self.vectors,
            mutants=bug_mutants,
            required_scenarios=self.required_scenarios,
            case_descriptors=self.case_descriptors,
            entry_driver_dir=driver,
            gocache=str(self.gocache) if self.gocache else None,
        )
        self.assertEqual(bug_rep["run"]["status"], "DIAGNOSTIC_FAIL")
        self.assertEqual(project_report.check_report_invariants(bug_rep), [])
        obs = bug_rep["observations"]
        self.assertFalse(obs["baseline_matched"])
        self.assertEqual(obs["killed"], [])
        self.assertEqual(obs["not_run"], ["drop-nested-check"])
        self.assertIsNone(obs["kill_rate"])
        statuses = {sr["id"]: sr["status"] for sr in obs["scenario_results"]}
        self.assertEqual(statuses, {"C0": "pass", "C1": "pass", "I01": "fail"})
        i01_diffs = {d["field"]: d for d in obs["counterexamples"][0]["field_diffs"]}
        self.assertEqual(i01_diffs["id"]["observed"], "int64:9007199254740992")
        self.assertEqual(i01_diffs["tags"]["observed"], "empty_slice")
        self.assertTrue(bug_rep["source"]["original_repo_unchanged"])
        self.assertFalse((buggy / "cmd").exists())

        # Fixed engine: all 3 scenarios pass, business mutant caught on target field.
        fixed = self.tmp / "fixed"
        _build_generic_engine(fixed, buggy_nested=False)
        fix_mutants = [{
            "id": "corrupt-nested-id",
            "source": "engine/eval.go",
            "old": 'if action == "nested" {\n\t\tidOut = id\n\t\ttagsOut = tags\n\t}',
            "new": 'if action == "nested" {\n\t\tidOut = "int64:9007199254740992"\n\t\ttagsOut = tags\n\t}',
            "case": 2,
            "field": "id",
            "assertion": "I01.id",
        }]
        fix_rep = project_runner.run_project_from_config(
            fixed,
            self._config(),
            vectors=self.vectors,
            mutants=fix_mutants,
            required_scenarios=self.required_scenarios,
            case_descriptors=self.case_descriptors,
            entry_driver_dir=driver,
            gocache=str(self.gocache) if self.gocache else None,
        )
        self.assertEqual(fix_rep["run"]["status"], "DIAGNOSTIC_PASS")
        self.assertEqual(project_report.check_report_invariants(fix_rep), [])
        self.assertEqual(fix_rep["observations"]["killed"], ["corrupt-nested-id"])
        self.assertEqual(fix_rep["observations"]["mutation_witnesses"]["corrupt-nested-id"]["assertion"], "I01.id")
        self.assertTrue(fix_rep["source"]["original_repo_unchanged"])

    def test_rejects_driver_referencing_expected_or_vectors(self):
        bad_driver = self.tmp / "bad-driver"
        _write_clean_driver(bad_driver, read_expected=True)
        fixed = self.tmp / "fixed"
        _build_generic_engine(fixed, buggy_nested=False)
        with self.assertRaises(go_module.ProjectError) as ctx:
            project_runner.run_project_from_config(
                fixed,
                self._config(),
                vectors=self.vectors,
                mutants=[{
                    "id": "m",
                    "source": "engine/eval.go",
                    "old": "return idOut, tagsOut",
                    "new": "return tagsOut, idOut",
                    "case": 0,
                }],
                entry_driver_dir=bad_driver,
                gocache=str(self.gocache) if self.gocache else None,
            )
        self.assertEqual(ctx.exception.reason, "driver_reads_expected")

    def test_opt_in_config_loader_and_missing_config(self):
        fixed = self.tmp / "cfg"
        _build_generic_engine(fixed, buggy_nested=False)
        with self.assertRaises(go_module.ProjectError) as ctx:
            project_cfg.load_project_config(fixed)
        self.assertEqual(ctx.exception.reason, "invalid_config")

        rattle_dir = fixed / ".rattleon"
        rattle_dir.mkdir()
        (rattle_dir / "project.json").write_text(json.dumps({
            "schema_version": 1,
            "mode": "go-module",
            "module": "example.test/hostengine",
            "entry_package": "cmd/replay",
            "business_packages": ["engine"],
            "mutable_files": ["engine/eval.go"],
        }), encoding="utf-8")
        cfg, cfg_dir = project_cfg.load_project_config(fixed)
        self.assertEqual(cfg.mode, "go-module")
        self.assertEqual(cfg_dir, rattle_dir.resolve())

    def test_cli_fail_closed_exit_codes_and_allow_diagnostic_pass(self):
        cases = [
            ("VERIFIED", [], 0),
            ("VERIFIED", ["--allow-diagnostic-pass"], 0),
            ("DIAGNOSTIC_PASS", [], 2),
            ("DIAGNOSTIC_PASS", ["--allow-diagnostic-pass"], 0),
            ("DIAGNOSTIC_FAIL", [], 1),
            ("DIAGNOSTIC_FAIL", ["--allow-diagnostic-pass"], 1),
            ("ERROR", [], 1),
            ("ERROR", ["--allow-diagnostic-pass"], 1),
            ("INVALID_EVIDENCE", [], 1),
            ("INVALID_EVIDENCE", ["--allow-diagnostic-pass"], 1),
            ("UNKNOWN_STATUS", [], 1),
            ("UNKNOWN_STATUS", ["--allow-diagnostic-pass"], 1),
        ]
        cfg = self._config()
        for status, extra_args, expected_code in cases:
            with self.subTest(status=status, extra_args=extra_args):
                fake_report = {"run": {"status": status, "runner_version": project_report.RUNNER_VERSION}}
                stdout = io.StringIO()
                with (
                    mock.patch.object(project_cfg, "load_project_config", return_value=(cfg, self.tmp)),
                    mock.patch.object(project_runner, "run_project_from_config", return_value=fake_report),
                    mock.patch.object(sys, "stdout", stdout),
                ):
                    code = project_runner.main(["--project", str(self.tmp), *extra_args])
                self.assertEqual(code, expected_code)
                emitted = json.loads(stdout.getvalue())
                self.assertEqual(emitted["run"]["status"], status)

    def test_cli_subprocess_diagnostic_pass_exit_codes_preserve_json_status(self):
        fixed = self.tmp / "cli-fixed"
        _build_generic_engine(fixed, buggy_nested=False)
        driver = self.tmp / "cli-driver"
        _write_clean_driver(driver)
        rattle_dir = fixed / ".rattleon"
        rattle_dir.mkdir()
        (rattle_dir / "vectors.json").write_text(json.dumps(self.vectors), encoding="utf-8")
        (rattle_dir / "mutants.json").write_text(json.dumps([{
            "id": "corrupt-nested-id",
            "source": "engine/eval.go",
            "old": 'if action == "nested" {\n\t\tidOut = id\n\t\ttagsOut = tags\n\t}',
            "new": 'if action == "nested" {\n\t\tidOut = "int64:9007199254740992"\n\t\ttagsOut = tags\n\t}',
            "case": 2,
            "field": "id",
            "assertion": "I01.id",
        }]), encoding="utf-8")
        (rattle_dir / "scenarios.json").write_text(
            json.dumps({"required": self.required_scenarios, "cases": self.case_descriptors}),
            encoding="utf-8",
        )
        (rattle_dir / "project.json").write_text(json.dumps({
            "schema_version": 1,
            "mode": "go-module",
            "module": "example.test/hostengine",
            "entry_package": "cmd/replay",
            "business_packages": ["engine"],
            "mutable_files": ["engine/eval.go"],
            "design": {
                "vectors": "vectors.json",
                "scenarios": "scenarios.json",
                "mutants": "mutants.json",
                "proof_status": "diagnostic_only",
            },
            "entry_driver": {"dir": str(driver)},
        }), encoding="utf-8")

        repo_root = Path(__file__).resolve().parents[1]
        gocache = self.tmp / "gocache"
        gocache.mkdir()
        out_default = self.tmp / "report-default.json"
        res_default = subprocess.run(
            [
                sys.executable, "-m", "client.runner",
                "--project", str(fixed),
                "--gocache", str(gocache),
                "--out", str(out_default),
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(res_default.returncode, 2, res_default.stderr)
        rep_default = json.loads(out_default.read_text(encoding="utf-8"))
        self.assertEqual(rep_default["run"]["status"], "DIAGNOSTIC_PASS")
        self.assertEqual(rep_default["run"]["runner_version"], "0.0.2")

        out_allow = self.tmp / "report-allow.json"
        res_allow = subprocess.run(
            [
                sys.executable, "-m", "client.runner",
                "--project", str(fixed),
                "--gocache", str(gocache),
                "--out", str(out_allow),
                "--allow-diagnostic-pass",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=240,
        )
        self.assertEqual(res_allow.returncode, 0, res_allow.stderr)
        rep_allow = json.loads(out_allow.read_text(encoding="utf-8"))
        self.assertEqual(rep_allow["run"]["status"], "DIAGNOSTIC_PASS")
        self.assertEqual(rep_allow["run"]["runner_version"], "0.0.2")

    def test_cli_usage_errors_and_truncated_opt_in_flag_exit_1(self):
        repo_root = Path(__file__).resolve().parents[1]
        bad_invocations = [
            [],
            ["--project", str(self.tmp), "--budget", "not-a-number"],
            ["--project", str(self.tmp), "--allow-diagnostic-pas"],
        ]
        for args in bad_invocations:
            with self.subTest(args=args):
                stderr = io.StringIO()
                with mock.patch.object(sys, "stderr", stderr), self.assertRaises(SystemExit) as ctx:
                    project_runner.main(args)
                self.assertEqual(ctx.exception.code, 1)
                self.assertIn("error:", stderr.getvalue())

                res = subprocess.run(
                    [sys.executable, "-m", "client.runner", *args],
                    cwd=repo_root,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertEqual(res.stdout, "")
                self.assertIn("error:", res.stderr)
