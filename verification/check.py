"""Check the reviewed proofs and replay their production adapters."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DESIGN = ROOT / "verification/design"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
from rattle_server import replay

# Re-pin only after independently reviewing a newly proved design.
RECEIPT = "f6893df75aa892001b5f1b4d4d2f196e3bf765045962eff78143956da2123974"
ACCESS_RECEIPT = "d421c32b98d9def7c747e444d24dadaff34d6e414f15de9615b014958949bf4a"
CONTROLS = {
    "python": {"skip-controls", "skip-mutants", "skip-freeze"},
    "go": {"skip-oracle", "skip-real", "skip-replay"},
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
    vectors = frozen_vectors()
    for language, required in CONTROLS.items():
        adapter = ROOT / "adapters" / language
        manifest = json.loads((adapter / "adapter.json").read_text())
        source = {"python": "policy.py", "go": "main.go"}[language]
        if manifest["language"] != language or manifest["source"] != source:
            raise ValueError(f"{language} adapter no longer targets {source}")
        killed = replay.run(adapter, vectors)
        if (set(killed) != required or len(killed) != len(required)
                or len(manifest["mutants"]) != len(required)
                or {m["id"] for m in manifest["mutants"]} != required):
            raise ValueError(f"{language} mutation coverage regressed")
        print(f"{language}: {len(vectors)} cases matched, {len(killed)} mutants killed")
    subprocess.run(["go", "test", "./..."], cwd=ROOT, check=True)
    run_suite(ROOT, "server", [sys.executable])
    run_suite(ROOT / "mcp_bridge", "mcp", ["uv", "run", "--frozen", "python"])


def run_suite(folder, target, command):
    runner = ROOT / "verification/run_tests.py"
    with tempfile.TemporaryDirectory() as tmp:
        marker = Path(tmp) / "completed"
        subprocess.run([*command, "-B", "-W", "error", runner, target, marker], cwd=folder, check=True)
        if not marker.is_file() or marker.read_text() != "completed":
            raise RuntimeError(f"{target} suite exited before completing verification")


if __name__ == "__main__":
    main()
