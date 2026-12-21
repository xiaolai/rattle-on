"""Local grant administration and access checks for delegated clients."""
import argparse
from contextlib import suppress
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from adapters.access.policy import allow

SCOPES = frozenset("predesign verify doctor targets status result cancel audit proof_delta capabilities jobs version upstream_status".split())


@dataclass(frozen=True)
class Principal:
    owner: str
    scopes: set
    targets: set

    def require(self, op: str, target: str | None = None, owner: str | None = None):
        local = self.owner == "operator"
        flags = (
            bool(self.owner),
            op in self.scopes or (local and "*" in self.scopes),
            owner is not None,
            owner == self.owner,
            target is None or target in self.targets or (local and "*" in self.targets),
        )
        if not allow(sum(1 << i for i, flag in enumerate(flags) if flag)):
            raise ValueError("denied")


def _valid(name):
    return isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name)


def _principal(owner, scopes, targets):
    if (not _valid(owner) or owner == "operator"
            or type(scopes) is not list or not scopes or any(s not in SCOPES for s in scopes)
            or type(targets) is not list or not targets or not all(map(_valid, targets))):
        raise ValueError("invalid grant")
    return Principal(owner, frozenset(scopes), frozenset(targets))


def _read(state):
    try:
        grants = json.loads((state / "grants.json").read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(grants, dict):
        raise ValueError("invalid grants")
    return grants


def _digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def authenticate(state: Path, key: str) -> Principal:
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", key):
        raise ValueError("denied")
    try:
        grants = _read(state)
    except (ValueError, RecursionError):
        raise OSError("invalid grant store") from None
    try:
        grant = grants[_digest(key)]
    except KeyError:
        raise ValueError("denied") from None
    try:
        return _principal(**grant)
    except (TypeError, ValueError, RecursionError):
        raise OSError("invalid grant store") from None


def _update(state, args):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / "grants.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        grants = _read(state)
        if args.command == "issue":
            grant = dict(owner=args.owner, scopes=args.scopes, targets=args.targets)
            _principal(**grant)
            key = secrets.token_urlsafe(32)
            if args.out.resolve() == (state / "grants.json").resolve():
                raise ValueError("invalid output path")
            grants[_digest(key)] = grant
        else:
            grants = {k: v for k, v in grants.items() if v["owner"] != args.owner}

        staged = None
        created = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=state, delete=False) as temp:
                staged = Path(temp.name)
                json.dump(grants, temp, sort_keys=True)
                temp.flush()
                os.fsync(temp.fileno())
            if args.command == "issue":
                fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                created = os.fstat(fd)
                with os.fdopen(fd, "w") as stream:
                    stream.write(key + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
            os.replace(staged, state / "grants.json")
        except BaseException:
            if staged is not None:
                staged.unlink(missing_ok=True)
            if created is not None:
                with suppress(FileNotFoundError):
                    if os.path.samestat(created, args.out.lstat()):
                        args.out.unlink()
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", type=Path, default=Path(os.environ.get(
        "RATTLE_STATE", Path.home() / ".local/state/rattle-server")))
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("issue")
    issue.add_argument("owner")
    issue.add_argument("targets", nargs="+")
    issue.add_argument("--out", type=Path, required=True)
    issue.add_argument("--scopes", nargs="+", choices=sorted(SCOPES), default=sorted(SCOPES))
    commands.add_parser("revoke").add_argument("owner")
    args = parser.parse_args()
    try:
        _update(args.state, args)
    except (OSError, ValueError, TypeError, KeyError):
        parser.exit(1, "Grant update failed. Check grant settings and file permissions.\n")


if __name__ == "__main__":
    main()
