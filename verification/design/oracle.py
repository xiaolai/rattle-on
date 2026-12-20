"""Enumerate the complete Boolean domain, least significant evidence bit first."""
import argparse
import json
import subprocess


def check(binary):
    inputs = "".join(" ".join(reversed(f"{i:08b}")) + "\n" for i in range(256))
    actual = subprocess.run([binary], input=inputs, text=True, stdout=subprocess.PIPE,
                            timeout=15, check=True).stdout.splitlines()
    if len(actual) != 256:
        raise ValueError("incomplete or extra output")
    rows = []
    for i, line in enumerate(actual):
        expected = f"{int(i % 16 == 15)} {int(i == 255)}"
        if line != expected:
            raise ValueError(f"mask {i}: {line!r} != {expected!r}")
        rows.append([i, *map(int, line.split())])
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True)
    print(json.dumps(check(parser.parse_args().binary)))
