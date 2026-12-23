"""Check the reviewed proofs and replay their production adapters."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

EXTRA_TOOL_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/local/go/bin",
    str(Path.home() / ".local/bin"),
    str(Path.home() / ".cargo/bin"),
    str(Path.home() / ".pyenv/shims"),
)


def _ensure_tool_path() -> None:
    parts = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    # Append missing fallback tool dirs so shims (e.g. ~/.pyenv/shims) never hijack existing PATH entries.
    suffix = [d for d in EXTRA_TOOL_DIRS if d not in parts and Path(d).is_dir()]
    os.environ["PATH"] = os.pathsep.join([*parts, *suffix])


def _resolve_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    search_path = os.pathsep.join([os.environ.get("PATH", ""), *EXTRA_TOOL_DIRS])
    return shutil.which(name, path=search_path) or name


def _resolve_python() -> str:
    if sys.version_info >= (3, 10):
        return sys.executable
    for d in EXTRA_TOOL_DIRS:
        candidate = Path(d) / "python3"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            probe = subprocess.run(
                [str(candidate), "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"],
                capture_output=True,
            )
            if probe.returncode == 0:
                return str(candidate)
    return sys.executable

ROOT = Path(__file__).resolve().parents[1]
DESIGN = ROOT / "verification/design"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
from rattle_server import replay

# Re-pin only after independently reviewing a newly proved design.
RECEIPT = "f6893df75aa892001b5f1b4d4d2f196e3bf765045962eff78143956da2123974"
ACCESS_RECEIPT = "d421c32b98d9def7c747e444d24dadaff34d6e414f15de9615b014958949bf4a"
AUDIT_RECEIPT = "b2f34c2889a2bb8a60cb42817e2cd87c2a77378f7636b5e6941d28f6123e42bb"
CONTROLS = {
    "python": {"skip-controls", "skip-mutants", "skip-freeze"},
    "go": {"skip-oracle", "skip-real", "skip-replay"},
    "rust": {"skip-oracle", "skip-real", "skip-replay"},
}


def checked(path, expected):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected regular proof file: {path.name}")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"proof input or artifact drift: {path.name}")
    return data


def checked_vectors(folder, pin, controls, conditions, cases):
    receipt = json.loads(checked(folder / "proof_receipt.json", pin))
    if (receipt["rattle_sha"] != "3237c1496bb7566637d2bacf51c67d8c984d4e56"
            or receipt["result"] != "PROVED" or receipt["proof_escapes"] != 0
            or receipt["oracle_passed"] is not True
            or receipt["cases"] != cases or receipt["postconditions"] != conditions
            or receipt["negative_controls"] != controls):
        raise ValueError("unacceptable proof receipt")
    spec = {"BUILD.bazel", "src/main.rt", "proofs/Lib.antt"}
    source = folder / "rattle"
    entries = {p.relative_to(source).as_posix(): p for p in source.rglob("*")}
    if (set(receipt["inputs"]) != spec | {"prove.py", "oracle.py"}
            or source.is_symlink() or set(entries) != spec | {"src", "proofs"}
            or any(p.is_symlink() for p in entries.values())):
        raise ValueError("unexpected proof package")
    for name, digest in receipt["inputs"].items():
        base = folder if name.endswith(".py") else folder / "rattle"
        checked(base / name, digest)
    digest = receipt["vectors_sha256"]
    if (folder / "vectors.json.sha256").read_bytes() != f"{digest}  vectors.json\n".encode():
        raise ValueError("vector digest file drift")
    return json.loads(checked(folder / "vectors.json", digest))


def frozen_vectors():
    rows = checked_vectors(DESIGN, RECEIPT, ["freeze", "verify"], 13, 256)
    if rows != [[m, int(m & 15 == 15), int(m == 255)] for m in range(256)]:
        raise ValueError("incomplete or incorrect admission vectors")
    return rows


def main():
    _ensure_tool_path()
    access = ROOT / "verification/access"
    controls = ["authenticated", "authorized_scope", "requires_owner", "owner_matches", "target_allowed"]
    rows = checked_vectors(access, ACCESS_RECEIPT, controls, 12, 32)
    if rows != [[m, int(m in (19, 27, 31))] for m in range(32)]:
        raise ValueError("incomplete or incorrect access vectors")
    access_dir = ROOT / "adapters/access"
    spec = json.loads((access_dir / "adapter.json").read_text())
    if spec["source"] != "policy.py" or spec["language"] != "python" or len(spec["mutants"]) != 5:
        raise ValueError("wrong production access adapter")
    killed = replay.run(access_dir, rows)
    if set(killed) != {"skip-auth", "skip-scope", "skip-owner-required", "skip-owner-match", "skip-target"}:
        raise ValueError("access mutation coverage regressed")
    print("access: 32 cases matched, 5 mutants killed")
    audit = ROOT / "verification/audit"
    audit_controls = [
        "design_valid",
        "identity_match",
        "baseline_ran",
        "baseline_matched",
        "all_mutants_killed",
        "witnesses_complete",
    ]
    audit_rows = checked_vectors(audit, AUDIT_RECEIPT, audit_controls, 17, 64)
    from adapters.audit.policy import decide as audit_decide
    if audit_rows != [[m, *audit_decide(m)] for m in range(64)]:
        raise ValueError("incomplete or incorrect audit vectors")
    audit_dir = ROOT / "adapters/audit"
    audit_spec = json.loads((audit_dir / "adapter.json").read_text())
    if audit_spec["source"] != "policy.py" or audit_spec["language"] != "python" or len(audit_spec["mutants"]) != 6:
        raise ValueError("wrong production audit adapter")
    audit_killed = replay.run(audit_dir, audit_rows)
    if set(audit_killed) != {
        "skip-design",
        "skip-identity",
        "skip-baseline-ran",
        "skip-baseline-match",
        "skip-mutants",
        "skip-witnesses",
    }:
        raise ValueError("audit mutation coverage regressed")
    print("audit: 64 cases matched, 6 mutants killed")
    vectors = frozen_vectors()
    for language, required in CONTROLS.items():
        adapter = ROOT / "adapters" / language
        manifest = json.loads((adapter / "adapter.json").read_text())
        source = {"python": "policy.py", "go": "main.go", "rust": "main.rs"}[language]
        if manifest["language"] != language or manifest["source"] != source:
            raise ValueError(f"{language} adapter no longer targets {source}")
        killed = replay.run(adapter, vectors)
        if (set(killed) != required or len(killed) != len(required)
                or len(manifest["mutants"]) != len(required)
                or {m["id"] for m in manifest["mutants"]} != required):
            raise ValueError(f"{language} mutation coverage regressed")
        print(f"{language}: {len(vectors)} cases matched, {len(killed)} mutants killed")
    subprocess.run([_resolve_tool("go"), "test", "./..."], cwd=ROOT, check=True)
    run_suite(ROOT, "server", [_resolve_python()])
    run_suite(ROOT / "mcp_bridge", "mcp", [_resolve_tool("uv"), "run", "--frozen", "python"])


def run_suite(folder, target, command):
    runner = ROOT / "verification/run_tests.py"
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "completed"
        subprocess.run([*command, "-B", "-W", "error", runner, target, marker], cwd=folder, check=True)
        if not marker.is_file() or marker.read_text() != "completed":
            raise RuntimeError(f"{target} suite exited before completing verification")


if __name__ == "__main__":
    main()
