"""Check a deployed HTTPS endpoint with the MCP SDK, without a local worker."""
import asyncio
import os
import re
from pathlib import Path
import ssl
from urllib.parse import urlsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def inspect_tools(session):
    info = await session.initialize()
    page = await session.list_tools()
    if page.nextCursor is not None:
        raise RuntimeError("unexpected paginated tool inventory")
    tools = page.tools
    ops = "doctor version upstream_status capabilities targets jobs predesign verify audit proof_delta status result cancel"
    required = {"rattle_" + op for op in ops.split()}
    if len(tools) != len(required) or {tool.name for tool in tools} != required:
        raise RuntimeError("unexpected tool inventory")
    if any(not tool.outputSchema or tool.outputSchema.get("type") != "object" for tool in tools):
        raise RuntimeError("missing or invalid structured output schema")
    response = await session.call_tool("rattle_doctor", {})
    body = response.structuredContent
    data = body.get("data") if isinstance(body, dict) and body.get("ok") is True else None
    if response.isError or not isinstance(data, dict) or data.get("worker") != "running":
        raise RuntimeError("worker check failed")
    print(info.protocolVersion, len(tools), "tools, doctor OK")


async def check(url, key, context=None):
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None
            or parts.path != "/mcp" or "?" in url or "#" in url or parts.port == 0
            or parts.netloc.endswith(":") or any(c.isspace() for c in url)):
        raise ValueError("Expected the HTTPS /mcp endpoint")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]", key):
        raise ValueError("Invalid client key")
    headers = {"Authorization": "Bearer " + key}
    async with httpx.AsyncClient(headers=headers, verify=context or ssl.create_default_context(),
                                 timeout=45, trust_env=False, follow_redirects=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            async with ClientSession(read, write) as session:
                await inspect_tools(session)


if __name__ == "__main__":
    try:
        context = ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE") or None)
        key = Path(os.environ["RATTLE_KEY_FILE"]).read_text().removesuffix("\n")
        asyncio.run(asyncio.wait_for(check(os.environ["RATTLE_URL"], key, context), 60))
    except Exception:
        raise SystemExit("MCP check failed. Check URL, TLS trust, grant and worker status.") from None
