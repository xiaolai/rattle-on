"""Verdicts for the eight evidence flags in the frozen design."""

import json
import sys


def decide(mask: int) -> list[int]:
    if type(mask) is not int or not 0 <= mask <= 255:
        raise ValueError("expected an integer evidence mask from 0 to 255")
    frozen = (mask & 15) == 15
    verified = frozen and (mask & 240) == 240
    return [int(frozen), int(verified)]


if __name__ == "__main__":
    try:
        masks = json.load(sys.stdin)
        if not isinstance(masks, list):
            raise ValueError("expected an array")
        json.dump([[mask, *decide(mask)] for mask in masks], sys.stdout)
    except ValueError as exc:
        sys.exit(str(exc))
