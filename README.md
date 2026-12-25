# Rattle On

**Prove a design before you build it. Check the code you ship against the same design.**

Rattle On is a development server for engineers and coding agents. It uses [Rattle](https://github.com/anthropics/rattle) to check a small, executable model of a rule, then gives you a set of inputs and expected outputs you can reuse across implementations. Your application can stay in Go, Python, Rust, or another language with a suitable adapter.

**Current release:** `v0.0.2` (see [VERSION](VERSION) and [Changelog](CHANGELOG)).

[Run with Docker](#run-with-docker) · [Try the example](#quick-start) · [Try the skill](#try-the-rattle-on-skill) · [See the results](#how-many-known-bugs-did-the-tests-catch) · [Connect an agent](#connect-a-coding-agent) · [Register a project](#bring-your-own-project) · [Host a worker](docs/SELF-HOSTING.md) · [Changelog](CHANGELOG)

## Run with Docker

> [!WARNING]
> [Upstream Rattle](https://github.com/anthropics/rattle#rattle) is an unmaintained research preview and has not been security audited. Use Rattle On in a trusted development environment. Keep it out of production and never run untrusted code through it.

The [Docker Hub image](https://hub.docker.com/r/xiaolai/rattle-on) includes Rattle On and the precompiled Rattle toolchain. You can skip cloning this repository and building Rattle.

**1. Check your machine.** Use Docker on **native Linux amd64 (x86-64) with AVX2** and allow **30 GB of free disk space**. The bundled examples passed with container memory limits of 4 GiB and 8 GiB. Other workloads may need more memory.

On a Mac or ARM machine, run the demo on a compatible Linux host. To keep your agent on your own machine, [connect to a worker configured for HTTPS](#connect-a-coding-agent). The Docker demo alone does not expose an HTTPS endpoint.

**2. Run the demo.** Docker downloads the image (about 3.58 GB) on the first run. The demo itself runs offline.

```sh
docker run --rm --init --network none xiaolai/rattle-on:0.0.2 demo
```

Look for **`Demo passed`**. The demo proves the bundled `admission` rule, replays 256 cases in Python, Go, and Rust, catches three deliberate mistakes in each language, and checks the MCP connection. Docker removes the container when it exits.

If Docker can't find `demo` or starts the Python SDK's `mcp` command, [refresh the cached image](docs/DOCKER.md#refresh-the-cached-image).

### Connect over stdio

**3. Connect your agent on the Linux host.** Each session starts a temporary worker with full operator access. Use a trusted MCP client that supports the `mcpServers` format. If you skipped the demo, run `docker pull xiaolai/rattle-on:0.0.2` first to avoid a timeout during download.

[Download the JSON configuration](https://raw.githubusercontent.com/xiaolai/rattle-on/main/docs/mcp-docker-hub.json) or copy it below. If you already have servers configured, add just the `rattle` entry to your existing `mcpServers` object.

```json
{
  "mcpServers": {
    "rattle": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--init", "--network", "none", "xiaolai/rattle-on:0.0.2", "mcp"]
    }
  }
}
```

**4. Check the connection.** Save the configuration and reconnect the `rattle` server or restart your client. Give your agent this prompt.

> Call `rattle_doctor` and tell me whether the worker is running. Then call `rattle_targets` and tell me whether the bundled `admission` target is available.

Expect `running` from the worker and `admission` in the target list.

The temporary worker discards jobs and results when the session ends. To save them, [start a persistent worker](docs/DOCKER.md#start-a-persistent-worker). To check your own code, [register your project](docs/SELF-HOSTING.md#register-a-trusted-project). For a disconnected machine, [load an archive](docs/DOCKER.md#load-and-start-the-worker).

## Why Rattle On?

Suppose a chat client receives a **read** receipt before a delayed **delivered** receipt. Should the message move backward from *Read* to *Delivered*?

A coding agent can implement either behavior and write tests that agree with its choice. Two clients could pass their own tests and still disagree about what to display. Decide the rule first. For example, once a message is read, a late delivery event must leave it read.

Rattle On helps at two points where that decision matters.

- **Predesign** gives you a chance to find contradictions in the rule while it is still cheap to change. State the property, prove it for the model, and check the model's answers against an independently written reference.
- **Verification** checks each implementation against the same expectations. Replay the agreed cases against real code, then deliberately introduce known mistakes to check whether the cases catch them.

The chat example illustrates how to choose a rule. The [runnable example below](#worked-example-when-can-we-trust-a-verdict) uses Rattle On's own verification policy.

## What is Rattle?

[Rattle](https://github.com/anthropics/rattle) is a new open-source research project from Anthropic. Its [initial release](https://github.com/anthropics/rattle/commit/3237c1496bb7566637d2bacf51c67d8c984d4e56) is dated **December 17, 2026 (UTC)**. It combines a Rust-like programming language, a compiler, and a proof assistant called **AnTT**. The project's goal is to let developers prove that a program meets its specification all the way down to the machine code a processor runs.

In Rattle, you can write a **contract** alongside a function. A `requires` clause states what must be true when the function is called. An `ensures` clause states what the function promises to return. A machine-checked proof establishes that the promise holds for every input covered by the assumptions.

Take the chat example above. A test might check what happens when *Delivered* arrives after *Read*. A contract can go further and require that **once a message is read, no valid receipt can move it backward**. Proving that property for the transition function covers every receipt in the model. You still need to check that the model includes every kind of receipt your clients actually receive.

## What does Rattle On add?

**Rattle On** is a separate project that lets you use Rattle for predesign and verification while keeping your application in its existing language. A trusted worker runs the proof toolchain, compares the model's outputs with an independent reference called an *oracle*, and saves the agreed cases. A developer or agent can later ask the worker to replay those cases against each implementation.

The frozen cases are ordinary JSON. You can read the [frozen cases](verification/design/vectors.json), run them in another language, and keep them as regression tests. You need the pinned Rattle toolchain to regenerate the proof. Your deployed application needs no connection to the worker.

## How it works

Start at **Requirements** in the upper left. Before you write production code, use the [Rattle On skill](#try-the-rattle-on-skill) to design a short test that would expose a likely mistake. Once you implement the rule, run the test locally against the real code. The worker checks the revision your operator registers.

![A failed proof leads back to predesign. After freezing the cases, design tests and implement the rule. Failed tests or verification lead back to implementation. A successful verification gives the team a receipt to review before release.](docs/assets/rattle-on-workflow.png)

[Mermaid source](docs/assets/rattle-on-workflow.mmd)

| Stage | What happens | What you get |
| --- | --- | --- |
| **1. Predesign** | The worker proves the registered specification, checks the oracle, and runs negative controls to confirm that invalid designs fail as expected. | A frozen design ID, proof metadata, expected results, and a readable guide to the decisions. |
| **2. Design tests** | You or your agent choose a likely mistake and the shortest sequence that would reveal it. | A focused test with an expected outcome derived from the rule. |
| **3. Implement** | Write the code in your usual language and run the focused tests. Once they pass, an operator registers the reviewed source and adapter. | A specific revision that the worker can execute. |
| **4. Audit** | The worker compares actual and expected outputs, then runs deliberately altered copies of the source. | The first mismatch, a mutation that went undetected, or an audit report showing which cases caught the changes. |
| **5. Verify** | The worker checks the installed revision against the frozen design using the same replay and mutation checks. | A verification receipt tied to the design, cases, and implementation hashes. |

Audit helps diagnose a problem. Only a successful `verify` job issues a `VERIFIED` verdict. The release decision stays with your team.

## Worked example: when can we trust a verdict?

The bundled `admission` target answers two questions. Can we freeze this design? Can we accept this implementation?

The [Rattle specification](verification/design/rattle/src/main.rt) requires four conditions to freeze a design. The proof must pass, no proof obligation may be skipped, the oracle must agree, and the negative controls must work. Verification also requires matching input identities, execution of the real implementation, matching outputs, and detection of every registered mutation.

Those eight yes-or-no checks give **256 possible combinations**. The [independent oracle](verification/design/oracle.py) checks every combination. Each row in the [resulting file](verification/design/vectors.json) is `[input mask, freeze, verify]`, where `1` means yes. The [decision guide](verification/design/atlas/README.md) explains which bit represents each check.

| Input mask | What happened | Freeze | Verify |
| --- | --- | --- | --- |
| 11 | The proof passed, but the oracle disagreed. | No | No |
| 15 | The design checks passed. Implementation evidence is still missing. | Yes | No |
| 127 | Everything passed except mutation testing. | Yes | No |
| 255 | All eight checks passed. | Yes | Yes |

**Would the tests catch a missing oracle check?** The [Go adapter](adapters/go/adapter.json) deliberately removes that requirement in a temporary copy. For input `11`, the altered code returns `[11,1,0]` instead of `[11,0,0]`. That single row catches the bug. If the altered code passed the designated case, verification would fail.

### Quick start

To generate a fresh proof on Linux x86-64 with AVX2, [run the Docker image offline](docs/DOCKER.md). It includes the compiled Rattle toolchain and the Rattle On worker.

From the repository root, try the same four inputs with either implementation. This takes only Python 3 or Go 1.22+ and requires no running server.

```sh
echo '[11,15,127,255]' | python3 adapters/python/policy.py
echo '[11,15,127,255]' | go run ./adapters/go
```

Both commands produce the same JSON values.

```json
[[11,0,0],[15,1,0],[127,1,0],[255,1,1]]
```

For the complete local check, install Python 3.11+, Go 1.22+, and `uv`, then run this command from the repository root.

```sh
python3 -B verification/check.py
```

This checks the saved proof artifacts, replays the 256 admission cases in each language, 64 [audit verdict](verification/audit/atlas/README.md) cases in Python, and 32 [access policy](verification/access/atlas/README.md) cases in Python, tests 20 source mutations (5 access, 6 audit, and 3 admission mutations per language across Python, Go, and Rust, which share the 256 admission inputs), and runs the server and MCP test suites. To generate a fresh proof, use a [configured worker](docs/SELF-HOSTING.md).

## What a passing result means

| Evidence | What it establishes | What still needs review |
| --- | --- | --- |
| Formal proof | The model satisfies its stated properties under its assumptions. | Do those properties express the intended requirement? |
| Oracle agreement | The model and an independent reference agree on the checked inputs. | Do both share a mistaken assumption? |
| Replay | The registered implementation produced the expected outputs for the frozen cases. | What happens outside those cases or in the surrounding application? |
| Mutation testing | The cases detected each registered change at its designated input. | Which plausible mistakes are missing from the mutation list? |

The 256 cases exhaust the example's eight Boolean inputs. They say nothing about whether a real system collected those inputs correctly. A proof of the model does not transfer automatically to a Go or Python program. For a chat client, you would still need to test network behavior, persistence, and what users actually see.

## Try the Rattle On skill

Before changing your code, a coding agent using the [Rattle On skill](skills/rattle-on/SKILL.md) asks **“What test would catch this mistake?”** It works with your project's test runner. A [connected worker](#connect-a-coding-agent) adds formal predesign and verification of registered code.

Suppose an upload disappears after a network interruption. Ask the agent to design a test first.

> $rattle-on Design tests only. An upload must stay pending until the server acknowledges it. Show the shortest sequence that exposes a lost upload.

A useful test queues one item, polls twice without an acknowledgment, and expects the item both times. **The second poll is the key.** A queue that discards the item on the first poll still passes a test that checks only the first response.

When you ask for a fix, the agent can [test the real queue](skills/rattle-on/references/test-design.md), show the failure, change the code, and rerun the same test. Keep short checks like this in the edit loop. Run the full set of required checks before integration.

### Try the offline lesson

From the repository root, run the lesson with Python 3.11 or later. No server is required.

```sh
python3 -B skills/rattle-on/scripts/try_workflow.py --extended
```

Three short sequences and 781 generated sequences both catch all three deliberate faults in the example queue. Try removing the second poll in a scratch copy to see which fault escapes.

### Install the skill

To install in Codex, copy the entire skill folder into your skills directory. This command leaves any existing installation untouched.

```sh
dest="${CODEX_HOME:-$HOME/.codex}/skills/rattle-on"
if mkdir -p "$(dirname "$dest")" && mkdir "$dest"; then
    cp -R skills/rattle-on/. "$dest/"
fi
```

Start a new session in your project and try one of these prompts.

- `$rattle-on Design tests only. A late delivery receipt must never move a read message backward. Show the smallest failing sequence.`
- `$rattle-on Fix the retry bug in this queue. Demonstrate the failure, then run the focused tests on the fix.`
- With a [connected worker](#connect-a-coding-agent), try `$rattle-on Run predesign for admission and verify its registered Go adapter. Report the evidence and its limits.`

Other skill clients can load the same folder using their own invocation syntax.

### How many known bugs did the tests catch?

We tested the approach behind this skill on **100 previously fixed bugs** selected from 63 commits. A bug counted once if the same check failed for the expected reason before the fix and passed afterward.

![Original checks caught 5 of 100 bugs. Behavioral checks added 77 for a total of 82. Targeted regression tests added 15 for a total of 97. Three cases were inconclusive.](docs/assets/rattle-on-benchmark.png)

<details>
<summary>How we counted overlapping results</summary>

| Checks included | Additional bugs caught | Total caught |
| --- | ---: | ---: |
| Existing frozen cases and model checks | 5 | 5/100 |
| Add behavioral checks across inputs and event orders | 77 | 82/100 |
| Add regression tests for specific failures | 15 | **97/100** |

The original checks exercised the relevant behavior for only 13 bugs. They caught 5 and missed 8. For the other 87, the first step was to find a way to trigger the behavior.

Targeted regression tests caught 72 bugs. The behavioral checks had already caught 57 of them, so only 15 increased the total. Three inconclusive cases stayed in the denominator.

</details>

**This was a retrospective test.** We knew the fixes when designing the checks. Some tests used isolated components with simulated dependencies. The result measures regression coverage on this private sample and cannot predict how often the skill will find new bugs. The offline lesson above is a separate example.

### How small can the fast suite be?

On a subset of six bugs, we reduced the number of observations per revision from **60 to 9**. Both suites caught all six. Median runtime on the same fixed revision fell from **2.76 s to 1.17 s** across three local runs per suite.

Before moving a test out of the fast suite, ask which failure would slip through without it. In the queue example, that question tells you to keep the second poll.

## Connect a coding agent

For local Docker sessions, [connect over stdio](#connect-over-stdio).

If your operator already runs Rattle On, use an MCP client that supports **Streamable HTTP** and bearer authentication. The client needs network access and a trusted TLS certificate for the endpoint. It can run without a local installation of Rattle, Python, or SSH.

| Setting | Value |
| --- | --- |
| Transport | Streamable HTTP |
| URL | Your operator's endpoint, for example `https://mcp.example.org:8443/mcp` |
| Authentication | Bearer token from the client's secret store, or a custom `Authorization: Bearer <secret-key>` header |

Keep the key out of prompts and source files. Once connected, try this prompt.

> Check my available targets and permissions. If I have access to admission, run predesign and wait for the result. Explain why case 11 must fail to freeze. Audit the Go adapter against that design, then verify it. Report the design ID, source hashes, case count, and mutations detected. If a step fails, show me the first failure.

The agent can discover permissions with `rattle_capabilities` and projects with `rattle_targets`. It submits work with `rattle_predesign`, `rattle_audit`, and `rattle_verify`, then checks `rattle_status` and `rattle_result`. A job ID acknowledges submission. Check the completed result before relying on it.

See [MCP configuration](mcp_bridge/README.md) for HTTPS and local stdio, or [the CLI walkthrough](docs/SELF-HOSTING.md#cli-walkthrough) for local and SSH access.

## Bring your own project

1. **Pick one decision.** Good starting points include a state transition, a permission check, or a conflict resolution rule. Write down an input that must be rejected.
2. **Freeze the design.** Write a Rattle specification and a separate oracle. Include a deliberately invalid design as a negative control. Have the operator register the reviewed design, then run predesign and save the frozen design ID.
3. **Design the tests.** Pick a short sequence that would expose each important mistake. Record the expected observation and which production entry point to exercise. See the [queue example](skills/rattle-on/references/test-design.md).
4. **Implement and test.** Run the focused tests against your implementation. Provide an adapter that runs your implementation and name the mistakes you expect the cases to catch. The bundled runners support Python, Go, Rust, and standalone executable scripts. More complex builds need a reviewed adapter extension.
5. **Register and run.** Have the operator install the reviewed implementation and adapter. Run audit and verify against the design ID from step 2.

Agents can request registered targets. They cannot upload arbitrary code, supply shell commands, or point the worker at a local checkout. After changing your implementation, register the new revision and verify it again.

See the [registration guide](docs/SELF-HOSTING.md#register-a-trusted-project), [target registry](targets.json), and [example proof runner](verification/design/prove.py).

### Local Go module runner (`client.runner`)

For opt-in local Go module checks configured via `.rattleon/project.json`, run `python3 -m client.runner --project <path>`. Starting in **`v0.0.2`**, CLI exit codes are fail-closed:

| Exit code | Report status (`run.status`) | Meaning |
| --- | --- | --- |
| `0` | `VERIFIED` | All checks passed **and** `proof_status == "proved"` (or `DIAGNOSTIC_PASS` only when `--allow-diagnostic-pass` is explicitly passed). |
| `2` | `DIAGNOSTIC_PASS` | Replay and registered mutations passed, but `proof_status != "proved"` (default fail-closed exit). |
| `1` | `DIAGNOSTIC_FAIL`, `ERROR`, `INVALID_EVIDENCE`, argument error, or other | Replay mismatch, surviving/inconclusive mutant, build/runtime error, drift, invalid evidence, or malformed CLI invocation. |

Pass `--allow-diagnostic-pass` (exact flag; abbreviations are disabled) when a CI or local diagnostic workflow wants `DIAGNOSTIC_PASS` to exit `0`; the JSON report always keeps `"status": "DIAGNOSTIC_PASS"` unchanged, and failure/error/invalid-evidence/usage-error exits always return `1` (exit `2` is reserved strictly for `DIAGNOSTIC_PASS`).

## Self-hosting and reference

The worker runs on a trusted Linux host. It executes installed code within a single trust domain. An optional HTTPS service gives agents scoped, revocable access.

- [Upstream tracking](docs/UPSTREAM.md) explains daily checks, isolated candidate evaluation, and the read-only `rattle_version` and `rattle_upstream_status` tools.
- [Self-hosting guide](docs/SELF-HOSTING.md) covers the pinned toolchain, installation, rollback, CLI, and access grants.
- [HTTPS deployment](deploy/HTTP.md) covers TLS, the MCP service, and upgrades.
- [Architecture and protocol](docs/DESIGN.md) describes the worker, jobs, and evidence.
- [Acceptance criteria](docs/PRODUCT.md) explains how to evaluate the service.

## License

Rattle On’s original code and documentation are available under the [ISC License](LICENSE). You may use, copy, modify, and distribute them for any purpose, with or without a fee. Keep the copyright and permission notices in all copies.

Upstream Rattle and other third-party components in the Docker image retain their own licenses.
