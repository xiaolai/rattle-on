"""Offline lesson. No server, source edits, third-party packages or formal proof."""
import argparse
from itertools import product
from pathlib import Path


# Contract: each distinct pending ID is returned once per poll until acknowledged.
# The reference uses a set. The example queue uses an append-only list until ack.
def expected(trace):
    pending = set()
    for event in trace:
        if event == "poll":
            yield tuple(sorted(pending))
        elif event.startswith("ack:"):
            pending.discard(event[4:])
        else:
            pending.add(event)


def observed(trace, fault=None):
    entries = []
    for event in trace:
        if event == "poll":
            batch = entries if fault == "duplicates" else set(entries)
            yield tuple(sorted(batch))
            if fault == "early removal":
                entries.clear()
        elif event.startswith("ack:"):
            if fault != "ignored ack":
                entries = [x for x in entries if x != event[4:]]
        else:
            entries.append(event)


def compare(trace, fault=None):
    wanted = list(expected(trace))
    actual = list(observed(trace, fault))
    return wanted, actual


FAULTS = ("duplicates", "early removal", "ignored ack")
QUICK = (("A", "A", "poll"), ("A", "poll", "poll"),
         ("A", "poll", "ack:A", "poll"))


def expanded():
    for size in range(1, 6):
        for trace in product(("A", "B", "ack:A", "ack:B", "poll"), repeat=size):
            if trace[-1] == "poll":
                yield trace


def batches(values):
    return " then ".join("[" + ", ".join(batch) + "]" for batch in values)


def exercise(traces, verbose):
    hits = set()
    count = 0
    for trace in traces:
        count += 1
        wanted, actual = compare(trace)
        if actual != wanted:
            raise SystemExit(f"Reference mismatch at {trace}: {actual} != {wanted}")
        for fault in FAULTS:
            wanted, actual = compare(trace, fault)
            if actual != wanted and fault not in hits:
                hits.add(fault)
                if verbose:
                    print(f"  {fault} | {' -> '.join(trace)} | expected {batches(wanted)}, got {batches(actual)}")
    if hits != set(FAULTS):
        raise SystemExit(f"Undetected example faults: {sorted(set(FAULTS) - hits)}")
    print(f"{count} traces, reference matched, {len(hits)}/{len(FAULTS)} example faults exposed")


def check():
    root = Path(__file__).resolve().parents[1]
    for name in ("SKILL.md", "references/test-design.md", "references/worker.md",
                 "agents/openai.yaml"):
        path = root / name
        if not path.is_file() or not path.read_text(encoding="utf-8").strip():
            raise SystemExit(f"Missing skill content: {name}")
    # Each quick trace must contribute a distinct failure, with known good outputs.
    examples = ([("A",)], [("A",), ("A",)], [("A",), ()])
    for trace, signal, result in zip(QUICK, FAULTS, examples, strict=True):
        if list(expected(trace)) != result:
            raise SystemExit(f"Contract changed for {trace}")
        caught = [fault for fault in FAULTS if list(observed(trace, fault)) != result]
        if caught != [signal]:
            raise SystemExit(f"Expected only {signal} at {trace}, got {caught}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--extended", action="store_true", help="also enumerate longer traces")
    parser.add_argument("--check", action="store_true", help="validate the kit and both suites")
    args = parser.parse_args()
    print("Local teaching example only. No Rattle job or product verdict.")
    print("A queues an item. Each poll returns every pending ID once. Only ack:A removes A.")
    if args.check:
        check()
    exercise(QUICK, True)
    if args.extended or args.check:
        exercise(expanded(), False)
