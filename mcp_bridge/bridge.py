"""Shared Rattle v1 MCP tools and the stdio entry point."""
import asyncio
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings
from mcp.types import ToolAnnotations

# MCP 1.26 defines Settings before FastMCP, leaving lifespan's type unresolved.
Settings.model_rebuild()

INSTRUCTIONS = (
    "Discover registered targets, submit predesign, then verify a real adapter. "
    "Submission IDs acknowledge queued jobs only. Check status and result before "
    "using evidence. Match the returned digests to the intended revision."
)


def command():
    dest = os.getenv("RATTLE_SSH")
    if dest is None:
        return ["rattlectl"]
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:@[A-Za-z0-9_][A-Za-z0-9_.-]*)?", dest):
        raise ValueError("Invalid RATTLE_SSH destination")
    return ["ssh", "-T", "-oBatchMode=yes", "-oConnectTimeout=8",
            "-oStrictHostKeyChecking=yes", "--", dest, "rattlectl"]


def request(op, **fields):
    argv = command()
    key = None
    if "RATTLE_KEY_FILE" in os.environ:
        try:
            key = Path(os.environ["RATTLE_KEY_FILE"]).read_text(encoding="utf-8").removesuffix("\n")
        except (OSError, ValueError):
            raise RuntimeError("Cannot read Rattle key file.") from None
        if not re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", key):
            raise RuntimeError("Invalid Rattle key format.")
    return run_cli(argv, key, op, fields)


def run_cli(argv, key, op, fields, *, state=None):
    payload = {"v": 1, "op": op, **fields}
    if key is not None:
        argv = [*argv, "--gateway"]
        payload["key"] = key
    try:
        proc = subprocess.run(argv, input=json.dumps(payload).encode(), timeout=30,
                              env=None if state is None else dict(os.environ, RATTLE_STATE=str(state)),
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Rattle timeout. Check jobs before retrying.") from None
    except OSError:
        raise RuntimeError("Could not launch Rattle transport.") from None
    if argv[0] == "ssh" and proc.returncode == 255:
        raise RuntimeError("Rattle SSH connection failed.")
    try:
        response = json.loads(proc.stdout)
        if (not isinstance(response, dict) or type(response.get("v")) is not int
                or response["v"] != 1 or type(response.get("ok")) is not bool
                or response["ok"] and "data" not in response):
            raise ValueError
        if key and key in json.dumps(response, ensure_ascii=False):
            raise ValueError
    except (ValueError, RecursionError):
        raise RuntimeError("Malformed Rattle protocol response.") from None
    if not response["ok"]:
        raise RuntimeError("Rattle rejected request. Check access, identifiers and job state.")
    if proc.returncode:
        raise RuntimeError("Rattle CLI exited unsuccessfully.")
    return response


def register_tools(mcp, request):
    """Bind each transport to its own dispatcher, with identical tool schemas."""
    @mcp.tool(name="rattle_doctor")
    async def doctor() -> dict[str, Any]:
        """Check whether the worker is running."""
        return await request("doctor")

    @mcp.tool(name="rattle_version", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def version() -> dict[str, Any]:
        """Compare the last observed Rattle revision with the pinned revision."""
        return await request("version")

    @mcp.tool(name="rattle_upstream_status", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def upstream_status() -> dict[str, Any]:
        """Read the cached upstream check without fetching or installing anything."""
        return await request("upstream_status")

    @mcp.tool(name="rattle_capabilities")
    async def capabilities() -> dict[str, Any]:
        """Inspect protocol capabilities available to this client."""
        return await request("capabilities")

    @mcp.tool(name="rattle_targets")
    async def targets() -> dict[str, Any]:
        """List registered designs and adapter names."""
        return await request("targets")

    @mcp.tool(name="rattle_jobs")
    async def jobs() -> dict[str, Any]:
        """List recent jobs available to this client."""
        return await request("jobs")

    @mcp.tool(name="rattle_predesign")
    async def predesign(target: str) -> dict[str, Any]:
        """Queue a formal proof and independent oracle check for a registered target."""
        return await request("predesign", target=target)

    @mcp.tool(name="rattle_verify")
    async def verify(target: str, design: str, adapter: str) -> dict[str, Any]:
        """Queue implementation replay against a successful predesign job ID."""
        return await request("verify", target=target, design=design, adapter=adapter)

    @mcp.tool(name="rattle_audit")
    async def audit(target: str, design: str, adapter: str) -> dict[str, Any]:
        """Audit a registered adapter using the supplied predesign job ID."""
        return await request("audit", target=target, design=design, adapter=adapter)

    @mcp.tool(name="rattle_proof_delta", annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def proof_delta(target: str, base_design: str, head_design: str) -> dict[str, Any]:
        """Compare two succeeded predesign jobs for a target without re-running proofs."""
        return await request("proof_delta", target=target, base_design=base_design, head_design=head_design)

    @mcp.tool(name="rattle_status")
    async def status(id: str) -> dict[str, Any]:
        """Check job state without retrieving the full receipt."""
        return await request("status", id=id)

    @mcp.tool(name="rattle_result")
    async def result(id: str) -> dict[str, Any]:
        """Retrieve job details including proof or verification evidence when available."""
        return await request("result", id=id)

    @mcp.tool(name="rattle_cancel")
    async def cancel(id: str) -> dict[str, Any]:
        """Cancel an unfinished job. Confirm the intended ID before cancelling."""
        return await request("cancel", id=id)

    return doctor, version, upstream_status, capabilities, targets, jobs, predesign, verify, audit, proof_delta, status, result, cancel


async def stdio_request(op, **fields):
    return await asyncio.to_thread(request, op, **fields)


mcp = FastMCP("Rattle", instructions=INSTRUCTIONS)
(doctor, version, upstream_status, capabilities, targets, jobs, predesign, verify, audit, proof_delta, status, result, cancel) = register_tools(mcp, stdio_request)


if __name__ == "__main__":
    mcp.run(transport="stdio")
