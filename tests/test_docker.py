"""Exercise the image launchers with real subprocesses and disposable CLI stand-ins."""
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest


class LauncherTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        launcher = Path(__file__).resolve().parents[1] / "deploy/docker/launch.py"
        for name in ("demo", "mcp"):
            (self.root / name).symlink_to(launcher)
        self.program("grep", "import os; sys.exit(int(os.getenv('NO_AVX', '0')))")
        self.program("rattlectl", """
import json, os, time
from pathlib import Path
if sys.argv[1:] == ['--worker']:
    print('worker diagnostic', flush=True)
    Path('pid').write_text(str(os.getpid()))
    if os.getenv('CRASH'):
        sys.exit(7)
    time.sleep(30)
assert json.load(sys.stdin) == {'v': 1, 'op': 'doctor'}
ready = Path('probe').exists() and Path('pid').exists()
Path('probe').touch()
if ready:
    Path('ready').touch()
print(json.dumps(dict(v=1, ok=True, data=dict(worker='running' if ready else 'offline'))))
""")
        self.program("rattle-mcp", """
import os, signal, time
from pathlib import Path
assert Path('ready').exists()
Path('bridge').write_text(str(os.getpid()))
if os.getenv('STUBBORN') and os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('descendant').touch()
    time.sleep(10)
    sys.exit(1)
sys.stdout.write(sys.stdin.read())
""")
        (self.root / "scripts").mkdir()
        self.program("scripts/smoke_worker.py", """
import os
from pathlib import Path
assert Path('ready').exists() and sys.argv[1:] == ['rattlectl']
Path('proved').touch()
sys.exit(int(os.getenv('FAIL_PROOF', '0')))
""")
        self.program("scripts/smoke_stdio.py", """
from pathlib import Path
assert Path('proved').exists()
Path('checked').touch()
""")

    def program(self, name, body):
        path = self.root / name
        path.write_text("#!/usr/bin/env python3\nimport sys\n" + body)
        path.chmod(0o755)

    def launch(self, mode, **env):
        return subprocess.Popen([sys.executable, self.root / mode], cwd=self.root,
                                env=dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", **env),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def finish(self, proc, code, message=""):
        with proc:
            out, err = proc.communicate(message, timeout=10)
        self.assertEqual(proc.returncode, code, err)
        for pid in (self.root / "pid", self.root / "bridge"):
            if pid.exists():
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid.read_text()), 0)
        return out, err

    def test_mcp_waits_for_readiness_and_preserves_stdio_until_eof(self):
        message = '{"jsonrpc":"2.0","id":1}\n'
        out, err = self.finish(self.launch("mcp"), 0, message)
        self.assertEqual(out, message)
        self.assertIn("worker diagnostic", err)

    def test_signal_stops_bridge_and_worker(self):
        with self.launch("mcp", STUBBORN="1") as proc:
            try:
                deadline = time.monotonic() + 5
                while not (self.root / "descendant").exists() and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue((self.root / "descendant").exists())
                self.assertTrue((self.root / "bridge").read_text().isdigit())
            finally:
                proc.terminate()
            # Leave stdin open. Even a stubborn grandchild must release stdout.
            proc.wait(timeout=8)
            self.assertTrue(select.select([proc.stdout], [], [], 1)[0])
            self.assertEqual(proc.stdout.read(1), "")
            self.finish(proc, 128 + signal.SIGTERM)

    def test_worker_exit_fails_startup(self):
        self.finish(self.launch("mcp", CRASH="1"), 7)
        self.assertFalse((self.root / "bridge").exists())

    def test_unsupported_cpu(self):
        out, err = self.finish(self.launch("mcp", NO_AVX="1"), 1)
        self.assertFalse(out)
        self.assertIn("AVX2", err)
        self.assertFalse((self.root / "pid").exists())

    def test_failed_proof_stops_demo(self):
        out, _ = self.finish(self.launch("demo", FAIL_PROOF="5"), 5)
        self.assertNotIn("Demo passed", out)
        self.assertFalse((self.root / "checked").exists())

    def test_demo_runs_both_checks(self):
        out, _ = self.finish(self.launch("demo"), 0)
        self.assertTrue((self.root / "checked").exists())
        self.assertIn("Demo passed", out)
