#!/usr/bin/env bash
# Linux integration check. Only the public fetch URL is changed in the test copy.
set -euo pipefail
umask 077
runner=$(cd "$(dirname "$0")" && pwd -P)/evaluate_candidate.sh
tmp=$(mktemp -d /tmp/rattle-evaluator-test.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
export HOME="$tmp/home" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
export RATTLE_EVAL_GO_ROOT="$tmp/go" EVALUATOR_CANARY=not-for-builds
dev=$HOME/.local/opt/rattle-dev
mkdir -p "$dev/upstream/rattle/build" "$HOME/.local/share/rattle-server/private" \
    "$HOME/.cache/bazel/_bazel_$(id -un)/cache/repos" "$HOME/.cache/bazelisk" \
    "$HOME/.cargo/registry"/{index,cache}/index.crates.io-test "$HOME/.rustup/toolchains" \
    go/bin scripts verification/{design,access} adapters rattle_server fixture/rattle
sentinels=("$dev/upstream/rattle/build/rattle" "$dev/upstream/pin"
           "$HOME/.local/share/rattle-server/private/registry" "$HOME/.cache/bazelisk/source")
for path in "${sentinels[@]}"; do echo original > "$path"; done
sha256sum "${sentinels[@]}" > saved
for path in verification/{design,access}/proof verification/check.py adapters/adapter \
    rattle_server/{__init__,replay}.py; do echo fixture > "$path"; done
grep -Fq 'https://github.com/anthropics/rattle.git' "$runner"
sed "s@https://github.com/anthropics/rattle.git@file://$tmp/fixture@g" "$runner" > scripts/evaluate_candidate.sh
! grep -Fq 'https://' scripts/evaluate_candidate.sh || exit 1

cat > "$dev/bazelisk" <<'BAZEL'
#!/bin/bash
set -eu
test "$1" = build
test -x build/rattle
echo warm > build/warmed
BAZEL
cat > fixture/rattle/bootstrap.sh <<'BOOT'
#!/bin/bash
set -eu
bash check.sh
test ! -e /release
test ! -e fail-build || exit 31
mkdir build
cp /bin/true build/rattle
echo build-log
BOOT
cat > fixture/rattle/check.sh <<'CHECK'
set -eu
test "$HOME" = /work/home
test -z "${EVALUATOR_CANARY+x}"
test "$CARGO_NET_OFFLINE" = true
test ! -e "$HOME/.local/opt/rattle-dev"
test ! -e "$HOME/.local/share/rattle-server/private"
test "$(awk -F: 'NR>2 {gsub(/ /,"",$1);print $1}' /proc/net/dev)" = lo
echo changed > "$HOME/.cache/bazelisk/source"
CHECK
printf 'test ! -e %q\n' "$HOME" >> fixture/rattle/check.sh
chmod +x fixture/rattle/bootstrap.sh
cat > scripts/check_candidate.py <<'PY'
import errno, json, os, subprocess, sys
from pathlib import Path
root = Path("/work/upstream/rattle")
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
assert sys.argv[1:] == ["--root", str(root), "--sha", sha]
assert Path.cwd() == Path("/release")
assert (root / "build/warmed").read_text() == "warm\n"
assert os.access(root / "build/rattle", os.X_OK)
subprocess.run(["bash", "check.sh"], cwd=root, check=True)
for path in ("verification/design/proof", "verification/access/proof", "verification/check.py",
             "adapters/adapter", "rattle_server/__init__.py", "rattle_server/replay.py"):
    assert Path(path).read_text() == "fixture\n"
    try:
        Path(path).write_text("unexpected")
    except OSError as exc:
        assert exc.errno == errno.EROFS
    else:
        raise RuntimeError("writable release")
if (root / "fail-validator").exists():
    sys.exit(32)
print(json.dumps({"sha": sha}))
PY
git init -q --template= fixture
for case in success fail-validator fail-build; do
    if [[ $case == fail-build ]]; then rm fixture/rattle/fail-validator; fi
    touch "fixture/rattle/$case"
    git -C fixture add rattle
    git -C fixture -c user.name=Fixture -c user.email=test@example.invalid commit -qm "$case"
    sha=$(git -C fixture rev-parse HEAD)
    rc=0
    bash scripts/evaluate_candidate.sh "$sha" >output 2>diagnostics || rc=$?
    sha256sum -c --status saved
    ! compgen -G "$HOME/.cache/rattle-eval.*" >/dev/null || exit 1
    case $case in
        success) [[ $rc == 0 && $(cat output) == "{\"sha\": \"$sha\"}" ]] || { cat diagnostics >&2; exit 1; }
                 grep -qx build-log diagnostics ;;
        fail-validator) [[ $rc == 32 && ! -s output ]] ;;
        fail-build) [[ $rc == 31 && ! -s output ]] ;;
    esac
    echo "PASS $case"
done
