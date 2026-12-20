---
name: rattle-on
description: Design focused behavioral tests before implementing a change, replay them on real code, or run Rattle On predesign, audit and verification for a registered target. Use for $rattle-on, /rattle-on, counterexample design and historical bug backtests.
---

# Rattle On

Start with the user's goal in their language. Infer the affected behavior and test command from the repository. Ask only when an unresolved choice would change the expected outcome.

## Choose the smallest useful path

- **Show me how.** Run `python3 -B scripts/try_workflow.py` from this skill's directory. Explain one mismatch. Add `--extended` to compare the suites. This local example needs Python 3.11+ and no service. It supplies no product evidence.
- **Design tests only.** Stop after step 2 with runnable examples or a test plan, respecting the requested scope. A request for formal predesign still requires a successful proof.
- **Change or fix a project.** Follow the steps below. Use its native test runner even without a Rattle server. For a trivial change, one existing check may suffice.
- **Check a registered target.** Read [worker instructions](references/worker.md) before any submission. If the user only wants verification, reuse the matching frozen design and skip implementation. A missing registration limits remote evidence. Continue useful local checks.

## Workflow

1. **Predesign.** State what a user should observe, one way it could go wrong, and how to judge it independently. For a formal target, design the properties, oracle and negative controls before requesting a freeze. A new contract requires a new design.
2. **Design tests before implementation.** Read [test design](references/test-design.md). Choose the shortest distinguishing sequence, write down expected observations and select the real entry point. For a fix, run it against the broken version first when possible. Record a gap if that version is unavailable.
3. **Implement.** Work in the project's language. Preserve the agreed expectations. If the requirement changes, revisit the design and affected tests before continuing.
4. **Verify.** Run the focused checks on the real implementation. Keep required project gates and the full formal replay intact. Exercise a plausible wrong behavior in isolation when the test's sensitivity is uncertain. Report any surviving fault or untested boundary.
5. **Review and hand off.** Rerun affected checks after edits. Give the result first, then the behavior, evidence, revision, elapsed time if measured and remaining uncertainty. Separate local observations, worker receipts and release decisions. Respect repository rules and the user's publication scope.

Try `$rattle-on Fix the queue losing a pending upload after a disconnect. Show the failing sequence and keep the fast suite small.`
