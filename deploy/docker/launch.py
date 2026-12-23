#!/usr/bin/env python3
"""Run the Docker demo or MCP bridge with a private, supervised worker."""
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


stop_signal = None


def request_stop(signum, frame):
    # Defer exit until any in-flight Popen has a registered cleanup handler.
    global stop_signal
    stop_signal = signum


@contextmanager
def child(argv, **streams):
    proc = subprocess.Popen(argv, start_new_session=True, **streams)
    try:
        yield proc
    finally:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            pass
        # Descendants may still hold the MCP pipes after their leader exits.
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def exit_code(code):
    return code if code >= 0 else 128 - code


def check_worker(worker):
    if stop_signal:
        sys.exit(128 + stop_signal)
    if worker.poll() is not None:
        print(f"Worker exited unexpectedly ({worker.returncode})", file=sys.stderr)
        sys.exit(exit_code(worker.returncode) or 1)


def wait_ready(worker):
    deadline = time.monotonic() + 30
    while (remaining := deadline - time.monotonic()) > 0:
        check_worker(worker)
        try:
            probe = subprocess.run(["rattlectl"], input=b'{"v":1,"op":"doctor"}\n',
                                   stdout=subprocess.PIPE, timeout=min(1, remaining))
            reply = json.loads(probe.stdout)
            if (probe.returncode == 0 and isinstance(reply, dict)
                    and type(reply.get("v")) is int and reply["v"] == 1
                    and reply.get("ok") is True and isinstance(reply.get("data"), dict)
                    and reply["data"].get("worker") == "running"):
                return
        except (subprocess.TimeoutExpired, ValueError):
            pass
        time.sleep(.1)
    sys.exit("Timed out waiting for a running worker")


def run(worker, argv):
    check_worker(worker)
    with child(argv) as proc:
        while proc.poll() is None:
            check_worker(worker)
            time.sleep(.1)
        check_worker(worker)
        if proc.returncode:
            sys.exit(exit_code(proc.returncode))


def main():
    mode = Path(sys.argv[0]).name
    if mode not in ("demo", "mcp") or len(sys.argv) != 1:
        sys.exit("Usage: demo | mcp")
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    if subprocess.run(["grep", "-qw", "avx2", "/proc/cpuinfo"]).returncode:
        sys.exit("Rattle requires AVX2")
    if mode == "demo":
        print("Starting Rattle worker...", flush=True)
    with child(["rattlectl", "--worker"], stdin=subprocess.DEVNULL, stdout=sys.stderr) as worker:
        wait_ready(worker)
        if mode == "mcp":
            run(worker, ["rattle-mcp"])
            return
        print("Proving admission and verifying Python, Go, and Rust adapters...", flush=True)
        run(worker, [sys.executable, "scripts/smoke_worker.py", "rattlectl"])
        print("Checking MCP tools and worker status over stdio...", flush=True)
        run(worker, [sys.executable, "scripts/smoke_stdio.py"])
        print("Demo passed", flush=True)


if __name__ == "__main__":
    try:
        main()
    except OSError as exc:
        sys.exit(f"Launcher failed: {exc}")
