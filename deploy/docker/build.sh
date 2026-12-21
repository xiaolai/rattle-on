#!/usr/bin/env bash
# Assemble a narrow context from committed inputs. Never send a host checkout to Docker.
set -euo pipefail
umask 022
upstream=$(realpath "${1:?usage: build.sh UPSTREAM_REPOSITORY BAZEL_BINARY}")
bazel=$(realpath "${2:?missing Bazel binary}")
cd "$(dirname "$0")/../.."
pin=3237c1496bb7566637d2bacf51c67d8c984d4e56
context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
mkdir "$context/app"
git archive HEAD LICENSE rattlectl targets.json adapters rattle_server verification/{access,audit,design} \
    mcp_bridge/bridge.py scripts/smoke_{worker,stdio}.py | tar -x -C "$context/app"
git archive HEAD deploy/docker/{Dockerfile,compiler.sha256,launch.py} mcp_bridge/{pyproject.toml,uv.lock} | tar -x -C "$context"
mv "$context"/deploy/docker/* "$context/"
uv export --project "$context/mcp_bridge" --frozen --no-dev --no-emit-project --no-header > "$context/requirements.txt"
install -m 755 "$upstream/rattle/build/rattle" "$context/rattle"
install -m 755 "$bazel" "$context/bazel"
# The detached shallow checkout needs just the pinned commit and its tree.
{
    echo "$pin"
    git --no-replace-objects -C "$upstream" rev-list --objects --no-object-names "$pin^{tree}"
} | git --no-replace-objects -C "$upstream" pack-objects --stdout > "$context/source.pack"
docker build --platform linux/amd64 --tag rattleon:local "$context"
