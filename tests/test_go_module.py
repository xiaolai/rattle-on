"""Tests for local single-module, multi-package Go runner (WI-002 / G3)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest

from rattle_server import go_module, replay


def _make_dual_pkg_module(root: Path, *, module: str = "example.test/roundtrip", body: str = "return i + 1") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "go.mod").write_text(f"module {module}\n\ngo 1.22\n", encoding="utf-8")
    (root / "model").mkdir(exist_ok=True)
    (root / "model/selector.go").write_text(
        f"package model\n\nfunc Select(i int) int {{ {body} }}\n",
        encoding="utf-8",
    )
    (root / "main.go").write_text(
        f"""package main

import (
\t"encoding/json"
\t"os"
\t"{module}/model"
)

func main() {{
\tvar xs []int
\tif err := json.NewDecoder(os.Stdin).Decode(&xs); err != nil {{
\t\tpanic(err)
\t}}
\trows := [][]int{{}}
\tfor _, x := range xs {{
\t\trows = append(rows, []int{{x, model.Select(x)}})
\t}}
\tif err := json.NewEncoder(os.Stdout).Encode(rows); err != nil {{
\t\tpanic(err)
\t}}
}}
""",
        encoding="utf-8",
    )
    return root


class GoModuleRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.mod_dir = _make_dual_pkg_module(self.tmp / "proj")
        self.gocache = None
        self.vectors = [[0, 1], [5, 6]]
        self.mutants = [
            {
                "id": "biz-plus-2",
                "source": "model/selector.go",
                "old": "return i + 1",
                "new": "return i + 2",
                "case": 0,
            }
        ]

    def _run(self, **overrides):
        kwargs = dict(
            module="example.test/roundtrip",
            entry_package=".",
            business_packages=["model"],
            mutable_files=["model/selector.go"],
            vectors=self.vectors,
            mutants=self.mutants,
            gocache=str(self.gocache) if self.gocache else None,
        )
        kwargs.update(overrides)
        return go_module.run_project(self.mod_dir, **kwargs)

    def _assert_partition(self, obs: dict, expected_ids: list[str]):
        groups = (obs["killed"], obs["survived"], obs["inconclusive"], obs["not_run"])
        combined = [m for g in groups for m in g]
        self.assertEqual(len(combined), len(set(combined)))
        self.assertEqual(set(combined), set(expected_ids))
        self.assertEqual(obs["registered_count"], len(expected_ids))
        self.assertTrue(set(obs["build_failed"]).issubset(set(obs["inconclusive"])))

    def test_g3_dual_package_pass_kill_and_3x_repeatability_with_cold_warm_timings(self):
        # Also confirm direct go run matches [[0, 1]].
        direct = subprocess.check_output(
            ["go", "run", "-mod=readonly", "."],
            cwd=self.mod_dir,
            input=b"[0]",
            env=go_module._sanitized_go_env(),
        )
        self.assertEqual(json.loads(direct), [[0, 1]])

        fresh_cache = self.tmp / "cold-cache"
        fresh_cache.mkdir()
        results = []
        for idx in range(3):
            res = self._run(gocache=str(fresh_cache))
            results.append(res)
            obs = res["observations"]
            self.assertTrue(obs["baseline_ran"])
            self.assertTrue(obs["baseline_matched"])
            self.assertEqual(obs["killed"], ["biz-plus-2"])
            self.assertEqual(obs["survived"], [])
            self.assertEqual(obs["inconclusive"], [])
            self.assertEqual(obs["not_run"], [])
            self.assertEqual(obs["kill_rate"], 1.0)
            self.assertEqual(obs["mutation_witnesses"]["biz-plus-2"]["observed"], [0, 2])
            self.assertEqual(obs["mutation_witnesses"]["biz-plus-2"]["source"], "model/selector.go")
            self.assertTrue(res["build"]["binary_module_verified"])
            self.assertEqual(res["build"]["binary_module_path"], "example.test/roundtrip")
            self.assertIn("model/selector.go", res["build"]["compiled_files"])
            self.assertTrue(res["original_repo_unchanged"])
            self.assertEqual(res["stray_processes"], 0)
            self._assert_partition(obs, ["biz-plus-2"])
            if idx == 0:
                self.assertFalse(res["cache_hit"])
            else:
                self.assertTrue(res["cache_hit"])
            self.assertGreater(res["timings_ms"]["baseline_build_ms"], 0.0)
            self.assertGreater(res["timings_ms"]["total_wall_ms"], 0.0)

        # Deterministic identity fields match across all 3 runs.
        for other in results[1:]:
            self.assertEqual(other["product_digest"], results[0]["product_digest"])
            self.assertEqual(other["entry_digest"], results[0]["entry_digest"])
            self.assertEqual(other["build"]["compiled_files"], results[0]["build"]["compiled_files"])
            self.assertEqual(other["observations"]["regression_lock"], results[0]["observations"]["regression_lock"])

        # Legacy single-file Go mode remains intact (still rejects cross-package import).
        (self.mod_dir / "adapter.json").write_text(json.dumps({
            "language": "go",
            "source": "main.go",
            "mutants": [{"id": "demo", "old": "model.Select(x)", "new": "model.Select(x)+1", "case": 0}],
        }))
        legacy = replay.audit(self.mod_dir, [[0, 1]])
        self.assertFalse(legacy["baseline_ran"])
        self.assertTrue(legacy["baseline_build_failed"])

    def test_wrapper_only_mutation_rejected(self):
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run(
                mutable_files=["main.go"],
                mutants=[{
                    "id": "wrap",
                    "source": "main.go",
                    "old": "model.Select(x)",
                    "new": "model.Select(x) + 1",
                    "case": 0,
                }],
            )
        self.assertEqual(ctx.exception.reason, "wrapper_mutation")

    def test_wrong_module_rejected(self):
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run(module="example.test/other")
        self.assertEqual(ctx.exception.reason, "wrong_module")

    def test_excluded_build_tag_file_rejected(self):
        (self.mod_dir / "model/extra.go").write_text(
            "//go:build special\n\npackage model\n\nfunc Unused() int { return 9 }\n",
            encoding="utf-8",
        )
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run(
                mutable_files=["model/extra.go"],
                mutants=[{
                    "id": "unbuilt",
                    "source": "model/extra.go",
                    "old": "return 9",
                    "new": "return 10",
                    "case": 0,
                }],
            )
        self.assertEqual(ctx.exception.reason, "file_not_built")

    def test_wrong_toolchain_rejected(self):
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run(expected_go_version="go1.0.0")
        self.assertEqual(ctx.exception.reason, "toolchain_mismatch")

    def test_external_replace_rejected(self):
        (self.mod_dir / "go.mod").write_text(
            "module example.test/roundtrip\n\ngo 1.22\n\n"
            "require example.test/ext v0.1.0\n\n"
            "replace example.test/ext => ../outside-ext\n",
            encoding="utf-8",
        )
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.reason, "external_replace")

    def test_missing_offline_dependency_rejected(self):
        (self.mod_dir / "model/selector.go").write_text(
            'package model\n\nimport "example.test/doesnotexist/pkg"\n\nfunc Select(i int) int { return pkg.Add(i, 1) }\n',
            encoding="utf-8",
        )
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run(
                mutants=[{
                    "id": "biz-plus-2",
                    "source": "model/selector.go",
                    "old": "pkg.Add(i, 1)",
                    "new": "pkg.Add(i, 2)",
                    "case": 0,
                }]
            )
        self.assertEqual(ctx.exception.reason, "missing_dependency")

    def test_go_work_rejected(self):
        (self.mod_dir / "go.work").write_text("go 1.22\n\nuse .\n", encoding="utf-8")
        with self.assertRaises(go_module.ProjectError) as ctx:
            self._run()
        self.assertEqual(ctx.exception.reason, "go_work_disallowed")

    def test_cancel_and_cleanup_leave_zero_stray_processes(self):
        slow_dir = self.tmp / "slow"
        _make_dual_pkg_module(slow_dir, body="return i + 1")
        (slow_dir / "main.go").write_text(
            """package main

import (
\t"encoding/json"
\t"os"
\t"time"
\t"example.test/roundtrip/model"
)

func main() {
\ttime.Sleep(10 * time.Second)
\tvar xs []int
\t_ = json.NewDecoder(os.Stdin).Decode(&xs)
\trows := [][]int{}
\tfor _, x := range xs {
\t\trows = append(rows, []int{x, model.Select(x)})
\t}
\t_ = json.NewEncoder(os.Stdout).Encode(rows)
}
""",
            encoding="utf-8",
        )
        stop = threading.Event()
        timer = threading.Timer(0.8, stop.set)
        timer.start()
        try:
            t0 = time.monotonic()
            with self.assertRaises(go_module.ProjectError) as ctx:
                go_module.run_project(
                    slow_dir,
                    module="example.test/roundtrip",
                    entry_package=".",
                    business_packages=["model"],
                    mutable_files=["model/selector.go"],
                    vectors=self.vectors,
                    mutants=self.mutants,
                    gocache=str(self.gocache) if self.gocache else None,
                    cancelled=stop.is_set,
                )
            elapsed = time.monotonic() - t0
        finally:
            timer.cancel()
        self.assertEqual(ctx.exception.reason, "cancelled")
        self.assertLess(elapsed, 6.0)

    def test_bad_baseline_stops_scoring_and_keeps_not_run(self):
        bad_dir = self.tmp / "bad"
        _make_dual_pkg_module(bad_dir, body="return i + 9")
        res = go_module.run_project(
            bad_dir,
            module="example.test/roundtrip",
            entry_package=".",
            business_packages=["model"],
            mutable_files=["model/selector.go"],
            vectors=self.vectors,
            mutants=[{
                "id": "biz-plus-2",
                "source": "model/selector.go",
                "old": "return i + 9",
                "new": "return i + 2",
                "case": 0,
            }],
            gocache=str(self.gocache) if self.gocache else None,
        )
        obs = res["observations"]
        self.assertTrue(obs["baseline_ran"])
        self.assertFalse(obs["baseline_matched"])
        self.assertEqual(obs["baseline_stage"], "mismatch")
        self.assertEqual(obs["killed"], [])
        self.assertEqual(obs["not_run"], ["biz-plus-2"])
        self.assertIsNone(obs["kill_rate"])
        self._assert_partition(obs, ["biz-plus-2"])
