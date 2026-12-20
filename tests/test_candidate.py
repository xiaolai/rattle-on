"""Candidate acceptance with a temporary Git fixture and a local Bazel stand-in."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import check_candidate as candidate


BAZEL = r'''#!/usr/bin/env python3
from pathlib import Path
import sys
folder, target = sys.argv[-1][2:].split(":")
binary = Path("bazel-bin") / folder / target
if binary.exists():
    source = (Path(folder) / "src/main.rt").read_text()
    fn = "allow" if target == "agent_access" else ("freeze" if "controls == 0" in source else "verify")
    print(fn + "-returns-goal the goal does not follow")
    sys.exit(1)
print("build progress")
binary.parent.mkdir(parents=True)
expr = ("int(i in (19,27,31))" if target == "agent_access"
        else "int(i % 16 == 15), int(i == 255)")
binary.write_text("#!/usr/bin/env python3\nimport sys\nfor i,_ in enumerate(sys.stdin): print(" + expr + ")\n")
binary.chmod(0o700)
'''


class CandidateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "rattle"
        self.root.mkdir()
        (self.root / ".gitignore").write_text("build/\nbazel-bin/\n")
        self.compiler = self.root / "build/rattle"
        self.compiler.parent.mkdir()
        self.compiler.write_bytes(b"fixture")
        self.compiler.chmod(0o700)
        bazel = self.root / "build/bazel"
        bazel.write_text(BAZEL)
        bazel.chmod(0o700)
        self.git("init", "-q", "..")
        self.git("add", ".gitignore")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--no-gpg-sign", "-qm", "fixture")
        self.sha = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, text=True)

    def run_candidate(self):
        env = dict(os.environ, PATH=str(self.compiler.parent) + os.pathsep + os.environ["PATH"],
                   GOPROXY="off", GOTOOLCHAIN="local")
        result = subprocess.run([sys.executable, "-B", candidate.__file__, "--root", self.root,
                                 "--sha", self.sha], env=env, capture_output=True, text=True, timeout=90)
        return result

    def test_real_runners_oracles_controls_and_replay(self):
        result = self.run_candidate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertEqual(json.loads(result.stdout), dict(sha=self.sha, cases=544, proofs=2,
                         mutants=11, compiler_sha256=hashlib.sha256(b"fixture").hexdigest()))

    def test_oracle_failure_and_inconclusive_control_never_emit_success(self):
        bazel = self.compiler.parent / "bazel"
        for broken, reason in ((BAZEL.replace("i == 255", "i == 254"), "mask 254"),
                               (BAZEL.replace("the goal does not follow", "build failure"),
                                "negative control inconclusive")):
            with self.subTest(reason=reason):
                bazel.write_text(broken)
                result = self.run_candidate()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(reason, result.stderr)
                self.assertEqual(result.stdout, "")

    def test_rejects_dirty_and_wrong_checkout(self):
        with patch.object(candidate, "prove") as prover:
            with self.assertRaises(ValueError):
                candidate.validate(self.root, "0" * 40)
            for file in ("untracked", ".gitignore"):
                (self.root / file).touch()
                if file == ".gitignore":
                    (self.root / "untracked").unlink()
                    (self.root / file).write_text("changed")
                with self.assertRaises(ValueError):
                    candidate.validate(self.root, self.sha)
            prover.assert_not_called()

    def test_receipt_and_vectors_must_match_exactly(self):
        folder = candidate.ACCESS
        receipt = json.loads((folder / "proof_receipt.json").read_bytes())
        for name in ("vectors.json", "vectors.json.sha256"):
            (self.root / name).write_bytes((folder / name).read_bytes())
        path = self.root / "proof_receipt.json"
        for change in ({"rattle_sha": "0"*40}, {"oracle_passed": 1}, {"proof_escapes": 1},
                       {"negative_controls": []}, {"result": "UNKNOWN"}):
            modified = dict(receipt, rattle_sha=self.sha)
            modified.update(change)
            path.write_text(json.dumps(modified, sort_keys=True, indent=2) + "\n")
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate.compare(folder, self.root, self.sha)
        receipt["rattle_sha"] = self.sha
        path.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        candidate.compare(folder, self.root, self.sha)
        with (self.root / "vectors.json").open("ab") as stream:
            stream.write(b" ")
        with self.assertRaises(ValueError):
            candidate.compare(folder, self.root, self.sha)

    def test_incomplete_replay_and_compiler_drift_fail(self):
        with patch.object(candidate, "prove"), patch.object(candidate, "compare"):
            with patch.object(candidate.replay, "run", return_value=["wrong"] * 5):
                with self.assertRaisesRegex(ValueError, "mutation coverage"):
                    candidate.validate(self.root, self.sha)
            with patch.object(candidate, "snapshot", side_effect=["first", "changed"]):
                with self.assertRaisesRegex(ValueError, "compiler changed"):
                    candidate.validate(self.root, self.sha)
