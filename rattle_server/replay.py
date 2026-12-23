"""Run trusted single-source and Cargo crate/workspace adapters against frozen JSON vectors."""
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    tomllib = None

SINGLE_FILE_LANGUAGES = ("python", "go", "executable", "rust")
SUPPORTED_LANGUAGES = (*SINGLE_FILE_LANGUAGES, "cargo")
RUST_EDITIONS = ("2015", "2018", "2021", "2024")
DEFAULT_RUST_EDITION = "2021"
CARGO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_STDERR_TAIL_LIMIT = 2048
_DEFAULT_RUN_TIMEOUT = 120
_DEFAULT_BUILD_TIMEOUT = 300
_ALLOWED_CONFIG_KEYS = {
    "python": {"language", "source", "mutants", "output_bits"},
    "go": {"language", "source", "mutants", "output_bits"},
    "executable": {"language", "source", "mutants", "output_bits"},
    "rust": {"language", "source", "mutants", "output_bits", "edition"},
    "cargo": {"language", "source", "mutants", "output_bits", "package", "bin"},
}
_DEP_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")
_CARGO_TARGET_TABLES = ("lib", "bin", "example", "test", "bench")
_ALLOWED_CARGO_SOURCE_KEYS = {"replace-with", "directory", "local-registry"}


class BuildError(ValueError):
    """Raised when compiling an adapter or launching its toolchain fails."""


class _ProcessError(ValueError):
    def __init__(self, message: str, *, stdout: bytes = b"", stderr: bytes = b""):
        super().__init__(message)
        self.stdout = stdout
        self.stderr = stderr


def _tail_text(data: bytes, limit: int = _STDERR_TAIL_LIMIT) -> str:
    return data[-limit:].decode(errors="replace").strip()


def capture(argv, cwd, payload, label, *, env=None, capture_stderr=False, timeout=_DEFAULT_RUN_TIMEOUT):
    limit = 8 << 20
    deadline = time.monotonic() + timeout
    buf = bytearray()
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
            try:
                selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
                if capture_stderr and proc.stderr is not None:
                    selector.register(proc.stderr, selectors.EVENT_READ, data="stderr")
                while selector.get_map():
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(f"{label} timed out")
                    events = selector.select(left)
                    if not events:
                        raise TimeoutError(f"{label} timed out")
                    for key, _ in events:
                        block = os.read(key.fd, 65536)
                        if not block:
                            selector.unregister(key.fileobj)
                            continue
                        if key.data == "stdout":
                            if len(buf) + len(block) > limit:
                                raise ValueError(f"{label} output too large")
                            buf.extend(block)
                        else:
                            err_buf.extend(block)
                            if len(err_buf) > _STDERR_TAIL_LIMIT:
                                del err_buf[:-_STDERR_TAIL_LIMIT]
                if proc.wait(timeout=max(0, deadline - time.monotonic())):
                    err_data = bytes(err_buf)
                    detail = _tail_text(err_data)
                    msg = f"{label} exited {proc.returncode}"
                    if detail:
                        msg = f"{msg}: {detail}"
                    raise _ProcessError(msg, stdout=bytes(buf), stderr=err_data)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(f"{label} timed out") from exc
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return buf


def _same_shape(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_shape(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_shape(a[k], b[k]) for k in a)
    return True


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _validate_vectors(vectors: list) -> bytes:
    if type(vectors) is not list or not vectors or any(
            type(row) is not list or len(row) < 2 for row in vectors):
        raise ValueError("invalid JSON vectors")
    json.dumps(vectors, allow_nan=False)
    return json.dumps([r[0] for r in vectors]).encode()


def _validate_relative_source(source, *, allow_nested: bool) -> str:
    if not isinstance(source, str) or not source or "\x00" in source or "\\" in source:
        raise ValueError("invalid source")
    if source.startswith("/"):
        raise ValueError("invalid source")
    parts = source.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("invalid source")
    if not allow_nested and len(parts) != 1:
        raise ValueError("invalid source")
    return PurePosixPath(*parts).as_posix()


def _reject_symlinks(root: Path) -> None:
    if root.is_symlink():
        raise ValueError("unexpected symlink")
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("unexpected symlink")


def _load_toml(path: Path) -> dict:
    if tomllib is None:
        raise BuildError("tomllib requires Python 3.11+ for cargo adapters")
    try:
        return tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise BuildError(f"invalid TOML in {path.name}: {exc}") from exc


def _check_in_tree_path(base_dir: Path, raw_path, adapter_root: Path, label: str) -> None:
    if not isinstance(raw_path, str) or not raw_path or "\x00" in raw_path or "\\" in raw_path:
        raise ValueError(f"invalid {label}")
    if os.path.isabs(raw_path) or PurePosixPath(raw_path).is_absolute():
        raise ValueError(f"{label} escapes adapter directory")
    resolved = (base_dir / raw_path).resolve()
    if not resolved.is_relative_to(adapter_root):
        raise ValueError(f"{label} escapes adapter directory")


def _check_dep_table(table, base_dir: Path, adapter_root: Path, label: str) -> None:
    if not isinstance(table, dict):
        return
    for name, spec in table.items():
        if isinstance(spec, dict) and "path" in spec:
            _check_in_tree_path(base_dir, spec["path"], adapter_root, f"{label} path for {name}")


def _validate_cargo_config(cfg_path: Path, adapter_root: Path) -> None:
    data = _load_toml(cfg_path)
    unexpected = set(data) - {"source"}
    if unexpected:
        raise ValueError(f"disallowed .cargo config section(s): {', '.join(sorted(unexpected))}")
    sources = data.get("source", {})
    if not isinstance(sources, dict):
        raise ValueError("invalid .cargo [source] configuration")
    base_dir = cfg_path.parent.parent
    for src_name, src_cfg in sources.items():
        if not isinstance(src_cfg, dict):
            raise ValueError(f"invalid .cargo [source.{src_name}] configuration")
        bad_keys = set(src_cfg) - _ALLOWED_CARGO_SOURCE_KEYS
        if bad_keys:
            raise ValueError(f"disallowed .cargo source key(s): {', '.join(sorted(bad_keys))}")
        if "replace-with" in src_cfg:
            target_src = src_cfg["replace-with"]
            if not isinstance(target_src, str) or target_src not in sources:
                raise ValueError(f"invalid .cargo replace-with for {src_name}")
        for key in ("directory", "local-registry"):
            if key in src_cfg:
                _check_in_tree_path(base_dir, src_cfg[key], adapter_root, f".cargo source.{src_name}.{key}")


def _validate_cargo_manifest(adapter: Path, *, allow_build_rs: bool) -> str:
    adapter_root = adapter.resolve(strict=True)
    if (adapter / "target").exists():
        raise ValueError("cargo adapter must not contain target/")
    root_toml = adapter / "Cargo.toml"
    if not root_toml.is_file():
        raise ValueError("missing Cargo.toml")
    _reject_symlinks(adapter)
    manifest_entries = []
    for path in sorted(adapter.rglob("*")):
        rel = path.relative_to(adapter)
        if path.is_dir() and path.name == "target" and (path.parent / "Cargo.toml").is_file():
            raise ValueError("cargo adapter must not contain target/")
        if not path.is_file():
            continue
        if path.name == "build.rs" and not allow_build_rs:
            raise BuildError("build.rs disallowed without operator approval")
        if path.name == "Cargo.toml":
            data = _load_toml(path)
            manifest_entries.append([rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()])
            pkg = data.get("package")
            if isinstance(pkg, dict):
                if "build" in pkg and pkg["build"] is not False and not allow_build_rs:
                    raise BuildError("package.build disallowed without operator approval")
                if "workspace" in pkg:
                    _check_in_tree_path(path.parent, pkg["workspace"], adapter_root, "package.workspace")
            workspace = data.get("workspace")
            if isinstance(workspace, dict):
                for key in ("members", "exclude"):
                    items = workspace.get(key)
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, str) or not item or "\x00" in item or "\\" in item:
                                raise ValueError(f"invalid workspace.{key} entry")
                            if item.startswith("/") or ".." in item.split("/"):
                                raise ValueError(f"workspace.{key} escapes adapter directory")
                _check_dep_table(workspace.get("dependencies"), path.parent, adapter_root, "workspace.dependencies")
            for dep_key in _DEP_TABLES:
                _check_dep_table(data.get(dep_key), path.parent, adapter_root, dep_key)
            _check_dep_table(data.get("replace"), path.parent, adapter_root, "replace")
            targets = data.get("target")
            if isinstance(targets, dict):
                for target_cfg in targets.values():
                    if isinstance(target_cfg, dict):
                        for dep_key in _DEP_TABLES:
                            _check_dep_table(target_cfg.get(dep_key), path.parent, adapter_root, f"target.{dep_key}")
            patches = data.get("patch")
            if isinstance(patches, dict):
                for patch_name, patch_table in patches.items():
                    _check_dep_table(patch_table, path.parent, adapter_root, f"patch.{patch_name}")
            for sec in _CARGO_TARGET_TABLES:
                entries = data.get(sec)
                items = [entries] if isinstance(entries, dict) else (entries if isinstance(entries, list) else [])
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    if sec == "lib" and (entry.get("proc-macro") is True or entry.get("proc_macro") is True):
                        if not allow_build_rs:
                            raise BuildError("proc-macro disallowed without operator approval")
                    if "path" in entry:
                        _check_in_tree_path(path.parent, entry["path"], adapter_root, f"{sec}.path")
        elif path.name == "Cargo.lock":
            manifest_entries.append([rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()])
        elif path.parent.name == ".cargo" and path.name in ("config", "config.toml"):
            _validate_cargo_config(path, adapter_root)
            manifest_entries.append([rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest()])
    return hashlib.sha256(json.dumps(manifest_entries).encode()).hexdigest()[:16]


def _default_cargo_target_base() -> Path:
    env_dir = os.environ.get("RATTLE_CARGO_TARGET_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    base = Path(tempfile.gettempdir()) / f"rattleon-cargo-target-{os.getuid()}"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(base)
    if st.st_uid != os.getuid() or (st.st_mode & 0o022) != 0:
        raise ValueError("unsafe fallback CARGO_TARGET_DIR ownership or permissions")
    return base


def _resolve_cargo_target_dir(
    adapter_root: Path,
    cargo_target_dir: Path | None,
    manifest_key: str,
) -> Path:
    base = Path(cargo_target_dir) if cargo_target_dir is not None else _default_cargo_target_base()
    if base.is_symlink():
        raise ValueError("CARGO_TARGET_DIR must not be a symlink")
    target_dir = base.resolve() / manifest_key
    if target_dir.is_symlink():
        raise ValueError("CARGO_TARGET_DIR must not be a symlink")
    resolved_target = target_dir.resolve()
    if resolved_target.is_relative_to(adapter_root) or adapter_root.is_relative_to(resolved_target):
        raise ValueError("CARGO_TARGET_DIR must be strictly outside adapter directory")
    return resolved_target


def _load_adapter(adapter: Path, *, allow_build_rs: bool = False) -> dict:
    adapter_path = Path(adapter)
    if adapter_path.is_symlink() or not adapter_path.is_dir():
        raise ValueError("invalid adapter directory")
    manifest_path = adapter_path / "adapter.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("missing adapter.json")
    config = json.loads(manifest_path.read_text())
    if not isinstance(config, dict):
        raise ValueError("unknown adapter")
    language = config.get("language")
    if language not in SUPPORTED_LANGUAGES:
        raise ValueError("unknown adapter")
    extra_keys = set(config) - _ALLOWED_CONFIG_KEYS[language]
    if extra_keys:
        raise ValueError(f"unsupported adapter config key(s): {', '.join(sorted(extra_keys))}")
    source = _validate_relative_source(config.get("source"), allow_nested=(language == "cargo"))
    bits = config.get("output_bits", False)
    if type(bits) is not bool:
        raise ValueError("invalid output_bits")
    mutants = config.get("mutants")
    if not isinstance(mutants, list) or not mutants:
        raise ValueError("missing mutants")
    source_path = adapter_path / source
    if source_path.is_symlink() or not source_path.is_file():
        raise ValueError("invalid source")
    adapter_root = adapter_path.resolve(strict=True)
    if not source_path.resolve(strict=True).is_relative_to(adapter_root):
        raise ValueError("source escapes adapter directory")
    original = source_path.read_bytes().decode()
    spec = {
        "adapter": adapter_path,
        "adapter_root": adapter_root,
        "language": language,
        "source": source,
        "original": original,
        "output_bits": bits,
        "mutants": mutants,
    }
    if language == "rust":
        edition = config.get("edition", DEFAULT_RUST_EDITION)
        if not isinstance(edition, str) or edition not in RUST_EDITIONS:
            raise ValueError("invalid rust edition")
        spec["edition"] = edition
    elif language == "cargo":
        for field in ("package", "bin"):
            value = config.get(field)
            if value is not None:
                if not isinstance(value, str) or not CARGO_NAME_RE.fullmatch(value):
                    raise ValueError(f"invalid cargo {field}")
            spec[field] = value
        spec["manifest_key"] = _validate_cargo_manifest(adapter_path, allow_build_rs=allow_build_rs)
    return spec


def _validate_mutant(mutant, original: str, vector_count: int, seen: set[str]) -> tuple[str, str, str, int]:
    if type(mutant) is not dict or set(mutant) != {"id", "old", "new", "case"}:
        raise ValueError("malformed mutant")
    name, old, new, index = (mutant[k] for k in ("id", "old", "new", "case"))
    if not isinstance(name, str) or not name.strip() or name in seen:
        raise ValueError("invalid or duplicate mutant ID")
    if type(index) is not int or not 0 <= index < vector_count:
        raise ValueError(f"{name} invalid case")
    if (not isinstance(old, str) or not isinstance(new, str)
            or old == new or not old or old not in original
            or original.find(old) != original.rfind(old)):
        raise ValueError(f"{name} invalid mutation site")
    return name, old, new, index


def _validate_output_rows(data, vectors: list, bits: bool, label: str) -> list:
    rows = json.loads(data, object_pairs_hook=_object)
    json.dumps(rows, allow_nan=False)
    if type(rows) is not list or len(rows) != len(vectors):
        raise ValueError(f"{label} wrong row count")
    for i, (actual, expected) in enumerate(zip(rows, vectors)):
        if (not _same_shape(actual, expected) or actual[0] != expected[0]
                or bits and any(type(x) is not int or x not in (0, 1) for x in actual[1:])):
            raise ValueError(f"{label} invalid row at case {i}")
    return rows


def _cargo_error_detail(stdout: bytes, stderr: bytes) -> str:
    rendered = []
    for line in stdout.splitlines():
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("reason") == "compiler-message":
            inner = msg.get("message")
            if isinstance(inner, dict) and isinstance(inner.get("rendered"), str):
                text = inner["rendered"].strip()
                if text:
                    rendered.append(text)
                    if len(rendered) >= 2:
                        break
    if rendered:
        return "\n".join(rendered)[-_STDERR_TAIL_LIMIT:]
    return _tail_text(stderr) or _tail_text(stdout)


def _find_cargo_executable(stdout: bytes, target_dir: Path, package: str | None, bin_name: str | None) -> Path:
    resolved_target = target_dir.resolve()
    candidates = []
    seen_exes = set()
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            raise BuildError(f"malformed cargo JSON output: {exc}") from exc
        if not isinstance(msg, dict) or msg.get("reason") != "compiler-artifact":
            continue
        exe = msg.get("executable")
        target = msg.get("target")
        if not isinstance(exe, str) or not isinstance(target, dict):
            continue
        kinds = target.get("kind")
        if not isinstance(kinds, list) or "bin" not in kinds:
            continue
        if exe in seen_exes:
            continue
        seen_exes.add(exe)
        candidates.append((exe, target.get("name"), msg.get("manifest_path")))
    if bin_name is not None:
        matched = [item for item in candidates if item[1] == bin_name]
    elif package is not None:
        matched = [item for item in candidates if item[1] == package]
        if not matched:
            for item in candidates:
                manifest_path = item[2]
                if isinstance(manifest_path, str):
                    mp = Path(manifest_path)
                    if mp.is_file() and not mp.is_symlink():
                        data = _load_toml(mp)
                        if isinstance(data.get("package"), dict) and data["package"].get("name") == package:
                            matched.append(item)
    else:
        matched = candidates
    if len(matched) != 1:
        if not matched:
            raise BuildError("cargo build produced no matching binary artifact")
        raise BuildError("multiple cargo binaries built; specify 'bin' in adapter.json")
    exe_path = Path(matched[0][0])
    if exe_path.is_symlink() or not exe_path.is_file():
        raise BuildError("invalid cargo executable artifact")
    if not exe_path.resolve(strict=True).is_relative_to(resolved_target):
        raise BuildError("cargo executable artifact outside CARGO_TARGET_DIR")
    return exe_path


class _AdapterRunner:
    """Shared execution path for replay.run() and replay.audit()."""

    def __init__(self, spec: dict, vectors: list, inputs: bytes, *, cargo_target_dir: Path | None = None):
        self.spec = spec
        self.vectors = vectors
        self.inputs = inputs
        self._cargo_tmp = None
        self._crate = None
        self._crate_root = None
        self._target_dir = None
        self._last_mtime_ns = 0
        if spec["language"] == "cargo":
            self._target_dir = _resolve_cargo_target_dir(
                spec["adapter_root"], cargo_target_dir, spec["manifest_key"]
            )

    def __enter__(self):
        if self.spec["language"] == "cargo":
            tmp = tempfile.TemporaryDirectory()
            try:
                self._crate = Path(tmp.name) / "crate"
                shutil.copytree(
                    self.spec["adapter"],
                    self._crate,
                    symlinks=True,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
                self._crate_root = self._crate.resolve(strict=True)
                if (
                    self._target_dir.is_relative_to(self._crate_root)
                    or self._crate_root.is_relative_to(self._target_dir)
                ):
                    raise ValueError("CARGO_TARGET_DIR must be strictly outside workspace directory")
                self._target_dir.mkdir(parents=True, exist_ok=True)
            except BaseException:
                tmp.cleanup()
                raise
            self._cargo_tmp = tmp
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._cargo_tmp is not None:
            self._cargo_tmp.cleanup()
            self._cargo_tmp = None

    def _run_build(self, argv, cwd, label, *, env=None, cargo_json=False):
        try:
            return capture(
                argv,
                cwd,
                b"",
                f"{label} build",
                env=env,
                capture_stderr=True,
                timeout=_DEFAULT_BUILD_TIMEOUT,
            )
        except _ProcessError as exc:
            if cargo_json:
                detail = _cargo_error_detail(exc.stdout, exc.stderr)
                msg = f"{label} build failed: {detail}" if detail else f"{label} build failed: {exc}"
            else:
                msg = f"{label} build failed: {exc}"
            raise BuildError(msg) from exc
        except (ValueError, TimeoutError, OSError) as exc:
            raise BuildError(f"{label} build failed: {exc}") from exc

    def _run_exec(self, argv, cwd, label):
        try:
            return capture(argv, cwd, self.inputs, label)
        except OSError as exc:
            raise BuildError(f"{label} toolchain error: {exc}") from exc

    def _bump_mtime_after(self, path: Path, floor_ns: int) -> int:
        st = path.stat()
        if st.st_mtime_ns <= floor_ns:
            os.utime(path, ns=(st.st_atime_ns, floor_ns + 1_000_000))
            st = path.stat()
            if st.st_mtime_ns <= floor_ns:
                os.utime(path, ns=(st.st_atime_ns, floor_ns + 1_000_000_000))
                st = path.stat()
        return st.st_mtime_ns

    def _execute_cargo(self, code: str, label: str) -> bytes:
        src_file = self._crate / self.spec["source"]
        if src_file.is_symlink() or not src_file.resolve().is_relative_to(self._crate_root):
            raise ValueError("invalid source")
        run_bin = Path(self._cargo_tmp.name) / "adapter_bin"
        lock_path = self._target_dir / ".rattle-cargo.lock"
        # Separate build from execute with --offline --quiet --message-format=json
        # so compile errors classify strictly as BuildError (never surviving mutants)
        # and cargo output never pollutes adapter JSON stdout. Hold an advisory lock
        # across mtime bump + build + private binary copy so parallel runs against
        # the shared warm CARGO_TARGET_DIR can never swap or reuse a stale binary.
        with lock_path.open("a+b") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                lock_file.seek(0)
                raw_floor = lock_file.read().strip()
                persisted_ns = int(raw_floor) if raw_floor.isdigit() else 0
                floor_ns = max(self._last_mtime_ns, persisted_ns)
                src_file.write_text(code)
                new_ns = self._bump_mtime_after(src_file, floor_ns)
                self._last_mtime_ns = new_ns
                lock_file.seek(0)
                lock_file.truncate()
                lock_file.write(f"{new_ns}\n".encode())
                lock_file.flush()
                argv = ["cargo", "build", "--offline", "--quiet", "--message-format=json"]
                if self.spec["package"] is not None:
                    argv.extend(["-p", self.spec["package"]])
                if self.spec["bin"] is not None:
                    argv.extend(["--bin", self.spec["bin"]])
                env = dict(os.environ, CARGO_TARGET_DIR=str(self._target_dir), CARGO_NET_OFFLINE="true")
                build_stdout = self._run_build(argv, self._crate, label, env=env, cargo_json=True)
                exe_path = _find_cargo_executable(
                    build_stdout, self._target_dir, self.spec["package"], self.spec["bin"]
                )
                try:
                    run_bin.unlink(missing_ok=True)
                    shutil.copy2(exe_path, run_bin)
                    run_bin.chmod(0o700)
                except OSError as exc:
                    raise BuildError(f"{label} failed to stage executable: {exc}") from exc
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        return self._run_exec([str(run_bin)], self._crate, label)

    def execute(self, code: str, label: str) -> list:
        language = self.spec["language"]
        if language == "cargo":
            data = self._execute_cargo(code, label)
        else:
            with tempfile.TemporaryDirectory() as work:
                work_path = Path(work)
                file = work_path / self.spec["source"]
                file.write_text(code)
                if language == "python":
                    data = self._run_exec([sys.executable, "-I", str(file)], work, label)
                elif language == "executable":
                    if not code.startswith("#!"):
                        raise ValueError("missing shebang")
                    file.chmod(0o700)
                    data = self._run_exec([str(file)], work, label)
                elif language == "go":
                    binary = work_path / "adapter_bin"
                    self._run_build(["go", "build", "-o", str(binary), str(file)], work, label)
                    data = self._run_exec([str(binary)], work, label)
                elif language == "rust":
                    binary = work_path / "adapter_bin"
                    self._run_build(
                        ["rustc", f"--edition={self.spec['edition']}", "-o", str(binary), str(file)],
                        work,
                        label,
                    )
                    data = self._run_exec([str(binary)], work, label)
                else:  # pragma: no cover - guarded by _load_adapter
                    raise ValueError("unknown adapter")
        return _validate_output_rows(data, self.vectors, self.spec["output_bits"], label)


def run(
    adapter: Path,
    vectors: list,
    *,
    witnesses=None,
    allow_build_rs: bool = False,
    cargo_target_dir: Path | None = None,
) -> list[str]:
    inputs = _validate_vectors(vectors)
    spec = _load_adapter(adapter, allow_build_rs=allow_build_rs)
    original = spec["original"]
    with _AdapterRunner(spec, vectors, inputs, cargo_target_dir=cargo_target_dir) as runner:
        for i, actual in enumerate(runner.execute(original, "baseline")):
            if actual != vectors[i]:
                raise ValueError(f"case {i} expected {vectors[i]}, got {actual}")
        killed = []
        seen = set()
        for mutant in spec["mutants"]:
            name, old, new, index = _validate_mutant(mutant, original, len(vectors), seen)
            seen.add(name)
            actual = runner.execute(original.replace(old, new), name)
            if actual[index] == vectors[index]:
                raise ValueError(f"{name} survived case {index}")
            if witnesses is not None:
                witnesses[name] = dict(
                    case=index,
                    expected=vectors[index],
                    observed=actual[index],
                    differences=sum(a != b for a, b in zip(actual, vectors)),
                )
            killed.append(name)
    return killed


def _regression_lock(vectors: list, indices: set[int]) -> dict:
    cases = sorted(indices)
    locked_rows = [vectors[i] for i in cases]
    canonical = (json.dumps(locked_rows, separators=(",", ":")) + "\n").encode()
    return {
        "cases": cases,
        "count": len(cases),
        "regression_vectors_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def audit(
    adapter: Path,
    vectors: list,
    *,
    max_counterexamples: int = 16,
    allow_build_rs: bool = False,
    cargo_target_dir: Path | None = None,
) -> dict:
    """Diagnostic replay for audit: never aborts on first mismatch, build failure, or surviving mutant."""
    if type(max_counterexamples) is not int or max_counterexamples < 1:
        raise ValueError("invalid max_counterexamples")
    inputs = _validate_vectors(vectors)
    spec = _load_adapter(adapter, allow_build_rs=allow_build_rs)
    original = spec["original"]

    with _AdapterRunner(spec, vectors, inputs, cargo_target_dir=cargo_target_dir) as runner:
        try:
            baseline_rows = runner.execute(original, "baseline")
        except (ValueError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            return {
                "baseline_ran": False,
                "baseline_matched": False,
                "baseline_build_failed": isinstance(exc, BuildError),
                "error": str(exc)[:500],
                "cases": len(vectors),
                "mismatch_count": 0,
                "counterexamples": [],
                "killed": [],
                "survived": [],
                "build_failed": [],
                "mutation_witnesses": {},
                "surviving_witnesses": {},
                "build_failed_witnesses": {},
                "regression_lock": _regression_lock(vectors, set()),
            }

        counterexamples = []
        mismatched_indices = set()
        for i, (actual, expected) in enumerate(zip(baseline_rows, vectors)):
            if actual != expected:
                mismatched_indices.add(i)
                if len(counterexamples) < max_counterexamples:
                    counterexamples.append({
                        "case": i,
                        "input": expected[0],
                        "expected": expected,
                        "observed": actual,
                    })

        killed = []
        survived = []
        build_failed = []
        seen = set()
        mutation_witnesses = {}
        surviving_witnesses = {}
        build_failed_witnesses = {}
        locked_indices = set(mismatched_indices)

        for mutant in spec["mutants"]:
            name, old, new, index = _validate_mutant(mutant, original, len(vectors), seen)
            seen.add(name)
            locked_indices.add(index)
            try:
                actual = runner.execute(original.replace(old, new), name)
            except BuildError as exc:
                build_failed.append(name)
                build_failed_witnesses[name] = {
                    "case": index,
                    "expected": vectors[index],
                    "observed": None,
                    "total_differences": 0,
                    "error": str(exc)[:500],
                }
                continue
            except (ValueError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                survived.append(name)
                surviving_witnesses[name] = {
                    "case": index,
                    "expected": vectors[index],
                    "observed": None,
                    "total_differences": 0,
                    "error": str(exc)[:500],
                }
                continue
            total_differences = sum(a != b for a, b in zip(actual, vectors))
            witness = {
                "case": index,
                "expected": vectors[index],
                "observed": actual[index],
                "total_differences": total_differences,
            }
            if actual[index] != vectors[index]:
                killed.append(name)
                mutation_witnesses[name] = witness
            else:
                survived.append(name)
                surviving_witnesses[name] = witness

    return {
        "baseline_ran": True,
        "baseline_matched": len(mismatched_indices) == 0,
        "cases": len(vectors),
        "mismatch_count": len(mismatched_indices),
        "counterexamples": counterexamples,
        "killed": killed,
        "survived": survived,
        "build_failed": build_failed,
        "mutation_witnesses": mutation_witnesses,
        "surviving_witnesses": surviving_witnesses,
        "build_failed_witnesses": build_failed_witnesses,
        "regression_lock": _regression_lock(vectors, locked_indices),
    }
