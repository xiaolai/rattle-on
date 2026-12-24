"""Versioned evidence report builder, required-scenario validation, and drift checks (WI-003)."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from rattle_server import replay

REPORT_SCHEMA_VERSION = 1
RUNNER_VERSION = "0.2.0"
_REQUIRED_SCENARIO_KEYS = {"id", "input_type", "access_action", "writes", "reuses_input", "compare_fields"}
_CASE_DESCRIPTOR_KEYS = {"case", "case_id", "input_type", "access_action", "writes", "reuses_input", "compared_fields"}


def _sha256_canonical(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _is_relative_safe_path(path: Any) -> bool:
    if type(path) is not str or not path or path.startswith("/") or "\\" in path or "\x00" in path:
        return False
    return all(part not in ("", ".", "..") for part in path.split("/"))


def validate_required_scenarios(
    required_scenarios: list[dict[str, Any]],
    case_descriptors: list[dict[str, Any]],
) -> dict[str, Any]:
    """Map actual case descriptors to required scenarios without trusting labels or counts."""
    if not isinstance(required_scenarios, list) or not required_scenarios:
        return {
            "valid": False,
            "missing_scenarios": [],
            "scenario_results": [],
            "errors": ["required_scenarios must be a non-empty list"],
        }
    if not isinstance(case_descriptors, list) or not case_descriptors:
        return {
            "valid": False,
            "missing_scenarios": [str(s.get("id", "")) for s in required_scenarios if isinstance(s, dict)],
            "scenario_results": [],
            "errors": ["case_descriptors must be a non-empty list"],
        }

    errors: list[str] = []
    seen_case_ids: set[str] = set()
    seen_case_indices: set[int] = set()
    valid_descriptors: list[dict[str, Any]] = []
    for desc in case_descriptors:
        if type(desc) is not dict or not _CASE_DESCRIPTOR_KEYS.issubset(set(desc)):
            errors.append("malformed case descriptor")
            continue
        cid = desc["case_id"]
        idx = desc["case"]
        if type(cid) is not str or not cid.strip() or cid in seen_case_ids:
            errors.append(f"invalid or duplicate case_id: {cid!r}")
            continue
        if type(idx) is not int or idx < 0 or idx in seen_case_indices:
            errors.append(f"invalid or duplicate case index: {idx!r}")
            continue
        if type(desc["writes"]) is not bool or type(desc["reuses_input"]) is not bool:
            errors.append(f"case {cid} writes/reuses_input must be booleans")
            continue
        if not isinstance(desc["compared_fields"], list) or not all(
            type(f) is str and f for f in desc["compared_fields"]
        ):
            errors.append(f"case {cid} compared_fields must be a list of non-empty strings")
            continue
        seen_case_ids.add(cid)
        seen_case_indices.add(idx)
        valid_descriptors.append(desc)

    seen_scenario_ids: set[str] = set()
    scenario_results: list[dict[str, Any]] = []
    missing_scenarios: list[str] = []

    for req in required_scenarios:
        if type(req) is not dict or not _REQUIRED_SCENARIO_KEYS.issubset(set(req)):
            errors.append("malformed required scenario")
            continue
        sid = req["id"]
        if type(sid) is not str or not sid.strip() or sid in seen_scenario_ids:
            errors.append(f"invalid or duplicate scenario id: {sid!r}")
            continue
        seen_scenario_ids.add(sid)
        req_fields = req["compare_fields"]
        if not isinstance(req_fields, list) or not req_fields or not all(
            type(f) is str and f for f in req_fields
        ):
            errors.append(f"scenario {sid} compare_fields must be a non-empty list of strings")
            missing_scenarios.append(sid)
            continue

        matched_desc = None
        label_collision_reasons: list[str] = []
        for desc in valid_descriptors:
            mismatches: list[str] = []
            if desc["input_type"] != req["input_type"]:
                mismatches.append(f"input_type mismatch: expected {req['input_type']!r}, got {desc['input_type']!r}")
            if desc["access_action"] != req["access_action"]:
                mismatches.append(
                    f"access_action mismatch: expected {req['access_action']!r}, got {desc['access_action']!r}"
                )
            if desc["writes"] != req["writes"]:
                mismatches.append(f"writes mismatch: expected {req['writes']!r}, got {desc['writes']!r}")
            if desc["reuses_input"] != req["reuses_input"]:
                mismatches.append(
                    f"reuses_input mismatch: expected {req['reuses_input']!r}, got {desc['reuses_input']!r}"
                )
            missing_fields = sorted(set(req_fields) - set(desc["compared_fields"]))
            if missing_fields:
                mismatches.append(f"missing compared_fields: {missing_fields}")
            if not mismatches:
                matched_desc = desc
                break
            if desc["case_id"] == sid:
                label_collision_reasons = mismatches

        if matched_desc is not None:
            scenario_results.append({
                "id": sid,
                "covered": True,
                "case": matched_desc["case"],
                "case_id": matched_desc["case_id"],
                "input_type": req["input_type"],
                "access_action": req["access_action"],
                "writes": req["writes"],
                "reuses_input": req["reuses_input"],
                "compare_fields": list(req_fields),
            })
        else:
            missing_scenarios.append(sid)
            reason = (
                "; ".join(label_collision_reasons)
                if label_collision_reasons
                else "no case descriptor satisfies required semantic properties"
            )
            errors.append(f"missing required scenario {sid}: {reason}")
            scenario_results.append({
                "id": sid,
                "covered": False,
                "case": None,
                "case_id": None,
                "input_type": req["input_type"],
                "access_action": req["access_action"],
                "writes": req["writes"],
                "reuses_input": req["reuses_input"],
                "compare_fields": list(req_fields),
                "reason": reason,
            })

    return {
        "valid": len(missing_scenarios) == 0 and len(errors) == 0,
        "missing_scenarios": missing_scenarios,
        "scenario_results": scenario_results,
        "errors": errors,
    }


def _field_diffs_for_row(expected_row: list[Any], observed_row: list[Any], compare_fields: list[str] | None) -> list[dict[str, Any]]:
    if len(expected_row) != 2 or len(observed_row) != 2:
        return []
    exp_out, obs_out = expected_row[1], observed_row[1]
    if type(exp_out) is not dict or type(obs_out) is not dict:
        return []
    fields = compare_fields if compare_fields else sorted(set(exp_out) | set(obs_out))
    diffs = []
    for name in fields:
        e_present = name in exp_out
        o_present = name in obs_out
        e_val = exp_out.get(name) if e_present else None
        o_val = obs_out.get(name) if o_present else None
        if e_present != o_present or not replay._values_equal(e_val, o_val):
            diffs.append({"field": name, "expected": e_val, "observed": o_val})
    return diffs


def build_report(
    run_result: dict[str, Any],
    *,
    git_sha: str,
    vectors: list[Any],
    mutants: list[dict[str, Any]],
    proof_status: str = "diagnostic_only",
    required_scenarios: list[dict[str, Any]] | None = None,
    case_descriptors: list[dict[str, Any]] | None = None,
    model_sha256: str | None = None,
    oracle_sha256: str | None = None,
    evidence_ref: str | None = None,
) -> dict[str, Any]:
    obs = dict(run_result["observations"])
    baseline_rows = obs.pop("baseline_rows", None)
    build = dict(run_result["build"])
    vectors_raw = (json.dumps(vectors, separators=(",", ":")) + "\n").encode("utf-8")
    vectors_sha256 = hashlib.sha256(vectors_raw).hexdigest()
    mutants_sha256 = _sha256_canonical(mutants)
    scenarios_payload = {
        "required": required_scenarios or [],
        "cases": case_descriptors or [],
    }
    scenarios_sha256 = _sha256_canonical(scenarios_payload) if (required_scenarios or case_descriptors) else None

    if required_scenarios is not None:
        scen_check = validate_required_scenarios(required_scenarios, case_descriptors or [])
        missing_scenarios = scen_check["missing_scenarios"]
        scenario_results = scen_check["scenario_results"]
        scenario_errors = scen_check["errors"]
        case_to_fields = {
            sr["case"]: sr["compare_fields"] for sr in scenario_results if sr["covered"] and sr["case"] is not None
        }
    else:
        missing_scenarios = []
        scenario_results = []
        scenario_errors = []
        case_to_fields = {}

    # Attach per-case status and field-level diffs to scenario_results + counterexamples.
    enriched_counterexamples = []
    for cx in obs["counterexamples"]:
        idx = cx["case"]
        fields = case_to_fields.get(idx)
        entry = dict(cx)
        fdiffs = _field_diffs_for_row(cx["expected"], cx["observed"], fields)
        if fdiffs:
            entry["field_diffs"] = fdiffs
        enriched_counterexamples.append(entry)
    obs["counterexamples"] = enriched_counterexamples

    if baseline_rows is not None:
        for sr in scenario_results:
            idx = sr["case"]
            if not sr["covered"] or idx is None or idx >= len(baseline_rows):
                sr["status"] = "missing"
                sr["field_diffs"] = []
                continue
            fdiffs = _field_diffs_for_row(vectors[idx], baseline_rows[idx], sr["compare_fields"])
            row_ok = replay._values_equal(baseline_rows[idx], vectors[idx])
            sr["status"] = "pass" if (row_ok and not fdiffs) else "fail"
            sr["field_diffs"] = fdiffs

    witness_map = {
        "mutation_witnesses": obs["mutation_witnesses"],
        "surviving_witnesses": obs["surviving_witnesses"],
        "build_failed_witnesses": obs["build_failed_witnesses"],
        "inconclusive_witnesses": obs["inconclusive_witnesses"],
        "not_run_witnesses": obs["not_run_witnesses"],
        "regression_lock": obs["regression_lock"],
    }
    witness_map_sha256 = _sha256_canonical(witness_map)

    source_section = {
        "git_sha": git_sha,
        "module": run_result["module"],
        "entry_package": run_result["entry_package"],
        "business_packages": run_result["business_packages"],
        "mutable_files": run_result["mutable_files"],
        "product_digest": run_result["product_digest"],
        "entry_digest": run_result["entry_digest"],
        "product_files": run_result["product_files"],
        "entry_files": run_result["entry_files"],
        "original_repo_unchanged": bool(run_result["original_repo_unchanged"]),
    }

    # Deterministic digest explicitly excludes timestamps, durations, cache_hit, and absolute paths.
    design_digest_input = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "mode": "go-module",
        "module": run_result["module"],
        "entry_package": run_result["entry_package"],
        "business_packages": run_result["business_packages"],
        "mutable_files": run_result["mutable_files"],
        "product_digest": run_result["product_digest"],
        "entry_digest": run_result["entry_digest"],
        "go_version": build["go_version"],
        "goos": build["goos"],
        "goarch": build["goarch"],
        "tags": build["tags"],
        "dependencies_digest": build["dependencies_digest"],
        "model_sha256": model_sha256,
        "oracle_sha256": oracle_sha256,
        "scenarios_sha256": scenarios_sha256,
        "vectors_sha256": vectors_sha256,
        "mutants_sha256": mutants_sha256,
        "proof_status": proof_status,
    }
    design_digest = _sha256_canonical(design_digest_input)

    design_section = {
        "model_sha256": model_sha256,
        "oracle_sha256": oracle_sha256,
        "scenarios_sha256": scenarios_sha256,
        "vectors_sha256": vectors_sha256,
        "mutants_sha256": mutants_sha256,
        "witness_map_sha256": witness_map_sha256,
        "proof_status": proof_status,
        "design_digest": design_digest,
    }

    obs["scenario_results"] = scenario_results
    obs["missing_scenarios"] = missing_scenarios
    obs["scenario_errors"] = scenario_errors
    obs["witness_digest"] = witness_map_sha256

    registered = obs["registered_mutants"]
    all_killed = (
        obs["baseline_ran"]
        and obs["baseline_matched"]
        and not obs["survived"]
        and not obs["build_failed"]
        and not obs["inconclusive"]
        and not obs["not_run"]
        and sorted(obs["killed"]) == sorted(registered)
    )
    if not source_section["original_repo_unchanged"]:
        status, reason = "INVALID_EVIDENCE", "original_repo_modified"
    elif not obs["baseline_ran"] and obs.get("baseline_build_failed"):
        status, reason = "ERROR", obs["baseline_reason"] or "build_error"
    elif not build["binary_module_verified"] or not obs["resolved_files_match"]:
        status, reason = "INVALID_EVIDENCE", "build_identity_unverified"
    elif missing_scenarios or scenario_errors:
        status, reason = "INVALID_EVIDENCE", "missing_required_scenarios"
    elif not obs["baseline_ran"]:
        status, reason = "ERROR", obs["baseline_reason"] or "baseline_failed"
    elif not obs["baseline_matched"]:
        status, reason = "DIAGNOSTIC_FAIL", "baseline_mismatch"
    elif not all_killed:
        status, reason = "DIAGNOSTIC_FAIL", "mutants_not_all_killed"
    elif proof_status == "proved":
        status, reason = "VERIFIED", "all_checks_passed"
    else:
        status, reason = "DIAGNOSTIC_PASS", f"proof_status_{proof_status}"

    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "mode": "go-module",
        "source": source_section,
        "build": build,
        "design": design_section,
        "observations": obs,
        "run": {
            "runner_version": RUNNER_VERSION,
            "elapsed_ms": run_result["timings_ms"]["total_wall_ms"],
            "timings_ms": run_result["timings_ms"],
            "cache_hit": bool(run_result["cache_hit"]),
            "stray_processes": int(run_result["stray_processes"]),
            "evidence_ref": evidence_ref,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "status_reason": reason,
        },
    }
    return report


def check_report_invariants(report: dict[str, Any]) -> list[str]:
    """Validate structural, partition, witness, and status invariants on a report."""
    errors: list[str] = []
    if report.get("schema_version") != REPORT_SCHEMA_VERSION or report.get("mode") != "go-module":
        errors.append("invalid schema_version or mode")
        return errors
    source = report.get("source") or {}
    build = report.get("build") or {}
    design = report.get("design") or {}
    obs = report.get("observations") or {}
    run = report.get("run") or {}

    for list_key, section in (
        ("compiled_files", build),
    ):
        for p in section.get(list_key) or []:
            if not _is_relative_safe_path(p):
                errors.append(f"non-relative path in build.{list_key}: {p!r}")
    for list_key in ("product_files", "entry_files"):
        for entry in source.get(list_key) or []:
            p = entry.get("path") if isinstance(entry, dict) else None
            if not _is_relative_safe_path(p):
                errors.append(f"non-relative path in source.{list_key}: {p!r}")

    reg = obs.get("registered_mutants") or []
    reg_count = obs.get("registered_count")
    killed = obs.get("killed") or []
    survived = obs.get("survived") or []
    inconclusive = obs.get("inconclusive") or []
    not_run = obs.get("not_run") or []
    build_failed = obs.get("build_failed") or []

    combined = [*killed, *survived, *inconclusive, *not_run]
    if reg_count != len(reg):
        errors.append("registered_count does not match len(registered_mutants)")
    if len(combined) != len(set(combined)):
        errors.append("duplicate mutant IDs across terminal states")
    if set(combined) != set(reg):
        errors.append("terminal state partition does not equal registered_mutants")
    if not set(build_failed).issubset(set(inconclusive)):
        errors.append("build_failed is not a subset of inconclusive")
    if not obs.get("baseline_matched") and killed:
        errors.append("killed must be empty when baseline did not match")
    if not obs.get("baseline_matched") and obs.get("kill_rate") is not None:
        errors.append("kill_rate must be None when baseline did not match")
    if inconclusive and obs.get("kill_rate") is not None:
        errors.append("kill_rate must be None when inconclusive mutants exist")

    for ids_key, w_key in (
        ("killed", "mutation_witnesses"),
        ("survived", "surviving_witnesses"),
        ("build_failed", "build_failed_witnesses"),
        ("inconclusive", "inconclusive_witnesses"),
        ("not_run", "not_run_witnesses"),
    ):
        ids_set = set(obs.get(ids_key) or [])
        w_map = obs.get(w_key)
        if not isinstance(w_map, dict) or set(w_map) != ids_set:
            errors.append(f"missing or extra entries in observations.{w_key}")

    if not obs.get("witness_digest") or obs.get("witness_digest") != design.get("witness_map_sha256"):
        errors.append("witness_digest mismatch")

    if run.get("status") == "VERIFIED":
        if design.get("proof_status") != "proved":
            errors.append("cannot emit VERIFIED without proof_status='proved'")
        if not (obs.get("baseline_ran") and obs.get("baseline_matched")):
            errors.append("cannot emit VERIFIED without matching baseline")
        if obs.get("missing_scenarios"):
            errors.append("cannot emit VERIFIED with missing_scenarios")
        if not build.get("binary_module_verified") or not obs.get("resolved_files_match"):
            errors.append("cannot emit VERIFIED with unverified build identity")
        if not source.get("original_repo_unchanged"):
            errors.append("cannot emit VERIFIED when original repo changed")
        if survived or inconclusive or build_failed or not_run or len(killed) != len(reg):
            errors.append("cannot emit VERIFIED without killing all registered mutants")
    return errors


def verify_report_binding(
    report: dict[str, Any],
    *,
    expected_git_sha: str,
    expected_product_digest: str,
    expected_module: str,
    expected_go_version: str,
    expected_goos: str,
    expected_goarch: str,
    require_witnesses: bool = True,
) -> list[str]:
    """Verify a saved report actually matches the intended source, module, toolchain, and witnesses."""
    errors = check_report_invariants(report)
    source = report.get("source") or {}
    build = report.get("build") or {}
    obs = report.get("observations") or {}

    if source.get("git_sha") != expected_git_sha:
        errors.append(f"git_sha mismatch: expected {expected_git_sha}, got {source.get('git_sha')}")
    if source.get("product_digest") != expected_product_digest:
        errors.append("product_digest mismatch (swapped file or stale report)")
    if source.get("module") != expected_module or build.get("binary_module_path") != expected_module:
        errors.append(f"module mismatch: expected {expected_module}")
    if not build.get("binary_module_verified"):
        errors.append("binary_module_verified is False")
    if build.get("go_version") != expected_go_version:
        errors.append(f"go_version drift: expected {expected_go_version}, got {build.get('go_version')}")
    if build.get("goos") != expected_goos or build.get("goarch") != expected_goarch:
        errors.append(
            f"platform drift: expected {expected_goos}/{expected_goarch}, got {build.get('goos')}/{build.get('goarch')}"
        )
    if obs.get("missing_scenarios"):
        errors.append(f"missing required scenarios: {obs['missing_scenarios']}")
    if require_witnesses:
        expected_w = {
            "mutation_witnesses": obs.get("mutation_witnesses") or {},
            "surviving_witnesses": obs.get("surviving_witnesses") or {},
            "build_failed_witnesses": obs.get("build_failed_witnesses") or {},
            "inconclusive_witnesses": obs.get("inconclusive_witnesses") or {},
            "not_run_witnesses": obs.get("not_run_witnesses") or {},
            "regression_lock": obs.get("regression_lock"),
        }
        computed = _sha256_canonical(expected_w)
        if obs.get("witness_digest") != computed:
            errors.append("witness_digest does not match embedded witnesses")
    return errors
