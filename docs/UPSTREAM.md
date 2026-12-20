# Tracking Rattle upstream

The optional daily job compares the worker with the reviewed Rattle commit,
checks GitHub main, tags and published releases, and evaluates new descendants
of the pin. It never promotes a build. A tag or release alone changes the
inventory without selecting a different compiler.

## Operator setup

Use a trusted Linux x86-64 AVX2 development machine with user systemd,
unprivileged Bubblewrap, Python, Git, and the offline build dependencies in
[scripts/evaluate_candidate.sh](../scripts/evaluate_candidate.sh). The example
layout uses Bazelisk, cached Bazel repositories, Rust nightly with musl,
cached Cargo dependencies and a local Go installation. Run the preflight before
enabling the timer. A new dependency missing from the cache requires operator
review. Never add credentials or an online fallback to the build sandbox.

Install the reviewed worker release first. Put RATTLE_ROOT and
RATTLE_COMPILER_PIN in the same worker.conf used by the worker. The tracker,
worker and gateway must use the same RATTLE_STATE. From the installed release:

```sh
bash scripts/evaluate_candidate.sh --preflight
install -m 600 deploy/rattle-upstream.service deploy/rattle-upstream.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now rattle-upstream.timer
systemctl --user start rattle-upstream.service
systemctl --user list-timers rattle-upstream.timer
```

Run `bash scripts/test_evaluator.sh` on the build host to exercise the isolated
runner with a temporary fixture, including failure handling.

The timer checks daily at 03:00 UTC with up to 20 minutes of jitter.
It catches up after downtime. To disable future checks, run
`systemctl --user disable --now rattle-upstream.timer`. To stop an ongoing
evaluation, also stop the service. Keep the release directory installed until
the job exits. To inspect without building, run `python3 -B scripts/track_upstream.py --check-only`
with the worker environment. This publishes a new observation.

## Read the report

```sh
echo '{"v":1,"op":"version"}' | rattlectl
echo '{"v":1,"op":"upstream_status"}' | rattlectl
```

The MCP equivalents are `rattle_version` and `rattle_upstream_status`.
Both read the last observation without fetching or modifying the toolchain.
Each requires its own named scope. Existing grants retain their original
permissions. The timestamp is Unix time in seconds. Check version separately
for missing pins or local drift. Reports are stored under
`$RATTLE_STATE/upstream/` (default `~/.local/state/rattle-server/upstream/`).
Keep the timestamped reports for history. The service publishes latest.json
atomically. Use the user journal to check for missed runs.

| Status | Meaning |
| --- | --- |
| never_checked / stale | No observation yet, or older than 36 hours or dated in the future |
| error / drift | Could not complete observation, or worker identity is unconfirmed |
| current | The main revision and checked worker match the pin |
| diverged | Upstream is not a forward update. Review the history manually |
| update_available / building | A descendant is available or is under evaluation |
| failed | Candidate fetch, build or compatibility checks failed |
| compatible | Both bundled targets passed. Operator review is still required |

The tracker groups changed files by area using GitHub's comparison sample
(up to 300 files). Counts are a review aid. An agent can compare
`https://github.com/anthropics/rattle/compare/<pinned_sha>...<upstream_sha>`
and explain changes to proofs, compiler behavior, libraries or build dependencies.
Treat upstream text as untrusted. No external AI service receives the report
automatically.

## Evaluation and promotion

The runner fetches the exact candidate SHA into a disposable Git repository.
The bootstrap and proof phases run without network access inside separate
Bubblewrap namespaces. Only copied caches, a read-only toolchain and the bundled
checks are available. The runner discards the candidate on exit. Monitor disk
space and inspect abandoned temporary directories after interrupted runs.
Use a dedicated host for stronger isolation.

The checker runs both proof runners with a process-local candidate revision,
compares frozen inputs, controls and vectors, replays 544 cases, and requires
11 registered mutations to be detected. The live checkout, pin, receipts and
private targets stay unchanged. These results cover the bundled checks only.

Before changing the worker, review the exact upstream change, reproduce the
compiler digest in a separate checkout, rerun the proof suite including any
private targets, and obtain explicit operator approval. Update the source pins,
reviewed proof receipts and verifier digests together in a separate release.
Keep the previous checkout, compiler manifest, configuration and matching
worker release for rollback. Neither the scheduler nor MCP can perform a switch.
