#!/usr/bin/env bash
# Evaluate a public candidate without changing the serving compiler or its checkout.
set -euo pipefail
umask 077
[[ $# == 1 && ( $1 == --preflight || $1 =~ ^[0-9a-f]{40}$ ) ]] || {
    echo 'usage: evaluate_candidate.sh --preflight | <40 lowercase hex digits>' >&2
    exit 2
}
candidate=$1
release=$(cd "$(dirname "$0")/.." && pwd -P)
export PATH=/usr/bin:/bin
ulimit -c 0
go_root=${RATTLE_EVAL_GO_ROOT:-$HOME/.local/share/mise/installs/go/1.25.14}
for tool in bwrap git timeout python3 gcc rustup cargo; do command -v "$tool" >&2; done
[[ $(uname -m) == x86_64 ]] && grep -qw avx2 /proc/cpuinfo || {
    echo 'x86-64 with AVX2 required' >&2; exit 1
}
work=$(mktemp -d "$HOME/.cache/rattle-eval.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
home=$work/home
uid=$(id -u)
gid=$(id -g)
mkdir -p "$work/upstream" "$home/.cache/bazel/_bazel_runner/cache" "$home/.cargo/registry" "$work/bin"
printf 'runner:x:%s:%s::/work/home:/bin/bash\n' "$uid" "$gid" > "$work/passwd"
printf 'runner:x:%s:\n' "$gid" > "$work/group"
printf '127.0.0.1 localhost runner\n' > "$work/hosts"
install -m 755 "$HOME/.local/opt/rattle-dev/bazelisk" "$work/bin/bazel"
copy=(cp -a --reflink=auto)
"${copy[@]}" "$HOME/.cache/bazelisk" "$home/.cache/"
"${copy[@]}" "$HOME/.cache/bazel/_bazel_$(id -un)/cache/repos" "$home/.cache/bazel/_bazel_runner/cache/"
for part in index cache; do
    mkdir "$home/.cargo/registry/$part"
    "${copy[@]}" "$HOME/.cargo/registry/$part"/index.crates.io-* "$home/.cargo/registry/$part/"
done
# The caller's environment, account files, user config and live caches stay outside.
box=(bwrap --die-with-parent --unshare-all --new-session --clearenv --hostname runner
     --ro-bind /usr /usr --tmpfs /usr/local --symlink usr/lib /lib --symlink usr/lib /lib64
     --symlink usr/bin /bin --proc /proc --dev /dev --tmpfs /tmp
     --ro-bind "$work/passwd" /etc/passwd --ro-bind "$work/group" /etc/group
     --ro-bind "$work/hosts" /etc/hosts --bind "$home" /work/home
     --bind "$work/upstream" /work/upstream --chdir /work --ro-bind "$work/bin" /work/bin
     --ro-bind "$go_root" /opt/go --setenv GOTOOLCHAIN local --setenv GOMAXPROCS 4
     --ro-bind "$HOME/.rustup/toolchains" /work/home/.rustup/toolchains
     --setenv HOME /work/home --setenv USER runner --setenv PATH /work/bin:/opt/go/bin:/usr/bin:/bin
     --setenv CARGO_NET_OFFLINE true --setenv JOBS 6 --setenv CARGO_BUILD_JOBS 6
     --setenv RAYON_NUM_THREADS 6 --setenv LC_ALL C)
if [[ $candidate == --preflight ]]; then
    "${box[@]}" bash -euc '
        export RUSTUP_TOOLCHAIN=nightly-2026-08-15
        git --version; python3 -V; go version; gcc -dumpversion; cargo --version; rustc --version
        test -d "$(rustc --print target-libdir --target x86_64-unknown-linux-musl)"
        USE_BAZEL_VERSION=9.3.1 bazel --batch version
        test -d "$HOME/.cache/bazel/_bazel_runner/cache/repos/v1"
    ' </dev/null >&2
    exit 0
fi
# Fetch without any user Git settings, helper, prompt or checkout on the host.
(
    cd "$work"
    clean=(env -i PATH=/usr/bin:/bin HOME="$home" GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0)
    "${clean[@]}" git init --quiet --template= upstream
    timeout 10m "${clean[@]}" git -C upstream -c credential.helper= -c http.followRedirects=false fetch \
        --no-tags --depth=1 https://github.com/anthropics/rattle.git "$candidate"
    test "$("${clean[@]}" git -C upstream rev-parse FETCH_HEAD)" = "$candidate"
) >&2
timeout -k 1m 10h nice -n 10 "${box[@]}" bash -euc '
    git -C upstream checkout --detach "$1"
    cd upstream/rattle
    ./bootstrap.sh
    test -x build/rattle
    bazel build --jobs=4 --output_groups=code //library/{core,os,access,heap,global,alloc,std}
' runner "$candidate" </dev/null >&2
timeout -k 1m 2h nice -n 10 "${box[@]}" \
    --ro-bind "$release/scripts/check_candidate.py" /release/scripts/check_candidate.py \
    --ro-bind "$release/verification/design" /release/verification/design \
    --ro-bind "$release/verification/access" /release/verification/access \
    --ro-bind "$release/verification/check.py" /release/verification/check.py \
    --ro-bind "$release/rattle_server/__init__.py" /release/rattle_server/__init__.py \
    --ro-bind "$release/rattle_server/replay.py" /release/rattle_server/replay.py \
    --ro-bind "$release/adapters" /release/adapters \
    --chdir /release /usr/bin/python3 -B scripts/check_candidate.py \
    --root /work/upstream/rattle --sha "$candidate" </dev/null
