import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from rattle_server import auth

ROOT = Path(__file__).resolve().parents[1]


class AccessTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.state = Path(work.name)

    def command(self, *args, success=True, script=ROOT / "scripts/auth.py"):
        result = subprocess.run([sys.executable, "-B", script, "--state", self.state, *args],
                                cwd=self.state, capture_output=True, timeout=15)
        self.assertEqual(result.returncode == 0, success)
        self.assertEqual(result.stdout, b"")
        if success:
            self.assertEqual(result.stderr, b"")
        else:
            self.assertEqual(result.stderr, b"Grant update failed. Check grant settings and file permissions.\n")

    def issue(self, owner, name, *extra):
        path = self.state / name
        self.command("issue", owner, "admission", "--out", path, *extra)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        return path.read_text().strip()

    def test_version_scopes_are_independent_and_existing_keys_stay_limited(self):
        original = "predesign verify doctor targets status result cancel audit capabilities jobs".split()
        legacy = self.issue("legacy", "old-key", "--scopes", *original)

        def call(key, op, **kwargs):
            payload = dict(v=1, op=op, key=key, **kwargs)
            process = subprocess.run([sys.executable, "-B", ROOT / "rattlectl", "--gateway"],
                                     cwd=self.state, input=json.dumps(payload), text=True,
                                     env=dict(os.environ, RATTLE_STATE=str(self.state)),
                                     capture_output=True, timeout=10)
            response = json.loads(process.stdout)
            self.assertEqual(response["ok"], process.returncode == 0)
            return response

        for permitted, other in (("version", "upstream_status"), ("upstream_status", "version")):
            key = self.issue("reader", permitted, "--scopes", "capabilities", permitted)
            self.assertEqual(call(key, "capabilities")["data"]["operations"], ["capabilities", permitted])
            data = call(key, permitted)["data"]
            self.assertIn("pinned_sha", data)
            if permitted == "upstream_status":
                self.assertEqual(data["state"], "never_checked")
            else:
                self.assertIn("installed_sha", data)
            self.assertFalse(call(key, permitted, target="admission")["ok"])
            self.assertFalse(call(key, other)["ok"])
            self.assertFalse(call(legacy, permitted)["ok"])
        self.assertEqual(call(legacy, "capabilities")["data"]["operations"], sorted(original))

    def test_legacy_cli_and_canonical_cli_share_grants(self):
        legacy = ROOT / "auth.py"
        self.assertEqual(legacy.resolve(strict=True), ROOT / "scripts/auth.py")
        canonical = ROOT / "scripts/auth.py"
        other = self.issue("bob", "unrelated")
        for i, (issuer, revoker) in enumerate(((legacy, canonical), (canonical, legacy))):
            with self.subTest(issuer=issuer, revoker=revoker):
                path = self.state / f"grant-{i}"
                self.command("issue", "alice", "access", "--out", path, script=issuer)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                keys = (path.read_text().strip(), self.issue("alice", path.name + "-second"))
                for key in keys:
                    self.assertEqual(auth.authenticate(self.state, key).owner, "alice")
                self.command("revoke", "alice", script=revoker)
                for key in keys:
                    with self.assertRaises(ValueError):
                        auth.authenticate(self.state, key)
                self.assertEqual(auth.authenticate(self.state, other).owner, "bob")
        self.command("issue", "operator", "access", "--out", self.state / "bad",
                     script=legacy, success=False)
        self.assertFalse((self.state / "bad").exists())

    def test_cross_entrypoints_with_default_home(self):
        legacy, canonical = ROOT / "auth.py", ROOT / "scripts/auth.py"
        env = dict(HOME=str(self.state), PATH=os.environ["PATH"])
        state = self.state / ".local/state/rattle-server"
        for index, (issue, revoke) in enumerate(((legacy, canonical), (canonical, legacy))):
            with self.subTest(issue=issue):
                path = self.state / f"credential-{index}"
                subprocess.run([sys.executable, "-B", issue, "issue", "alice", "access", "--out", path],
                               env=env, check=True, cwd=self.state, timeout=10)
                key = path.read_text().strip()
                self.assertEqual(auth.authenticate(state, key).owner, "alice")
                subprocess.run([sys.executable, "-B", revoke, "revoke", "alice"],
                               env=env, check=True, cwd=self.state, timeout=10)
                with self.assertRaisesRegex(ValueError, "^denied$"):
                    auth.authenticate(state, key)

    def test_output_cannot_replace_grant_store(self):
        store = self.state / "grants.json"
        for entry in (ROOT / "auth.py", ROOT / "scripts/auth.py"):
            with self.subTest(entry=entry):
                self.command("issue", "alice", "access", "--out", store, script=entry, success=False)
                self.assertFalse(store.exists())

    def test_invalid_key_encoding_is_a_denial(self):
        with self.assertRaisesRegex(ValueError, "^denied$"):
            auth.authenticate(self.state, json.loads(r'"\ud800"'))

    def test_invalid_keys_rejected_before_grant_read(self):
        with patch.object(auth, "_read", side_effect=PermissionError) as read:
            for key in ("", None, 1, b"bytes", "café", "  ", "\x00", "\r\n", " " + "A"*43, "A"*43 + "\n",
                        "A"*42, "A"*44, "A"*42 + "B",
                        *(c + "A"*42 for c in "\ud800é/\x00 +\n")):
                with self.subTest(key=key), self.assertRaisesRegex(ValueError, "^denied$"):
                    auth.authenticate(self.state, key)
            read.assert_not_called()
            with self.assertRaises(PermissionError):
                auth.authenticate(self.state, "A" * 43)

    def test_unusable_grant_store_is_not_a_bad_credential(self):
        store = self.state / "grants.json"
        digest = auth._digest("A" * 43)
        for data in ("{", "[]", "[" * 5000 + "]" * 5000, json.dumps({digest: None}),
                     json.dumps({digest: {"owner": "operator", "scopes": [], "targets": []}})):
            store.write_text(data)
            with self.assertRaisesRegex(OSError, "invalid grant store"):
                auth.authenticate(self.state, "A" * 43)
            with self.assertRaisesRegex(ValueError, "^denied$"):
                auth.authenticate(self.state, "")

    def test_store_missing_directory_and_malformed_entries(self):
        key = "A" * 43
        with self.assertRaises(ValueError):
            auth.authenticate(self.state, key)
        path = self.state / "grants.json"
        path.mkdir()
        with self.assertRaises(IsADirectoryError):
            auth.authenticate(self.state, key)
        path.rmdir()
        valid = dict(owner="a", scopes=["status"], targets=["access"])
        entries = [[], "x", {}, dict(valid, extra=True), dict(valid, owner=123),
                   dict(valid, scopes="status"), dict(valid, targets=None),
                   *(dict(valid, owner=v) for v in ("operator", "", "*")),
                   *(dict(valid, scopes=v) for v in ([], ["unknown"], [123], ["*"], [{}])),
                   *(dict(valid, targets=v) for v in ([], [123], [""], ["*"])),
                   *({k: v for k, v in valid.items() if k != missing} for missing in valid)]
        encoded = [json.dumps({auth._digest(key): entry}).encode() for entry in entries]
        for raw in [b"", b"\xff\xfe", b"null", b"123", b"true", b'"x"', *encoded]:
            path.write_bytes(raw)
            with self.assertRaises(OSError):
                auth.authenticate(self.state, key)
        path.write_text(json.dumps({auth._digest(key): valid}))
        with patch.object(auth, "_principal", side_effect=RecursionError), self.assertRaises(OSError):
            auth.authenticate(self.state, key)

    def test_scoped_grant(self):
        key = self.issue("a", "first", "--scopes", "status")
        principal = auth.authenticate(self.state, key)
        principal.require("status")
        principal.require("status", "admission", "a")
        for request in [("result",), ("status", "other"), ("status", "admission", "b")]:
            with self.assertRaisesRegex(ValueError, "^denied$"):
                principal.require(*request)
        data = (self.state / "grants.json").read_text()
        self.assertNotIn(key, data)
        self.assertIn(auth._digest(key), json.loads(data))
        self.command("issue", "a", "admission", "--out", self.state / "first", success=False)
        self.assertEqual((self.state / "first").read_text().strip(), key)

    def test_serialized_issue_and_revoke(self):
        with concurrent.futures.ThreadPoolExecutor() as pool:
            keys = list(pool.map(lambda n: self.issue("a" if n < 3 else "b", str(n)), range(4)))
        for key in keys:
            self.assertEqual(auth.authenticate(self.state, key).scopes, auth.SCOPES)
        self.command("revoke", "a")
        for key in [*keys[:3], "invalid", ""]:
            with self.assertRaisesRegex(ValueError, "^denied$"):
                auth.authenticate(self.state, key)
        self.assertEqual(auth.authenticate(self.state, keys[3]).owner, "b")

    def test_revoke_during_issue_preserves_both_updates(self):
        prior = [self.issue("alice", f"old{i}") for i in range(2)]
        issue = SimpleNamespace(command="issue", owner="bob", scopes=["status"],
                                targets=["admission"], out=self.state / "fresh")
        revoke = SimpleNamespace(command="revoke", owner="alice")
        paused, contended = threading.Event(), threading.Event()
        flock, replace = auth.fcntl.flock, auth.os.replace

        def observe_lock(file, mode):
            if paused.is_set() and mode == auth.fcntl.LOCK_EX:
                with self.assertRaises(BlockingIOError):
                    flock(file, mode | auth.fcntl.LOCK_NB)
                contended.set()
            return flock(file, mode)

        def pause_first_publish(src, dst):
            if not paused.is_set():
                paused.set()
                self.assertTrue(contended.wait(5))
            return replace(src, dst)

        with patch.object(auth.fcntl, "flock", observe_lock), patch.object(
                auth.os, "replace", pause_first_publish), concurrent.futures.ThreadPoolExecutor(2) as pool:
            issuing = pool.submit(auth._update, self.state, issue)
            self.assertTrue(paused.wait(5))
            revoking = pool.submit(auth._update, self.state, revoke)
            issuing.result(timeout=10)
            revoking.result(timeout=10)
        for key in prior:
            with self.assertRaisesRegex(ValueError, "^denied$"):
                auth.authenticate(self.state, key)
        self.assertEqual(auth.authenticate(self.state, issue.out.read_text().strip()).owner, "bob")

    def test_reserved_grants(self):
        for owner, target in [("operator", "admission"), ("*", "admission"), ("a", "*")]:
            self.command("issue", owner, target, "--out", self.state / "unused", success=False)
        auth.Principal("operator", {"*"}, {"*"}).require("status", "any")
        with self.assertRaises(ValueError):
            auth.Principal("a", {"*"}, {"*"}).require("status", "any")

    def test_issue_cleanup(self):
        previous = self.issue("a", "existing")
        original = set(self.state.iterdir())
        store = self.state / "grants.json"
        saved = store.read_bytes()
        args = SimpleNamespace(command="issue", owner="b", scopes=["status"],
                               targets=["admission"], out=self.state / "new")
        for failure in ("rattle_server.auth.json.dump", "rattle_server.auth.os.replace"):
            with patch(failure, side_effect=OSError("write failed")), self.assertRaises(OSError):
                auth._update(self.state, args)
            self.assertEqual(set(self.state.iterdir()), original)
            self.assertEqual(store.read_bytes(), saved)
            self.assertEqual(auth.authenticate(self.state, previous).owner, "a")

        def replace_output(*unused):
            args.out.rename(self.state / "moved")
            args.out.write_text("replacement")
            raise OSError("publication failed")

        with patch("rattle_server.auth.os.replace", side_effect=replace_output), self.assertRaises(OSError):
            auth._update(self.state, args)
        self.assertEqual(args.out.read_text(), "replacement")
        self.assertEqual(store.read_bytes(), saved)

    def test_proof_delta_scope_is_explicit_and_enforced(self):
        self.assertIn("proof_delta", auth.SCOPES)
        key = self.issue("delta-user", "delta-key", "--scopes", "proof_delta")
        principal = auth.authenticate(self.state, key)
        principal.require("proof_delta", "admission", "delta-user")
        for req in (("audit", "admission", "delta-user"),
                    ("proof_delta", "access", "delta-user"),
                    ("proof_delta", "admission", "other-user")):
            with self.assertRaisesRegex(ValueError, "^denied$"):
                principal.require(*req)
