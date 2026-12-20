"""Observe upstream main, tags and releases. Never promote a candidate."""
import argparse
from collections import Counter
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rattle_server import engine, upstream

API = "https://api.github.com/repos/anthropics/rattle"
PIN = upstream.PIN


def fetch(path):
    request = Request(API + path, headers={"Accept": "application/vnd.github+json",
                                           "User-Agent": "rattle-on-tracker"})
    with urlopen(request, timeout=30) as response:
        data = response.read(8_000_001)
    if len(data) > 8_000_000:
        raise ValueError("response too large")
    return json.loads(data)


def pages(kind):
    for page in range(1, 11):
        rows = fetch(f"/{kind}?per_page=100&page={page}")
        if not isinstance(rows, list):
            raise ValueError("invalid upstream inventory")
        yield from rows
        if len(rows) < 100:
            return
    raise ValueError("inventory exceeds limit")


def sha(value):
    if not re.fullmatch("[a-f0-9]{40}", value):
        raise ValueError("invalid Git identity")
    return value


def observe(row, previous):
    head = sha(fetch("/commits/main")["sha"])
    tags = sorted((t["name"], sha(t["commit"]["sha"])) for t in pages("tags"))
    releases = sorted((r["id"], r["tag_name"], r["published_at"]) for r in pages("releases"))
    digest = hashlib.sha256(json.dumps([tags, releases]).encode()).hexdigest()
    row.update(upstream_sha=head, tags=len(tags), releases=len(releases), refs_digest=digest,
               refs_changed=previous.get("refs_digest", digest) != digest)
    if head == PIN:
        return "current"
    change = fetch(f"/compare/{PIN}...{head}")
    if (change["status"] != "ahead" or change["merge_base_commit"]["sha"] != PIN
            or change["base_commit"]["sha"] != PIN):
        return "diverged"
    if type(change["ahead_by"]) is not int or change["ahead_by"] < 1:
        raise ValueError("invalid comparison")
    areas = Counter()
    for item in change["files"]:
        path = item["filename"]
        group = next((name for name in upstream.AREAS if path.startswith(name + "/")), "other")
        areas[group] += 1
    row.update(ahead_by=change["ahead_by"], areas=dict(areas), files_sampled=sum(areas.values()))
    return "update_available"


def inspect_worker(row):
    root = engine.RATTLE
    row["installed_sha"] = sha(subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, timeout=30, text=True).strip())
    row["compiler_sha256"] = engine.sha((root / "build/rattle").read_bytes())
    row["toolchain"] = "drift"
    if row["installed_sha"] != PIN:
        return
    if not os.getenv("RATTLE_COMPILER_PIN"):
        row["toolchain"] = "unpinned"
        return
    try:
        engine.check_toolchain()
    except ValueError:
        return
    row["toolchain"] = "pinned"


def publish(path, row):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "report"
        staged.write_text(json.dumps(row, sort_keys=True, indent=2) + "\n")
        staged.replace(path)


def evaluate(head):
    proc = subprocess.run(["bash", ROOT / "scripts/evaluate_candidate.sh", head],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=13 * 3600)
    report = json.loads(proc.stdout)
    if (report["sha"] != head or not re.fullmatch("[0-9a-f]{64}", report["compiler_sha256"])
            or any(type(report[k]) is not int or report[k] != v
                   for k, v in (("cases", 544), ("proofs", 2), ("mutants", 11)))):
        raise ValueError("unexpected evidence")
    return dict(candidate_sha256=report["compiler_sha256"], proofs=2, cases=544, mutants=11)


def track(state, check_only=False):
    directory = state / "upstream"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    latest = directory / "latest.json"
    with (directory / "check.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = upstream._snapshot(state)
        row = dict(schema=1, pinned_sha=PIN, checked_at=int(time.time()), stage="worker")
        try:
            inspect_worker(row)
            row["stage"] = "github"
            observed = observe(row, previous)
            row["state"] = observed if row["toolchain"] == "pinned" else "drift"
            if row["state"] == "update_available" and not check_only:
                row.update(state="building", stage="candidate")
                publish(latest, row)
                row.update(evaluate(row["upstream_sha"]))
                row.update(state="compatible", stage="review")
            elif row["state"] == "current":
                row["stage"] = "complete"
        except Exception:
            if row["stage"] != "candidate":
                # Only a complete observation can replace the comparison baseline.
                for field in ("refs_digest", "refs_changed", "tags", "releases"):
                    row.pop(field, None)
                if "refs_digest" in previous:
                    row["refs_digest"] = previous["refs_digest"]
            row["state"] = "failed" if row["stage"] == "candidate" else "error"
        row["finished_at"] = int(time.time())
        publish(directory / f"report-{time.time_ns()}.json", row)
        publish(latest, row)
        return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", help="skip isolated candidate build")
    args = parser.parse_args()
    os.umask(0o077)
    state = Path(os.getenv("RATTLE_STATE", Path.home() / ".local/state/rattle-server"))
    result = track(state, args.check_only)
    print(json.dumps(upstream.status(state)))
    sys.exit(int(result["state"] not in ("current", "compatible", "update_available")))
