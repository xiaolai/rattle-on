# Product acceptance

A client can inspect a contract, request a proven design, implement in an
independent language, audit an actual installed implementation and verify a
corrected revision. An audit reports the first counterexample or surviving
mutation. Only verify issues a passing implementation verdict. Both use the
same execution engine. Upstream requirements, UX judgment and review of
the formalization remain independent human or agent responsibilities.

## Identity and execution boundaries

Accept authenticated SSH or MCP Streamable HTTP over HTTPS. Require a
separate revocable key for each delegated client. For delegated SSH clients,
force a dedicated gateway command with no shell access. Never send the key as argv, store it in the spool, log it,
or make it part of an MCP tool schema. Scope each grant to named operations
and targets. Owners can read or cancel only their own jobs. The OS account
continues to administer its own jobs via the trusted local CLI.
A full shell on the service account carries operator authority regardless
of application controls. No unauthenticated network listener.

## Operator evidence

Keep job timestamps, attempts, source identity, error classes and result
digests. Provide a bounded history per owner, capabilities, cancellation
and durable recovery. Keep proof and implementation receipts separate.
Do not reuse unverified completed jobs. Quota exhaustion must not silently
drop a prior job. Exercise cold startup, bad keys, revoked keys, wrong owner,
restricted targets, interrupted jobs, replay and deliberate divergence.
