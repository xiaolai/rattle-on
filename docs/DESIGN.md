# Rattle On v1

An agent can request a design before writing an implementation. Any language
can consume the returned cases. A separate operation asks a trusted adapter
to build and run an installed implementation against that exact design.

## Remote MCP

The optional HTTPS service accepts stateless MCP messages at `/mcp`.
A bearer grant is required even for discovery. Each tool maps to a v1
operation and passes the request credential to the local gateway on stdin.
The gateway rechecks the grant, operation, target and job owner. HTTP clients
cannot select an executable, a remote host or the operator identity.
The [access model](../verification/access/atlas/README.md) covers the authorization
decision. Transport behavior and isolation are tested independently.

## Protocol

Send one JSON object on stdin to `rattlectl` locally or over authenticated SSH.
Set `v` to `1` and choose an `op` from the table.

| Operation | Additional fields |
| --- | --- |
| `doctor`, `version`, `upstream_status`, `capabilities`, `targets`, `jobs` | None |
| `predesign` | `target` |
| `verify`, `audit` | `target`, `design` (a successful predesign job ID), `adapter` |
| `status`, `result`, `cancel` | `id` (job ID) |

Send `{"v":1,"op":"version"}` for the last observed and pinned Rattle revisions.
Send `{"v":1,"op":"upstream_status"}` for the cached upstream check.
A version state of `unavailable` means the installation could not be confirmed.
Both operations read local data without starting a fetch, build or upgrade.
They require their respective scopes. Existing grants keep their original
permissions. Check `capabilities` for authorized operations.

Receipts carry input hashes and
artifacts. A mismatched or missing design cannot pass. No shell strings, paths,
uploaded code or self-attested verdicts are part of the request.

## Admission

An operator installs trusted target directories. The worker checks the target
digest before and after execution. Target programs own the Rattle invocation,
toolchain pin, independent oracle and named negative controls. A freeze requires
positive evidence of a proof, no escapes, agreement with the oracle and all
negative controls rejected as expected. Require a nonempty vector set.
A verification receipt additionally requires matching identities, successful
live execution, exact case equality and detection of every registered mutant.
Failure to build is never a kill. Emit a first differing case for debugging.

## Durability and scope

One worker per private SQLite spool. Acknowledge only committed jobs. Coalesce
identical in-flight requests. Interrupted jobs can be retried on restart.
Publish artifacts atomically with the verdict. A cancelled job cannot publish
late results. Bound execution time and log size. Multiple readers use the same
OS account. This is a trusted single-operator service. Do not grant remote
shell accounts to untrusted callers. No anonymous access, GitHub Actions,
automatic project discovery or cross-user trust in v1.

## Acceptance risks

Exercise the installed Rattle compiler, two languages, one wrong implementation,
corruption, restart, input drift, timeout and cancellation. Reproduce every
decision mask against the live admission code. Check mutations independently.
An unsuccessful proof leaves the design unfrozen. Preserve the existing proof
installation. Roll back by stopping the user service and restoring the prior
release. Keep previous receipts readable.

## Review decisions

1. Hash design and adapter separately. An implementation change invalidates
   verification for that adapter and leaves design content reusable.
2. Require exact, nonempty control and mutant inventories with unique IDs.
   Each mutant must fail at a designated valid case.
3. Check stored artifact digests on both retrieval and consumption.
4. Complete only a running attempt with the expected attempt number. Bound
   recovery and stop process groups on cancellation and timeout.
