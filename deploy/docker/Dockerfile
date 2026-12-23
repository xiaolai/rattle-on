FROM debian:trixie-slim@sha256:faa19aad47c2bab02ff384beff2e98af8a452d6a089015a639b502e123d48979
RUN test "$(dpkg --print-architecture)" = amd64 && grep -qw avx2 /proc/cpuinfo \
 && apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates cargo git g++ golang-go python3-venv rustc unzip zip \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 worker \
 && install -d -o worker -g worker /opt/upstream /home/worker/.local/state/rattle-server

ENV HOME=/home/worker USER=worker RATTLE_ROOT=/opt/upstream/rattle \
    RATTLE_COMPILER_PIN=/opt/compiler.sha256 GOTOOLCHAIN=local \
    PATH=/opt/venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    python3 -m venv /opt/venv && pip install --no-cache-dir --require-hashes \
      --only-binary=:all: -r /tmp/requirements.txt
COPY --chmod=755 bazel /usr/local/bin/bazel
COPY compiler.sha256 /opt/compiler.sha256
RUN echo '7f775b54bbec487efaf0f49ccda1d2ed02cd34f582edfdd6aeeec76e39ef585c  /usr/local/bin/bazel' | sha256sum -c -
USER worker
WORKDIR /opt/upstream
RUN --mount=type=bind,source=source.pack,target=/tmp/source.pack \
    --mount=type=bind,source=rattle,target=/tmp/rattle \
    set -eu; pin=3237c1496bb7566637d2bacf51c67d8c984d4e56; \
    git init -q --template=; echo "$pin" > .git/shallow; \
    git index-pack --stdin < /tmp/source.pack; git checkout -q --detach "$pin"; \
    cd rattle; install -D /tmp/rattle build/rattle; sha256sum -c "$RATTLE_COMPILER_PIN"; \
    test "$(cat .bazelversion)" = 9.3.1; \
    echo 'startup --batch' > "$HOME/.bazelrc"
# Build a real proof at the final paths. Keep Bazel's dependencies, never a worker spool.
RUN --mount=type=bind,source=app/verification/design/rattle,target=/tmp/spec \
    cd "$RATTLE_ROOT" && cp -R /tmp/spec warmup \
 && bazel build --jobs=6 //warmup:verdict && rm -rf warmup \
 && test -z "$(git status --porcelain --untracked-files=all)"

WORKDIR /opt/rattleon
COPY app/ ./
USER root
RUN ln -s /opt/rattleon/rattlectl /usr/local/bin/rattlectl \
 && printf '#!/bin/sh\nexec python3 /opt/rattleon/mcp_bridge/bridge.py\n' > /usr/local/bin/rattle-mcp \
 && chmod 755 /usr/local/bin/rattle-mcp
# Prefer the bundled launcher over the MCP SDK's unrelated console script.
ENV PATH=/usr/local/bin:$PATH
COPY --chmod=755 launch.py /usr/local/bin/demo
RUN ln -s demo /usr/local/bin/mcp
USER worker
HEALTHCHECK --interval=10s --timeout=5s --start-period=5s \
  CMD echo '{"v":1,"op":"doctor"}' | rattlectl | python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["data"]["worker"] != "running")'
CMD ["sh", "-ec", "grep -qw avx2 /proc/cpuinfo || { echo 'Rattle requires AVX2' >&2; exit 1; }; exec rattlectl --worker"]
