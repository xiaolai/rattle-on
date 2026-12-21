#!/usr/bin/env bash
# Run on a native AVX2 host before distributing an image.
set -euo pipefail
image=${1:-rattleon:local}
id=$(docker run --detach --network none --init "$image")
trap 'docker rm -fv "$id" >/dev/null' EXIT
for _ in {1..30}; do
    status=$(docker inspect --format '{{.State.Status}} {{.State.Health.Status}}' "$id")
    [[ $status == 'running healthy' ]] && break
    [[ $status == 'running starting' ]] || break
    sleep 1
done
if [[ $status != 'running healthy' ]]; then
    docker logs "$id" >&2
    echo "Worker failed to start: $status" >&2
    exit 1
fi
docker exec "$id" sh -ec '
    test "$(id -u)" -ne 0
    cd "$RATTLE_ROOT"
    sha256sum -c "$RATTLE_COMPILER_PIN"
    test -z "$(git status --porcelain --untracked-files=all)"
'
echo '{"v":1,"op":"jobs"}' | docker exec -i "$id" rattlectl |
    python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["data"]["jobs"] != [])'
docker exec "$id" python3 scripts/smoke_worker.py rattlectl
docker exec "$id" python3 scripts/smoke_stdio.py
# Exercise the same command and pipes a desktop MCP client uses.
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}' |
    docker exec -i "$id" rattle-mcp |
    python3 -c 'import json,sys; sys.exit(json.load(sys.stdin)["result"]["serverInfo"]["name"] != "Rattle")'
# A modified compiler in this disposable container must fail before proving.
docker exec -i "$id" python3 - <<'PY'
from rattle_server import engine

engine.check_toolchain()
(engine.RATTLE / "build/rattle").write_bytes(b"changed")
try:
    engine.check_toolchain()
except ValueError as exc:
    if str(exc) != "compiler drift":
        raise
else:
    raise RuntimeError("accepted modified compiler")
print("Compiler drift rejected")
PY
