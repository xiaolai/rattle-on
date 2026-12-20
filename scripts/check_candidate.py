"""Compare an isolated candidate build with both reviewed proof packages."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from verification import check
from rattle_server import replay

ACCESS = ROOT / "verification/access"
ACCESS_CONTROLS = ["authenticated", "authorized_scope", "requires_owner", "owner_matches", "target_allowed"]
ACCESS_MUTANTS = {"skip-auth", "skip-scope", "skip-owner-required", "skip-owner-match", "skip-target"}

# The two reviewed runners both import a local module named oracle. Isolate
# their module namespaces and restrict the PIN override to one process each.
PROVER = """
from pathlib import Path
import sys
folder, root, out, sha = sys.argv[1:]
sys.path.insert(0, folder)
import prove
prove.PIN = sha
prove.prove(Path(root), Path(out))
"""


def snapshot(root, sha):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root, timeout=30)

    if (not re.fullmatch("[a-f0-9]{40}", sha)
            or git("rev-parse", "--show-prefix") not in (b"\n", b"rattle/\n")
            or git("rev-parse", "HEAD").strip().decode() != sha
            or git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")):
        raise ValueError("dirty checkout or wrong candidate revision")
    compiler = root / "build/rattle"
    if (not compiler.is_file() or not compiler.stat().st_size or not os.access(compiler, os.X_OK)
            or not compiler.resolve().is_relative_to(root)):
        raise ValueError("expected bootstrapped candidate compiler")
    return hashlib.sha256(compiler.read_bytes()).hexdigest()


def prove(root, sha, folder, out):
    subprocess.run([sys.executable, "-I", "-B", "-c", PROVER, folder, root, out, sha],
                   stdout=sys.stderr, check=True, timeout=2100)


def compare(folder, out, sha):
    expected = json.loads((folder / "proof_receipt.json").read_bytes())
    expected["rattle_sha"] = sha
    # Match the original runner's serialization, including JSON types.
    receipt = (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode()
    for name, data in (("proof_receipt.json", receipt),
                       ("vectors.json", (folder / "vectors.json").read_bytes()),
                       ("vectors.json.sha256", (folder / "vectors.json.sha256").read_bytes())):
        check.checked(out / name, hashlib.sha256(data).hexdigest())


def validate(root, sha):
    compiler = snapshot(root, sha)
    design = check.frozen_vectors()
    access = check.checked_vectors(ACCESS, check.ACCESS_RECEIPT, ACCESS_CONTROLS, 12, 32)
    with tempfile.TemporaryDirectory() as tmp:
        for folder in (check.DESIGN, ACCESS):
            out = Path(tmp) / folder.name
            prove(root, sha, folder, out)
            compare(folder, out, sha)
            if snapshot(root, sha) != compiler:
                raise ValueError("compiler changed during proof")

    cases = mutants = 0
    for name, vectors, required in (("access", access, ACCESS_MUTANTS),
                                    ("python", design, check.CONTROLS["python"]),
                                    ("go", design, check.CONTROLS["go"])):
        adapter = ROOT / "adapters" / name
        manifest = json.loads((adapter / "adapter.json").read_bytes())
        expected = ("go", "main.go") if name == "go" else ("python", "policy.py")
        if (manifest["language"], manifest["source"]) != expected:
            raise ValueError("unexpected adapter")
        killed = replay.run(adapter, vectors)
        if set(killed) != required or len(killed) != len(required):
            raise ValueError("mutation coverage mismatch")
        cases += len(vectors)
        mutants += len(killed)
    if (cases, mutants) != (544, 11) or snapshot(root, sha) != compiler:
        raise ValueError("incomplete replay or candidate drift")
    return dict(sha=sha, compiler_sha256=compiler, cases=cases, mutants=mutants, proofs=2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    print(json.dumps(validate(args.root.resolve(strict=True), args.sha)))
