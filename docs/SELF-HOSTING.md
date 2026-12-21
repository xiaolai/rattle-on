# Self-hosting Rattle On

Run the worker on a trusted Linux development host. Keep the Rattle toolchain outside your production application. Review every installed target and adapter before allowing agents to run it.

If you have the bundled image, [run the worker with Docker](DOCKER.md) and connect over stdio. The setup below covers a native installation with systemd.

[Worker setup](#operating-the-worker) · [Toolchain pinning](#pinned-worker) · [CLI walkthrough](#cli-walkthrough) · [Project registration](#register-a-trusted-project) · [Delegated access](#delegation-and-auditing) · [HTTPS setup](../deploy/HTTP.md)

## Operating the worker

Run the commands below from the repository root unless a step specifies another directory.

Use a trusted Linux account with Python 3.10+, Git, Go 1.22+, Bazel and the bootstrapped pinned Rattle checkout. See [engine.py](../rattle_server/engine.py) for the default path. Set RATTLE_ROOT via a systemd user override to change it. Install a Git archive at `~/.local/share/rattle-server/releases/<full-commit-sha>` and run `bash scripts/install.sh` there. To roll back, enter the previous release directory and run its own installer. Use `bash deploy/install.sh` on older releases that lack `scripts/install.sh`. Stop with `systemctl --user disable --now rattled.service`. Retain the private SQLite database under `~/.local/state/rattle-server`. Back up with SQLite backup and monitor free space. No automatic pruning.

One worker serves this account. Identical pending jobs share an ID. Finished jobs rerun on request. A service restart retries interrupted jobs once. Timeout is 20 minutes. Review failed jobs before retrying. Execution uses temporary directories and a shared trusted Bazel installation. This is not isolation against malicious projects. Use only within a single trust domain. The worker has no network listener. The optional HTTPS service accepts delegated requests. Receipts are local evidence without third-party signatures.

Fresh clones are standalone by design. They do not install hooks or enforce an operator's local merge policy. Run `python3 -B verification/check.py` from the repository root before deploying. In managed development environments, configure your merge gate to require this command.

Installer compatibility tests use [two bundled fixtures](../tests/fixtures) that preserve the installers, service units, and worker files needed to test both legacy locking methods. They run without Git history. The suite checks the frozen evidence, live Go and Python implementations, server tests and MCP transports. Install `uv` for the MCP tests, which use the locked dependencies and Python 3.11 or newer. The smoke test on the prover regenerates the formal proof.

## Pinned worker

Set `RATTLE_ROOT` and `RATTLE_COMPILER_PIN` in `~/.config/rattle-server/worker.conf`
for a dedicated checkout. The latter names a local sha256sum manifest with
the reviewed build/rattle digest. The pinned worker requires a clean tracked
and untracked Git tree before proving. The operator remains responsible for
ignored build dependencies and the Bazel installation. Inspect leftover
temporary packages after interrupted builds before resuming proofs.

## CLI walkthrough

Send one UTF-8 JSON object on stdin, close stdin and parse stdout. On a trusted SSH client use `ssh -T "$PROVER" rattlectl` with your own SSH destination. A successful request returns `{"v":1,"ok":true,"data":...}`. This acknowledges the request. Only a succeeded job with the intended receipt and matching input hashes counts as evidence.

```sh
echo '{"v":1,"op":"doctor"}' | rattlectl
echo '{"v":1,"op":"targets"}' | rattlectl
echo '{"v":1,"op":"predesign","target":"admission"}' | rattlectl
echo '{"v":1,"op":"status","id":"DESIGN_ID"}' | rattlectl
echo '{"v":1,"op":"result","id":"DESIGN_ID"}' | rattlectl
echo '{"v":1,"op":"audit","target":"admission","design":"DESIGN_ID","adapter":"go"}' | rattlectl
echo '{"v":1,"op":"result","id":"AUDIT_ID"}' | rattlectl
echo '{"v":1,"op":"verify","target":"admission","design":"DESIGN_ID","adapter":"go"}' | rattlectl
echo '{"v":1,"op":"result","id":"VERIFY_ID"}' | rattlectl
echo '{"v":1,"op":"cancel","id":"UNFINISHED_ID"}' | rattlectl
```

Use the returned IDs in place of placeholders. Poll until succeeded, failed or cancelled. Doctor reports worker lock ownership only. For an actual toolchain check run `python3 scripts/smoke_worker.py rattlectl` on the prover. A design result contains proof metadata, canonical vectors and a Markdown Atlas. Verification returns the source tree digest, design ID, vector hash, case count and detected mutations. Each ID is historical. Compare digests to the intended target before using any result. Never apply one to another revision.

## Register a trusted project

1. Add a named entry to [targets.json](../targets.json). Use paths relative to this release. Install immutable reviewed files only. The shipped example checks admission to freeze and verification across all 256 Boolean masks.
2. Supply a self-contained design with `atlas/README.md` and `prove.py --rattle-root PATH --out-dir NEW_DIR`. Follow [the proof runner](../verification/design/prove.py). Run the design once offline and install its reviewed deterministic proof_receipt.json as the expected result. Pin the toolchain, require Rattle success, verify zero escapes, cross-check an independent oracle and reject every named negative control for its intended proof failure. Emit canonical compact JSON plus LF for vectors and a proof receipt as in the example. Each row is an array of an input and one or more expected outputs.
3. Implement in any language. Put the implementation and [adapter.json](../adapters/python/adapter.json) in their own folder. A single source file reads a JSON array of inputs and writes the full rows in order. Use python, go or executable for a trusted standalone shebang script. List expected mutant IDs independently in targets.json. Declare each live replacement once with a unique ID and a zero-based case that must detect it. Complex builds require a reviewed adapter extension. Ensure the adapter executes actual production code.
4. Review and install a new release, then request design and verification. The server trusts installed runners to perform their declared checks. Agents cannot submit shell commands, paths or claimed passes over the protocol.

## Delegation and auditing

For a delegated SSH user, configure a restricted SSH identity with a forced
command to the absolute installed rattlectl path followed by --gateway.
Disable forwarding and interactive shell access for that identity. Use a
separate owner slug for each agent. Never supply the service account shell
or another agent's key to a delegated user.

```sh
python3 scripts/auth.py issue ci-example admission access --out /protected/new-key
python3 scripts/auth.py revoke ci-example
```

The first command creates a new 0600 file. Pass it privately to one agent
and set `RATTLE_KEY_FILE` in the MCP process. The second command removes all
grants for that owner, including rotated copies. Revocation applies to new
requests. It does not stop already accepted work. Use `--scopes` on issue to
limit the default twelve operations. The gateway accepts the key field over
stdin only. The local operator CLI does not require a key. Remote access
with a full SSH shell is equivalent to an operator, even with a client key.

Use capabilities for the operation list, jobs for the latest 50 visible
requests and audit with the same arguments as verify. An AUDITED result
includes the expected and actual row for each detected mutation. A failing
replay reports its first difference. Independent review should challenge
requirements and add new cases before relying on the evidence. Audit
coverage extends only to registered cases and mutants.

Private registrations live in `~/.local/share/rattle-server/private/<name>/`
with a `targets.json` relative to that directory. Keep names unique. Prepare
the package outside this directory, install it atomically, and restart the
worker to reload. Pin each production snapshot. Re-register when code changes.
Keep the registry and its execution environment under operator control.
