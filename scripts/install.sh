#!/bin/bash
# Run from a trusted extracted release. Re-run from an earlier release to roll back.
set -euo pipefail
umask 077
unset CDPATH
HOME=$(cd "$HOME" && pwd -P)
installer=$(readlink -f "$0")
release=$(cd "$(dirname "$installer")/.." && pwd -P)
timeout 5 systemctl --user show --property=Version --value >/dev/null || { echo "Unavailable systemd user manager" >&2; exit 1; }
root=$(cd "$HOME/.local/share/rattle-server" && pwd -P)
current=$root/current
cli=$HOME/.local/bin/rattlectl
unit=$HOME/.config/systemd/user/rattled.service
die() { echo "$*" >&2; exit 1; }
valid() {
    [[ ${1%/*} == "$root/releases" && ${1##*/} =~ ^[0-9a-f]{40}$ &&
       -f "$1/rattlectl" && -x "$1/rattlectl" && -f "$1/deploy/rattled.service" ]]
}
valid "$release" || die "Expected releases/<full commit SHA> with executable rattlectl"
# Only check the incoming package here. Rollback may target a pre-package release.
# Match the worker's refusal to hash symlinks, including unlisted target files.
[[ ! -L "$release/verification" && ! -L "$release/scripts" &&
   -L "$release/auth.py" && $(readlink "$release/auth.py") == scripts/auth.py ]] ||
    die "Incomplete worker package: invalid directory or grant CLI link"
links=$(find "$release"/{rattle_server,adapters,verification/design,verification/access} -type l -print) ||
    die "Incomplete worker package: cannot inspect dependencies"
[[ -z $links ]] || die "Incomplete worker package: symlinked dependency"
for required in scripts/auth.py rattle_server/{__init__,auth,engine,replay,service,spool,upstream}.py targets.json \
    adapters/{access,python,go}/adapter.json adapters/{access,python}/policy.py adapters/go/main.go \
    verification/{design,access}/{atlas/README.md,prove.py,oracle.py,proof_receipt.json,vectors.json,vectors.json.sha256,rattle/BUILD.bazel,rattle/src/main.rt,rattle/proofs/Lib.antt}; do
    [[ ! -L "$release/$required" && -f "$release/$required" && -s "$release/$required" ]] || die "Incomplete worker package: $required"
done
owned() {
    if [[ -e $1 || -L $1 ]]; then
        [[ -L $1 && $(readlink "$1") == "$2" ]] || die "Unmanaged path: $1"
    fi
}
inspect_installation() {
    owned "$cli" "$current/rattlectl"
    old=
    if [[ -L $current || -e $current ]]; then
        old=$(readlink "$current") || die "Unmanaged current directory"
        valid "$old" || die "Invalid current link"
    fi
    had_unit=false
    was_active=false
    was_enabled=false
    if [[ -e $unit || -L $unit ]]; then
        [[ -n $old && -f $unit && ! -L $unit ]] || die "Unmanaged unit"
        cmp -s "$unit" "$old/deploy/rattled.service" || die "Unmanaged unit"
        had_unit=true
        # A manager error must never be recorded as a disabled or stopped unit.
        active=$(timeout 5 systemctl --user show rattled.service -p ActiveState --value) ||
            die "Cannot query service activity"
        enabled=$(timeout 5 systemctl --user show rattled.service -p UnitFileState --value) ||
            die "Cannot query service enablement"
        case "$active" in
            active) was_active=true ;;
            inactive|failed) ;;
            *) die "Indeterminate service activity" ;;
        esac
        case "$enabled" in
            enabled) was_enabled=true ;;
            disabled) ;;
            *) die "Indeterminate service enablement" ;;
        esac
    else
        load=$(timeout 5 systemctl --user show rattled.service -p LoadState --value) ||
            die "Cannot query service load state"
        [[ $load == not-found ]] || die "Existing rattled.service"
    fi
}
# Intermediate releases lock the directory even when install.lock is absent.
# Retain both locks through service stabilization and any rollback.
exec 8<"$root"
flock -n 8 || die "Install in progress"
# Discovery must succeed before creating the shared lock. Capture current
# state again while holding the same inode used by pre-package installers.
inspect_installation
lock=$root/install.lock
[[ ! -L $lock && ( ! -e $lock || -f $lock ) ]] || die "Invalid install lock"
exec 9>>"$lock"
flock -n 9 || die "Install in progress"
inspect_installation
mkdir -p "$(dirname "$unit")" "$(dirname "$cli")"
# Only the installer holding the lock may own a pending selection.
for pending in "$root"/.next.*; do
    if [[ -L $pending && ${pending##*/} =~ ^\.next\.[0-9]+$ ]]; then
        target=$(readlink "$pending")
        if [[ ${target%/*} == "$root/releases" && ${target##*/} =~ ^[0-9a-f]{40}$ ]]; then
            unlink "$pending"
        fi
    fi
done
next=$root/.next.$$
[[ ! -e $next && ! -L $next ]] || die "Unmanaged selection path"
select_release() {
    ln -sT "$1" "$next" || return 1
    if ! mv -Tf "$next" "$current"; then
        unlink "$next"
        return 1
    fi
}
healthy() {
    local pid confirmed previous= deadline=$((SECONDS + 20))
    while (( SECONDS < deadline )); do
        if pid=$(timeout -k 1 2 systemctl --user show rattled.service -p MainPID --value) &&
           [[ $pid =~ ^[1-9][0-9]*$ ]] &&
           timeout -k 1 2 systemctl --user is-active --quiet rattled.service; then
            if [[ $previous == "$pid" ]] &&
               confirmed=$(timeout -k 1 2 systemctl --user show rattled.service -p MainPID --value) &&
               [[ $confirmed == "$pid" ]]; then
                return 0
            fi
            previous=$pid
        else
            previous=
        fi
        sleep 1
    done
    return 1
}
had_cli=false
if [[ -L $cli ]]; then had_cli=true; fi
remove_artifact() {
    if ! unlink "$1"; then
        echo "Rollback incomplete: could not remove $1" >&2
        restored=false
    fi
}
rollback() {
    local rc=$? restored=true
    trap - EXIT
    trap '' HUP INT TERM
    set +e
    if [[ -L $next ]]; then remove_artifact "$next"; fi
    # A failed switch leaves the old installation intact.
    if [[ ! -L $current || $(readlink "$current") != "$release" ]]; then
        exit "$rc"
    fi
    echo "Install failed. Restoring previous selection." >&2
    if ! "$was_active"; then systemctl --user stop rattled.service || restored=false; fi
    if ! "$was_enabled"; then systemctl --user disable rattled.service || restored=false; fi
    if [[ -n $old ]]; then
        select_release "$old" || die "Failed to restore $old"
    else
        remove_artifact "$current"
    fi
    if ! "$had_cli" && [[ -L $cli && $(readlink "$cli") == "$current/rattlectl" ]]; then
        remove_artifact "$cli"
    fi
    if "$had_unit"; then
        install -m 0600 "$old/deploy/rattled.service" "$unit" || die "Cannot restore unit"
    elif [[ -f $unit ]]; then
        remove_artifact "$unit"
    fi
    systemctl --user reset-failed rattled.service 2>/dev/null || true
    systemctl --user daemon-reload || restored=false
    if "$was_active"; then
        systemctl --user restart rattled.service || restored=false
        healthy || restored=false
    fi
    "$restored" || die "Rollback incomplete: check rattled.service"
    exit "$rc"
}
trap rollback EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
select_release "$release"
if [[ ! -L $cli ]]; then
    ln -s "$current/rattlectl" "$cli"
fi
install -m 0600 "$current/deploy/rattled.service" "$unit"
systemctl --user daemon-reload
systemctl --user enable rattled.service
systemctl --user restart rattled.service
systemctl --user is-active --quiet rattled.service
healthy || die "Worker did not stabilize"
trap - EXIT HUP INT TERM
echo "Installed $release. Previous release: ${old:-none}"
