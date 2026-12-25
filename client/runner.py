"""Orchestrate local opt-in go-module project runs and emit versioned reports."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

from . import project as project_cfg
from . import report as project_report
from rattle_server import go_module, replay


def _inspect_git_state(project_dir: Path, expected_sha: str | None, allow_dirty: bool) -> str:
    git_dir = project_dir / ".git"
    if not git_dir.exists():
        if expected_sha is None:
            return "non-git"
        return expected_sha
    sha = subprocess.check_output(["git", "-C", str(project_dir), "rev-parse", "HEAD"], text=True).strip()
    if expected_sha is not None and sha != expected_sha and not sha.startswith(expected_sha):
        raise go_module.ProjectError(
            f"git SHA mismatch: expected {expected_sha}, got {sha}", reason="source_drift"
        )
    if not allow_dirty:
        status = subprocess.check_output(
            ["git", "-C", str(project_dir), "status", "--porcelain", "--untracked-files=all"],
            text=True,
        ).strip()
        if status:
            raise go_module.ProjectError("project working tree has uncommitted changes", reason="source_drift")
    return sha


def _load_json_file(path: Path, label: str) -> Any:
    if not path.is_file() or path.is_symlink():
        raise go_module.ProjectError(f"missing {label}: {path.name}", reason="invalid_config")
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=replay._object)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise go_module.ProjectError(f"invalid {label}: {exc}", reason="invalid_config") from exc


def run_project_from_config(
    project_dir: Path,
    config: project_cfg.ProjectConfig,
    *,
    design_dir: Path | None = None,
    vectors: list[Any] | None = None,
    mutants: list[dict[str, Any]] | None = None,
    required_scenarios: list[dict[str, Any]] | None = None,
    case_descriptors: list[dict[str, Any]] | None = None,
    entry_driver_dir: Path | None = None,
    total_budget: float = go_module.DEFAULT_TOTAL_BUDGET,
    build_timeout: float = go_module.DEFAULT_BUILD_TIMEOUT,
    run_timeout: float = go_module.DEFAULT_RUN_TIMEOUT,
    gomodcache: str | None = None,
    gocache: str | None = None,
    cancelled: Callable[[], bool] | None = None,
    evidence_ref: str | None = None,
) -> dict[str, Any]:
    root = Path(project_dir).resolve(strict=True)
    git_sha = _inspect_git_state(root, config.git_sha, config.allow_dirty)
    base_design = Path(design_dir).resolve(strict=True) if design_dir is not None else root / ".rattleon"

    vec_data = vectors if vectors is not None else _load_json_file(base_design / config.vectors_path, "vectors")
    mut_data = mutants if mutants is not None else _load_json_file(base_design / config.mutants_path, "mutants")
    req_scen = required_scenarios
    case_desc = case_descriptors
    if req_scen is None and config.scenarios_path is not None:
        scen_obj = _load_json_file(base_design / config.scenarios_path, "scenarios")
        if type(scen_obj) is not dict:
            raise go_module.ProjectError("scenarios file must be a JSON object", reason="invalid_config")
        req_scen = scen_obj.get("required")
        case_desc = scen_obj.get("cases")

    driver_dir = entry_driver_dir
    if driver_dir is None and config.entry_driver_dir is not None:
        cand = Path(config.entry_driver_dir)
        driver_dir = cand if cand.is_absolute() else (base_design / cand).resolve(strict=True)

    run_result = go_module.run_project(
        root,
        module=config.module,
        entry_package=config.entry_package,
        business_packages=config.business_packages,
        mutable_files=config.mutable_files,
        vectors=vec_data,
        mutants=mut_data,
        entry_driver_dir=driver_dir,
        build_tags=config.build_tags,
        expected_go_version=config.go_version,
        expected_goos=config.goos,
        expected_goarch=config.goarch,
        output_bits=config.output_bits,
        total_budget=total_budget,
        build_timeout=build_timeout,
        run_timeout=run_timeout,
        gomodcache=gomodcache,
        gocache=gocache,
        cancelled=cancelled,
    )
    report = project_report.build_report(
        run_result,
        git_sha=git_sha,
        vectors=vec_data,
        mutants=mut_data,
        proof_status=config.proof_status,
        required_scenarios=req_scen,
        case_descriptors=case_desc,
        model_sha256=config.model_sha256,
        oracle_sha256=config.oracle_sha256,
        evidence_ref=evidence_ref,
    )
    return report


class _RunnerArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # Reserve exit code 2 strictly for DIAGNOSTIC_PASS; usage errors must fail with exit 1.
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def _exit_code_for_status(status: str, *, allow_diagnostic_pass: bool = False) -> int:
    if status == "VERIFIED":
        return 0
    if status == "DIAGNOSTIC_PASS":
        return 0 if allow_diagnostic_pass else 2
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = _RunnerArgumentParser(
        description="Run an opt-in local go-module Rattle On check.",
        allow_abbrev=False,
    )
    parser.add_argument("--project", required=True, type=Path, help="Path to the Go module root")
    parser.add_argument("--config", type=Path, default=None, help="Path to project.json (default: <project>/.rattleon/project.json)")
    parser.add_argument("--out", type=Path, default=None, help="Optional output path for JSON report")
    parser.add_argument("--gomodcache", default=None, help="Optional GOMODCACHE directory")
    parser.add_argument("--gocache", default=None, help="Optional GOCACHE directory")
    parser.add_argument("--budget", type=float, default=go_module.DEFAULT_TOTAL_BUDGET, help="Total wall-clock budget in seconds")
    parser.add_argument(
        "--allow-diagnostic-pass",
        action="store_true",
        default=False,
        help=(
            "Exit 0 on DIAGNOSTIC_PASS (replay and mutants green, proof_status != 'proved') "
            "while preserving 'status': 'DIAGNOSTIC_PASS' in the JSON report."
        ),
    )
    args = parser.parse_args(argv)

    cfg, cfg_dir = project_cfg.load_project_config(args.project, args.config)
    report = run_project_from_config(
        args.project,
        cfg,
        design_dir=cfg_dir,
        total_budget=args.budget,
        gomodcache=args.gomodcache,
        gocache=args.gocache,
    )
    payload = json.dumps(report, indent=2, sort_keys=False) + "\n"
    if args.out is not None:
        args.out.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    status = report["run"]["status"]
    return _exit_code_for_status(status, allow_diagnostic_pass=args.allow_diagnostic_pass)


if __name__ == "__main__":
    raise SystemExit(main())
