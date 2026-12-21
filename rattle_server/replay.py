"""Run trusted, single-source adapters against frozen JSON vectors."""
import hashlib
import json
from pathlib import Path
import subprocess
import selectors
import signal
import time
import os
import sys
import tempfile


def capture(argv, cwd, payload, label):
    limit = 8 << 20
    deadline = time.monotonic() + 120
    buf = bytearray()
    with tempfile.TemporaryFile() as src, selectors.DefaultSelector() as selector:
        src.write(payload)
        src.seek(0)
        with subprocess.Popen(argv, cwd=cwd, stdin=src, stdout=subprocess.PIPE, start_new_session=True) as proc:
            try:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise TimeoutError(f"{label} timed out")
                    block = os.read(proc.stdout.fileno(), 65536)
                    if not block:
                        break
                    if len(buf) + len(block) > limit:
                        raise ValueError(f"{label} output too large")
                    buf.extend(block)
                if proc.wait(timeout=max(0, deadline - time.monotonic())):
                    raise ValueError(f"{label} exited {proc.returncode}")
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(f"{label} timed out") from exc
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return buf


def _same_shape(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_shape(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same_shape(a[k], b[k]) for k in a)
    return True


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def run(adapter: Path, vectors: list, *, witnesses=None) -> list[str]:
    if type(vectors) is not list or not vectors or any(
            type(row) is not list or len(row) < 2 for row in vectors):
        raise ValueError("invalid JSON vectors")
    config = json.loads((adapter / "adapter.json").read_text())
    commands = {"python": [sys.executable, "-I"], "go": ["go", "run"], "executable": []}
    if not isinstance(config, dict) or config.get("language") not in tuple(commands):
        raise ValueError("unknown adapter")
    source = config.get("source")
    if (not isinstance(source, str) or Path(source).name != source
            or source in ("", ".", "..")):
        raise ValueError("invalid source")
    original = (adapter / source).read_bytes().decode()
    bits = config.get("output_bits", False)
    if type(bits) is not bool:
        raise ValueError("invalid output_bits")
    json.dumps(vectors, allow_nan=False)
    mutants = config.get("mutants")
    if not isinstance(mutants, list) or not mutants:
        raise ValueError("missing mutants")
    inputs = json.dumps([r[0] for r in vectors]).encode()

    def execute(code, label):
        with tempfile.TemporaryDirectory() as work:
            file = Path(work) / source
            file.write_text(code)
            if config["language"] == "executable":
                if not code.startswith("#!"):
                    raise ValueError("missing shebang")
                file.chmod(0o700)
            data = capture([*commands[config["language"]], str(file)], work, inputs, label)
            rows = json.loads(data, object_pairs_hook=_object)
        json.dumps(rows, allow_nan=False)
        if type(rows) is not list or len(rows) != len(vectors):
            raise ValueError(f"{label} wrong row count")
        for i, (actual, expected) in enumerate(zip(rows, vectors)):
            if (not _same_shape(actual, expected) or actual[0] != expected[0]
                    or bits and any(type(x) is not int or x not in (0, 1) for x in actual[1:])):
                raise ValueError(f"{label} invalid row at case {i}")
        return rows

    for i, actual in enumerate(execute(original, "baseline")):
        if actual != vectors[i]:
            raise ValueError(f"case {i} expected {vectors[i]}, got {actual}")
    killed = []
    for mutant in mutants:
        if type(mutant) is not dict or set(mutant) != {"id", "old", "new", "case"}:
            raise ValueError("malformed mutant")
        name, old, new, index = (mutant[k] for k in ("id", "old", "new", "case"))
        if not isinstance(name, str) or not name.strip() or name in killed:
            raise ValueError("invalid or duplicate mutant ID")
        if type(index) is not int or not 0 <= index < len(vectors):
            raise ValueError(f"{name} invalid case")
        if (not isinstance(old, str) or not isinstance(new, str)
                or old == new or not old or old not in original
                or original.find(old) != original.rfind(old)):
            raise ValueError(f"{name} invalid mutation site")
        actual = execute(original.replace(old, new), name)
        if actual[index] == vectors[index]:
            raise ValueError(f"{name} survived case {index}")
        if witnesses is not None:
            witnesses[name] = dict(case=index, expected=vectors[index], observed=actual[index],
                                   differences=sum(a != b for a, b in zip(actual, vectors)))
        killed.append(name)
    return killed


def _regression_lock(vectors: list, indices: set[int]) -> dict:
    cases = sorted(indices)
    locked_rows = [vectors[i] for i in cases]
    canonical = (json.dumps(locked_rows, separators=(",", ":")) + "\n").encode()
    return {
        "cases": cases,
        "count": len(cases),
        "regression_vectors_sha256": hashlib.sha256(canonical).hexdigest(),
    }


def audit(adapter: Path, vectors: list, *, max_counterexamples: int = 16) -> dict:
    """Diagnostic replay for audit: never aborts on first mismatch or surviving mutant."""
    if type(max_counterexamples) is not int or max_counterexamples < 1:
        raise ValueError("invalid max_counterexamples")
    if type(vectors) is not list or not vectors or any(
            type(row) is not list or len(row) < 2 for row in vectors):
        raise ValueError("invalid JSON vectors")
    config = json.loads((adapter / "adapter.json").read_text())
    commands = {"python": [sys.executable, "-I"], "go": ["go", "run"], "executable": []}
    if not isinstance(config, dict) or config.get("language") not in tuple(commands):
        raise ValueError("unknown adapter")
    source = config.get("source")
    if (not isinstance(source, str) or Path(source).name != source
            or source in ("", ".", "..")):
        raise ValueError("invalid source")
    original = (adapter / source).read_bytes().decode()
    bits = config.get("output_bits", False)
    if type(bits) is not bool:
        raise ValueError("invalid output_bits")
    json.dumps(vectors, allow_nan=False)
    mutants = config.get("mutants")
    if not isinstance(mutants, list) or not mutants:
        raise ValueError("missing mutants")
    inputs = json.dumps([r[0] for r in vectors]).encode()

    def execute(code, label):
        with tempfile.TemporaryDirectory() as work:
            file = Path(work) / source
            file.write_text(code)
            if config["language"] == "executable":
                if not code.startswith("#!"):
                    raise ValueError("missing shebang")
                file.chmod(0o700)
            data = capture([*commands[config["language"]], str(file)], work, inputs, label)
            rows = json.loads(data, object_pairs_hook=_object)
        json.dumps(rows, allow_nan=False)
        if type(rows) is not list or len(rows) != len(vectors):
            raise ValueError(f"{label} wrong row count")
        for i, (actual, expected) in enumerate(zip(rows, vectors)):
            if (not _same_shape(actual, expected) or actual[0] != expected[0]
                    or bits and any(type(x) is not int or x not in (0, 1) for x in actual[1:])):
                raise ValueError(f"{label} invalid row at case {i}")
        return rows

    try:
        baseline_rows = execute(original, "baseline")
    except (ValueError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        return {
            "baseline_ran": False,
            "baseline_matched": False,
            "error": str(exc)[:500],
            "cases": len(vectors),
            "mismatch_count": 0,
            "counterexamples": [],
            "killed": [],
            "survived": [],
            "mutation_witnesses": {},
            "surviving_witnesses": {},
            "regression_lock": _regression_lock(vectors, set()),
        }

    counterexamples = []
    mismatched_indices = set()
    for i, (actual, expected) in enumerate(zip(baseline_rows, vectors)):
        if actual != expected:
            mismatched_indices.add(i)
            if len(counterexamples) < max_counterexamples:
                counterexamples.append({
                    "case": i,
                    "input": expected[0],
                    "expected": expected,
                    "observed": actual,
                })

    killed = []
    survived = []
    seen = set()
    mutation_witnesses = {}
    surviving_witnesses = {}
    locked_indices = set(mismatched_indices)

    for mutant in mutants:
        if type(mutant) is not dict or set(mutant) != {"id", "old", "new", "case"}:
            raise ValueError("malformed mutant")
        name, old, new, index = (mutant[k] for k in ("id", "old", "new", "case"))
        if not isinstance(name, str) or not name.strip() or name in seen:
            raise ValueError("invalid or duplicate mutant ID")
        seen.add(name)
        if type(index) is not int or not 0 <= index < len(vectors):
            raise ValueError(f"{name} invalid case")
        if (not isinstance(old, str) or not isinstance(new, str)
                or old == new or not old or old not in original
                or original.find(old) != original.rfind(old)):
            raise ValueError(f"{name} invalid mutation site")
        locked_indices.add(index)
        try:
            actual = execute(original.replace(old, new), name)
        except (ValueError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            survived.append(name)
            surviving_witnesses[name] = {
                "case": index,
                "expected": vectors[index],
                "observed": None,
                "total_differences": 0,
                "error": str(exc)[:500],
            }
            continue
        total_differences = sum(a != b for a, b in zip(actual, vectors))
        witness = {
            "case": index,
            "expected": vectors[index],
            "observed": actual[index],
            "total_differences": total_differences,
        }
        if actual[index] != vectors[index]:
            killed.append(name)
            mutation_witnesses[name] = witness
        else:
            survived.append(name)
            surviving_witnesses[name] = witness

    return {
        "baseline_ran": True,
        "baseline_matched": len(mismatched_indices) == 0,
        "cases": len(vectors),
        "mismatch_count": len(mismatched_indices),
        "counterexamples": counterexamples,
        "killed": killed,
        "survived": survived,
        "mutation_witnesses": mutation_witnesses,
        "surviving_witnesses": surviving_witnesses,
        "regression_lock": _regression_lock(vectors, locked_indices),
    }
