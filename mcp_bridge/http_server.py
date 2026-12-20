"""Stateless Rattle On MCP endpoint, colocated with the trusted worker."""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from ipaddress import ip_address
import os
from pathlib import Path
import re
import sys

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import Response
import uvicorn

import bridge

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from rattle_server import auth

MAX_BODY = 64 * 1024
MAX_REQUESTS = 32
MAX_PER_OWNER = 8
BODY_TIMEOUT = 10
AUTH_TIMEOUT = 3
# No default. Missing request context must fail before spawning rattlectl.
_bearer: ContextVar[tuple[str, Path, str]] = ContextVar("rattle_bearer")


def gateway(op, **fields):
    key, state, _ = _bearer.get()
    return bridge.run_cli([str(ROOT / "rattlectl")], key, op, fields, state=state)


class _Pool:
    """Count actual in-flight work even when a client disconnects or times out."""
    def __init__(self, workers):
        self.workers = workers
        self.executor = ThreadPoolExecutor(max_workers=workers)
        self.pending = Counter()

    async def run(self, owner, fn, *args, **kwargs):
        # Do not queue work behind stalled threads after callers time out.
        if (self.pending.total() >= min(self.workers, MAX_REQUESTS)
                or (owner and self.pending[owner] >= MAX_PER_OWNER)):
            raise OSError("Server busy")
        # The completion callback and admission run on the same event loop.
        context = copy_context()
        try:
            job = asyncio.get_running_loop().run_in_executor(
                self.executor, lambda: context.run(fn, *args, **kwargs))
        except RuntimeError:
            # Lifespan shutdown can race a late submission.
            raise OSError("Server busy") from None
        self.pending[owner] += 1

        def release(done):
            self.pending[owner] -= 1
            if not self.pending[owner]:
                del self.pending[owner]
            if not done.cancelled():
                done.exception()  # Retrieve errors even after a timeout.

        # shield() need not yield for a finished future. Free the slot now
        # so consecutive fast calls cannot exhaust the pool on this tick.
        if job.done():
            release(job)
        else:
            job.add_done_callback(release)
        return await asyncio.shield(job)


def create_app(authority: str):
    parts = re.fullmatch(r"([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::([1-9][0-9]{0,4}))?", authority)
    if not parts or parts[2] and not 1 <= int(parts[2]) <= 65535:
        raise ValueError("Invalid RATTLE_HTTP_AUTHORITY or port")
    name = parts[1]
    if name.startswith("["):
        ip_address(name[1:-1])
    elif re.fullmatch(r"[0-9.]+", name):
        ip_address(name)
    elif len(name) > 253 or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                                 for label in name.split(".")):
        raise ValueError("Invalid RATTLE_HTTP_AUTHORITY hostname")
    authority = authority.lower()
    origin = "https://" + authority
    state = Path(os.environ.get("RATTLE_STATE") or Path.home() / ".local/state/rattle-server")
    server = FastMCP("Rattle", instructions=bridge.INSTRUCTIONS, stateless_http=True,
                     json_response=True, streamable_http_path="/mcp", debug=False,
                     transport_security=TransportSecuritySettings(
                         enable_dns_rebinding_protection=True, allowed_hosts=[authority],
                         allowed_origins=[origin]))
    checks, tools = _Pool(4), _Pool(MAX_REQUESTS)

    async def dispatch(op, **fields):
        try:
            return await tools.run(_bearer.get()[2], gateway, op, **fields)
        except OSError:
            raise RuntimeError("Rattle busy. Retry later.") from None

    bridge.register_tools(server, dispatch)
    sdk = server.streamable_http_app()
    active = Counter()

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            try:
                return await sdk(scope, receive, send)
            finally:
                for pool in (checks, tools):
                    pool.executor.shutdown(wait=False, cancel_futures=True)
        if scope["type"] != "http":
            return await send({"type": "websocket.close", "code": 1008})

        async def reject(status, **headers):
            headers["Cache-Control"] = "no-store"
            await Response(status_code=status, headers=headers)(scope, receive, send)

        if scope["path"] != "/mcp":
            return await reject(404)
        pairs = [(k.lower(), v.lower() if k.lower() in (b"host", b"origin") else v)
                 for k, v in scope["headers"]]
        headers = Headers(raw=pairs)
        if headers.getlist("host") != [authority] or headers.getlist("origin") not in ([], [origin]):
            return await reject(403)
        if scope["query_string"]:
            return await reject(400)
        values = headers.getlist("authorization")
        match = re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9_-]{42}[AEIMQUYcgkosw048])",
                             values[0] if len(values) == 1 else "")
        try:
            if not match:
                raise ValueError
            key = match[1]
            # Authenticate even initialize/list. The gateway checks the grant
            # again for each operation, including target and job ownership.
            principal = await asyncio.wait_for(checks.run(None, auth.authenticate, state, key), AUTH_TIMEOUT)
        except OSError:
            return await reject(503, **{"Retry-After": "1"})
        except ValueError:
            return await reject(401, **{"WWW-Authenticate": 'Bearer realm="rattle"'})
        if scope["method"] != "POST":
            return await reject(405, Allow="POST")
        if "mcp-session-id" in headers:
            return await reject(400)
        types = headers.getlist("content-type")
        if len(types) != 1 or not re.fullmatch(
                r'application/json(?:\s*;\s*charset\s*=\s*(?:utf-8|"utf-8"))?', types[0].strip(), re.I | re.ASCII):
            return await reject(415)
        # Admission and increment are synchronous on this ASGI event loop.
        if active.total() >= MAX_REQUESTS or active[principal.owner] >= MAX_PER_OWNER:
            return await reject(503, **{"Retry-After": "1"})
        active[principal.owner] += 1
        try:
            body = bytearray()
            try:
                async with asyncio.timeout(BODY_TIMEOUT):
                    while True:
                        message = await receive()
                        if message["type"] == "http.disconnect":
                            return
                        chunk = message.get("body", b"")
                        if len(body) + len(chunk) > MAX_BODY:
                            return await reject(413)
                        body.extend(chunk)
                        if not message.get("more_body"):
                            break
            except TimeoutError:
                return await reject(408)

            async def replay():
                nonlocal body
                if body is None:
                    return await receive()
                payload, body = bytes(body), None
                return {"type": "http.request", "body": payload, "more_body": False}

            async def respond(message):
                if message["type"] == "http.response.start":
                    outgoing = [(k, v) for k, v in message.get("headers", [])
                                if k.lower() != b"cache-control"]
                    message = dict(message, headers=[*outgoing, (b"cache-control", b"no-store")])
                await send(message)

            # Avoid propagating raw credentials to SDK metadata or diagnostics.
            clean = dict(scope, headers=[item for item in pairs if item[0] != b"authorization"])
            token = _bearer.set((key, state, principal.owner))
            try:
                await sdk(clean, replay, respond)
            finally:
                _bearer.reset(token)
        finally:
            active[principal.owner] -= 1
            if not active[principal.owner]:
                del active[principal.owner]

    return app


def main():
    host = os.environ.get("RATTLE_HTTP_HOST", "127.0.0.1")
    try:
        address = ip_address(host)
        loopback = address.is_loopback and not getattr(address, "ipv4_mapped", None)
        port = int(os.environ.get("RATTLE_HTTP_PORT", "8443"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise SystemExit("Set a numeric RATTLE_HTTP_HOST and a valid RATTLE_HTTP_PORT") from None
    cert = os.environ.get("RATTLE_TLS_CERT") or None
    key = os.environ.get("RATTLE_TLS_KEY") or None
    if bool(cert) != bool(key) or (not cert and not loopback):
        raise SystemExit("TLS certificate and key required outside loopback")
    try:
        application = create_app(os.environ.get("RATTLE_HTTP_AUTHORITY", ""))
    except ValueError as error:
        raise SystemExit(str(error)) from None
    uvicorn.run(application, host=host, port=port,
                ssl_certfile=cert, ssl_keyfile=key, proxy_headers=False, access_log=False,
                limit_concurrency=64, timeout_keep_alive=5, timeout_graceful_shutdown=40,
                ws="none", lifespan="on")


if __name__ == "__main__":
    main()
