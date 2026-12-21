"""Audit verdict policy used by the server engine and verification replay."""
import json
import sys

VERDICT_NAMES = {
    0: "AUDIT_CLEAN",
    1: "AUDIT_MUTANT_SURVIVED",
    2: "AUDIT_REGRESSION_MISMATCH",
    3: "AUDIT_EXECUTION_ERROR",
    4: "AUDIT_INVALID_INPUT",
}


def decide(mask: int) -> tuple[int, int]:
    if type(mask) is not int or not 0 <= mask < 64:
        raise ValueError("expected a six-bit audit mask")
    design_valid = bool(mask & 1)
    identity_match = bool(mask & 2)
    baseline_ran = bool(mask & 4)
    baseline_matched = bool(mask & 8)
    all_mutants_killed = bool(mask & 16)
    witnesses_complete = bool(mask & 32)
    if not (design_valid and identity_match):
        verdict = 4
    elif not baseline_ran:
        verdict = 3
    elif not baseline_matched:
        verdict = 2
    elif not all_mutants_killed:
        verdict = 1
    elif not witnesses_complete:
        verdict = 4
    else:
        verdict = 0
    return verdict, int(verdict == 0)


if __name__ == "__main__":
    masks = json.load(sys.stdin)
    if type(masks) is not list:
        sys.exit("expected an array")
    json.dump([[m, *decide(m)] for m in masks], sys.stdout)
