"""Exercise the worker smoke CLI without submitting a live job."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class WorkerSmokeTests(unittest.TestCase):
    def test_offline_worker_fails_at_both_entry_points(self):
        root = Path(__file__).resolve().parents[1]
        legacy = root / "verification/smoke.py"
        canonical = root / "scripts/smoke_worker.py"
        self.assertEqual(legacy.resolve(strict=True), canonical)
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "worker"
            cli.write_text(
                "#!/bin/sh\n"
                "read -r request || test -n \"$request\" || exit 2\n"
                "case $request in *doctor*) ;; *) exit 3 ;; esac\n"
                """echo '{"v":1,"ok":true,"data":{"worker":"offline"}}'\n"""
            )
            cli.chmod(0o700)
            for entry in (legacy, canonical):
                with self.subTest(entry=entry):
                    result = subprocess.run([sys.executable, "-B", entry, cli],
                                            cwd=folder, text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stderr.strip(), "Smoke failed: worker offline")

    def test_rejects_inconsistent_receipts(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            cli = Path(folder) / "worker"
            vectors = root / "verification/design/vectors.json"
            from rattle_server.engine import tree
            hashes = {key: tree(root / "adapters" / key) for key in ("python", "go")}
            cli.write_text(f"""#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path
req = json.load(sys.stdin)
job = req.get("id")
raw = Path({str(vectors)!r}).read_bytes()
digest = hashlib.sha256(raw).hexdigest()
design_hash = {tree(vectors.parent)!r}
field = os.environ["BAD_FIELD"]
if req["op"] == "doctor":
    data = dict(worker="running")
elif req["op"] == "predesign":
    data = dict(id="design")
elif req["op"] == "verify":
    data = dict(id=req["adapter"])
else:
    if job == "design":
        proof = json.loads(Path({str(vectors.with_name("proof_receipt.json"))!r}).read_text())
        result = dict(verdict="FROZEN", vectors=json.loads(raw), proof=proof)
        if field != "missing_frozen_hash":
            result["design_hash"] = "0" * 64 if field == "wrong_frozen_hash" else design_hash
        if field == "vectors":
            result["vectors"].pop()
        if field == "missing":
            proof.pop("oracle_passed")
        if field == "digest":
            proof["vectors_sha256"] = "0" * 64
        if field == "null":
            result["proof"] = None
        if field == "list":
            result["proof"] = []
        if field == "absent":
            del result["proof"]
        if field in ("oracle_passed", "proof_escapes", "result", "negative_controls"):
            proof[field] = dict(oracle_passed=False, proof_escapes=1, result="UNKNOWN", negative_controls=[])[field]
    else:
        killed = ["skip-controls", "skip-mutants", "skip-freeze"] if job == "python" else ["skip-oracle", "skip-real", "skip-replay"]
        result = dict(verdict="VERIFIED", design="design", adapter=job, vectors_sha256=digest, cases=256, killed=killed)
        result.update(design_hash=design_hash, adapter_hash={hashes!r}[job])
        if job == "go" and field in ("missing_design_hash", "missing_adapter_hash"):
            result.pop(field[8:])
        if job == "go" and field in ("design_hash", "adapter_hash"):
            result[field] = "0" * 64
        if job == "go" and field in ("design", "vectors_sha256", "killed"):
            result[field] = killed[:-1] if field == "killed" else "mismatch"
    result["target"] = "admission"
    data = dict(state="succeeded", id="other" if field == "job" else job, result=result)
print(json.dumps(dict(v=1, ok=True, data=data)))
""")
            cli.chmod(0o700)
            for entry in (root / "verification/smoke.py", root / "scripts/smoke_worker.py"):
                for field in ("", "design", "vectors_sha256", "killed", "vectors", "job", "missing",
                              "oracle_passed", "proof_escapes", "result", "negative_controls",
                              "digest", "null", "list", "absent", "missing_frozen_hash", "wrong_frozen_hash",
                              "missing_design_hash", "missing_adapter_hash", "design_hash", "adapter_hash"):
                    with self.subTest(entry=entry, field=field):
                        result = subprocess.run([sys.executable, "-B", entry, cli], cwd=folder,
                                                env={"PATH": str(Path(sys.executable).parent), "BAD_FIELD": field},
                                                text=True, capture_output=True, timeout=20)
                        self.assertEqual(result.returncode, int(bool(field)), result.stderr)
                        if field:
                            error = "unexpected admission vectors"
                            if field == "job":
                                error = "wrong job ID"
                            elif field in ("design", "vectors_sha256", "killed", "design_hash", "adapter_hash",
                                           "missing_design_hash", "missing_adapter_hash"):
                                error = "unexpected go verification receipt"
                            self.assertEqual(result.stderr.strip(), "Smoke failed: " + error)
