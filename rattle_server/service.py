import fcntl
import json
import os
from pathlib import Path
import signal
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time

from . import auth, engine
from .spool import Spool

STATE = Path(os.environ.get("RATTLE_STATE", str(Path.home() / ".local/state/rattle-server")))
LOCK = STATE / "worker.lock"
VERSION = 1


def design_for(db, req):
    if req["op"] in ("verify", "audit"):
        job = db.get(req["design"])
        if job["request"].get("owner", "operator") != req.get("owner", "operator"):
            raise ValueError("denied")
        if job["state"] != "succeeded" or job["request"]["op"] != "predesign":
            raise ValueError("design not ready")
        engine.check_design(req, job["result"])
        return job["result"]


def _proof_delta(db, msg, principal):
    target = msg["target"]
    if target not in engine.targets():
        raise ValueError("unknown target")
    jobs = {}
    for label, job_id in (("base", msg["base_design"]), ("head", msg["head_design"])):
        job = db.get(job_id)
        owner = job["request"].get("owner", "operator")
        principal.require("proof_delta", job["request"]["target"], owner)
        if job["request"]["target"] != target:
            raise ValueError("design mismatch")
        if job["state"] != "succeeded" or job["request"]["op"] != "predesign":
            raise ValueError("design not ready")
        res = job["result"]
        if (not isinstance(res, dict) or not isinstance(res.get("vectors"), list)
                or not isinstance(res.get("proof"), dict)
                or not isinstance(res.get("design_hash"), str)
                or not isinstance(res["proof"].get("vectors_sha256"), str)):
            raise ValueError("invalid design result")
        jobs[label] = res
    base, head = jobs["base"], jobs["head"]
    base_design_hash = base["design_hash"]
    head_design_hash = head["design_hash"]
    base_vectors_sha256 = base["proof"]["vectors_sha256"]
    head_vectors_sha256 = head["proof"]["vectors_sha256"]
    design_changed = base_design_hash != head_design_hash
    vectors_changed = base_vectors_sha256 != head_vectors_sha256

    def key_for(row):
        return json.dumps(row[0], sort_keys=True, separators=(",", ":"))

    def canonical_row(row):
        return json.dumps(row, sort_keys=True, separators=(",", ":"))

    def raw_row(row):
        return json.dumps(row, separators=(",", ":"))

    def group_rows(rows):
        groups = {}
        keys_seq = []
        for idx, row in enumerate(rows):
            key = key_for(row)
            keys_seq.append(key)
            groups.setdefault(key, []).append((idx, row))
        return groups, keys_seq

    def duplicate_summary(groups):
        entries = []
        extra_count = 0
        conflict_count = 0
        for rows in groups.values():
            if len(rows) > 1:
                extra_count += len(rows) - 1
                distinct = {canonical_row(row) for _, row in rows}
                conflicting = len(distinct) > 1
                if conflicting:
                    conflict_count += 1
                if len(entries) < 32:
                    entries.append({
                        "input": rows[0][1][0],
                        "indices": [idx for idx, _ in rows],
                        "count": len(rows),
                        "conflicting": conflicting,
                    })
        return entries, extra_count, conflict_count

    base_rows = base["vectors"]
    head_rows = head["vectors"]
    base_groups, base_keys_seq = group_rows(base_rows)
    head_groups, head_keys_seq = group_rows(head_rows)
    base_dup_entries, base_duplicate_count, base_conflict_count = duplicate_summary(base_groups)
    head_dup_entries, head_duplicate_count, head_conflict_count = duplicate_summary(head_groups)
    duplicates_detected = bool(base_duplicate_count or head_duplicate_count)
    duplicate_conflicts_detected = bool(base_conflict_count or head_conflict_count)

    added_count = 0
    removed_count = 0
    changed_count = 0
    object_key_order_changed_count = 0
    sample_diffs = []
    key_order_diffs = []
    for key, h_rows in head_groups.items():
        if key not in base_groups:
            added_count += 1
            if len(sample_diffs) < 32:
                sample_diffs.append({"kind": "added", "input": h_rows[0][1][0], "base": None, "head": h_rows[0][1]})
            continue
        b_rows = base_groups[key]
        if len(b_rows) == 1 and len(h_rows) == 1:
            b_row, h_row = b_rows[0][1], h_rows[0][1]
            if canonical_row(b_row) != canonical_row(h_row):
                changed_count += 1
                if len(sample_diffs) < 32:
                    sample_diffs.append({"kind": "changed", "input": h_row[0], "base": b_row, "head": h_row})
            elif raw_row(b_row) != raw_row(h_row):
                object_key_order_changed_count += 1
                if len(key_order_diffs) < 32:
                    key_order_diffs.append({
                        "kind": "key_order_changed",
                        "input": h_row[0],
                        "base": b_row,
                        "head": h_row,
                    })
        else:
            b_set = {canonical_row(row) for _, row in b_rows}
            h_set = {canonical_row(row) for _, row in h_rows}
            if b_set != h_set:
                changed_count += 1
                if len(sample_diffs) < 32:
                    sample_diffs.append({
                        "kind": "changed",
                        "input": h_rows[0][1][0],
                        "base": b_rows[0][1],
                        "head": h_rows[0][1],
                    })
            elif len(b_rows) == len(h_rows):
                for (_, b_row), (_, h_row) in zip(b_rows, h_rows):
                    if canonical_row(b_row) == canonical_row(h_row) and raw_row(b_row) != raw_row(h_row):
                        object_key_order_changed_count += 1
                        if len(key_order_diffs) < 32:
                            key_order_diffs.append({
                                "kind": "key_order_changed",
                                "input": h_row[0],
                                "base": b_row,
                                "head": h_row,
                            })
    for key, b_rows in base_groups.items():
        if key not in head_groups:
            removed_count += 1
            if len(sample_diffs) < 32:
                sample_diffs.append({"kind": "removed", "input": b_rows[0][1][0], "base": b_rows[0][1], "head": None})

    shared_keys = set(base_groups) & set(head_groups)
    base_unique_order = list(dict.fromkeys(k for k in base_keys_seq if k in shared_keys))
    head_unique_order = list(dict.fromkeys(k for k in head_keys_seq if k in shared_keys))
    base_shared_seq = [k for k in base_keys_seq if k in shared_keys]
    head_shared_seq = [k for k in head_keys_seq if k in shared_keys]
    same_shared_multiplicity = all(len(base_groups[k]) == len(head_groups[k]) for k in shared_keys)
    order_changed = (
        base_unique_order != head_unique_order
        or (same_shared_multiplicity and base_shared_seq != head_shared_seq)
    )
    order_changed_count = 0
    if order_changed:
        if same_shared_multiplicity:
            order_changed_count = sum(b != h for b, h in zip(base_shared_seq, head_shared_seq))
        else:
            order_changed_count = sum(b != h for b, h in zip(base_unique_order, head_unique_order))

    object_key_order_changed = object_key_order_changed_count > 0

    for key in head_groups:
        b_rows = base_groups.get(key, [])
        h_rows = head_groups[key]
        if len(b_rows) <= 1 and len(h_rows) <= 1:
            continue
        if len(sample_diffs) >= 32:
            break
        b_conflicting = len({canonical_row(row) for _, row in b_rows}) > 1
        h_conflicting = len({canonical_row(row) for _, row in h_rows}) > 1
        conflicting = b_conflicting or h_conflicting
        sample_diffs.append({
            "kind": "duplicate_conflict" if conflicting else "duplicate",
            "input": h_rows[0][1][0],
            "base_count": len(b_rows),
            "head_count": len(h_rows),
            "base_indices": [idx for idx, _ in b_rows],
            "head_indices": [idx for idx, _ in h_rows],
            "conflicting": conflicting,
        })
    for key in base_groups:
        if key in head_groups or len(base_groups[key]) <= 1:
            continue
        if len(sample_diffs) >= 32:
            break
        b_rows = base_groups[key]
        conflicting = len({canonical_row(row) for _, row in b_rows}) > 1
        sample_diffs.append({
            "kind": "duplicate_conflict" if conflicting else "duplicate",
            "input": b_rows[0][1][0],
            "base_count": len(b_rows),
            "head_count": 0,
            "base_indices": [idx for idx, _ in b_rows],
            "head_indices": [],
            "conflicting": conflicting,
        })
    if order_changed and len(sample_diffs) < 32:
        if same_shared_multiplicity:
            for pos, (b_key, h_key) in enumerate(zip(base_shared_seq, head_shared_seq)):
                if b_key != h_key and len(sample_diffs) < 32:
                    sample_diffs.append({
                        "kind": "reordered",
                        "position": pos,
                        "base_input": base_groups[b_key][0][1][0],
                        "head_input": head_groups[h_key][0][1][0],
                    })
        else:
            for pos, (b_key, h_key) in enumerate(zip(base_unique_order, head_unique_order)):
                if b_key != h_key and len(sample_diffs) < 32:
                    sample_diffs.append({
                        "kind": "reordered",
                        "position": pos,
                        "base_input": base_groups[b_key][0][1][0],
                        "head_input": head_groups[h_key][0][1][0],
                    })
    for entry in key_order_diffs:
        if len(sample_diffs) >= 32:
            break
        sample_diffs.append(entry)

    warnings = []
    if duplicates_detected:
        warnings.append(
            f"duplicate input rows detected (base: {base_duplicate_count} extra, "
            f"head: {head_duplicate_count} extra); row count {len(base_rows)} -> {len(head_rows)}"
        )
    if duplicate_conflicts_detected:
        warnings.append(
            f"conflicting expectations on duplicate input rows "
            f"(base: {base_conflict_count}, head: {head_conflict_count})"
        )
    if order_changed:
        warnings.append("row order changed (mutant case indices may be affected)")
    if object_key_order_changed:
        warnings.append(
            f"object key order changed in {object_key_order_changed_count} row(s) "
            "(serialized vectors_sha256 differs)"
        )

    if vectors_changed:
        audit_impact = "VECTORS_DELTA"
    elif design_changed:
        audit_impact = "DESIGN_ONLY_DELTA"
    else:
        audit_impact = "UNCHANGED_PROVED_CORE"

    return {
        "target": target,
        "design_changed": design_changed,
        "vectors_changed": vectors_changed,
        "audit_impact": audit_impact,
        "base_design_hash": base_design_hash,
        "head_design_hash": head_design_hash,
        "base_vectors_sha256": base_vectors_sha256,
        "head_vectors_sha256": head_vectors_sha256,
        "base_row_count": len(base_rows),
        "head_row_count": len(head_rows),
        "added_count": added_count,
        "removed_count": removed_count,
        "changed_count": changed_count,
        "duplicates_detected": duplicates_detected,
        "base_duplicate_count": base_duplicate_count,
        "head_duplicate_count": head_duplicate_count,
        "duplicate_count_delta": head_duplicate_count - base_duplicate_count,
        "duplicate_conflicts_detected": duplicate_conflicts_detected,
        "base_conflict_count": base_conflict_count,
        "head_conflict_count": head_conflict_count,
        "duplicate_inputs": {"base": base_dup_entries, "head": head_dup_entries},
        "order_changed": order_changed,
        "order_changed_count": order_changed_count,
        "object_key_order_changed": object_key_order_changed,
        "object_key_order_changed_count": object_key_order_changed_count,
        "warnings": warnings,
        "sample_diffs": sample_diffs,
    }


def handle(db, msg, principal=None):
    if principal is None:
        principal = auth.Principal("operator", {"*"}, {"*"})
    if (not isinstance(msg, dict) or type(msg.get("v")) is not int or msg["v"] != VERSION
            or any(type(v) is not str for k, v in msg.items() if k != "v")):
        raise ValueError("expected v1 request")
    op = msg.get("op")
    keys = {"predesign": {"target"}, "verify": {"target", "design", "adapter"},
            "doctor": set(), "targets": set(), "status": {"id"},
            "result": {"id"}, "cancel": {"id"}}
    keys.update(audit=keys["verify"], proof_delta={"target", "base_design", "head_design"},
                jobs=set(), capabilities=set(), version=set(), upstream_status=set())
    if op not in keys or set(msg) != keys[op] | {"v", "op"}:
        raise ValueError("unknown operation or invalid fields")
    principal.require(op, msg.get("target"))
    if op == "capabilities":
        return dict(operations=sorted(k for k in keys if "*" in principal.scopes or k in principal.scopes),
                    max_request_bytes=16384, max_active=32, timeout_seconds=1200,
                    policy="registered implementations only", protocol=VERSION)
    if op in ("version", "upstream_status"):
        from . import upstream
        return upstream.version() if op == "version" else upstream.status(STATE)
    if op == "proof_delta":
        return _proof_delta(db, msg, principal)
    if op == "jobs":
        return {"jobs": db.history(principal.owner, principal.targets)}
    if op == "doctor":
        with LOCK.open("a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"worker": "running"}
            return {"worker": "offline"}
    if op == "targets":
        return {k: list(t["adapters"]) for k, t in engine.targets().items()
                if "*" in principal.targets or k in principal.targets}
    if op in ("predesign", "verify", "audit"):
        req = dict(msg, owner=principal.owner, **engine.identity(msg))
        design_for(db, req)
        return {"id": db.submit(req)}
    job = db.get(msg["id"])
    principal.require(op, job["request"]["target"], job["request"].get("owner", "operator"))
    if op == "cancel":
        return {"cancelled": db.cancel(msg["id"])}
    if op == "status":
        del job["result"]
    return job


def bounded(argv, payload, cancelled, timeout):
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        inp.write(json.dumps(payload).encode())
        inp.seek(0)
        deadline = time.monotonic() + timeout
        p = subprocess.Popen(argv, stdin=inp, stdout=out, stderr=err, start_new_session=True)
        try:
            while p.poll() is None:
                if time.monotonic() >= deadline:
                    raise TimeoutError("execution timeout")
                if cancelled():
                    raise ValueError("cancelled")
                if max(out.tell(), err.tell()) > 8 << 20:
                    raise ValueError("output exceeded limit")
                time.sleep(.1)
            if time.monotonic() >= deadline:
                raise TimeoutError("execution timeout")
            if err.tell() > 8 << 20:
                raise ValueError("log too large")
            if p.returncode:
                err.seek(max(0, err.tell() - 1500))
                raise ValueError(err.read(1500).decode(errors="replace") or "execution failed")
            if out.tell() > 8 << 20:
                raise ValueError("result too large")
            out.seek(0)
            return json.load(out)
        finally:
            # Give the engine time to unwind its adapter group and proof workspace.
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(p.pid, sig)
                except ProcessLookupError:
                    break
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    continue
            p.wait()


def work(db):
    signal.signal(signal.SIGTERM, engine.stop)
    with LOCK.open("a") as f:
        for attempt in range(20):
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 19:
                    raise
                time.sleep(.05)
        db.recover()
        # Signal readiness from the actual unit with its own environment and spool.
        address = os.environ.pop("NOTIFY_SOCKET", None)
        if address:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
                if address.startswith("@"):
                    address = "\0" + address[1:]
                notifier.sendto(b"READY=1", address)
        while True:
            job = db.claim()
            if not job:
                time.sleep(.5)
                continue
            key = job["id"], job["attempt"]
            try:
                req = job["request"]
                result = bounded([sys.executable, "-B", engine.__file__],
                                 [req, design_for(db, req)],
                                 lambda: db.get(job["id"])["state"] != "running", 1200)
                if req["op"] in ("verify", "audit"):
                    design_for(db, req)
                if not isinstance(result, dict):
                    raise ValueError("invalid job result")
                db.finish(*key, result=result)
            except Exception as exc:
                db.finish(*key, error=str(exc)[-1600:])


def open_spool():
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Spool(STATE / "jobs.db")


def main():
    os.umask(0o077)
    gateway = sys.argv[1:] == ["--gateway"]
    try:
        if sys.argv[1:] == ["--worker"]:
            work(open_spool())
            return
        if sys.argv[1:] and not gateway:
            raise ValueError("expected --gateway, --worker or no arguments")
        data = sys.stdin.buffer.read(16385)
        if len(data) > 16384:
            raise ValueError("one JSON request up to 16 KiB expected")
        msg = json.loads(data)
        if type(msg) is not dict:
            raise ValueError("malformed request")
        principal = auth.authenticate(STATE, msg.pop("key", None)) if gateway else None
        db = None if msg.get("op") in ("version", "upstream_status") else open_spool()
        reply = handle(db, msg, principal)
        print(json.dumps({"v": VERSION, "ok": True, "data": reply}, allow_nan=False))
    except (ValueError, KeyError, TypeError, OSError, RecursionError, sqlite3.Error) as exc:
        if sys.argv[1:] == ["--worker"]:
            print(f"worker failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        error = str(exc)
        if gateway and error not in {"active job limit reached", "design not ready"}:
            error = "request denied or invalid"
        print(json.dumps({"v": VERSION, "ok": False, "error": error}))
        sys.exit(1)
