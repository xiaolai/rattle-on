import fcntl
import json
import os
from pathlib import Path
import tempfile
import subprocess
import unittest
from unittest.mock import patch, call

from rattle_server import upstream
from scripts import track_upstream as tracker


class Tracking(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.folder = self.state / "upstream"
        self.latest = self.folder / "latest.json"
        self.pin = upstream.PIN
        self.head = "a" * 40
        self.api = {"/commits/main": {"sha": self.pin}, "/tags?per_page=100&page=1": [],
                    "/releases?per_page=100&page=1": [],
                    f"/compare/{self.pin}...{self.head}": dict(status="ahead", ahead_by=1,
                        merge_base_commit=dict(sha=self.pin), base_commit=dict(sha=self.pin),
                        files=[dict(filename="rattle/compiler/file")])}
        self.evidence = dict(compiler_sha256="b"*64, proofs=2, cases=544, mutants=11, sha=self.head)
        mocks = (patch.dict(os.environ, RATTLE_STATE=tmp.name, RATTLE_COMPILER_PIN="fixture"),
                 patch.object(tracker, "fetch", side_effect=self.api.__getitem__),
                 patch.object(tracker.engine, "RATTLE", self.state),
                 patch.object(tracker.engine, "check_toolchain"),
                 patch.object(tracker.subprocess, "check_output", return_value=self.pin),
                 patch.object(tracker.subprocess, "run"))
        for item in mocks:
            self.addCleanup(item.stop)
        _, self.fetch, _, self.check, self.git, self.build = [item.start() for item in mocks]
        self.build.return_value.stdout = json.dumps(self.evidence)
        (self.state / "build").mkdir()
        (self.state / "build/rattle").write_bytes(b"pinned")

    def test_no_update_and_ref_activity(self):
        self.assertEqual(upstream.status(self.state)["state"], "never_checked")
        self.assertEqual(tracker.track(self.state)["state"], "current")
        self.api["/tags?per_page=100&page=1"].append(dict(name="new", commit=dict(sha=self.pin)))
        self.api["/releases?per_page=100&page=1"].append(dict(id=1, tag_name="new", published_at="now"))
        tracker.track(self.state)
        count = self.fetch.call_count
        self.assertTrue(upstream.status(self.state)["refs_changed"])
        self.assertEqual(upstream.version()["state"], "pinned")
        self.assertEqual(count, self.fetch.call_count)
        self.build.assert_not_called()
        self.assertEqual(len(list(self.folder.glob("report-*"))), 2)

    def test_candidate_never_promotes(self):
        self.api["/commits/main"]["sha"] = self.head
        self.assertEqual(tracker.track(self.state, True)["state"], "update_available")
        self.build.assert_not_called()
        tracker.track(self.state)
        status = upstream.status(self.state)
        self.assertEqual(status["state"], "compatible")
        self.assertEqual(status["areas"], {"rattle/compiler": 1})
        self.assertEqual(upstream.version()["installed_sha"], self.pin)
        self.assertEqual(self.git.call_args_list, [
            call(["git", "rev-parse", "HEAD"], cwd=self.state, timeout=30, text=True)] * 2)
        self.build.assert_called_once_with(
            ["bash", tracker.ROOT / "scripts/evaluate_candidate.sh", self.head],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=13*3600)
        self.assertEqual((self.state / "build/rattle").read_bytes(), b"pinned")
        for key, bad in (("sha", self.pin), ("compiler_sha256", "bad"), ("cases", 543),
                         ("proofs", 1), ("mutants", 10)):
            self.build.return_value.stdout = json.dumps({**self.evidence, key:bad})
            self.assertEqual(tracker.track(self.state)["state"], "failed")
            self.assertNotIn("candidate_sha256", upstream.status(self.state))

    def test_no_build_on_drift_or_divergence(self):
        self.api["/commits/main"]["sha"] = self.head
        self.check.side_effect = ValueError("drift")
        self.assertEqual(tracker.track(self.state)["state"], "drift")
        self.check.side_effect = None
        self.api[f"/compare/{self.pin}...{self.head}"]["status"] = "diverged"
        self.assertEqual(tracker.track(self.state)["state"], "diverged")
        self.api["/commits/main"]["sha"] = "--invalid"
        self.assertEqual(tracker.track(self.state)["state"], "error")
        self.build.assert_not_called()

    def test_lock_failure_stale_and_malformed_state(self):
        row = tracker.track(self.state)
        with (self.folder / "check.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                tracker.track(self.state)
        with patch.object(upstream.time, "time", return_value=row["checked_at"]+upstream.MAX_AGE+1):
            self.assertEqual(upstream.status(self.state)["state"], "stale")
            self.assertEqual(upstream.version()["state"], "unavailable")
        self.fetch.side_effect = TimeoutError("internal detail")
        self.assertEqual(tracker.track(self.state)["state"], "error")
        self.assertNotIn("internal detail", self.latest.read_text())
        for data in ("{", " "*65537, json.dumps(dict(row, areas={"private":1})),
                     json.dumps(dict(row, upstream_sha=self.head))):
            self.latest.write_text(data)
            self.assertEqual(upstream.status(self.state)["state"], "error")

    def test_recovery_compares_last_successful_inventory(self):
        tracker.track(self.state)
        self.fetch.side_effect = TimeoutError()
        for _ in range(2):
            self.assertEqual(tracker.track(self.state)["state"], "error")
        self.fetch.side_effect = self.api.__getitem__
        self.api["/releases?per_page=100&page=1"].append(dict(id=1, tag_name="v1", published_at="now"))
        self.assertTrue(tracker.track(self.state)["refs_changed"])
        self.assertFalse(tracker.track(self.state)["refs_changed"])

    def test_pinned_requires_consistent_observations_and_recovers(self):
        valid = tracker.track(self.state)
        for changes in (dict(checked_at=10**400), dict(state="drift", installed_sha=self.head),
                        dict(state="error", installed_sha=None, compiler_sha256=None),
                        dict(state="drift")):
            self.latest.write_text(json.dumps(dict(valid, **changes)))
            self.assertEqual(upstream.version()["state"], "unavailable")
            self.assertEqual(upstream.status(self.state)["state"], "error")
            self.assertEqual(tracker.track(self.state)["state"], "current")


class ReadOnlyQueries(unittest.TestCase):
    def test_cli_does_not_open_or_create_spool(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / "new"
            for existing in (False, True):
                if existing:
                    state.mkdir()
                    (state / "jobs.db").write_bytes(b"not a database")
                for op in ("version", "upstream_status"):
                    result = subprocess.check_output(
                        [tracker.ROOT / "rattlectl"], input=json.dumps(dict(v=1, op=op)).encode(),
                        env=dict(os.environ, RATTLE_STATE=str(state)), timeout=10)
                    self.assertTrue(json.loads(result)["ok"])
                    self.assertEqual(state.exists(), existing)
                    if existing:
                        self.assertEqual((state / "jobs.db").read_bytes(), b"not a database")
