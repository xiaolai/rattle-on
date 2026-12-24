# Run Rattle On offline with Docker

Use Docker on **native Linux x86-64 with AVX2** and allow **30 GB of free
disk space**. The bundled examples passed with container memory limits of
4 GiB and 8 GiB. Other workloads may need more memory.

> [!WARNING]
> Use Rattle On only for trusted development. Keep it out of production and
> never run untrusted code through it. Upstream Rattle is an unaudited research preview.

## Run the demo

Use the Docker Hub image below. Its tag identifies the bundled worker revision.
The distribution adds the `demo` and `mcp` launchers to that worker. An older
local build from the Git commit alone lacks these commands.

```sh
docker run --rm --init --network none xiaolai/rattle-on:79de569 demo
```

Look for **`Demo passed`**. The demo proves the bundled `admission` rule, replays 256 cases in Python, Go, and Rust, catches three deliberate mistakes in each language, and checks the MCP connection. Docker removes the container when it exits.

Docker needs network access to download the image once. The container runs
offline. On a disconnected host, [load an archive](#load-and-start-the-worker)
and substitute `rattleon:local` for `xiaolai/rattle-on:79de569`.

### Refresh the cached image

If a local build already uses the same tag, pull the published image and
check that both launchers resolve under `/usr/local/bin`.

```sh
docker pull xiaolai/rattle-on:79de569
docker run --rm --init --network none xiaolai/rattle-on:79de569 sh -ec 'command -v demo; command -v mcp'
```

The Docker Hub manifest tested with both commands is
`sha256:cfb74bbb54103238beaa9aff03f022f73e48266766f0e0b414c5ae9469feb261`.

## Connect a trusted coding agent

Paste this into your MCP client's configuration. Each stdio session starts a
fresh worker. Jobs and results disappear when the container exits.

```json
{
  "mcpServers": {
    "rattle": {
      "command": "docker",
      "args": ["run", "--rm", "-i", "--init", "--network", "none", "xiaolai/rattle-on:79de569", "mcp"]
    }
  }
}
```

If the client times out during the first download, run
`docker pull xiaolai/rattle-on:79de569` before reconnecting.
Keep `-i` for stdin and omit `-t` so terminal formatting stays out of the protocol.

This connection has full worker operator access. Use it only with trusted
clients and reviewed projects. Never give untrusted clients Docker access.
For scoped credentials, see [delegated access](SELF-HOSTING.md#delegation-and-auditing).

## Start a persistent worker

Omit the image command to run the default worker. Mount a named volume
to keep jobs and results across sessions.

```sh
docker pull xiaolai/rattle-on:79de569
docker run -d --name rattleon --network none --init \
  -v rattleon-state:/home/worker/.local/state/rattle-server \
  xiaolai/rattle-on:79de569
docker inspect --format '{{.State.Health.Status}}' rattleon
```

The worker runs as a non-root user with no network access or published ports.
The named volume `rattleon-state` stores jobs and results.
Repeat `docker inspect` until it reports `healthy`. If the worker exits or
stays unhealthy, check `docker logs rattleon` and confirm the host exposes
AVX2 with `grep -qw avx2 /proc/cpuinfo && echo AVX2`.

## Prove the example

The health check only confirms the worker is running. To exercise the
compiler and test the MCP connection, run both checks.

```sh
docker exec rattleon python3 scripts/smoke_worker.py rattlectl
docker exec rattleon python3 scripts/smoke_stdio.py
```

The first check generates a fresh proof for `admission`, replays 256 cases
each in Python, Go, and Rust, and detects three deliberate mistakes per language.
Look for `python 256`, `go 256`, and `rust 256` followed by the detected mistakes.
The second checks the MCP tool inventory and prints `doctor OK` after
calling `rattle_doctor` successfully.

To list installed targets, pipe a single JSON request into the CLI.
Use the same prefix for the other [CLI examples](SELF-HOSTING.md#cli-walkthrough).

```sh
echo '{"v":1,"op":"targets"}' | docker exec -i rattleon rattlectl
```

To connect your MCP client to this running worker, replace the `args` array
in the [stdio configuration](#connect-a-trusted-coding-agent) with
`["exec", "-i", "rattleon", "rattle-mcp"]`.

## Keep your results

Use `docker stop rattleon` and `docker start rattleon` to pause and resume
the worker. To replace it, stop it, run `docker rm rattleon` and repeat the
start command with the same named volume. The volume retains jobs and
results until you remove it. Run only one worker against it at a time,
back it up before upgrades and monitor disk space. There is no automatic pruning.

## Load and start the worker

Use this method instead of pulling from Docker Hub. Get `rattleon.tar.gz`
and its checksum from a trusted distributor. From the directory containing
both files, run the following commands. Stop if the checksum fails.
Loading the archive replaces any existing `rattleon:local` tag.

```sh
sha256sum -c rattleon.tar.gz.sha256 && docker load -i rattleon.tar.gz
```

```sh
docker run -d --name rattleon --network none --init \
  -v rattleon-state:/home/worker/.local/state/rattle-server \
  rattleon:local
docker inspect --format '{{.State.Health.Status}}' rattleon
```

Repeat `docker inspect` until it reports `healthy`, then [prove the example](#prove-the-example).

## Build and check a distribution archive

Maintainers need a native Linux amd64 AVX2 builder with Docker BuildKit,
Git, Bash, Python 3, uv, and network access for package downloads. Start
from a reviewed Rattle repository containing commit
`3237c1496bb7566637d2bacf51c67d8c984d4e56` and its prebuilt
`rattle/build/rattle`. Supply the Linux x86-64 Bazel 9.3.1 executable,
not a Bazelisk launcher. Both binaries must match the checked-in SHA-256
pins. A different bootstrap can produce a different digest. Review new
binaries and update the pins deliberately before rebuilding.

Run from the Rattle On repository root. The builder reads committed files
from HEAD and packs just the pinned upstream Git objects. It never copies
an installed worker's state, personal build caches or Git configuration.
The warm-up compiles the bundled example with the runtime user's Bazel
cache. The offline test uses a new disposable container with no volumes.

```sh
set -euo pipefail
deploy/docker/build.sh /path/to/upstream /path/to/bazel
deploy/docker/smoke.sh rattleon:local
docker save rattleon:local | gzip -1 > rattleon.tar.gz
sha256sum rattleon.tar.gz > rattleon.tar.gz.sha256
```

Before public distribution, review redistribution terms for all bundled
components. The upstream licenses and notices remain in `/opt/upstream`.
The optional upstream tracker is absent, so `version` may report
`unavailable` even after the proof passes.
