"""Access policy used by the request gateway and verification replay."""
import json
import sys


def allow(mask: int) -> int:
    if type(mask) is not int or not 0 <= mask < 32:
        raise ValueError("expected a five-bit access mask")
    authenticated = bool(mask & 1)
    scoped = bool(mask & 2)
    needs_owner = bool(mask & 4)
    matches = bool(mask & 8)
    permitted = bool(mask & 16)
    return int(authenticated and scoped and (not needs_owner or matches) and permitted)


if __name__ == "__main__":
    masks = json.load(sys.stdin)
    if type(masks) is not list:
        sys.exit("expected an array")
    json.dump([[m, allow(m)] for m in masks], sys.stdout)
