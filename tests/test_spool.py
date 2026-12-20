from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from threading import Barrier

from rattle_server.spool import Spool


class SpoolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "jobs.db"
        self.s = Spool(self.path)

    def test_concurrent_submit_and_claim(self):
        with ThreadPoolExecutor(8) as pool:
            ids = list(pool.map(lambda _: self.s.submit({"a": 1, "b": 2}), range(20)))
            self.assertEqual(len(set(ids)), 1)
            jobs = list(pool.map(lambda _: self.s.claim(), range(8)))
        self.assertEqual([j["id"] for j in jobs if j], ids[:1])
        self.assertEqual(self.s.submit({"b": 2, "a": 1}), ids[0])
        self.assertTrue(self.s.finish(ids[0], 1, result={"ok": True}))
        self.assertEqual(Spool(self.path).get(ids[0])["result"], {"ok": True})
        self.assertNotEqual(self.s.submit({"a": 1, "b": 2}), ids[0])

    def test_recover_and_fence(self):
        job = self.s.submit({})
        self.assertEqual(self.s.claim()["attempt"], 1)
        restarted = Spool(self.path)
        restarted.recover()
        self.assertEqual(restarted.claim()["attempt"], 2)
        self.assertFalse(self.s.finish(job, 1, result={}))
        restarted.recover()
        self.assertIsNone(restarted.claim())
        self.assertEqual(restarted.get(job)["state"], "failed")
        self.assertFalse(self.s.finish(job, 2, result={}))

    def test_cancel(self):
        a, b = [self.s.submit({"n": i}) for i in range(2)]
        self.assertEqual(self.s.claim()["id"], a)
        for job in [a, b]:
            self.assertTrue(self.s.cancel(job))
            self.assertFalse(self.s.finish(job, 1, result={}))
            self.assertEqual(self.s.get(job)["state"], "cancelled")
        self.assertIsNone(self.s.claim())

    def test_corrupt_active_resubmit(self):
        old = self.s.submit({"a":1})
        broken = self.s.submit({"a":2})
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        with db:
            db.execute("UPDATE jobs SET request_hash='wrong' WHERE id=?", (old,))
            db.execute("UPDATE jobs SET attempt='oops' WHERE id=?", (broken,))
        new = self.s.submit({"a":1})
        self.assertNotEqual(new, old)
        self.assertEqual(self.s.claim()["id"], new)

    def test_attempt_type_and_binary_result(self):
        job = self.s.submit({})
        self.s.claim()
        for invalid in (True, 1.0):
            self.assertFalse(self.s.finish(job, invalid, result={}))
        self.assertTrue(self.s.finish(job, 1, result={}))
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        db.execute("UPDATE jobs SET result=? WHERE id=?", (b"{}", job))
        with self.assertRaisesRegex(ValueError, "corrupt result"):
            self.s.get(job)

    def test_invalid_states_and_identifiers(self):
        exhausted, invalid, binary, missing, good = [self.s.submit({"n": i}) for i in range(5)]
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        db.execute("UPDATE jobs SET attempt=2 WHERE id=?", (exhausted,))
        db.execute("UPDATE jobs SET state='unknown' WHERE id=?", (invalid,))
        db.execute("UPDATE jobs SET id=? WHERE id=?", (b"binary", binary))
        db.execute("UPDATE jobs SET id=NULL WHERE id=?", (missing,))
        for job in (exhausted, invalid, b"binary"):
            with self.assertRaises(ValueError):
                self.s.get(job)
        self.assertEqual(self.s.claim()["id"], good)
        self.assertIsNone(self.s.claim())

    def test_tamper(self):
        a, b = [self.s.submit({"n": i}) for i in range(2)]
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        db.execute("UPDATE jobs SET request='{}' WHERE id=?", (a,))
        with self.assertRaisesRegex(ValueError, "corrupt request"):
            self.s.get(a)
        self.assertEqual(self.s.claim()["id"], b)
        self.s.finish(b, 1, result={"verified": False})
        db.execute("UPDATE jobs SET result='{}' WHERE id=?", (b,))
        with self.assertRaisesRegex(ValueError, "corrupt result"):
            self.s.get(b)

    def test_failure(self):
        job = self.s.submit({})
        self.s.claim()
        self.assertTrue(self.s.finish(job, 1, error="timeout"))
        self.assertEqual(self.s.get(job)["error"], "timeout")
        self.assertFalse(self.s.cancel(job))
        for action in [self.s.get, self.s.cancel, lambda k: self.s.finish(k, 1, result={})]:
            with self.assertRaisesRegex(ValueError, "unknown"):
                action("nope")

    def test_history_scope_and_dates(self):
        for n in range(51):
            job = self.s.submit({"op": "verify", "adapter": "go", "target": "a", "n": n})
            self.s.cancel(job)
        self.s.submit({"target": "b", "owner": "guest"})
        other = self.s.submit({"target": "b"})
        history = self.s.history("operator", {"a"})
        self.assertEqual(len(history), 50)
        self.assertEqual(history[0]["id"], job)
        self.assertIsNone(history[0]["started_at"])
        self.assertLessEqual(history[0]["queued_at"], history[0]["finished_at"])
        self.assertEqual(self.s.history("operator", {"*"})[0]["id"], other)
        self.assertEqual(self.s.history("guest", {"a"}), [])
        self.assertEqual(len(self.s.history("guest", {"*"})), 1)
        self.assertFalse(set(history[0]) & {"request", "result", "error", "n"})

    def test_quota_atomic_after_dedup(self):
        ids = [self.s.submit({"n": i}) for i in range(31)]
        job = self.s.claim()
        barrier = Barrier(4, timeout=10)

        def submit(i):
            barrier.wait()
            try:
                return self.s.submit({"n": i})
            except ValueError as exc:
                self.assertIn("limit", str(exc))
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(bool(k) for k in pool.map(submit, range(31, 35))), 1)
        self.assertEqual(self.s.submit({"n": 0}), ids[0])
        self.assertTrue(self.s.submit({"owner": "guest"}))
        self.s.finish(job["id"], 1, result={})
        self.assertTrue(self.s.submit({"n": 35}))
        self.assertLessEqual(job["queued_at"], job["started_at"])
        self.assertLessEqual(job["started_at"], self.s.get(job["id"])["finished_at"])

    def test_legacy_migration(self):
        from rattle_server.spool import digest, encode
        old = self.path.with_name("old.db")
        db = sqlite3.connect(old)
        req = encode({"target": "test"})
        key = digest("old", req)
        with db:
            db.execute("""CREATE TABLE jobs(id TEXT PRIMARY KEY,state TEXT,attempt INTEGER,
                request TEXT,request_hash TEXT,result TEXT,result_hash TEXT,error TEXT)""")
            db.execute("INSERT INTO jobs VALUES('old','succeeded',1,?,?,'{}',?,NULL)",
                       (req, key, digest(key, 1, "{}")))
        db.close()
        self.assertEqual(Spool(old).get("old")["result"], {})
        self.assertIsNone(Spool(old).history("operator", {"*"})[0]["queued_at"])
