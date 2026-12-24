"""Load and validate opt-in .rattleon/project.json configuration for go-module mode."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from rattle_server import go_module, replay

SCHEMA_VERSION = 1
SUPPORTED_MODE = "go-module"
ALLOWED_PROOF_STATUSES = {"proved", "diagnostic_only", "proof_pending", "unverified"}
_TOP_KEYS = {
    "schema_version",
    "mode",
    "module",
    "entry_package",
    "business_packages",
    "mutable_files",
    "build",
    "design",
    "source",
    "entry_driver",
    "output_bits",
}
_BUILD_KEYS = {"go_version", "goos", "goarch", "tags", "cgo_enabled"}
_DESIGN_KEYS = {"vectors", "scenarios", "mutants", "proof_status", "model_sha256", "oracle_sha256"}
_SOURCE_KEYS = {"git_sha", "allow_dirty"}
_DRIVER_KEYS = {"dir"}


@dataclass(frozen=True)
class ProjectConfig:
    schema_version: int
    mode: str
    module: str
    entry_package: str
    business_packages: list[str]
    mutable_files: list[str]
    go_version: str | None = None
    goos: str | None = None
    goarch: str | None = None
    build_tags: list[str] = field(default_factory=list)
    cgo_enabled: bool = False
    vectors_path: str = "vectors.json"
    scenarios_path: str | None = None
    mutants_path: str = "mutants.json"
    proof_status: str = "diagnostic_only"
    model_sha256: str | None = None
    oracle_sha256: str | None = None
    git_sha: str | None = None
    allow_dirty: bool = False
    entry_driver_dir: str | None = None
    output_bits: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ProjectConfig":
        if type(raw) is not dict:
            raise go_module.ProjectError("project config must be a JSON object", reason="invalid_config")
        extra = set(raw) - _TOP_KEYS
        if extra:
            raise go_module.ProjectError(
                f"unsupported project config key(s): {', '.join(sorted(extra))}", reason="invalid_config"
            )
        schema_version = raw.get("schema_version")
        if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
            raise go_module.ProjectError(
                f"unsupported schema_version: {schema_version!r} (expected {SCHEMA_VERSION})",
                reason="invalid_config",
            )
        mode = raw.get("mode")
        if mode != SUPPORTED_MODE:
            raise go_module.ProjectError(
                f"unsupported project mode: {mode!r} (expected {SUPPORTED_MODE!r})",
                reason="invalid_config",
            )
        module = raw.get("module")
        if type(module) is not str or not module.strip():
            raise go_module.ProjectError("missing or invalid module name", reason="invalid_config")
        entry_package = go_module._rel_posix(raw.get("entry_package"), allow_dot=True, label="entry_package")
        biz_raw = raw.get("business_packages")
        if not isinstance(biz_raw, list) or not biz_raw:
            raise go_module.ProjectError("business_packages must be a non-empty list", reason="invalid_config")
        business_packages = [
            go_module._rel_posix(p, allow_dot=True, label="business_package") for p in biz_raw
        ]
        mut_raw = raw.get("mutable_files")
        if not isinstance(mut_raw, list) or not mut_raw:
            raise go_module.ProjectError("mutable_files must be a non-empty list", reason="invalid_config")
        mutable_files = [go_module._rel_posix(p, label="mutable_file") for p in mut_raw]
        for mf in mutable_files:
            if go_module._is_in_package(mf, entry_package):
                raise go_module.ProjectError(
                    f"mutable_file {mf} cannot reside in entry_package {entry_package}",
                    reason="wrapper_mutation",
                )
            if not any(go_module._is_in_package(mf, bp) for bp in business_packages):
                raise go_module.ProjectError(
                    f"mutable_file {mf} is outside business_packages", reason="invalid_config"
                )
            if mf.endswith("_test.go"):
                raise go_module.ProjectError(f"mutable_file {mf} cannot be a test file", reason="invalid_config")

        build = raw.get("build", {})
        if type(build) is not dict or set(build) - _BUILD_KEYS:
            raise go_module.ProjectError("invalid build section", reason="invalid_config")
        if build.get("cgo_enabled", False) is not False:
            raise go_module.ProjectError("cgo_enabled=true is not supported in go-module mode", reason="cgo_unsupported")
        go_version = build.get("go_version")
        if go_version is not None and (type(go_version) is not str or not go_version.strip()):
            raise go_module.ProjectError("invalid build.go_version", reason="invalid_config")
        goos = build.get("goos")
        if goos is not None and (type(goos) is not str or not goos.strip()):
            raise go_module.ProjectError("invalid build.goos", reason="invalid_config")
        goarch = build.get("goarch")
        if goarch is not None and (type(goarch) is not str or not goarch.strip()):
            raise go_module.ProjectError("invalid build.goarch", reason="invalid_config")
        tags = build.get("tags", [])
        if not isinstance(tags, list) or not all(type(t) is str and go_module._GO_TAG_RE.fullmatch(t) for t in tags):
            raise go_module.ProjectError("invalid build.tags", reason="invalid_config")

        design = raw.get("design", {})
        if type(design) is not dict or set(design) - _DESIGN_KEYS:
            raise go_module.ProjectError("invalid design section", reason="invalid_config")
        vectors_path = go_module._rel_posix(design.get("vectors", "vectors.json"), label="design.vectors")
        scenarios_raw = design.get("scenarios")
        scenarios_path = (
            go_module._rel_posix(scenarios_raw, label="design.scenarios")
            if scenarios_raw is not None
            else None
        )
        mutants_path = go_module._rel_posix(design.get("mutants", "mutants.json"), label="design.mutants")
        proof_status = design.get("proof_status", "diagnostic_only")
        if proof_status not in ALLOWED_PROOF_STATUSES:
            raise go_module.ProjectError(f"invalid design.proof_status: {proof_status!r}", reason="invalid_config")
        model_sha256 = design.get("model_sha256")
        oracle_sha256 = design.get("oracle_sha256")

        source = raw.get("source", {})
        if type(source) is not dict or set(source) - _SOURCE_KEYS:
            raise go_module.ProjectError("invalid source section", reason="invalid_config")
        git_sha = source.get("git_sha")
        if git_sha is not None and (type(git_sha) is not str or not git_sha.strip()):
            raise go_module.ProjectError("invalid source.git_sha", reason="invalid_config")
        allow_dirty = source.get("allow_dirty", False)
        if type(allow_dirty) is not bool:
            raise go_module.ProjectError("invalid source.allow_dirty", reason="invalid_config")

        driver = raw.get("entry_driver", {})
        if type(driver) is not dict or set(driver) - _DRIVER_KEYS:
            raise go_module.ProjectError("invalid entry_driver section", reason="invalid_config")
        entry_driver_dir = driver.get("dir")
        if entry_driver_dir is not None and (type(entry_driver_dir) is not str or not entry_driver_dir.strip()):
            raise go_module.ProjectError("invalid entry_driver.dir", reason="invalid_config")

        output_bits = raw.get("output_bits", False)
        if type(output_bits) is not bool:
            raise go_module.ProjectError("invalid output_bits", reason="invalid_config")

        return cls(
            schema_version=schema_version,
            mode=mode,
            module=module,
            entry_package=entry_package,
            business_packages=business_packages,
            mutable_files=mutable_files,
            go_version=go_version,
            goos=goos,
            goarch=goarch,
            build_tags=list(tags),
            cgo_enabled=False,
            vectors_path=vectors_path,
            scenarios_path=scenarios_path,
            mutants_path=mutants_path,
            proof_status=proof_status,
            model_sha256=model_sha256,
            oracle_sha256=oracle_sha256,
            git_sha=git_sha,
            allow_dirty=allow_dirty,
            entry_driver_dir=entry_driver_dir,
            output_bits=output_bits,
        )


def load_project_config(project_dir: Path, config_path: Path | None = None) -> tuple[ProjectConfig, Path]:
    path = Path(config_path) if config_path is not None else Path(project_dir) / ".rattleon" / "project.json"
    if not path.is_file() or path.is_symlink():
        raise go_module.ProjectError(
            f"missing go-module config: {path.name} (opt-in mode requires .rattleon/project.json)",
            reason="invalid_config",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=replay._object)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise go_module.ProjectError(f"invalid project config JSON: {exc}", reason="invalid_config") from exc
    return ProjectConfig.from_dict(raw), path.resolve(strict=True).parent
