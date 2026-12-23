"""Run on the Linux service host against the installed CLI."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from rattle_server.engine import tree

DIGEST = "bff26d69139bb79da4f44fe022cc28608e73217b1446395409f1160c422009c2"
MUTANTS = {
    "python": ["skip-controls", "skip-mutants", "skip-freeze"],
    "go": ["skip-oracle", "skip-real", "skip-replay"],
    "rust": ["skip-oracle", "skip-real", "skip-replay"],
}


def call(cli, op, **values):
    req = dict(v=1, op=op, **values)
    proc = subprocess.run([cli], input=json.dumps(req), text=True,
                          capture_output=True, timeout=20)
    if proc.returncode:
        raise RuntimeError(f"{op} exited {proc.returncode}: {(proc.stderr or proc.stdout)[:300]}")
    try:
        resp = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{op} returned malformed JSON") from exc
    if (not isinstance(resp, dict) or type(resp.get("v")) is not int or resp["v"] != 1
            or resp.get("ok") is not True or not isinstance(resp.get("data"), dict)):
        raise ValueError(f"{op} invalid response")
    return resp["data"]


def wait(cli, job, expected):
    if not isinstance(job, str) or not job:
        raise ValueError("missing job ID")
    print("waiting", job, flush=True)
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        row = call(cli, "result", id=job)
        if row["id"] != job:
            raise ValueError("wrong job ID")
        if row["state"] == "succeeded":
            result = row["result"]
            if result["verdict"] != expected or result["target"] != "admission":
                raise ValueError("wrong verdict or target")
            return result
        if row["state"] not in ("queued", "running"):
            raise RuntimeError(row.get("error") or row["state"])
        time.sleep(1)
    raise TimeoutError(job)


def main(cli):
    design_hash = tree(ROOT / "verification/design")
    adapters = {name: tree(ROOT / "adapters" / name) for name in MUTANTS}
    if call(cli, "doctor")["worker"] != "running":
        raise RuntimeError("worker offline")
    job = call(cli, "predesign", target="admission")["id"]
    frozen = wait(cli, job, "FROZEN")
    raw = (json.dumps(frozen["vectors"], separators=(",", ":")) + "\n").encode()
    proof = frozen.get("proof")
    if (frozen.get("design_hash") != design_hash or not isinstance(proof, dict)
            or proof.get("result") != "PROVED" or proof.get("oracle_passed") is not True
            or type(proof.get("proof_escapes")) is not int or proof["proof_escapes"] != 0
            or proof.get("negative_controls") != ["freeze", "verify"]
            or proof.get("vectors_sha256") != DIGEST or hashlib.sha256(raw).hexdigest() != DIGEST
            or type(proof.get("cases")) is not int or proof["cases"] != 256):
        raise ValueError("unexpected admission vectors")
    print("design", DIGEST, proof["cases"])
    for adapter, required in MUTANTS.items():
        verify = call(cli, "verify", target="admission", design=job, adapter=adapter)
        receipt = wait(cli, verify["id"], "VERIFIED")
        if (receipt["design"] != job or receipt["adapter"] != adapter
                or receipt.get("design_hash") != design_hash or receipt.get("adapter_hash") != adapters[adapter]
                or receipt["vectors_sha256"] != DIGEST or type(receipt["cases"]) is not int
                or receipt["cases"] != 256 or not isinstance(receipt["killed"], list)
                or sorted(receipt["killed"]) != sorted(required)):
            raise ValueError(f"unexpected {adapter} verification receipt")
        print(adapter, receipt["cases"], receipt["killed"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli")
    try:
        main(parser.parse_args().cli)
    except (OSError, subprocess.TimeoutExpired, RuntimeError, ValueError,
            KeyError, TypeError, IndexError) as exc:
        sys.exit(f"Smoke failed: {exc}")
