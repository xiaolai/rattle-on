"""Local observations only. Neither MCP operation fetches or executes code."""
import json
import os
from pathlib import Path
import re
import time

ROOT = Path(__file__).resolve().parents[1]
PIN = json.loads((ROOT / "verification/design/proof_receipt.json").read_bytes())["rattle_sha"]
MAX_AGE = 36 * 3600
AREAS = ("rattle/compiler", "rattle/library", "rattle/bootstrap", "rattle/logic", "antt", "x86-model", "other")


def _snapshot(state):
    path = state / "upstream" / "latest.json"
    try:
        with path.open("rb") as handle:
            data = handle.read(65537)
            if len(data) > 65536:
                raise ValueError
            row = json.loads(data)
        if (not isinstance(row, dict) or row.get("schema") != 1
                or row.get("pinned_sha") != PIN
                or type(row.get("checked_at")) is not int or not 0 <= row["checked_at"] < 2**63
                or row.get("state") not in ("current", "update_available", "diverged",
                                             "building", "failed", "compatible", "error", "drift")):
            raise ValueError
        for key in ("installed_sha", "upstream_sha", "compiler_sha256", "candidate_sha256"):
            if row.get(key) is not None and not re.fullmatch(
                    "[a-f0-9]{64}" if key.endswith("256") else "[a-f0-9]{40}", row[key]):
                raise ValueError
        if "refs_digest" in row and not re.fullmatch("[a-f0-9]{64}", row["refs_digest"]):
            raise ValueError
        if row.get("toolchain") == "pinned" and (
                row["state"] == "drift" or row.get("installed_sha") != PIN or not row.get("compiler_sha256")):
            raise ValueError
        row.pop("last_state", None)
        if row.get("stage") not in ("worker", "github", "candidate", "review", "complete"):
            raise ValueError
        for k in ("tags", "releases", "ahead_by", "files_sampled", "proofs", "cases", "mutants"):
            if k in row and (type(row[k]) is not int or row[k] < 0):
                raise ValueError
        if "refs_changed" in row and type(row["refs_changed"]) is not bool:
            raise ValueError
        areas = row.get("areas", {})
        if not isinstance(areas, dict) or any(
                k not in AREAS or type(v) is not int or v < 0 for k, v in areas.items()):
            raise ValueError
        if row["state"] not in ("error", "drift"):
            if (row.get("toolchain") != "pinned" or row.get("installed_sha") != PIN
                    or not row.get("compiler_sha256") or not row.get("upstream_sha")
                    or (row["state"] == "current") != (row["upstream_sha"] == PIN)):
                raise ValueError
        if row["state"] == "compatible" and (not row.get("candidate_sha256")
                or (row.get("proofs"), row.get("cases"), row.get("mutants")) != (2, 544, 11)):
            raise ValueError
        if not 0 <= time.time() - row["checked_at"] <= MAX_AGE:
            row["last_state"] = row["state"]
            row["state"] = "stale"
        return row
    except FileNotFoundError:
        return {"state": "never_checked", "pinned_sha": PIN}
    except (OSError, TypeError, ValueError, RecursionError):
        return {"state": "error", "pinned_sha": PIN}


def version():
    """Report the last worker observation, even if the gateway runs elsewhere."""
    row = _snapshot(Path(os.getenv("RATTLE_STATE", Path.home() / ".local/state/rattle-server")))
    value = row.get("toolchain")
    if value not in ("pinned", "unpinned", "drift") or row["state"] == "stale":
        value = "unavailable"
    return dict(state=value, pinned_sha=PIN, checked_at=row.get("checked_at"),
                installed_sha=row.get("installed_sha"), compiler_sha256=row.get("compiler_sha256"))


def status(state):
    row = _snapshot(state)
    fields = ("state", "last_state", "checked_at", "pinned_sha", "upstream_sha",
              "candidate_sha256", "ahead_by", "tags", "releases", "refs_changed",
              "areas", "files_sampled", "stage", "cases", "mutants", "proofs")
    return {k: row[k] for k in fields if k in row}
