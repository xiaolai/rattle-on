"""Read-only SDK handshake and tool invocation on a test host."""
import asyncio
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def smoke():
    env = {k: os.environ[k] for k in ("RATTLE_KEY_FILE", "RATTLE_SSH", "SSH_AUTH_SOCK")
           if k in os.environ}
    server = StdioServerParameters(command=sys.executable,
                                   args=[str(Path(__file__).resolve().parents[1] / "mcp_bridge" / "bridge.py")], env=env)
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as client:
        info = await client.initialize()
        page = await client.list_tools()
        if page.nextCursor is not None:
            raise RuntimeError("unexpected paginated tool inventory")
        inventory = page.tools
        expected = "doctor version upstream_status capabilities targets jobs predesign verify audit proof_delta status result cancel".split()
        required = {"rattle_" + name for name in expected}
        if len(inventory) != len(required):
            raise RuntimeError("Unexpected MCP tool count")
        tools = {t.name: t for t in inventory}
        if tools.keys() != required:
            raise RuntimeError(f"MCP tool mismatch. Missing {sorted(required - tools.keys())}, "
                               f"extra count {len(tools.keys() - required)}")
        for name, tool in tools.items():
            if not tool.outputSchema or tool.outputSchema.get("type") != "object":
                raise RuntimeError(f"Missing structured output schema for {name}")
        response = await client.call_tool("rattle_doctor", {})
        if response.isError:
            raise RuntimeError("MCP doctor call failed. Check CLI access and doctor scope.")
        body = response.structuredContent
        if not isinstance(body, dict) or body.get("ok") is not True or not isinstance(body.get("data"), dict):
            raise RuntimeError("Malformed structured MCP doctor response")
        if body["data"].get("worker") != "running":
            raise RuntimeError("worker not running")
        print(info.serverInfo.name, info.protocolVersion, len(tools), "tools, doctor OK")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(smoke(), 45))
