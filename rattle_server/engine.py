"""Only operator-installed targets run. All identities refer to installed content."""
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    # The worker executes this file by absolute path from any directory.
    sys.path.insert(0, str(ROOT))

from adapters.audit.policy import VERDICT_NAMES as AUDIT_VERDICT_NAMES, decide as audit_decide
from adapters.python.policy import decide
from rattle_server import replay


def registry(private):
    configs = json.loads((ROOT / "targets.json").read_text())
    for path in sorted(private.glob("*/targets.json")):
        entries = json.loads(path.read_text())
        if not isinstance(entries, dict):
            raise ValueError("invalid registry")
        for name, cfg in entries.items():
            if not isinstance(cfg, dict) or not isinstance(cfg.get("adapters"), dict):
                raise ValueError("invalid registry entry")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", name):
                raise ValueError("invalid target name")
            if name in configs:
                raise ValueError("duplicate target")
            def locate(rel):
                src = (path.parent / rel).resolve(strict=True)
                if not src.is_dir() or not src.is_relative_to(path.parent.resolve()):
                    raise ValueError("target outside package")
                return str(src)
            cfg["design"] = locate(cfg["design"])
            cfg["adapters"] = {k: locate(v) for k, v in cfg["adapters"].items()}
            configs[name] = cfg
    return configs


def targets():
    return registry(Path(os.getenv("RATTLE_REGISTRY", Path.home() / ".local/share/rattle-server/private")))


RATTLE = Path(os.environ.get("RATTLE_ROOT") or Path.home() / ".local/opt/rattle-dev/upstream/rattle").resolve()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def tree(directory):
    entries = []
    for p in sorted(directory.rglob("*")):
        if "__pycache__" in p.relative_to(directory).parts:
            continue
        if p.is_symlink():
            raise ValueError("unexpected symlink")
        if p.is_file():
            entries.append([str(p.relative_to(directory)), sha(p.read_bytes())])
    if not entries:
        raise ValueError("empty target")
    return sha(json.dumps(entries).encode())


def identity(req):
    if req.get("op") not in ("predesign", "audit", "verify"):
        raise ValueError("unknown operation")
    cfg = targets().get(req.get("target"))
    if cfg is None:
        raise ValueError("unknown target")
    if req["op"] != "predesign" and req.get("adapter") not in cfg["adapters"]:
        raise ValueError("unknown adapter")
    digest = {"design_hash": tree(ROOT / cfg["design"]), "controls": cfg["controls"]}
    if req["op"] in ("verify", "audit"):
        inventory = cfg.get("mutants")
        ids = inventory.get(req["adapter"]) if isinstance(inventory, dict) else None
        if (not isinstance(ids, list) or not ids
                or not all(isinstance(name, str) and name.strip() for name in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError("invalid mutant inventory")
        digest["required_mutants"] = ids
        digest["adapter_hash"] = tree(ROOT / cfg["adapters"][req["adapter"]])
    return digest


def check_design(req, design):
    if (design["target"] != req["target"] or design["design_hash"] != req["design_hash"]
            or design["verdict"] != "FROZEN"):
        raise ValueError("design mismatch")
    proof = design["proof"]
    reference = ROOT / targets()[req["target"]]["design"] / "proof_receipt.json"
    if proof != json.loads(reference.read_bytes()):
        raise ValueError("fresh proof differs from reviewed receipt")
    vectors = design["vectors"]
    raw = (json.dumps(vectors, separators=(",", ":")) + "\n").encode()
    if (not isinstance(vectors, list) or not vectors or type(proof["cases"]) is not int
            or any(not isinstance(row, list) or len(row) < 2 for row in vectors)
            or proof["cases"] != len(vectors)
            or sha(raw) != proof["vectors_sha256"]):
        raise ValueError("vector mismatch")
    ids = req["controls"]
    evidence = [proof["result"] == "PROVED",
                type(proof["proof_escapes"]) is int and proof["proof_escapes"] == 0,
                proof["oracle_passed"] is True,
                isinstance(ids, list) and bool(ids) and all(type(i) is str and i for i in ids)
                and len(set(ids)) == len(ids) and proof["negative_controls"] == ids]
    mask = sum(1 << i for i, present in enumerate(evidence) if present)
    if not decide(mask)[0]:
        raise ValueError("incomplete proof evidence")
    return mask


def check_toolchain():
    pin = os.getenv("RATTLE_COMPILER_PIN")
    if pin:
        entries = Path(pin).read_text().strip().splitlines()
        if len(entries) != 1 or not re.fullmatch(r"[0-9a-f]{64}(?:  build/rattle)?", entries[0]):
            raise ValueError("invalid compiler pin")
        expected = entries[0][:64]
        if sha((RATTLE / "build/rattle").read_bytes()) != expected:
            raise ValueError("compiler drift")
        if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=RATTLE):
            raise ValueError("dirty prover checkout")


def _operator_adapter_options(cfg, adapter_name):
    allow_cfg = cfg.get("allow_build_rs", False)
    if isinstance(allow_cfg, dict):
        allow_build_rs = allow_cfg.get(adapter_name, False)
    else:
        allow_build_rs = allow_cfg
    if type(allow_build_rs) is not bool:
        raise ValueError("invalid allow_build_rs")
    cargo_dir = os.environ.get("RATTLE_CARGO_TARGET_DIR", "").strip()
    if cargo_dir:
        target_dir = Path(cargo_dir).resolve()
    else:
        state_dir = Path(os.environ.get("RATTLE_STATE", str(Path.home() / ".local/state/rattle-server")))
        target_dir = (state_dir / "cargo-target").resolve()
    return allow_build_rs, target_dir


def execute(req, design, tmp):
    if req["op"] not in {"verify", "predesign", "audit"}:
        raise ValueError("unknown operation")
    if not identity(req).items() <= req.items():
        raise ValueError("installed inputs changed")
    cfg = targets()[req["target"]]
    if req["op"] == "predesign":
        check_toolchain()
        src = shutil.copytree(ROOT / cfg["design"], tmp / "src", ignore=shutil.ignore_patterns("__pycache__"))
        if tree(src) != req["design_hash"]:
            raise ValueError("design drift")
        out = tmp / "out"
        subprocess.run([sys.executable, "-B", src / "prove.py", "--rattle-root", RATTLE,
                        "--out-dir", out], check=True, cwd=src, stdout=sys.stderr)
        result = dict(target=req["target"], design_hash=req["design_hash"], verdict="FROZEN",
                      proof=json.loads((out / "proof_receipt.json").read_bytes()),
                      vectors=json.loads((out / "vectors.json").read_bytes()),
                      atlas=(src / "atlas/README.md").read_text())
        check_design(req, result)
    elif req["op"] == "audit":
        check_design(req, design)
        allow_build_rs, cargo_target_dir = _operator_adapter_options(cfg, req["adapter"])
        src = shutil.copytree(ROOT / cfg["adapters"][req["adapter"]], tmp / "impl", ignore=shutil.ignore_patterns("__pycache__"))
        if tree(src) != req["adapter_hash"]:
            raise ValueError("adapter drift")
        report = replay.audit(
            src,
            design["vectors"],
            allow_build_rs=allow_build_rs,
            cargo_target_dir=cargo_target_dir,
        )
        expected = req["required_mutants"]
        baseline_ran = bool(report.get("baseline_ran"))
        baseline_matched = bool(report.get("baseline_matched"))
        killed = list(report.get("killed", []))
        survived = list(report.get("survived", []))
        build_failed = list(report.get("build_failed", []))
        mutation_witnesses = dict(report.get("mutation_witnesses", {}))
        surviving_witnesses = dict(report.get("surviving_witnesses", {}))
        build_failed_witnesses = dict(report.get("build_failed_witnesses", {}))
        regression_lock = report.get("regression_lock")
        all_mutants_killed = (
            baseline_ran
            and not survived
            and not build_failed
            and len(killed) == len(expected)
            and sorted(expected) == sorted(killed)
        )
        witnesses_complete = (
            set(mutation_witnesses) == set(killed)
            and set(surviving_witnesses) == set(survived)
            and set(build_failed_witnesses) == set(build_failed)
            and isinstance(regression_lock, dict)
            and isinstance(regression_lock.get("cases"), list)
            and type(regression_lock.get("count")) is int
            and isinstance(regression_lock.get("regression_vectors_sha256"), str)
        )
        audit_flags = (
            True,  # design_valid (checked by check_design)
            True,  # identity_match (checked by identity + adapter_hash)
            baseline_ran,
            baseline_matched,
            all_mutants_killed,
            witnesses_complete,
        )
        audit_mask = sum(1 << i for i, flag in enumerate(audit_flags) if flag)
        verdict_code, certify_bit = audit_decide(audit_mask)
        audit_verdict = AUDIT_VERDICT_NAMES[verdict_code]
        can_certify_core = bool(certify_bit)
        verdict = "AUDITED" if can_certify_core else "AUDIT_FAILED"
        result = dict(
            verdict=verdict,
            audit_verdict=audit_verdict,
            can_certify_core=can_certify_core,
            cases=len(design["vectors"]),
            mismatch_count=report["mismatch_count"],
            counterexamples=report["counterexamples"],
            killed=killed,
            survived=survived,
            build_failed=build_failed,
            mutation_witnesses=mutation_witnesses,
            surviving_witnesses=surviving_witnesses,
            build_failed_witnesses=build_failed_witnesses,
            regression_lock=regression_lock,
            vectors_sha256=design["proof"]["vectors_sha256"],
            scope="Registered mutants and frozen cases only",
            **req,
        )
        if report.get("error"):
            result["error"] = report["error"]
    else:
        mask = check_design(req, design)
        allow_build_rs, cargo_target_dir = _operator_adapter_options(cfg, req["adapter"])
        src = shutil.copytree(ROOT / cfg["adapters"][req["adapter"]], tmp / "impl", ignore=shutil.ignore_patterns("__pycache__"))
        if tree(src) != req["adapter_hash"]:
            raise ValueError("adapter drift")
        killed = replay.run(
            src,
            design["vectors"],
            allow_build_rs=allow_build_rs,
            cargo_target_dir=cargo_target_dir,
        )
        expected = req["required_mutants"]
        # replay.run raises on failed execution or unequal observations.
        mask |= 16 | 32 | 64
        if sorted(expected) == sorted(killed):
            mask |= 128
        if not decide(mask)[1]:
            raise ValueError("incomplete replay")
        result = dict(verdict="VERIFIED", killed=killed, cases=len(design["vectors"]),
                      vectors_sha256=design["proof"]["vectors_sha256"], **req)
    if not identity(req).items() <= req.items():
        raise ValueError("inputs changed during execution")
    return result


def stop(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    with tempfile.TemporaryDirectory() as d:
        print(json.dumps(execute(*json.load(sys.stdin), Path(d)), allow_nan=False))
