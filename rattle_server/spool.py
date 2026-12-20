"""Single-worker durable spool. Each operation uses its own SQLite transaction."""
from contextlib import contextmanager
import hashlib
import json
import sqlite3
import uuid


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(*parts):
    return hashlib.sha256(encode(parts).encode()).hexdigest()


class Spool:
    def __init__(self, path):
        self.path = path
        with self._db(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                id TEXT PRIMARY KEY, state TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
                request TEXT NOT NULL, request_hash TEXT NOT NULL,
                result TEXT, result_hash TEXT, error TEXT)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            # Preserve prior hashed inputs and leave unavailable historical times NULL.
            for name in ("queued_at", "started_at", "finished_at"):
                if name not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {name} TEXT")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_request
                ON jobs(request) WHERE state IN ('queued','running')""")

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.execute("COMMIT")
        finally:
            db.close()  # Uncommitted transactions roll back.

    @staticmethod
    def _row(db, job):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row is None:
            raise ValueError("unknown job")
        return row

    @staticmethod
    def _read(row):
        job = dict(row)
        state, attempt = job["state"], job["attempt"]
        if state not in {"queued", "running", "succeeded", "failed", "cancelled"}:
            raise ValueError("bad job state")
        if (type(attempt) is not int or not 0 <= attempt <= 2
                or state == "queued" and attempt >= 2
                or state in ("running", "succeeded") and attempt == 0):
            raise ValueError("bad attempt counter")
        if type(job["id"]) is not str or type(job["request"]) is not str:
            raise ValueError("corrupt request")
        key = job.pop("request_hash")
        if digest(job["id"], job["request"]) != key:
            raise ValueError("corrupt request")
        job["request"] = json.loads(job["request"])
        expected = job.pop("result_hash")
        if job["state"] == "succeeded":
            if type(job["result"]) is not str or digest(key, attempt, job["result"]) != expected:
                raise ValueError("corrupt result")
            job["result"] = json.loads(job["result"])
        elif job["result"] is not None or expected is not None:
            raise ValueError("unexpected result")
        return job

    def submit(self, request):
        data = encode(request)
        with self._db(write=True) as db:
            active = db.execute("""SELECT * FROM jobs WHERE request=?
                AND state IN ('queued','running')""", (data,)).fetchone()
            if active:
                try:
                    return self._read(active)["id"]
                except ValueError:
                    db.execute("UPDATE jobs SET state='failed',finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error='corrupt job' WHERE id IS ?",
                               (active["id"],))
            owner = request.get("owner", "operator")
            pending = db.execute("""SELECT id,request,request_hash FROM jobs
                WHERE state IN ('queued','running')""")
            if sum(json.loads(r["request"]).get("owner", "operator") == owner
                   for r in pending if type(r["request"]) is str and type(r["id"]) is str and digest(r["id"], r["request"]) == r["request_hash"]) >= 32:
                raise ValueError("active job limit reached")
            job = uuid.uuid4().hex
            db.execute("""INSERT INTO jobs(id,state,request,request_hash,queued_at)
                VALUES(?,'queued',?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""", (job, data, digest(job, data)))
            return job

    def history(self, owner: str, targets: set[str]):
        summaries = []
        with self._db() as db:
            for row in db.execute("""SELECT id,state,attempt,queued_at,started_at,finished_at,
                    request,request_hash FROM jobs ORDER BY rowid DESC"""):
                summary = dict(row)
                data = summary.pop("request")
                if digest(row["id"], data) != summary.pop("request_hash"):
                    continue  # Never trust a corrupted owner or target.
                req = json.loads(data)
                if req.get("owner", "operator") != owner:
                    continue
                if "*" not in targets and req.get("target") not in targets:
                    continue
                summary.update({k: req[k] for k in ("op", "target", "adapter") if k in req})
                summaries.append(summary)
                if len(summaries) == 50:
                    break
        return summaries

    def get(self, job):
        with self._db() as db:
            return self._read(self._row(db, job))

    def cancel(self, job):
        with self._db(write=True) as db:
            self._row(db, job)
            return db.execute("""UPDATE jobs SET state='cancelled',finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                WHERE id=? AND state IN ('queued','running')""", (job,)).rowcount == 1

    def recover(self):
        """Only the newly elected exclusive worker may recover interrupted jobs."""
        with self._db(write=True) as db:
            db.execute("""UPDATE jobs SET state='failed',finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), error='interrupted twice'
                WHERE state='running' AND attempt>=2""")
            db.execute("UPDATE jobs SET state='queued',started_at=NULL WHERE state='running'")

    def claim(self):
        with self._db(write=True) as db:
            while True:
                row = db.execute("""SELECT * FROM jobs WHERE state='queued'
                    ORDER BY rowid LIMIT 1""").fetchone()
                if not row:
                    return None
                try:
                    job = self._read(row)
                except ValueError:
                    db.execute("UPDATE jobs SET state='failed',finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),error='corrupt job' WHERE id IS ?",
                               (row["id"],))
                    continue
                db.execute("UPDATE jobs SET state='running',started_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),attempt=attempt+1 WHERE id=?",
                           (job["id"],))
                return self._read(self._row(db, job["id"]))

    def finish(self, job, attempt, result=None, error=None):
        with self._db(write=True) as db:
            row = self._row(db, job)
            if type(attempt) is not int or row["state"] != "running" or row["attempt"] != attempt:
                return False
            self._read(row)
            if (result is None) == (error is None):
                raise ValueError("supply either result or error")
            # Vector bytes depend on object member order. Only requests are canonicalized.
            data = json.dumps(result, allow_nan=False, separators=(",", ":")) if error is None else None
            checksum = digest(row["request_hash"], attempt, data) if data else None
            return db.execute("""UPDATE jobs SET state=?,finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),result=?,result_hash=?,error=?
                WHERE id=? AND state='running' AND attempt=?""",
                ("failed" if error is not None else "succeeded", data, checksum,
                 error, job, attempt)).rowcount == 1
