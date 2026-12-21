"""Real stateless SDK sessions against a disposable worker spool and grants."""
import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.test_pools import PoolCases

HERE = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def session(url, token):
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as http:
        async with streamable_http_client(url, http_client=http) as (reader, writer, _):
            async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=15)) as client:
                await client.initialize()
                yield client


class HTTPTests(PoolCases, unittest.IsolatedAsyncioTestCase):
    @classmethod
    def grant(cls, *args):
        subprocess.run([sys.executable, "-B", "../scripts/auth.py", *args], cwd=HERE, env=cls.env, check=True)

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        authority = "127.0.0.1:" + port
        cls.url = f"http://{authority}/mcp"
        cls.env = dict(HOME=str(root), PATH=os.environ["PATH"], RATTLE_STATE=str(root),
                       RATTLE_HTTP_HOST="127.0.0.1", RATTLE_HTTP_PORT=port,
                       RATTLE_HTTP_AUTHORITY=authority, RATTLE_KEY_FILE=str(root / "stale"))
        cls.keys = {}
        for name in ("alice", "bob", "stale", "limited", "temporary", "fifth"):
            scopes = ["--scopes", "targets"] if name == "limited" else []
            cls.grant("issue", name, "access", "--out", root / name, *scopes)
            cls.keys[name] = (root / name).read_text().strip()
        cls.grant("issue", "alice", "access", "--out", root / "another")
        cls.keys["another"] = (root / "another").read_text().strip()
        cls.logs = root / "server.log"
        with cls.logs.open("wb") as logs:
            proc = subprocess.Popen([sys.executable, "-B", "-W", "error", "http_server.py"],
                                    cwd=HERE, env=cls.env, stdout=logs, stderr=logs)
        cls.addClassCleanup(cls.stop, proc)
        with httpx.Client(trust_env=False, timeout=1) as check:
            for _ in range(150):
                if proc.poll() is not None:
                    raise RuntimeError("HTTP server exited during startup")
                try:
                    check.post(cls.url)
                    return
                except httpx.ConnectError:
                    time.sleep(0.05)
        raise TimeoutError("HTTP server failed to start")

    @classmethod
    def stop(cls, proc):
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        logs = cls.logs.read_bytes()
        if any(key.encode() in logs for key in cls.keys.values()):
            raise AssertionError("server logged a bearer credential")

    def test_non_loopback_requires_tls(self):
        import http_server
        for overrides in ({"RATTLE_HTTP_HOST": "0.0.0.0"}, {"RATTLE_HTTP_HOST": "::"},
                          {"RATTLE_HTTP_HOST": "localhost"}, {"RATTLE_TLS_CERT": "cert"},
                          {"RATTLE_TLS_KEY": "key"}, {"RATTLE_HTTP_AUTHORITY": ""},
                          {"RATTLE_HTTP_HOST": "192.0.2.10"}, {"RATTLE_HTTP_HOST": "::ffff:127.0.0.1"},
                          *({"RATTLE_HTTP_PORT": p} for p in ("0", "65536", "abc"))):
            with patch.dict(os.environ, self.env | overrides, clear=True), patch.object(http_server.uvicorn, "run") as run:
                with self.assertRaises(SystemExit):
                    http_server.main()
                run.assert_not_called()
        for authority in ("https://test", "test/path", "user@test", "test:0", "test:99999", "..",
                          "test:08443", "999.999.999.999", "[::1::2]", "-bad", "bad-", "a"*64,
                          ".".join(["a"*63]*5)):
            with self.assertRaises(ValueError):
                http_server.create_app(authority)

        env = dict(self.env, RATTLE_HTTP_HOST="2001:db8::1", RATTLE_HTTP_AUTHORITY="[2001:db8::1]:8443",
                   RATTLE_TLS_CERT="cert", RATTLE_TLS_KEY="key")
        with patch.dict(os.environ, env), patch.object(http_server.uvicorn, "run") as run:
            http_server.main()
            kw = run.call_args.kwargs
            self.assertEqual((kw["proxy_headers"], kw["access_log"], kw["ws"], kw["limit_concurrency"]),
                             (False, False, "none", 64))

    def test_http_boundaries(self):
        auth = ("Authorization", "Bearer " + self.keys["alice"])
        mime = ("Content-Type", "application/json")
        valid = [auth, mime, ("Accept", "application/json, text/event-stream")]
        with httpx.Client(trust_env=False) as client:
            def check(response, status):
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.headers["cache-control"], "no-store")
            check(client.get(self.url), 401)
            check(client.post(self.url, content=b"x" * 65537), 401)
            for suffix in ("/", "/mcp/"):
                check(client.post(self.url.removesuffix("/mcp") + suffix), 404)
            for headers in ([], [auth, auth], [("Authorization", "Basic invalid")],
                            [("Authorization", "Bearer " + "a"*42)],
                            [("Authorization", "Bearer " + "a"*42 + "B")],
                            [("Authorization", "Bearer " + secrets.token_urlsafe(32))]):
                for method in ("initialize", "tools/list", "tools/call"):
                    r = client.post(self.url, headers=headers, json=dict(jsonrpc="2.0", method=method, id=1))
                    check(r, 401)
                    self.assertTrue(r.headers["www-authenticate"].lower().startswith("bearer"))
            authority = self.env["RATTLE_HTTP_AUTHORITY"]
            for header in (("Origin", "https://" + authority + ".invalid"), ("Host", "127.0.0.1:1"),
                           ("Origin", "null"), ("Origin", "https://other.invalid"), ("Host", "other.invalid"),
                           ("Origin", self.url.removesuffix("/mcp"))):
                check(client.post(self.url, headers=[auth, header]), 403)
            check(client.post(self.url + "?a=b", headers=[auth]), 400)
            for extra in ([], [mime, mime], [("Content-Type", "text/plain")]):
                check(client.post(self.url, headers=[auth, *extra]), 415)
            for method in ("GET", "DELETE", "OPTIONS"):
                denied = client.request(method, self.url, headers=[auth])
                check(denied, 405)
                self.assertEqual(denied.headers["allow"], "POST")
            for body in (b"x" * 65537, iter([b"x" * 65536, b"x"])):
                check(client.post(self.url, headers=valid, content=body), 413)
            msg = b'{"jsonrpc":"2.0","method":"tools/list","id":1}'
            check(client.post(self.url, headers=[*valid, ("Mcp-Session-Id", "forged")], content=msg), 400)
            check(client.post(self.url, headers=[auth, valid[2], ("Content-Type", "application/json; charset=utf-16")],
                              content=msg), 415)
            for accept in (None, "text/event-stream", "text/html"):
                if accept:
                    client.headers["Accept"] = accept
                else:
                    del client.headers["Accept"]
                check(client.post(self.url, headers=[auth, mime], content=msg), 406)
            del client.headers["Accept"]
            for bad in (b"", b"{", b"null", b"123", b"[]", b"\xff\xfe", b"[" + msg + b"," + msg + b"]"):
                check(client.post(self.url, headers=valid, content=bad), 400)
            check(client.post(self.url, headers=valid, content=msg.ljust(65536)), 200)
            check(client.post(self.url, headers=[auth, valid[2], ("Content-Type", "application/json; charset=utf-8")],
                              content=msg), 200)
            large = dict(jsonrpc="2.0", method="tools/call", id=1,
                         params=dict(name="rattle_predesign", arguments={"target": "x"*17000}))
            response = client.post(self.url, headers=valid, json=large)
            check(response, 200)
            self.assertTrue(response.json()["result"]["isError"])

    def app(self, sdk):
        import http_server
        with patch.dict(os.environ, self.env), patch.object(http_server.FastMCP, "streamable_http_app", return_value=sdk):
            return http_server.create_app("example.test")

    async def exchange(self, app, owner="alice", receive=None, extra=(), omit_host=False, kind="http", pad=b""):
        headers = [(b"Authorization", b"Bearer " + self.keys[owner].encode() + pad),
                   (b"content-type", b"application/json"), *extra]
        if not omit_host:
            headers.append((b"host", b"EXAMPLE.test"))
        scope = dict(type=kind, method="POST", path="/mcp", headers=headers, query_string=b"")
        messages = []
        async def body():
            return {"type": "http.request", "body": b"{}"}
        async def send(message):
            messages.append(message)
        await app(scope, receive or body, send)
        return messages[0] if messages else {}

    async def test_header_and_bearer_context(self):
        import http_server
        async def sdk(scope, receive, send):
            self.assertNotIn(b"authorization", [k.lower() for k, _ in scope["headers"]])
            self.assertTrue(await asyncio.to_thread(http_server.gateway, "doctor"))
            raise RuntimeError("test SDK error")
        app = self.app(sdk)
        self.assertEqual((await self.exchange(app, pad=b" "))["status"], 401)
        self.assertEqual((await self.exchange(app, pad=b"\xff"))["status"], 401)
        for k in (b"host", b"origin", b"authorization"):
            result = await self.exchange(app, extra=((k, b"\xff"),), omit_host=k == b"host")
            self.assertEqual(result["status"], 401 if k == b"authorization" else 403)
            self.assertEqual(dict(result["headers"])[b"cache-control"], b"no-store")
        origin = (b"origin", b"https://example.test")
        for extra in ((origin, origin), ((b"host", b"example.test"),)):
            self.assertEqual((await self.exchange(app, extra=extra))["status"], 403)
        self.assertEqual((await self.exchange(app, omit_host=True))["status"], 403)
        self.assertEqual((await self.exchange(app, kind="websocket"))["code"], 1008)
        def check_key(argv, key, *args, state):
            return key == self.keys["alice"] and state == Path(self.env["RATTLE_STATE"])

        with patch.object(http_server.bridge, "run_cli", side_effect=check_key) as cli:
            for _ in range(http_server.MAX_PER_OWNER + 1):
                with self.assertRaisesRegex(RuntimeError, "test SDK error"):
                    await self.exchange(app, extra=((b"Origin", b"https://EXAMPLE.test"),))
            with self.assertRaises(LookupError):
                http_server.gateway("doctor")
            self.assertEqual(cli.call_count, http_server.MAX_PER_OWNER + 1)

    async def test_capacity_recovery(self):
        import http_server
        app = self.app(None)
        async def stalled():
            await asyncio.Event().wait()
        with patch.object(http_server, "BODY_TIMEOUT", .01):
            self.assertEqual((await self.exchange(app, receive=stalled))["status"], 408)
        async def oversized():
            return {"type": "http.request", "body": b"x"*65537}
        self.assertEqual((await self.exchange(app, receive=oversized))["status"], 413)
        entered = asyncio.Queue()
        release = asyncio.Event()
        async def disconnect():
            entered.put_nowait(True)
            await release.wait()
            return {"type": "http.disconnect"}

        async def blocked(owner):
            reply = await self.exchange(app, owner)
            self.assertEqual(reply["status"], 503)
            self.assertEqual(dict(reply["headers"])[b"retry-after"], b"1")

        async with asyncio.timeout(6), asyncio.TaskGroup() as tasks:
            active = []
            for owner in ("alice", "bob", "limited", "stale"):
                for _ in range(8):
                    active.append(tasks.create_task(self.exchange(app, owner, disconnect)))
                    await entered.get()
                await blocked(owner)
                if owner == "alice":
                    await blocked("another")
            await blocked("fifth")
            release.set()
        self.assertTrue(all(t.result() == {} for t in active))
        for owner in ("alice", "bob", "limited", "stale", "fifth"):
            self.assertEqual(await self.exchange(app, owner, disconnect), {})

    async def test_corrupt_grants(self):
        with tempfile.TemporaryDirectory() as state:
            store = Path(state) / "grants.json"
            with patch.dict(self.env, RATTLE_STATE=state):
                app = self.app(None)
            self.assertEqual((await self.exchange(app))["status"], 401)
            digest = hashlib.sha256(self.keys["alice"].encode()).hexdigest()
            for invalid in ("{", "[]", "null", json.dumps({digest: None}),
                            json.dumps({digest: dict(owner="operator", scopes=[], targets=[])})):
                store.write_text(invalid)
                self.assertEqual((await self.exchange(app))["status"], 503)
            store.write_bytes(b"\xff\xfe")
            self.assertEqual((await self.exchange(app))["status"], 503)
            store.unlink()
            store.mkdir()
            self.assertEqual((await self.exchange(app))["status"], 503)

    async def test_scope_and_target(self):
        async with session(self.url, self.keys["limited"]) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual(len(tools), 13)
            self.assertTrue(all(t.outputSchema for t in tools))
            targets = await client.call_tool("rattle_targets", {})
            self.assertEqual(list(targets.structuredContent["data"]), ["access"])
            self.assertTrue((await client.call_tool("rattle_doctor", {})).isError)
        async with session(self.url, self.keys["alice"]) as client:
            self.assertTrue((await client.call_tool("rattle_predesign", {"target": "admission"})).isError)

    async def test_read_only_revision_tools(self):
        async with session(self.url, self.keys["alice"]) as client:
            caps = (await client.call_tool("rattle_capabilities", {})).structuredContent["data"]
            for op in ("version", "upstream_status"):
                self.assertIn(op, caps["operations"])
                result = await client.call_tool("rattle_" + op, {})
                self.assertFalse(result.isError)
                data = result.structuredContent["data"]
                self.assertIn("pinned_sha", data)
                if op == "version":
                    self.assertIn("installed_sha", data)
                else:
                    self.assertEqual(data["state"], "never_checked")
        async with session(self.url, self.keys["limited"]) as client:
            for op in ("version", "upstream_status"):
                self.assertTrue((await client.call_tool("rattle_" + op, {})).isError)

    async def test_concurrent_grants(self):
        async with session(self.url, self.keys["alice"]) as a, session(self.url, self.keys["bob"]) as b:
            caps = await a.call_tool("rattle_capabilities", {})
            self.assertIn("verify", caps.structuredContent["data"]["operations"])
            for tool, args in (("unknown", {}), ("rattle_status", {}), ("rattle_status", {"id": []})):
                self.assertTrue((await a.call_tool(tool, args)).isError)
            first, second = await asyncio.gather(*(
                client.call_tool("rattle_predesign", {"target": "access"}) for client in (a, b)))
            x, y = (r.structuredContent["data"]["id"] for r in (first, second))
            self.assertNotEqual(x, y)
            for client, own, other in ((a, x, y), (b, y, x)):
                jobs = (await client.call_tool("rattle_jobs", {})).structuredContent["data"]["jobs"]
                self.assertEqual([j["id"] for j in jobs], [own])
                for op in ("status", "result", "cancel"):
                    self.assertTrue((await client.call_tool("rattle_" + op, {"id": other})).isError)
                self.assertFalse((await client.call_tool("rattle_status", {"id": own})).isError)

            # Play the worker using the reviewed fixture, so ownership is the only discriminator.
            with patch.object(sys, "path", [str(HERE.parent), *sys.path]):
                from rattle_server.spool import Spool
            db = Spool(Path(self.env["RATTLE_STATE"]) / "jobs.db")
            fixture = HERE.parent / "verification/access"
            for _ in range(2):
                job = db.claim()
                design = dict(target="access", design_hash=job["request"]["design_hash"], verdict="FROZEN",
                              vectors=json.loads((fixture / "vectors.json").read_bytes()),
                              proof=json.loads((fixture / "proof_receipt.json").read_bytes()))
                self.assertTrue(db.finish(job["id"], job["attempt"], result=design))
            for tool in ("rattle_verify", "rattle_audit"):
                for client, own, other in ((a, x, y), (b, y, x)):
                    args = dict(target="access", adapter="python", design=other)
                    self.assertTrue((await client.call_tool(tool, args)).isError)
                    args["design"] = own
                    self.assertIn("id", (await client.call_tool(tool, args)).structuredContent["data"])

    async def test_revoke_without_restart(self):
        import http_server
        async def revoke_before_dispatch(scope, receive, send):
            self.grant("revoke", "temporary")
            await asyncio.to_thread(http_server.gateway, "targets")

        with httpx.Client(trust_env=False, headers={
            "Authorization": "Bearer " + self.keys["temporary"],
            "Accept": "application/json, text/event-stream",
        }) as client:
            msg = dict(jsonrpc="2.0", method="tools/list", id=1)
            self.assertEqual(client.post(self.url, json=msg).status_code, 200)
            call = dict(msg, method="tools/call", params=dict(name="rattle_targets", arguments={}))
            self.assertFalse(client.post(self.url, json=call).json()["result"]["isError"])
            with self.assertRaisesRegex(RuntimeError, "Rattle rejected request"):
                await self.exchange(self.app(revoke_before_dispatch), "temporary")
            for request in (msg, call):
                self.assertEqual(client.post(self.url, json=request).status_code, 401)
            client.headers["Authorization"] = "Bearer " + self.keys["bob"]
            self.assertFalse(client.post(self.url, json=call).json()["result"]["isError"])

    async def test_https_requires_trust_and_uses_only_url_and_bearer(self):
        import ssl
        root = Path(self.env["RATTLE_STATE"])
        cert, key = root / "tls.crt", root / "tls.key"
        config = root / "tls.cnf"
        config.write_text("[req]\ndistinguished_name=dn\nx509_extensions=server\nprompt=no\n"
                          "[dn]\nCN=localhost\n[server]\nsubjectAltName=IP:127.0.0.1\n")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "1", "-config", config, "-keyout", key, "-out", cert],
                       check=True, stderr=subprocess.PIPE)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        authority = "127.0.0.1:" + port
        url = "https://" + authority + "/mcp"
        env = dict(self.env, RATTLE_HTTP_PORT=port, RATTLE_HTTP_AUTHORITY=authority,
                   RATTLE_TLS_CERT=str(cert), RATTLE_TLS_KEY=str(key))
        with self.logs.open("ab") as log, subprocess.Popen(
            [sys.executable, "-B", "http_server.py"], cwd=HERE, env=env,
            stdout=log, stderr=log
        ) as proc:
            try:
                ctx = ssl.create_default_context(cafile=str(cert))
                async with httpx.AsyncClient(verify=ctx, trust_env=False, timeout=5) as client:
                    for _ in range(150):
                        try:
                            response = await client.post(url)
                            break
                        except httpx.ConnectError:
                            self.assertIsNone(proc.poll())
                            await asyncio.sleep(.05)
                    else:
                        self.fail("HTTPS server not ready")
                    self.assertEqual(response.status_code, 401)
                    client.headers["Authorization"] = "Bearer " + self.keys["limited"]
                    client.headers["Origin"] = "HTTPS://" + authority
                    async with streamable_http_client(url, http_client=client) as (reader, writer, _):
                        async with ClientSession(reader, writer) as session:
                            await session.initialize()
                            result = await session.call_tool("rattle_targets", {})
                            self.assertEqual(list(result.structuredContent["data"]), ["access"])
                async with httpx.AsyncClient(trust_env=False) as untrusted:
                    with self.assertRaises(httpx.ConnectError):
                        await untrusted.post(url)
            finally:
                proc.terminate()
                proc.wait(timeout=10)

    async def test_auth_timeout_and_pool_isolation(self):
        import http_server
        app = self.app(None)
        stop = threading.Event()
        with patch.object(http_server, "AUTH_TIMEOUT", .05), patch.object(
                http_server.auth, "authenticate", side_effect=lambda *_: stop.wait(2)):
            try:
                result = await self.exchange(app)
                self.assertEqual(result["status"], 503)
                self.assertEqual(dict(result["headers"])[b"retry-after"], b"1")
            finally:
                stop.set()
        # A blocked shared executor must not prevent another owner's authentication.
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        slow = loop.run_in_executor(None, release.wait, 3)
        try:
            async with asyncio.timeout(1):
                self.assertEqual((await self.exchange(app, "bob", pad=b" "))["status"], 401)
                self.assertEqual((await self.exchange(app, "bob", extra=((b"content-type", b"x"),)))["status"], 415)
        finally:
            release.set()
            await slow

    async def test_cancelled_tool_keeps_slot_until_thread_finishes(self):
        import http_server
        pool = http_server._Pool(2)
        release = threading.Event()
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        def slow():
            loop.call_soon_threadsafe(started.set)
            release.wait(3)
        try:
            with patch.object(http_server, "MAX_PER_OWNER", 1):
                task = asyncio.create_task(pool.run("alice", slow))
                await asyncio.wait_for(started.wait(), 1)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                with self.assertRaises(OSError):
                    await pool.run("alice", int)
                self.assertEqual(await pool.run("bob", int), 0)
                release.set()
                async with asyncio.timeout(1):
                    while pool.pending:
                        await asyncio.sleep(.01)
                self.assertEqual(await pool.run("alice", int), 0)
        finally:
            release.set()
            pool.executor.shutdown()

    async def test_gateway_failures_are_sanitized(self):
        import http_server
        token = self.keys["alice"]
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
        checks, tools = http_server._Pool(1), http_server._Pool(1)
        with patch.object(http_server, "_Pool", side_effect=[checks, tools]), patch.dict(
                os.environ, self.env | {"RATTLE_COMMAND": "not-used"}):
            app = http_server.create_app("testserver")
        events, replies = asyncio.Queue(), asyncio.Queue()
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://testserver", headers=headers) as client:
            tasks.create_task(app({"type": "lifespan"}, events.get, replies.put))
            await events.put({"type": "lifespan.startup"})
            self.assertEqual((await replies.get())["type"], "lifespan.startup.complete")
            async def call(args):
                msg = dict(jsonrpc="2.0", method="tools/call", id=1,
                           params=dict(name="rattle_doctor", arguments=args))
                reply = await client.post("/mcp", json=msg)
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(reply.headers["cache-control"], "no-store")
                self.assertFalse(token in reply.text)
                return reply.json()["result"]
            # Saturate the tool pool alone. Discovery must still authenticate.
            release = threading.Event()
            slow = tasks.create_task(tools.run("alice", release.wait, 5))
            try:
                while not tools.pending:
                    await asyncio.sleep(.01)
                with patch.object(http_server, "MAX_REQUESTS", 1):
                    bob = {"Authorization": "Bearer " + self.keys["bob"]}
                    listed = await client.post("/mcp", headers=bob, json=dict(
                        jsonrpc="2.0", method="tools/list", id=2))
                    self.assertEqual(listed.status_code, 200)
                    busy = await call({})
                    self.assertTrue(busy["isError"])
                    self.assertIn("Rattle busy", str(busy["content"]))
            finally:
                release.set()
                await slow
            good = b'{"v":1,"ok":true,"data":{"worker":"offline"}}'
            failures = (OSError("unavailable"), subprocess.TimeoutExpired("test", 30, output=token.encode()),
                        subprocess.CompletedProcess([], 1, good),
                        subprocess.CompletedProcess([], 0, token.encode()))
            for failure in failures * 3:
                with patch.object(subprocess, "run", side_effect=[failure]):
                    self.assertTrue((await call({}))["isError"])
            with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, good)) as run:
                self.assertFalse((await call({"op": "cancel", "key": "ignored"}))["isError"])
                self.assertEqual(run.call_count, 1)
                self.assertFalse((await call({}))["isError"])
                for invocation in run.call_args_list:
                    self.assertEqual(invocation.args[0], [str(HERE.parent / "rattlectl"), "--gateway"])
                    payload = json.loads(invocation.kwargs["input"])
                    self.assertTrue(payload == {"v": 1, "op": "doctor", "key": token})
            await events.put({"type": "lifespan.shutdown"})
            self.assertEqual((await replies.get())["type"], "lifespan.shutdown.complete")
