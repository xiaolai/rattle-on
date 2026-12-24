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
        baseline_build_failed = bool(report.get("baseline_build_failed", False))
        baseline_stage = report.get("baseline_stage")
        if baseline_stage is None:
            if not baseline_ran:
                baseline_stage = "build_failed" if baseline_build_failed else "execution_error"
            elif not baseline_matched:
                baseline_stage = "mismatch"
            else:
                baseline_stage = "passed"
        baseline_reason = report.get("baseline_reason")
        if baseline_reason is None and baseline_stage != "passed":
            baseline_reason = (
                "build_error" if baseline_stage == "build_failed"
                else ("mismatch" if baseline_stage == "mismatch" else "execution_error")
            )
        scoring_stopped = bool(report.get("scoring_stopped", not (baseline_ran and baseline_matched)))
        killed = list(report.get("killed", []))
        survived = list(report.get("survived", []))
        build_failed = list(report.get("build_failed", []))
        has_inconclusive = "inconclusive" in report
        inconclusive = list(report.get("inconclusive", []))
        not_run = list(report.get("not_run", []))
        mutation_witnesses = dict(report.get("mutation_witnesses", {}))
        surviving_witnesses = dict(report.get("surviving_witnesses", {}))
        build_failed_witnesses = dict(report.get("build_failed_witnesses", {}))
        has_inconclusive_w = "inconclusive_witnesses" in report
        inconclusive_witnesses = dict(report.get("inconclusive_witnesses", {}))
        has_not_run_w = "not_run_witnesses" in report
        not_run_witnesses = dict(report.get("not_run_witnesses", {}))
        has_registered = "registered_mutants" in report
        registered_mutants = list(report["registered_mutants"]) if has_registered else list(expected)
        registered_count = len(registered_mutants)
        regression_lock = report.get("regression_lock")
        partition_lists = (killed, survived, inconclusive, not_run)
        partition_ids = [name for group in partition_lists for name in group]
        partition_strings = all(isinstance(name, str) and bool(name.strip()) for name in partition_ids)
        partition_unique = partition_strings and len(partition_ids) == len(set(partition_ids))
        inconclusive_valid = (not has_inconclusive) or set(build_failed) <= set(inconclusive)
        registered_valid = (not has_registered) or (
            sorted(registered_mutants) == sorted(expected)
            and set(partition_ids) == set(registered_mutants)
        )
        all_mutants_killed = (
            baseline_ran
            and baseline_matched
            and not survived
            and not build_failed
            and not inconclusive
            and not not_run
            and len(killed) == len(expected)
            and sorted(expected) == sorted(killed)
        )
        witnesses_complete = (
            set(mutation_witnesses) == set(killed)
            and set(surviving_witnesses) == set(survived)
            and set(build_failed_witnesses) == set(build_failed)
            and ((not has_inconclusive_w) or set(inconclusive_witnesses) == set(inconclusive))
            and ((not has_not_run_w) or set(not_run_witnesses) == set(not_run))
            and inconclusive_valid
            and partition_unique
            and registered_valid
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
        if audit_verdict == "AUDIT_CLEAN":
            audit_reason = "clean"
        elif audit_verdict == "AUDIT_INVALID_INPUT":
            audit_reason = "invalid_witnesses"
        elif audit_verdict == "AUDIT_EXECUTION_ERROR":
            audit_reason = baseline_reason or "execution_error"
        elif audit_verdict == "AUDIT_REGRESSION_MISMATCH":
            audit_reason = "baseline_mismatch"
        elif not witnesses_complete:
            audit_reason = "invalid_witnesses"
        elif survived and inconclusive:
            audit_reason = "mutant_survived_and_inconclusive"
        elif inconclusive:
            audit_reason = "mutant_inconclusive"
        elif build_failed:
            audit_reason = "mutant_build_failed"
        elif not_run:
            audit_reason = "mutant_not_run"
        elif survived:
            audit_reason = "mutant_survived"
        else:
            audit_reason = "incomplete_mutant_coverage"
        if (not witnesses_complete or scoring_stopped or inconclusive
                or build_failed or not_run or not registered_count):
            kill_rate = None
        else:
            kill_rate = report.get("kill_rate")
            if kill_rate is None and (can_certify_core or (baseline_ran and baseline_matched)):
                kill_rate = len(killed) / registered_count
        result = dict(
            verdict=verdict,
            audit_verdict=audit_verdict,
            audit_reason=audit_reason,
            can_certify_core=can_certify_core,
            baseline_ran=baseline_ran,
            baseline_matched=baseline_matched,
            baseline_build_failed=baseline_build_failed,
            baseline_stage=baseline_stage,
            baseline_reason=baseline_reason,
            scoring_stopped=scoring_stopped,
            cases=len(design["vectors"]),
            mismatch_count=report["mismatch_count"],
            counterexamples=report["counterexamples"],
            registered_mutants=registered_mutants,
            registered_count=registered_count,
            kill_rate=kill_rate,
            killed=killed,
            survived=survived,
            build_failed=build_failed,
            inconclusive=inconclusive,
            not_run=not_run,
            mutation_witnesses=mutation_witnesses,
            surviving_witnesses=surviving_witnesses,
            build_failed_witnesses=build_failed_witnesses,
            inconclusive_witnesses=inconclusive_witnesses,
            not_run_witnesses=not_run_witnesses,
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
