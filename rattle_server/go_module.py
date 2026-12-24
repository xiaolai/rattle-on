"""Local single-module, multi-package Go runner for opt-in project mode."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Any, Callable

from . import replay

DEFAULT_TOTAL_BUDGET = 1200
DEFAULT_BUILD_TIMEOUT = replay._DEFAULT_BUILD_TIMEOUT
DEFAULT_RUN_TIMEOUT = replay._DEFAULT_RUN_TIMEOUT
MAX_OUTPUT_BYTES = 8 << 20
_STDERR_TAIL_LIMIT = replay._STDERR_TAIL_LIMIT
_GO_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_DRIVER_FORBIDDEN_PATTERNS = (
    re.compile(r"""["'][^"']*vectors\.json["']"""),
    re.compile(r"""["'][^"']*proof_receipt\.json["']"""),
    re.compile(r"""["'][^"']*oracle\.py["']"""),
    re.compile(r"""["']expected(?:_output|_rows|_values)?["']"""),
)
_GO_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


class ProjectError(ValueError):
    """Structured error carrying a machine-readable failure reason."""

    def __init__(self, message: str, *, reason: str = "invalid_config"):
        super().__init__(message)
        self.reason = reason


def _rel_posix(raw: Any, *, allow_dot: bool = False, label: str = "path") -> str:
    if type(raw) is not str or not raw or "\x00" in raw or "\\" in raw:
        raise ProjectError(f"invalid {label}", reason="invalid_config")
    cleaned = raw
    if allow_dot and cleaned == ".":
        return "."
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/") or _DRIVE_RE.match(cleaned):
        raise ProjectError(f"{label} escapes project root", reason="invalid_config")
    parts = [p for p in cleaned.split("/") if p != ""]
    if not parts or any(p in (".", "..") for p in parts):
        raise ProjectError(f"invalid {label}", reason="invalid_config")
    return PurePosixPath(*parts).as_posix()


def _pkg_spec(rel_dir: str) -> str:
    return "." if rel_dir == "." else f"./{rel_dir}"


def _is_in_package(rel_file: str, pkg_dir: str) -> bool:
    file_parent = PurePosixPath(rel_file).parent.as_posix()
    return file_parent == pkg_dir


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hash_tree_files(root: Path, *, exclude_dirs: set[str] | None = None, only_prefix: str | None = None) -> tuple[list[dict[str, str]], str]:
    skip = exclude_dirs or set()
    entries: list[dict[str, str]] = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if any(part in skip for part in rel.parts):
            continue
        if path.is_symlink():
            raise ProjectError(f"unexpected symlink: {rel.as_posix()}", reason="invalid_config")
        if not path.is_file():
            continue
        rel_str = rel.as_posix()
        if only_prefix is not None and not (rel_str == only_prefix or rel_str.startswith(only_prefix + "/")):
            continue
        entries.append({"path": rel_str, "sha256": _sha256_bytes(path.read_bytes())})
    digest = _sha256_bytes(json.dumps([[e["path"], e["sha256"]] for e in entries], separators=(",", ":")).encode())
    return entries, digest


def _sanitized_go_env(
    *,
    goos: str | None = None,
    goarch: str | None = None,
    gomodcache: str | None = None,
    gocache: str | None = None,
) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "HOME", "TMPDIR", "GOPATH", "GOMODCACHE", "GOCACHE", "USER", "LOGNAME"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["GOWORK"] = "off"
    env["GOTOOLCHAIN"] = "local"
    env["GOPROXY"] = "off"
    env["GOSUMDB"] = "off"
    env["CGO_ENABLED"] = "0"
    if goos is not None:
        env["GOOS"] = goos
    if goarch is not None:
        env["GOARCH"] = goarch
    if gomodcache is not None:
        env["GOMODCACHE"] = gomodcache
    if gocache is not None:
        env["GOCACHE"] = gocache
    return env


def _is_cancelled(cancelled: Callable[[], bool] | None) -> bool:
    return bool(cancelled is not None and cancelled())


def _remaining(deadline: float, limit: float, label: str) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError(f"{label} exceeded total budget")
    return min(limit, left)


def _capture_cancellable(
    argv: list[str],
    cwd: Path,
    payload: bytes,
    label: str,
    *,
    env: dict[str, str],
    capture_stderr: bool = True,
    timeout: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> tuple[bytes, bytes]:
    deadline = time.monotonic() + timeout
    out_buf = bytearray()
    err_buf = bytearray()
    with tempfile.TemporaryFile() as src, selectors.DefaultSelector() as selector:
        src.write(payload)
        src.seek(0)
        with subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=src,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture_stderr else None,
            start_new_session=True,
        ) as proc:
            if spawned_pgids is not None:
                spawned_pgids.add(proc.pid)
            try:
                selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
                if capture_stderr and proc.stderr is not None:
                    selector.register(proc.stderr, selectors.EVENT_READ, data="stderr")
                while selector.get_map():
                    if _is_cancelled(cancelled):
                        raise ProjectError(f"{label} cancelled", reason="cancelled")
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(f"{label} timed out")
                    events = selector.select(min(left, 0.1))
                    for key, _ in events:
                        block = os.read(key.fd, 65536)
                        if not block:
                            selector.unregister(key.fileobj)
                            continue
                        if key.data == "stdout":
                            if len(out_buf) + len(block) > MAX_OUTPUT_BYTES:
                                raise ValueError(f"{label} output too large")
                            out_buf.extend(block)
                        else:
                            err_buf.extend(block)
                            if len(err_buf) > _STDERR_TAIL_LIMIT:
                                del err_buf[:-_STDERR_TAIL_LIMIT]
                if _is_cancelled(cancelled):
                    raise ProjectError(f"{label} cancelled", reason="cancelled")
                rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                if rc != 0:
                    detail = bytes(err_buf).decode(errors="replace").strip()
                    msg = f"{label} exited {rc}" + (f": {detail}" if detail else "")
                    raise replay._ProcessError(msg, stdout=bytes(out_buf), stderr=bytes(err_buf))
                return bytes(out_buf), bytes(err_buf)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(f"{label} timed out") from exc
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass


def _count_live_pgids(pgids: set[int]) -> int:
    alive = 0
    for pgid in pgids:
        try:
            os.killpg(pgid, 0)
            alive += 1
        except ProcessLookupError:
            continue
        except PermissionError:
            alive += 1
    return alive


def _run_go_cmd(
    argv: list[str],
    cwd: Path,
    label: str,
    *,
    env: dict[str, str],
    deadline: float,
    limit: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> tuple[bytes, bytes]:
    timeout = _remaining(deadline, limit, label)
    try:
        return _capture_cancellable(
            argv,
            cwd,
            b"",
            label,
            env=env,
            capture_stderr=True,
            timeout=timeout,
            cancelled=cancelled,
            spawned_pgids=spawned_pgids,
        )
    except ProjectError:
        raise
    except TimeoutError as exc:
        raise replay.BuildError(f"{label} timed out: {exc}") from exc
    except replay._ProcessError as exc:
        detail = exc.stderr.decode(errors="replace").strip()
        lower = detail.lower()
        if "gotoolchain=local" in lower:
            raise ProjectError(f"{label} toolchain mismatch: {detail}", reason="toolchain_mismatch") from exc
        if any(
            token in lower
            for token in (
                "goproxy=off",
                "module lookup disabled",
                "cannot find module providing package",
                "missing go.sum entry",
                "updates to go.mod needed",
                "unknown revision",
            )
        ):
            raise ProjectError(f"{label} missing offline dependency: {detail}", reason="missing_dependency") from exc
        raise replay.BuildError(f"{label} failed: {exc}") from exc
    except OSError as exc:
        raise replay.BuildError(f"{label} toolchain error: {exc}") from exc


def probe_toolchain(
    env: dict[str, str],
    *,
    expected_version: str | None = None,
    expected_goos: str | None = None,
    expected_goarch: str | None = None,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> dict[str, str]:
    eff_deadline = deadline if deadline is not None else time.monotonic() + DEFAULT_BUILD_TIMEOUT
    try:
        out, _ = _run_go_cmd(
            ["go", "env", "-json", "GOVERSION", "GOOS", "GOARCH"],
            Path(tempfile.gettempdir()),
            "go env",
            env=env,
            deadline=eff_deadline,
            limit=30,
            cancelled=cancelled,
            spawned_pgids=spawned_pgids,
        )
    except replay.BuildError as exc:
        raise ProjectError(f"go toolchain probe failed: {exc}", reason="toolchain_mismatch") from exc
    try:
        info = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProjectError(f"invalid go env output: {exc}", reason="toolchain_mismatch") from exc
    go_version = str(info.get("GOVERSION", "")).strip()
    goos = str(info.get("GOOS", "")).strip()
    goarch = str(info.get("GOARCH", "")).strip()
    if not go_version:
        raise ProjectError("empty GOVERSION from go toolchain", reason="toolchain_mismatch")
    if expected_version is not None and go_version != expected_version:
        raise ProjectError(
            f"go version mismatch: expected {expected_version}, got {go_version}",
            reason="toolchain_mismatch",
        )
    if expected_goos is not None and goos != expected_goos:
        raise ProjectError(
            f"GOOS mismatch: expected {expected_goos}, got {goos}",
            reason="toolchain_mismatch",
        )
    if expected_goarch is not None and goarch != expected_goarch:
        raise ProjectError(
            f"GOARCH mismatch: expected {expected_goarch}, got {goarch}",
            reason="toolchain_mismatch",
        )
    return {"go_version": go_version, "goos": goos, "goarch": goarch}


def _check_driver_isolation(entry_dir: Path) -> None:
    if not entry_dir.is_dir():
        return
    for path in sorted(entry_dir.glob("*.go")):
        if path.name.endswith("_test.go"):
            continue
        raw = path.read_text(encoding="utf-8")
        stripped = _GO_COMMENT_RE.sub("", raw)
        for pattern in _DRIVER_FORBIDDEN_PATTERNS:
            match = pattern.search(stripped)
            if match:
                raise ProjectError(
                    f"entry driver {path.name} references disallowed expected/design token: {match.group(0)}",
                    reason="driver_reads_expected",
                )


def _validate_go_mod(
    copy_root: Path,
    expected_module: str,
    *,
    env: dict[str, str],
    deadline: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> dict[str, Any]:
    if (copy_root / "go.work").exists() or (copy_root / "go.work.sum").exists():
        raise ProjectError("go.work workspaces are not supported in go-module mode", reason="go_work_disallowed")
    go_mod = copy_root / "go.mod"
    if not go_mod.is_file() or go_mod.is_symlink():
        raise ProjectError("missing go.mod", reason="invalid_config")
    out, _ = _run_go_cmd(
        ["go", "mod", "edit", "-json"],
        copy_root,
        "go mod edit -json",
        env=env,
        deadline=deadline,
        limit=30,
        cancelled=cancelled,
        spawned_pgids=spawned_pgids,
    )
    try:
        mod_json = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProjectError(f"invalid go.mod JSON: {exc}", reason="invalid_config") from exc
    module_info = mod_json.get("Module") or {}
    actual_module = module_info.get("Path")
    if actual_module != expected_module:
        raise ProjectError(
            f"module mismatch: expected {expected_module}, got {actual_module!r}",
            reason="wrong_module",
        )
    replaces = mod_json.get("Replace") or []
    for rep in replaces:
        new_spec = (rep or {}).get("New") or {}
        new_path = str(new_spec.get("Path") or "")
        new_version = str(new_spec.get("Version") or "")
        if (
            not new_version
            or new_path.startswith(("/", "./", "../"))
            or new_path in (".", "..")
            or _DRIVE_RE.match(new_path)
        ):
            raise ProjectError(
                f"external or local replace directive unsupported: {new_path!r}",
                reason="external_replace",
            )
    go_sum = copy_root / "go.sum"
    return {
        "module": actual_module,
        "go_mod_sha256": _sha256_bytes(go_mod.read_bytes()),
        "go_sum_sha256": _sha256_bytes(go_sum.read_bytes()) if go_sum.is_file() else None,
        "mod_json": mod_json,
    }


def _parse_json_stream(raw: bytes) -> list[dict[str, Any]]:
    text = raw.decode("utf-8")
    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    items: list[dict[str, Any]] = []
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        obj, end = decoder.raw_decode(text, idx)
        if not isinstance(obj, dict):
            raise ProjectError("unexpected non-object record from go list", reason="invalid_package")
        items.append(obj)
        idx = end
    return items


def _resolve_deps(
    copy_root: Path,
    expected_module: str,
    entry_pkg: str,
    business_pkgs: list[str],
    build_tags: list[str],
    *,
    env: dict[str, str],
    deadline: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> dict[str, Any]:
    argv = ["go", "list", "-mod=readonly", "-deps", "-json"]
    if build_tags:
        argv.extend(["-tags", ",".join(build_tags)])
    argv.append(_pkg_spec(entry_pkg))
    out, _ = _run_go_cmd(
        argv,
        copy_root,
        "go list -deps -json",
        env=env,
        deadline=deadline,
        limit=DEFAULT_BUILD_TIMEOUT,
        cancelled=cancelled,
        spawned_pgids=spawned_pgids,
    )
    pkgs = _parse_json_stream(out)
    resolved_root = copy_root.resolve(strict=True)
    entry_import = expected_module if entry_pkg == "." else f"{expected_module}/{entry_pkg}"
    compiled_files: set[str] = set()
    loaded_business: set[str] = set()
    deps_map: dict[str, dict[str, Any]] = {}
    entry_found = False

    for pkg in pkgs:
        if pkg.get("Error"):
            raise ProjectError(f"go list error for {pkg.get('ImportPath')}: {pkg['Error']}", reason="missing_dependency")
        if pkg.get("Standard"):
            continue
        import_path = str(pkg.get("ImportPath") or "")
        pkg_dir_raw = pkg.get("Dir")
        mod = pkg.get("Module") or {}
        mod_path = str(mod.get("Path") or "")
        mod_replace = mod.get("Replace")
        if mod_replace:
            rep_path = str(mod_replace.get("Path") or "")
            rep_ver = str(mod_replace.get("Version") or "")
            if not rep_ver or rep_path.startswith(("/", "./", "../")) or _DRIVE_RE.match(rep_path):
                raise ProjectError(
                    f"external replace detected for dependency {mod_path}: {rep_path!r}",
                    reason="external_replace",
                )
        if not pkg_dir_raw:
            raise ProjectError(f"missing Dir for package {import_path}", reason="missing_dependency")
        pkg_dir = Path(pkg_dir_raw).resolve()

        if mod_path == expected_module:
            if not pkg_dir.is_relative_to(resolved_root):
                raise ProjectError(
                    f"module package {import_path} resolved outside temp copy",
                    reason="wrong_module",
                )
            rel_dir = pkg_dir.relative_to(resolved_root).as_posix()
            if rel_dir in business_pkgs:
                loaded_business.add(rel_dir)
            for field in ("GoFiles", "CgoFiles", "SFiles"):
                for fname in pkg.get(field) or []:
                    compiled_files.add((pkg_dir / fname).relative_to(resolved_root).as_posix())
            if import_path == entry_import or rel_dir == entry_pkg:
                if pkg.get("Name") != "main":
                    raise ProjectError(
                        f"entry package {entry_pkg} must be package main, got {pkg.get('Name')!r}",
                        reason="invalid_package",
                    )
                entry_found = True
        else:
            if not mod_path:
                raise ProjectError(
                    f"package {import_path} has no resolved module (expected inside {expected_module})",
                    reason="wrong_module",
                )
            deps_map[mod_path] = {
                "path": mod_path,
                "version": str(mod.get("Version") or ""),
            }

    if not entry_found:
        raise ProjectError(f"entry package {entry_pkg} not found under module {expected_module}", reason="invalid_package")
    missing_business = [p for p in business_pkgs if p not in loaded_business]
    if missing_business:
        raise ProjectError(
            f"business package(s) not compiled by entry {entry_pkg}: {', '.join(missing_business)}",
            reason="file_not_built",
        )
    dependencies = sorted(deps_map.values(), key=lambda d: (d["path"], d["version"]))
    deps_digest = _sha256_bytes(json.dumps(dependencies, sort_keys=True, separators=(",", ":")).encode())
    return {
        "compiled_files": sorted(compiled_files),
        "dependencies": dependencies,
        "dependencies_digest": deps_digest,
        "loaded_business_packages": sorted(loaded_business),
    }


def _parse_go_version_m(output: str) -> dict[str, Any]:
    lines = output.splitlines()
    go_version = ""
    pkg_path = ""
    mod_path = ""
    mod_version = ""
    deps: list[dict[str, str]] = []
    build_settings: dict[str, str] = {}
    if lines:
        parts = lines[0].split(": ")
        if len(parts) >= 2:
            go_version = parts[-1].strip()
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) < 3 or fields[0] != "":
            continue
        kind = fields[1]
        if kind == "path":
            pkg_path = fields[2]
        elif kind == "mod":
            mod_path = fields[2]
            mod_version = fields[3] if len(fields) >= 4 else ""
        elif kind == "dep":
            deps.append({"path": fields[2], "version": fields[3] if len(fields) >= 4 else ""})
        elif kind == "build" and "=" in fields[2]:
            k, v = fields[2].split("=", 1)
            build_settings[k] = v
    return {
        "go_version": go_version,
        "path": pkg_path,
        "module": mod_path,
        "module_version": mod_version,
        "deps": sorted(deps, key=lambda d: (d["path"], d["version"])),
        "build_settings": build_settings,
    }


def _build_and_verify_binary(
    copy_root: Path,
    binary: Path,
    entry_pkg: str,
    expected_module: str,
    expected_go_version: str,
    build_tags: list[str],
    *,
    env: dict[str, str],
    deadline: float,
    build_timeout: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> tuple[dict[str, Any], float]:
    t0 = time.monotonic()
    argv = ["go", "build", "-mod=readonly", "-trimpath"]
    if build_tags:
        argv.extend(["-tags", ",".join(build_tags)])
    argv.extend(["-o", str(binary), _pkg_spec(entry_pkg)])
    _run_go_cmd(
        argv,
        copy_root,
        "go build",
        env=env,
        deadline=deadline,
        limit=build_timeout,
        cancelled=cancelled,
        spawned_pgids=spawned_pgids,
    )
    build_ms = round((time.monotonic() - t0) * 1000.0, 2)
    meta_out, _ = _run_go_cmd(
        ["go", "version", "-m", str(binary)],
        copy_root,
        "go version -m",
        env=env,
        deadline=deadline,
        limit=30,
        cancelled=cancelled,
        spawned_pgids=spawned_pgids,
    )
    meta = _parse_go_version_m(meta_out.decode("utf-8", errors="replace"))
    if meta["module"] != expected_module:
        raise ProjectError(
            f"binary module mismatch: expected {expected_module}, got {meta['module']!r}",
            reason="wrong_module",
        )
    if meta["go_version"] and meta["go_version"] != expected_go_version:
        raise ProjectError(
            f"binary go version mismatch: expected {expected_go_version}, got {meta['go_version']!r}",
            reason="toolchain_mismatch",
        )
    return meta, build_ms


def _validate_project_mutants(
    mutants: list[Any],
    copy_root: Path,
    vectors: list[Any],
    entry_pkg: str,
    business_pkgs: list[str],
    mutable_files: list[str],
) -> list[dict[str, Any]]:
    if not isinstance(mutants, list) or not mutants:
        raise ProjectError("missing mutants", reason="invalid_manifest")
    allowed_keys = {"id", "source", "old", "new", "case", "field", "assertion", "scenario"}
    required_keys = {"id", "source", "old", "new", "case"}
    mutable_set = set(mutable_files)
    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    source_cache: dict[str, str] = {}

    for mutant in mutants:
        if type(mutant) is not dict:
            raise ProjectError("malformed mutant", reason="invalid_manifest")
        keys = set(mutant)
        if not required_keys.issubset(keys) or not keys.issubset(allowed_keys):
            raise ProjectError("malformed mutant", reason="invalid_manifest")
        name = mutant["id"]
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise ProjectError("invalid or duplicate mutant ID", reason="invalid_manifest")
        src_rel = _rel_posix(mutant["source"], label=f"{name} source")
        if _is_in_package(src_rel, entry_pkg):
            raise ProjectError(
                f"mutant {name} targets entry package {entry_pkg}; wrapper mutation disallowed",
                reason="wrapper_mutation",
            )
        if not any(_is_in_package(src_rel, pkg) for pkg in business_pkgs):
            raise ProjectError(
                f"mutant {name} source {src_rel} is outside declared business_packages",
                reason="wrapper_mutation",
            )
        if src_rel not in mutable_set:
            raise ProjectError(
                f"mutant {name} source {src_rel} is not in mutable_files",
                reason="invalid_manifest",
            )
        if src_rel.endswith("_test.go"):
            raise ProjectError(
                f"mutant {name} cannot target test file {src_rel}",
                reason="invalid_manifest",
            )
        src_path = copy_root / src_rel
        if not src_path.is_file() or src_path.is_symlink():
            raise ProjectError(f"mutant {name} source missing: {src_rel}", reason="invalid_manifest")
        if src_rel not in source_cache:
            source_cache[src_rel] = src_path.read_text(encoding="utf-8")
        original = source_cache[src_rel]
        old, new, index = mutant["old"], mutant["new"], mutant["case"]
        if type(index) is not int or not 0 <= index < len(vectors):
            raise ProjectError(f"{name} invalid case", reason="invalid_manifest")
        if (
            not isinstance(old, str)
            or not isinstance(new, str)
            or not old
            or old == new
            or old not in original
            or original.find(old) != original.rfind(old)
        ):
            raise ProjectError(f"{name} invalid mutation site in {src_rel}", reason="invalid_manifest")
        field = None
        field_path = None
        if "field" in mutant:
            field = mutant["field"]
            field_path = replay._validate_target_field(name, field, vectors[index])
        assertion = None
        if "assertion" in mutant:
            assertion = mutant["assertion"]
            if type(assertion) is not str or not assertion.strip():
                raise ProjectError(f"{name} invalid assertion", reason="invalid_manifest")
        scenario = None
        if "scenario" in mutant:
            scenario = mutant["scenario"]
            if type(scenario) is not str or not scenario.strip():
                raise ProjectError(f"{name} invalid scenario", reason="invalid_manifest")
        seen.add(name)
        entry = {
            "id": name,
            "source": src_rel,
            "old": old,
            "new": new,
            "case": index,
            "field": list(field) if isinstance(field, list) else field,
            "field_path": field_path,
            "assertion": assertion,
        }
        if scenario is not None:
            entry["scenario"] = scenario
        validated.append(entry)
    return validated


def _execute_binary(
    binary: Path,
    cwd: Path,
    inputs: bytes,
    vectors: list[Any],
    output_bits: bool,
    label: str,
    *,
    env: dict[str, str],
    deadline: float,
    run_timeout: float,
    cancelled: Callable[[], bool] | None = None,
    spawned_pgids: set[int] | None = None,
) -> tuple[list[Any], float]:
    t0 = time.monotonic()
    timeout = _remaining(deadline, run_timeout, label)
    out, _ = _capture_cancellable(
        [str(binary)],
        cwd,
        inputs,
        label,
        env=env,
        capture_stderr=True,
        timeout=timeout,
        cancelled=cancelled,
        spawned_pgids=spawned_pgids,
    )
    run_ms = round((time.monotonic() - t0) * 1000.0, 2)
    rows = replay._validate_output_rows(out, vectors, output_bits, label)
    return rows, run_ms


def _copy_project_tree(src: Path, dst: Path) -> None:
    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored = set()
        for name in names:
            if name in (".git", "__pycache__", ".rattleon"):
                ignored.add(name)
        return ignored

    shutil.copytree(src, dst, symlinks=True, ignore=_ignore)


def run_project(
    project_dir: Path,
    *,
    module: str,
    entry_package: str,
    business_packages: list[str],
    mutable_files: list[str],
    vectors: list[Any],
    mutants: list[Any],
    entry_driver_dir: Path | None = None,
    build_tags: list[str] | None = None,
    expected_go_version: str | None = None,
    expected_goos: str | None = None,
    expected_goarch: str | None = None,
    output_bits: bool = False,
    total_budget: float = DEFAULT_TOTAL_BUDGET,
    build_timeout: float = DEFAULT_BUILD_TIMEOUT,
    run_timeout: float = DEFAULT_RUN_TIMEOUT,
    max_counterexamples: int = 16,
    gomodcache: str | None = None,
    gocache: str | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute baseline and single-file business mutants on an isolated copy of a Go module."""
    wall_start = time.monotonic()
    deadline = wall_start + total_budget
    spawned_pgids: set[int] = set()
    tags = list(build_tags or [])
    for tag in tags:
        if type(tag) is not str or not _GO_TAG_RE.fullmatch(tag):
            raise ProjectError(f"invalid build tag: {tag!r}", reason="invalid_config")
    if type(max_counterexamples) is not int or max_counterexamples < 1:
        raise ProjectError("invalid max_counterexamples", reason="invalid_config")

    inputs = replay._validate_vectors(vectors)
    root = Path(project_dir).resolve(strict=True)
    if not root.is_dir():
        raise ProjectError("project_dir must be a directory", reason="invalid_config")
    entry_pkg = _rel_posix(entry_package, allow_dot=True, label="entry_package")
    if not isinstance(business_packages, list) or not business_packages:
        raise ProjectError("business_packages must be a non-empty list", reason="invalid_config")
    biz_pkgs = [_rel_posix(p, allow_dot=True, label="business_package") for p in business_packages]
    if not isinstance(mutable_files, list) or not mutable_files:
        raise ProjectError("mutable_files must be a non-empty list", reason="invalid_config")
    mut_files = [_rel_posix(p, label="mutable_file") for p in mutable_files]
    for mf in mut_files:
        if _is_in_package(mf, entry_pkg):
            raise ProjectError(f"mutable file {mf} cannot reside in entry_package {entry_pkg}", reason="wrapper_mutation")
        if not any(_is_in_package(mf, bp) for bp in biz_pkgs):
            raise ProjectError(f"mutable file {mf} is outside business_packages", reason="invalid_config")
        if mf.endswith("_test.go"):
            raise ProjectError(f"mutable file {mf} cannot be a test file", reason="invalid_config")

    before_entries, before_digest = _hash_tree_files(root, exclude_dirs={".git", "__pycache__", ".rattleon"})
    cache_prewarmed = bool(gocache and Path(gocache).is_dir() and any(Path(gocache).iterdir()))
    env = _sanitized_go_env(
        goos=expected_goos,
        goarch=expected_goarch,
        gomodcache=gomodcache,
        gocache=gocache,
    )

    timings: dict[str, Any] = {
        "prepare_copy_ms": 0.0,
        "toolchain_probe_ms": 0.0,
        "resolve_deps_ms": 0.0,
        "baseline_build_ms": 0.0,
        "baseline_run_ms": 0.0,
        "mutants_total_ms": 0.0,
        "cleanup_ms": 0.0,
        "total_wall_ms": 0.0,
        "mutants": {},
    }

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp_root = Path(tmp_name)
        base_copy = tmp_root / "base"
        t0 = time.monotonic()
        _copy_project_tree(root, base_copy)
        replay._reject_symlinks(base_copy)
        product_files, product_digest = _hash_tree_files(base_copy)
        entry_files: list[dict[str, str]] = []
        entry_digest: str
        if entry_driver_dir is not None:
            driver_src = Path(entry_driver_dir).resolve(strict=True)
            if not driver_src.is_dir():
                raise ProjectError("entry_driver_dir must be a directory", reason="invalid_config")
            overlay_dst = base_copy / entry_pkg if entry_pkg != "." else base_copy
            overlay_dst.mkdir(parents=True, exist_ok=True)
            for item in sorted(driver_src.iterdir()):
                if item.is_symlink():
                    raise ProjectError("entry driver must not contain symlinks", reason="invalid_config")
                if item.is_file():
                    shutil.copy2(item, overlay_dst / item.name)
            entry_files, entry_digest = _hash_tree_files(driver_src)
            _check_driver_isolation(overlay_dst)
        else:
            overlay_dir = base_copy / entry_pkg if entry_pkg != "." else base_copy
            _check_driver_isolation(overlay_dir)
            prefix = None if entry_pkg == "." else entry_pkg
            entry_files = [
                f for f in product_files
                if (prefix is None and "/" not in f["path"])
                or (prefix is not None and PurePosixPath(f["path"]).parent.as_posix() == prefix)
            ]
            entry_digest = _sha256_bytes(
                json.dumps([[e["path"], e["sha256"]] for e in entry_files], separators=(",", ":")).encode()
            )
        timings["prepare_copy_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # 1. Validate mutant manifest BEFORE toolchain/build/run (WI-001 rule).
        validated_mutants = _validate_project_mutants(mutants, base_copy, vectors, entry_pkg, biz_pkgs, mut_files)
        registered_mutants = [m["id"] for m in validated_mutants]

        # 2. Probe exact Go toolchain (fail closed on version/OS/arch drift).
        t0 = time.monotonic()
        toolchain = probe_toolchain(
            env,
            expected_version=expected_go_version,
            expected_goos=expected_goos,
            expected_goarch=expected_goarch,
            deadline=deadline,
            cancelled=cancelled,
            spawned_pgids=spawned_pgids,
        )
        timings["toolchain_probe_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        # 3. Validate go.mod and resolve dependencies + compiled GoFiles under same build tags.
        t0 = time.monotonic()
        mod_info = _validate_go_mod(
            base_copy,
            module,
            env=env,
            deadline=deadline,
            cancelled=cancelled,
            spawned_pgids=spawned_pgids,
        )
        dep_info = _resolve_deps(
            base_copy,
            module,
            entry_pkg,
            biz_pkgs,
            tags,
            env=env,
            deadline=deadline,
            cancelled=cancelled,
            spawned_pgids=spawned_pgids,
        )
        timings["resolve_deps_ms"] = round((time.monotonic() - t0) * 1000.0, 2)

        compiled_set = set(dep_info["compiled_files"])
        for item in validated_mutants:
            if item["source"] not in compiled_set:
                raise ProjectError(
                    f"mutant {item['id']} source {item['source']} was not compiled with tags {tags!r}",
                    reason="file_not_built",
                )

        # 4. Build and verify baseline binary module metadata.
        bin_dir = tmp_root / "bin"
        bin_dir.mkdir()
        base_bin = bin_dir / "baseline"
        baseline_build_meta: dict[str, Any] | None = None
        baseline_error: str | None = None
        baseline_stage = "passed"
        baseline_reason: str | None = None
        baseline_ran = False
        baseline_matched = False
        baseline_build_failed = False
        baseline_rows: list[Any] = []
        counterexamples: list[dict[str, Any]] = []
        mismatched_indices: set[int] = set()

        try:
            baseline_build_meta, b_ms = _build_and_verify_binary(
                base_copy,
                base_bin,
                entry_pkg,
                module,
                toolchain["go_version"],
                tags,
                env=env,
                deadline=deadline,
                build_timeout=build_timeout,
                cancelled=cancelled,
                spawned_pgids=spawned_pgids,
            )
            timings["baseline_build_ms"] = b_ms
            if _is_cancelled(cancelled):
                raise ProjectError("baseline cancelled", reason="cancelled")
            baseline_rows, r_ms = _execute_binary(
                base_bin,
                tmp_root,
                inputs,
                vectors,
                output_bits,
                "baseline",
                env=env,
                deadline=deadline,
                run_timeout=run_timeout,
                cancelled=cancelled,
                spawned_pgids=spawned_pgids,
            )
            timings["baseline_run_ms"] = r_ms
            baseline_ran = True
        except ProjectError:
            raise
        except (replay.BuildError, replay._ProcessError, TimeoutError, ValueError, json.JSONDecodeError, OSError) as exc:
            baseline_error = str(exc)[:500]
            baseline_build_failed = isinstance(exc, replay.BuildError)
            baseline_stage = "build_failed" if baseline_build_failed else "execution_error"
            baseline_reason = replay._classify_execution_error(exc)

        killed: list[str] = []
        survived: list[str] = []
        build_failed: list[str] = []
        inconclusive: list[str] = []
        not_run: list[str] = []
        mutation_witnesses: dict[str, dict[str, Any]] = {}
        surviving_witnesses: dict[str, dict[str, Any]] = {}
        build_failed_witnesses: dict[str, dict[str, Any]] = {}
        inconclusive_witnesses: dict[str, dict[str, Any]] = {}
        not_run_witnesses: dict[str, dict[str, Any]] = {}
        locked_indices: set[int] = set()
        scoring_stopped = False

        if not baseline_ran:
            scoring_stopped = True
            not_run = list(registered_mutants)
            not_run_witnesses = {
                item["id"]: replay._build_witness(
                    item, vectors, observed=None, total_differences=0, reason="baseline_failed"
                )
                for item in validated_mutants
            }
        else:
            for i, (actual, expected) in enumerate(zip(baseline_rows, vectors)):
                if not replay._values_equal(actual, expected):
                    mismatched_indices.add(i)
                    if len(counterexamples) < max_counterexamples:
                        counterexamples.append({
                            "case": i,
                            "input": expected[0],
                            "expected": expected,
                            "observed": actual,
                        })
            baseline_matched = len(mismatched_indices) == 0
            if not baseline_matched:
                baseline_stage = "mismatch"
                baseline_reason = "mismatch"
                scoring_stopped = True
                not_run = list(registered_mutants)
                locked_indices = set(mismatched_indices)
                not_run_witnesses = {
                    item["id"]: replay._build_witness(
                        item, vectors, observed=None, total_differences=0, reason="baseline_mismatch"
                    )
                    for item in validated_mutants
                }
            else:
                # 5. Execute each mutant against a fresh clean copy of base_copy.
                mut_t0 = time.monotonic()
                for item in validated_mutants:
                    if _is_cancelled(cancelled):
                        raise ProjectError("mutation run cancelled", reason="cancelled")
                    name = item["id"]
                    src_rel = item["source"]
                    index = item["case"]
                    path = item["field_path"]
                    locked_indices.add(index)
                    m_copy = tmp_root / f"mut-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
                    m_bin = bin_dir / f"mut-{hashlib.sha256(name.encode()).hexdigest()[:12]}"
                    m_build_ms = 0.0
                    m_run_ms = 0.0
                    try:
                        shutil.copytree(base_copy, m_copy, symlinks=True)
                        target_file = m_copy / src_rel
                        orig_text = target_file.read_text(encoding="utf-8")
                        target_file.write_text(orig_text.replace(item["old"], item["new"], 1), encoding="utf-8")
                        _, m_build_ms = _build_and_verify_binary(
                            m_copy,
                            m_bin,
                            entry_pkg,
                            module,
                            toolchain["go_version"],
                            tags,
                            env=env,
                            deadline=deadline,
                            build_timeout=build_timeout,
                            cancelled=cancelled,
                            spawned_pgids=spawned_pgids,
                        )
                        actual_rows, m_run_ms = _execute_binary(
                            m_bin,
                            tmp_root,
                            inputs,
                            vectors,
                            output_bits,
                            name,
                            env=env,
                            deadline=deadline,
                            run_timeout=run_timeout,
                            cancelled=cancelled,
                            spawned_pgids=spawned_pgids,
                        )
                    except ProjectError:
                        raise
                    except replay.BuildError as exc:
                        build_failed.append(name)
                        inconclusive.append(name)
                        w = replay._build_witness(
                            item, vectors, observed=None, total_differences=0, reason="build_error", error=exc
                        )
                        w["source"] = src_rel
                        build_failed_witnesses[name] = w
                        inconclusive_witnesses[name] = w
                        timings["mutants"][name] = {"build_ms": m_build_ms, "run_ms": m_run_ms}
                        continue
                    except (TimeoutError, replay._ProcessError, ValueError, json.JSONDecodeError, OSError) as exc:
                        inconclusive.append(name)
                        w = replay._build_witness(
                            item,
                            vectors,
                            observed=None,
                            total_differences=0,
                            reason=replay._classify_execution_error(exc),
                            error=exc,
                        )
                        w["source"] = src_rel
                        inconclusive_witnesses[name] = w
                        timings["mutants"][name] = {"build_ms": m_build_ms, "run_ms": m_run_ms}
                        continue
                    finally:
                        shutil.rmtree(m_copy, ignore_errors=True)
                        m_bin.unlink(missing_ok=True)
                    timings["mutants"][name] = {"build_ms": m_build_ms, "run_ms": m_run_ms}
                    total_differences = sum(not replay._values_equal(a, b) for a, b in zip(actual_rows, vectors))
                    target_expected = replay._extract_field(vectors[index], path)
                    target_observed = replay._extract_field(actual_rows[index], path)
                    if not replay._values_equal(target_observed, target_expected):
                        killed.append(name)
                        w = replay._build_witness(
                            item,
                            vectors,
                            observed=actual_rows[index],
                            total_differences=total_differences,
                            reason="target_diverged",
                            actual_row=actual_rows[index],
                        )
                        w["source"] = src_rel
                        mutation_witnesses[name] = w
                    else:
                        survived.append(name)
                        w = replay._build_witness(
                            item,
                            vectors,
                            observed=actual_rows[index],
                            total_differences=total_differences,
                            reason="target_unchanged",
                            actual_row=actual_rows[index],
                        )
                        w["source"] = src_rel
                        surviving_witnesses[name] = w
                timings["mutants_total_ms"] = round((time.monotonic() - mut_t0) * 1000.0, 2)

        t_clean = time.monotonic()

    timings["cleanup_ms"] = round((time.monotonic() - t_clean) * 1000.0, 2)
    timings["total_wall_ms"] = round((time.monotonic() - wall_start) * 1000.0, 2)

    _, after_digest = _hash_tree_files(root, exclude_dirs={".git", "__pycache__", ".rattleon"})
    original_repo_unchanged = before_digest == after_digest
    stray_processes = _count_live_pgids(spawned_pgids)
    kill_rate = (
        len(killed) / len(registered_mutants)
        if (not scoring_stopped and not inconclusive and registered_mutants)
        else None
    )

    result = {
        "module": module,
        "entry_package": entry_pkg,
        "business_packages": biz_pkgs,
        "mutable_files": mut_files,
        "product_files": product_files,
        "product_digest": product_digest,
        "entry_files": entry_files,
        "entry_digest": entry_digest,
        "original_repo_unchanged": original_repo_unchanged,
        "build": {
            "go_version": toolchain["go_version"],
            "goos": toolchain["goos"],
            "goarch": toolchain["goarch"],
            "tags": tags,
            "cgo_enabled": False,
            "mod_mode": "readonly",
            "gowork": "off",
            "gotoolchain": "local",
            "goproxy": "off",
            "go_mod_sha256": mod_info["go_mod_sha256"],
            "go_sum_sha256": mod_info["go_sum_sha256"],
            "dependencies": dep_info["dependencies"],
            "dependencies_digest": dep_info["dependencies_digest"],
            "compiled_files": dep_info["compiled_files"],
            "loaded_business_packages": dep_info["loaded_business_packages"],
            "binary_module_path": baseline_build_meta["module"] if baseline_build_meta else None,
            "binary_module_verified": bool(baseline_build_meta and baseline_build_meta["module"] == module),
            "binary_deps": baseline_build_meta["deps"] if baseline_build_meta else [],
        },
        "observations": {
            "resolved_module": mod_info["module"],
            "resolved_files_match": all(m["source"] in compiled_set for m in validated_mutants),
            "baseline_ran": baseline_ran,
            "baseline_matched": baseline_matched,
            "baseline_build_failed": baseline_build_failed,
            "baseline_stage": baseline_stage,
            "baseline_reason": baseline_reason,
            "scoring_stopped": scoring_stopped,
            "cases": len(vectors),
            "mismatch_count": len(mismatched_indices),
            "counterexamples": counterexamples,
            "baseline_rows": baseline_rows if baseline_ran else None,
            "registered_mutants": registered_mutants,
            "registered_count": len(registered_mutants),
            "kill_rate": kill_rate,
            "killed": killed,
            "survived": survived,
            "build_failed": build_failed,
            "inconclusive": inconclusive,
            "not_run": not_run,
            "mutation_witnesses": mutation_witnesses,
            "surviving_witnesses": surviving_witnesses,
            "build_failed_witnesses": build_failed_witnesses,
            "inconclusive_witnesses": inconclusive_witnesses,
            "not_run_witnesses": not_run_witnesses,
            "regression_lock": replay._regression_lock(
                vectors, mismatched_indices if not baseline_matched else locked_indices
            ),
        },
        "timings_ms": timings,
        "cache_hit": cache_prewarmed,
        "stray_processes": stray_processes,
    }
    if baseline_error is not None:
        result["observations"]["error"] = baseline_error
    return result
