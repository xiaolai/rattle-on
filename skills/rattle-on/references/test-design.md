# From a requirement to a small test

Fill in one line per distinct risk. Reuse the project's test files or task notes. A separate document is optional.

| Behavior at risk | Real entry point | Short action sequence | Independent expectation | Wrong behavior exposed | When to run |
| --- | --- | --- | --- | --- | --- |
| Retrying an upload | Queue's public poll method | Add A → poll → disconnect before acknowledgment → poll | Both polls return A | A disappears on the first poll | On queue changes |
| Duplicate enqueue | Same method | Add A twice → poll | Exactly one A | Two copies in a batch | On queue changes |
| Acknowledged work | Same method | Add A → poll → acknowledge A → poll | Final poll is empty | Completed item reappears | On queue changes |

For these examples a disconnect drops the acknowledgment. If reconnecting recreates the process, include an actual reopen of the store. The bundled lesson only models the missing acknowledgment.

## Pick a useful boundary

Write the expected observation before reading back the result. Derive it from a requirement, independent calculation, small reference model or explicit user example. Avoid deriving expected values from the function being tested. If requirements conflict, isolate the choice instead of guessing.

Use the smallest real entry point that can expose the risk. A reducer can check legal transitions. A persistence claim needs a write and read. A retry race needs delayed replies and attempt identity. A focus request alone cannot establish that the OS moved focus. Control external clocks, devices and transports where needed and name those substitutions.

For a fix, look for a specific failing assertion on the prior implementation and the same assertion passing after the repair. Missing APIs, build errors, timeouts in setup and unrelated failures are inconclusive. For a new feature, use a negative example or a plausible fault in a disposable copy. Keep changes out of the user's working files. Require the intended failure signal. Avoid adding a test just to raise a count.

## Keep feedback fast

- **During edits** run the relevant short traces. Prefer deterministic scheduling, fixed seeds and minimized counterexamples. Retain at least one witness per distinct risk, including important risks without past examples.
- **Before integration** run required checks, neighboring behavior and the full registered replay and mutation inventory when applicable. A fast subset cannot issue a formal verdict.
- **Periodically or when the verifier changes** try broader combinations, costly integrations and historical pairs. Move redundant permutations here when they add no distinct signal. Measure time and flaky failures. Never silently weaken mandatory checks or change frozen inputs.

A useful stopping rule is that the important failure modes each have a witness, the relevant checks pass, and the next proposed case adds no new boundary or fault. Report any gap that remains within the time budget. For the lesson, three traces and 781 enumerated traces expose the same three seeded faults. Other failure modes may need other tests.

## Historical evaluation

Freeze the cases, revisions, checker and budget. Compare the same behaviors across versions. Record each distinct defect once, along with the failing observation, passing counterpart and test source. Keep untested and inconclusive cases in the denominator. Separate pre-existing checks, new properties and targeted regressions, reporting their overlap. If the fixes informed the tests, label the result retrospective. For prospective evidence, freeze the suite before new defects are disclosed and track independent escapes and false alarms too.
