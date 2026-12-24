# Changelog

All notable changes to Rattle On are documented in this file.

## 2026-12-24

### Added
- **First-class Rust and Cargo replay adapters (`#2915`):**
  - Added bundled Rust `admission` adapter (`adapters/rust/adapter.json`, `adapters/rust/main.rs`) and registered `"rust"` in `targets.json`, `scripts/install.sh`, and `scripts/smoke_worker.py` (256 cases and 3 mutants: `skip-oracle`, `skip-real`, `skip-replay`).
  - Added unified replay execution (`rattle_server/replay.py`) supporting both single-file `rustc` and Cargo crate/workspace adapters (`Cargo.toml` / `Cargo.lock` with `--offline` safety).
- **Docker image Rust toolchain (`deploy/docker/Dockerfile`, `deploy/docker/launch.py`):**
  - Installed `cargo` and `rustc` in the Debian `trixie-slim` container image and extended the offline `demo` launcher to verify Python, Go, and Rust adapters.
- **Repository skill (`#2894`):** Added project-specific `.agents/skills/rattleon-repo/SKILL.md`.
- **Changelog:** Added `CHANGELOG.md` in the repository root.

### Changed
- **Fail-closed `build_failed` status (`#2915`):** Separated compiler/build failures (`build_failed`) from surviving mutants (`survived`) across `rattle_server/replay.py` and `rattle_server/service.py`.
- **Cargo build hardening (`#2915`):**
  - Added file locking on the shared `CARGO_TARGET_DIR` outside `engine.py:tree()` and resolved target directories cleanly (`rattle_server/engine.py`, `rattle_server/replay.py`).
  - Gated `[lib] proc-macro` targets (`allow_build_rs` operator approval required).
  - Bounded captured `stderr` output during replay builds and persisted the incremental `mtime` floor.

### Fixed
- **Verification `PATH` ordering (`#2842`):** Updated `verification/check.py` (`_ensure_tool_path`) to append missing fallback tool directories rather than prepending them, preventing shims (such as `~/.pyenv/shims`) from hijacking existing `PATH` binaries.

## 2026-12-21

### Added
- **ISC License (`0f871f9`):** Licensed Rattle On's original code and documentation under the [ISC License](LICENSE) and included `LICENSE` in the Docker build context (`deploy/docker/build.sh`, `README.md`).
- **Docker distribution & one-command launchers (`b21bd3d`, `51dc076`, `3bdba8f`, `8a69632`, `a95969c`, `027cbe3`, `aae55f8`):**
  - Packaged the pinned Rattle compiler (`3237c1496bb7566637d2bacf51c67d8c984d4e56`), Bazel `9.3.1` SHA-256 verification, and offline worker for Linux `amd64` AVX2 (`deploy/docker/build.sh`, `deploy/docker/smoke.sh`, `deploy/docker/Dockerfile`).
  - Added `deploy/docker/launch.py` (`demo` and `mcp` entrypoints) with supervised worker lifecycle and pipe cleanup (`b1bffaa`), plus `docs/DOCKER.md` and `docs/mcp-docker-hub.json`.
- **Formally proved audit verdict policy (`b28ce0b`):** Added `verification/audit/` (Rattle spec, independent oracle, frozen 64-case vectors), `adapters/audit/`, diagnostic replay, and `proof_delta` reporting across `rattle_server` and `mcp_bridge`.

### Changed
- **Installer cleanup (`49961c1`):** Removed the legacy root `auth.py` symlink and its installer requirement (`scripts/install.sh`).

### Fixed
- **Launchd verification `PATH` (`3c297b0`):** Resolved `go`, `uv`, and Python 3.10+ under minimal `launchd` `PATH` environments in `verification/check.py` and `verification/run_tests.py`.

## 2026-12-20

### Added
- **Initial release (`85d8740`):** Rattle On worker (`rattle_server`, `rattlectl`), MCP stdio and Streamable HTTP bridges (`mcp_bridge`), bundled `admission` and `access` formal specifications, Python and Go adapters, `rattle-on` agent skill (`skills/rattle-on`), upstream tracking scripts, and verification suites.
