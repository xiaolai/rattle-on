import json
import os
from pathlib import Path
import subprocess
import shutil
import sqlite3
import socket
import tempfile
import sys
import unittest

from rattle_server import engine
from rattle_server.service import Spool


class Identifiers(unittest.TestCase):
    def test_keyless_gateway_never_queues(self):
        with tempfile.TemporaryDirectory() as folder:
            db = Spool(Path(folder) / "jobs.db")
            result = subprocess.run([engine.ROOT / "rattlectl", "--gateway"], cwd=folder,
                                    env=dict(HOME=folder, PATH=os.environ["PATH"], RATTLE_STATE=folder),
                                    input=json.dumps(dict(v=1, op="predesign", target="admission")),
                                    text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "")
            self.assertEqual(json.loads(result.stdout),
                             dict(v=1, ok=False, error="request denied or invalid"))
            self.assertIsNone(db.claim())

    def test_gateway_persists_owner_without_key(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            keyfile = state / "key"
            env = dict(HOME=folder, PATH=os.environ["PATH"], RATTLE_STATE=folder)
            subprocess.run([sys.executable, "-B", engine.ROOT / "scripts/auth.py", "issue",
                            "alice", "admission", "--out", keyfile], env=env, check=True, timeout=5)
            key = keyfile.read_text().strip()
            request = dict(v=1, op="predesign", target="admission", key=key)
            reply = json.loads(subprocess.check_output(
                [engine.ROOT / "rattlectl", "--gateway"], input=json.dumps(request), text=True,
                cwd=folder, env=env, timeout=5))
            self.assertTrue(reply["ok"])
            job = Spool(state / "jobs.db").get(reply["data"]["id"])
            self.assertEqual(job["request"]["owner"], "alice")
            self.assertFalse("key" in job["request"])
            self.assertFalse(key in json.dumps(job))

    def test_unsupported_identifiers_never_queued(self):
        cases = [
            (dict(v=1, op="predesign", target="no-such-target"), "unknown target"),
            (dict(v=1, op="verify", target="admission", adapter="no-such-adapter",
                  design="unused"), "unknown adapter"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            for req, expected in cases:
                with self.assertRaisesRegex(ValueError, expected):
                    engine.identity(req)
                p = subprocess.run([engine.ROOT / "rattlectl"], input=json.dumps(req),
                                   env=dict(os.environ, RATTLE_STATE=folder),
                                   text=True, capture_output=True, timeout=5)
                self.assertEqual(p.returncode, 1)
                self.assertEqual(json.loads(p.stdout), dict(v=1, ok=False, error=expected))
                db = sqlite3.connect(Path(folder) / "jobs.db")
                try:
                    self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
                finally:
                    db.close()

    def test_invalid_private_registrations_never_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "registry/pkg"
            (pkg / "valid").mkdir(parents=True)
            (pkg / "outside").symlink_to(root, target_is_directory=True)
            state = root / "state"
            env = dict(os.environ, RATTLE_REGISTRY=str(pkg.parent), RATTLE_STATE=str(state))
            for name, design, adapter, error in (
                ("admission", "valid", "valid", "duplicate target"),
                ("private", "missing", "valid", "No such file"),
                ("private", "valid", "missing", "No such file"),
                ("private", "outside", "valid", "target outside package"),
                ("private", "valid", "../..", "target outside package"),
            ):
                with self.subTest(name=name, design=design, adapter=adapter):
                    cfg = dict(design=design, adapters={"python": adapter}, controls=["proof"])
                    (pkg / "targets.json").write_text(json.dumps({name: cfg}))
                    req = dict(v=1, op="predesign", target=name)
                    result = subprocess.run([engine.ROOT / "rattlectl"], cwd=root, env=env,
                                            input=json.dumps(req), text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    reply = json.loads(result.stdout)
                    self.assertFalse(reply["ok"])
                    self.assertIn(error, reply["error"])
                    self.assertIsNone(Spool(state / "jobs.db").claim())

    def test_installed_symlink_from_unrelated_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            base = home / ".local/share/rattle-server"
            release = base / "releases" / ("a" * 40)
            release.mkdir(parents=True)
            for name in ("rattlectl", "targets.json"):
                shutil.copy2(engine.ROOT / name, release)
            for name in ("rattle_server", "adapters", "verification/design"):
                shutil.copytree(engine.ROOT / name, release / name)
            (base / "current").symlink_to(release, target_is_directory=True)
            cli = home / ".local/bin/rattlectl"
            cli.parent.mkdir()
            cli.symlink_to(base / "current/rattlectl")
            cwd = home / "unrelated"
            cwd.mkdir()
            env = dict(HOME=tmp, PATH=os.environ["PATH"], PYTHONNOUSERSITE="1")
            req = dict(v=1, op="predesign", target="admission")
            reply = json.loads(subprocess.check_output(
                [cli], input=json.dumps(req), text=True, cwd=cwd, env=env, timeout=5))
            self.assertTrue(reply["ok"])
            self.assertTrue(reply["data"]["id"])
            path = home / ".local/state/rattle-server/jobs.db"
            self.assertTrue(path.is_file())
            job = Spool(path).claim()
            self.assertIsNotNone(job)
            self.assertEqual(job["id"], reply["data"]["id"])
            self.assertEqual(job["request"]["target"], "admission")
            self.assertEqual(job["request"]["op"], "predesign")

    def test_readiness_after_recovery(self):
        from unittest.mock import patch
        from rattle_server import service
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            state = Path(folder)
            db = Spool(state / "jobs.db")
            jid = db.submit({"op": "predesign"})
            db.claim()
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                address = str(state / "notify")
                sock.bind(address)
                sock.setblocking(False)
                states = []

                class Notifier(socket.socket):
                    def sendto(self, *args):
                        states.append(db.get(jid)["state"])
                        return super().sendto(*args)

                with patch.dict(os.environ, NOTIFY_SOCKET=address), patch.object(
                        service, "LOCK", state/"lock"), patch.object(
                        service.signal, "signal"), patch.object(
                        db, "recover", side_effect=RuntimeError("recovery failed")):
                    with self.assertRaisesRegex(RuntimeError, "recovery failed"):
                        service.work(db)
                with self.assertRaises(BlockingIOError):
                    sock.recv(64)

                with patch.dict(os.environ, NOTIFY_SOCKET=address), patch.object(
                        service, "LOCK", state/"lock"), patch.object(
                        db, "claim", side_effect=KeyboardInterrupt), patch.object(
                        service.signal, "signal"), patch.object(
                        service.socket, "socket", Notifier), self.assertRaises(KeyboardInterrupt):
                    service.work(db)
                self.assertEqual(states, ["queued"])
                sock.settimeout(2)
                self.assertEqual(sock.recv(64), b"READY=1")
                self.assertEqual(db.get(jid)["state"], "queued")
