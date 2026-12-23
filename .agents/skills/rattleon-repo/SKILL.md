---
name: rattleon-repo
description: >-
  Maintenance workflow for the Rattle On repository itself (Go MCP/HTTP bridge,
  pinned Linux amd64 Rattle server/compiler, offline Docker worker, candidate
  evaluator, and self-admission proofs). Load before editing rattleon/main; use
  the global rattle-on skill when applying Rattle On to other projects.
---

# Rattle On Repository Maintenance

Rattle On is an ISC-licensed development server and MCP bridge (`mcp_bridge/`, `rattle_server/`, `adapters/`, `verification/`, `deploy/`) that compiles Rattle/AnTT specifications on Linux amd64 AVX2, validates them against an independent oracle, freezes JSON vectors, and verifies target-language adapters + mutants.

## 1. Repo Layout & Worktree Rule

- **Worktree hub:** Top directory is NOT a git repo; `main/` and `dev-docs/` are separate repos. Create linked worktrees with `./scripts/new-worktree.sh <name>` from the hub root (never nest worktrees). Keep `.env` at the hub root outside both repos and never read it.
- **Key directories in `main/`:**
  - `mcp_bridge/` & `go.mod` — Go MCP/HTTP bridge and CLI (`rattlectl`).
  - `rattle_server/` & `deploy/` — Python Rattle execution worker and pinned Docker image build (`LICENSE` included in container).
  - `adapters/` — Target-language replay adapters (`python/`, `go/`, `access/`, `audit/`).
  - `verification/` — Self-hosting Rattle specifications (`design/`, `access/`, `audit/`), `check.py`, `run_tests.py`, `smoke.py`.
  - `scripts/` — Smoke checks, evaluator, upstream Rattle tracker, installer (`install.sh`).
  - `skills/rattle-on/` — Portable user-facing `/rattle-on` workflow skill (keep separate from this repo-maintenance skill).

## 2. Verification, Smoke & Evaluator Commands

```bash
# 1. Self-verification gate (replays frozen proofs & production adapters)
python3 -B verification/check.py
python3 verification/run_tests.py
python3 verification/smoke.py

# 2. Bridge & worker smoke checks
python3 scripts/smoke_stdio.py
python3 scripts/smoke_http.py
python3 scripts/smoke_worker.py

# 3. Candidate & evaluator checks
python3 scripts/check_candidate.py --help
bash scripts/test_evaluator.sh
python3 scripts/track_upstream.py --help

# 4. Offline Docker demo check (Linux amd64 x86-64 with AVX2 only)
docker run --rm --init --network none xiaolai/rattle-on:51dc076 demo
```

## 3. Hard-Won Scars & Domain Invariants

- **Local `.legion/verification.yaml` stays gitignored:** Public clones have no Legion dependency. Managed checkouts provision `.legion/verification.yaml` from `$(git rev-parse --git-common-dir)/rattle-local/verification.yaml` via hooks. Verify with `git config --get core.hooksPath`, `git rev-parse --git-common-dir`, and `git check-ignore .legion/verification.yaml`.
- **Inherited MCP pipe shutdown:** Close inherited MCP pipes explicitly on exit/cancel even when a descendant process ignores shutdown, and keep bridge shutdown tests synchronized.
- **Keep root free of stray `auth.py` symlinks:** `scripts/auth.py` belongs under `scripts/`; do not reintroduce a root `auth.py` symlink or installer dependency.
- **Docker & licensing parity:** Keep ISC `LICENSE` copied into Docker image builds, keep pinned Docker Hub digests in sync with `docs/DOCKER.md` / `README.md`, and verify upstream Rattle compiler drift via `scripts/track_upstream.py`.
- **Linux amd64 AVX2 boundary:** Upstream Rattle compiles/runs on native Linux amd64 with AVX2 (`ssh:linux_avx2` for remote builds); Mac/ARM hosts run pure Python/Go tests and `verification/check.py` against frozen vectors or connect to a remote HTTPS worker.

## 4. Boundaries & Security Hygiene

- **Public ISC repo & untrusted-code boundary:** Rattle On uses an unmaintained upstream research compiler; keep it out of production, never run untrusted code through it, and never commit `.env` values, private tokens, SSH host aliases, or private IPs.
- **Never `git push` without explicit owner approval.**

## 5. References

- `README.md`, `docs/DOCKER.md`, `docs/SELF-HOSTING.md`, `targets.json`
