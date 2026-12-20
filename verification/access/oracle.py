"""Enumerate the complete Boolean domain, least significant evidence bit first."""
import argparse
import json
import subprocess


def check(binary):
    cases = [list(map(int, reversed(f"{i:05b}"))) for i in range(32)]
    # Exercise every out-of-domain field at both boundaries with ownership
    # required and optional, even when all other flags would allow access.
    for required in (0, 1):
        for column in range(5):
            for invalid in (2, 2**64 - 1):
                flags = [1, 1, required, 1, 1]
                flags[column] = invalid
                cases.append(flags)
    inputs = "".join(" ".join(map(str, flags)) + "\n" for flags in cases)
    actual = subprocess.run([binary], input=inputs, text=True, stdout=subprocess.PIPE,
                            timeout=15, check=True).stdout.splitlines()
    if len(actual) != len(cases):
        raise ValueError("incomplete or extra output")
    rows = []
    for i, line in enumerate(actual):
        expected = str(int(i in (19, 27, 31)))
        if line != expected:
            raise ValueError(f"input {cases[i]}: {line!r} != {expected!r}")
        if i < 32:
            rows.append([i, int(line)])
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    print(json.dumps(check(parser.parse_args().binary)))
