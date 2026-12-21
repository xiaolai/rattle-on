"""Run this trusted target against a pinned, bootstrapped Rattle checkout."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import oracle

HERE = Path(__file__).resolve().parent
PIN = "3237c1496bb7566637d2bacf51c67d8c984d4e56"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def prove(root, out):
    if out.exists() or out.is_symlink():
        raise FileExistsError("provide a new output directory")
    if subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip() != PIN:
        raise ValueError("unexpected toolchain revision")
    subprocess.run(["git", "diff", "--exit-code", "--quiet", "HEAD"], cwd=root, check=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="audit_policy_") as tmp:
        pkg = Path(tmp)
        shutil.copytree(HERE / "rattle", pkg, dirs_exist_ok=True)
        files = ["BUILD.bazel", "src/main.rt", "proofs/Lib.antt"]
        hashes = {f: digest((pkg / f).read_bytes()) for f in files}
        hashes.update({f: digest((HERE / f).read_bytes()) for f in ("prove.py", "oracle.py")})
        src = pkg / "src/main.rt"
        original = src.read_text()
        predicates, split, _ = original.partition("#[unconfined]\nfn main()")
        if not split or predicates.count("#[total]") != 2 or predicates.count("ensures") != 17:
            raise ValueError("unexpected predicate layout")
        if re.search(r"\b(admit|axiom|sorry|assume|unsafe|unconfined|unchecked)\b",
                     predicates + (pkg / "proofs/Lib.antt").read_text()):
            raise ValueError("proof escape")
        command = ["bazel", "build", "--jobs=4", f"//{pkg.name}:audit_policy"]
        subprocess.run(command, cwd=root, timeout=300, check=True)
        rows = oracle.check(root / "bazel-bin" / pkg.name / "audit_policy")
        controls = [
            "design_valid",
            "identity_match",
            "baseline_ran",
            "baseline_matched",
            "all_mutants_killed",
            "witnesses_complete",
        ]
        for field in controls:
            site = f"{field} == 1"
            if original.count(site) != 1:
                raise ValueError("negative control site changed")
            src.write_text(original.replace(site, f"{field} == 0"))
            run = subprocess.run(command, cwd=root, timeout=300, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
            if (run.returncode != 1
                    or not re.search(r"audit_verdict-returns(?:-clause-unnamed-[0-9]+)?-goal", run.stdout)
                    or ("the goal does not follow" not in run.stdout
                        and "`audit_verdict` has goals that its tactic doesn't prove" not in run.stdout)):
                raise ValueError(f"{field} negative control inconclusive: {run.stdout[-1500:]}")
    vectors = (json.dumps(rows, separators=(",", ":")) + "\n").encode()
    receipt = dict(rattle_sha=PIN, inputs=hashes, proof_escapes=0, postconditions=17,
                   oracle_passed=True, cases=len(rows), negative_controls=controls,
                   vectors_sha256=digest(vectors), result="PROVED")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as staging:
        stage = Path(staging)
        (stage / "vectors.json").write_bytes(vectors)
        (stage / "vectors.json.sha256").write_text(digest(vectors) + "  vectors.json\n")
        (stage / "proof_receipt.json").write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")
        stage.rename(out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--rattle-root", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    prove(args.rattle_root.resolve(), args.out_dir.absolute())
