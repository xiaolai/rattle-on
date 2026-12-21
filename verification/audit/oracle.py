"""Enumerate the complete 6-bit Boolean audit domain, least significant bit first."""
import argparse
import json
import subprocess


def expected_decision(flags):
    if any(v not in (0, 1) for v in flags):
        return 4, 0
    design_valid, identity_match, baseline_ran, baseline_matched, all_mutants_killed, witnesses_complete = flags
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


def check(binary):
    cases = [list(map(int, reversed(f"{i:06b}"))) for i in range(64)]
    for column in range(6):
        for invalid in (2, 2**64 - 1):
            flags = [1, 1, 1, 1, 1, 1]
            flags[column] = invalid
            cases.append(flags)
    inputs = "".join(" ".join(map(str, flags)) + "\n" for flags in cases)
    actual = subprocess.run([binary], input=inputs, text=True, stdout=subprocess.PIPE,
                            timeout=15, check=True).stdout.splitlines()
    if len(actual) != len(cases):
        raise ValueError("incomplete or extra output")
    rows = []
    for i, line in enumerate(actual):
        verdict, certify = expected_decision(cases[i])
        expected = f"{verdict} {certify}"
        if line != expected:
            raise ValueError(f"input {cases[i]}: {line!r} != {expected!r}")
        if i < 64:
            rows.append([i, verdict, certify])
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    print(json.dumps(check(parser.parse_args().binary)))
