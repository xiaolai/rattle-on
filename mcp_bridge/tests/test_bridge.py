import asyncio
from threading import Barrier
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import unittest
from unittest.mock import patch

import bridge

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))


class StartupTests(unittest.TestCase):
    def test_fresh_import_resolves_settings(self):
        subprocess.run(
            [sys.executable, "-c", """
import warnings
from pydantic_settings.exceptions import IncompleteFieldDefinitionWarning
warnings.simplefilter("error", IncompleteFieldDefinitionWarning)
import bridge
"""],
            cwd=Path(__file__).resolve().parents[1], check=True, timeout=15,
        )


@patch.dict(os.environ, {}, clear=True)
class BridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.run_cli = patch("bridge.subprocess.run").start()
        self.addCleanup(patch.stopall)
        self.run_cli.return_value = subprocess.CompletedProcess([], 0, b'{"v":1,"ok":true,"data":{}}')

    async def test_operations(self):
        for op in "doctor version upstream_status capabilities targets jobs predesign verify audit proof_delta status result cancel".split():
            args = {}
            if op in ("predesign", "verify", "audit"):
                args["target"] = "design"
                if op != "predesign":
                    args.update(design="id", adapter="go")
            elif op == "proof_delta":
                args.update(target="design", base_design="base", head_design="head")
            elif op in ("status", "result", "cancel"):
                args["id"] = "id"
            await getattr(bridge, op)(**args)
            call = self.run_cli.call_args
            self.assertEqual(call.args[0], ["rattlectl"])
            self.assertEqual(json.loads(call.kwargs["input"]), {"v": 1, "op": op, **args})

    async def test_rotation(self):
        os.environ.update(RATTLE_KEY_FILE="placeholder", RATTLE_SSH="user@example.test")
        samples = [secrets.token_urlsafe(32) for _ in range(2)]
        with patch("bridge.Path.read_text", side_effect=[s + "\n" for s in samples]):
            for sample in samples:
                await bridge.jobs()
                call = self.run_cli.call_args
                self.assertEqual(call.args[0][-3:], ["user@example.test", "rattlectl", "--gateway"])
                self.assertNotIn(sample, str(call.args))
                self.assertEqual(json.loads(call.kwargs["input"])["key"], sample)

    async def test_reject_destinations(self):
        for dest in ["", "-v", "a b", "a;echo"]:
            os.environ["RATTLE_SSH"] = dest
            with self.assertRaises(ValueError):
                await bridge.doctor()
        self.run_cli.assert_not_called()

    async def test_invalid_keys_never_launch(self):
        os.environ["RATTLE_KEY_FILE"] = "placeholder"
        token = secrets.token_urlsafe(32)
        for key in ("", " ", "short", token + "\nx", token + "\n\n", token + "x"):
            with patch("bridge.Path.read_text", return_value=key):
                with self.assertRaisesRegex(RuntimeError, "key format"):
                    await bridge.doctor()
        self.run_cli.assert_not_called()

    async def test_fail_closed(self):
        os.environ.update(RATTLE_KEY_FILE="placeholder", RATTLE_SSH="example.test")
        token = secrets.token_urlsafe(32)
        success = b'{"v":1,"ok":true,"data":{}}'
        echo = json.dumps({"v": 1, "ok": True, "data": ["prefix" + token]}).encode()
        with patch("bridge.Path.read_text", return_value=token):
            for code, output, message in [
                (1, success, "exited unsuccessfully"),
                (255, success, "SSH connection failed"),
                (0, b'{"v":1,"ok":true}', "Malformed"),
                (0, echo, "Malformed"),
                (0, b"sample", "Malformed"),
                (0, b'{"v":2,"ok":true,"data":{}}', "Malformed"),
                (1, b'{"v":1,"ok":false,"error":"sample"}', "rejected"),
            ]:
                self.run_cli.return_value = subprocess.CompletedProcess([], code, output)
                with self.assertRaisesRegex(RuntimeError, message) as ctx:
                    await bridge.doctor()
                self.assertNotIn(token, str(ctx.exception))
                self.assertNotIn("sample", str(ctx.exception))
            self.run_cli.side_effect = subprocess.TimeoutExpired(token, 30)
            with self.assertRaisesRegex(RuntimeError, "timeout") as ctx:
                await bridge.doctor()
            self.assertNotIn(token, str(ctx.exception))

    async def test_sdk_overlapping_requests(self):
        barrier = Barrier(2, timeout=3)

        def slow_cli(*args, **kwargs):
            barrier.wait()
            return self.run_cli.return_value

        self.run_cli.side_effect = slow_cli
        replies = await asyncio.gather(
            bridge.mcp.call_tool("rattle_doctor", {}),
            bridge.mcp.call_tool("rattle_status", {"id": "demo"}),
        )
        for _, structured in replies:
            self.assertEqual(structured, {"v": 1, "ok": True, "data": {}})
        schemas = {tool.name: tool for tool in await bridge.mcp.list_tools()}
        self.assertTrue(all(t.outputSchema for t in schemas.values()))
        self.assertEqual(schemas["rattle_status"].inputSchema["required"], ["id"])
        self.assertEqual(schemas["rattle_proof_delta"].inputSchema["required"], ["target", "base_design", "head_design"])
        self.assertTrue(schemas["rattle_proof_delta"].annotations.readOnlyHint)

    async def test_proof_delta_preserves_duplicate_and_order_diagnostics(self):
        payload = {
            "v": 1,
            "ok": True,
            "data": {
                "target": "admission",
                "vectors_changed": True,
                "added_count": 0,
                "removed_count": 0,
                "changed_count": 0,
                "duplicates_detected": True,
                "base_duplicate_count": 0,
                "head_duplicate_count": 1,
                "duplicate_conflicts_detected": False,
                "order_changed": False,
                "object_key_order_changed": False,
                "warnings": ["duplicate input rows detected"],
            },
        }
        self.run_cli.return_value = subprocess.CompletedProcess([], 0, json.dumps(payload).encode())
        _, structured = await bridge.mcp.call_tool(
            "rattle_proof_delta",
            {"target": "admission", "base_design": "base", "head_design": "head"},
        )
        self.assertEqual(structured, payload)
        self.assertTrue(structured["data"]["duplicates_detected"])
        self.assertEqual(structured["data"]["head_duplicate_count"], 1)


class HTTPSProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_endpoint_never_sends_auth(self):
        import smoke_http
        with patch.object(smoke_http.httpx, "AsyncClient") as client:
            for key in ("", "bad", "A"*43 + "\nA", " "*43, "A"*42+"B", None):
                with self.subTest(length=len(key or "")), self.assertRaises(ValueError):
                    await smoke_http.check("https://example.org/mcp", key)
            for url in ("https://example.org:/mcp", "https://:pwd@example.org/mcp",
                        "https://example .org/mcp", "http://example.org/mcp", "https://user@example.org/mcp",
                        "https://example.org/v1", "https://example.org/mcp?probe=1",
                        "https://example.org/mcp#token", "https:///mcp", "https://example.org:99999/mcp",
                        "https://example.org/mcp?", "https://example.org/mcp#", "https://example.org:0/mcp"):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    await smoke_http.check(url, secrets.token_urlsafe(32))
            client.assert_not_called()

    async def test_incomplete_inventory_or_unhealthy_worker(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        import smoke_http
        session = AsyncMock()
        from mcp.types import ListToolsResult
        session.list_tools.return_value = ListToolsResult(tools=[])
        with self.assertRaisesRegex(RuntimeError, "inventory"):
            await smoke_http.inspect_tools(session)
        session.call_tool.assert_not_called()
        tools = await bridge.mcp.list_tools()
        for replacement in ("rattle_doctor", "unexpected_tool"):
            broken = [t.model_copy(update={"name": replacement}) if t.name == "rattle_verify" else t
                      for t in tools]
            session.list_tools.return_value = ListToolsResult(tools=broken)
            with self.assertRaisesRegex(RuntimeError, "inventory"):
                await smoke_http.inspect_tools(session)
            session.call_tool.assert_not_called()
        session.list_tools.return_value = ListToolsResult(tools=tools, nextCursor="more")
        with self.assertRaisesRegex(RuntimeError, "paginated"):
            await smoke_http.inspect_tools(session)
        for schema in (None, {}, {"type": "string"}):
            broken = [t.model_copy(update={"outputSchema": schema}) if t.name == "rattle_verify" else t
                      for t in tools]
            session.list_tools.return_value = ListToolsResult(tools=broken)
            with self.assertRaisesRegex(RuntimeError, "schema"):
                await smoke_http.inspect_tools(session)
        session.call_tool.assert_not_called()
        session.list_tools.return_value = ListToolsResult(tools=tools)
        for error, worker in ((True, "running"), (False, "offline")):
            session.call_tool.return_value = SimpleNamespace(
                isError=error, structuredContent={"ok": True, "data": {"worker": worker}})
            with self.assertRaisesRegex(RuntimeError, "worker"):
                await smoke_http.inspect_tools(session)

        running = {"worker": "running"}
        session.call_tool.return_value = SimpleNamespace(
            isError=False, structuredContent={"ok": True, "data": running})
        await smoke_http.inspect_tools(session)
        for body in ([], None, {"ok": True, "data": None}, {"ok": True, "data": []},
                     {"data": running}, *({"ok": ok, "data": running} for ok in (False, 1, "true", None))):
            session.call_tool.return_value = SimpleNamespace(isError=False, structuredContent=body)
            with self.assertRaisesRegex(RuntimeError, "worker"):
                await smoke_http.inspect_tools(session)

    def test_failure_hides_credentials(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "key"
            secret = secrets.token_urlsafe(32)
            key.write_text(secret)
            result = subprocess.run([sys.executable, "-B", "../scripts/smoke_http.py"], cwd=Path(__file__).resolve().parents[1],
                                    env=dict(os.environ, RATTLE_URL=f"https://{secret}@example.org/mcp",
                                             RATTLE_KEY_FILE=str(key), SSL_CERT_FILE=""),
                                    capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(secret, result.stdout + result.stderr)
            self.assertIn("MCP check failed", result.stderr)

    async def test_live_tls_failures_never_follow_redirects(self):
        proxies = {"HTTPS_PROXY": "http://127.0.0.1:1", "ALL_PROXY": "http://127.0.0.1:1",
                   "NO_PROXY": "", "no_proxy": ""}
        self.enterContext(patch.dict(os.environ, proxies))
        import ssl
        import tempfile
        import smoke_http
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pem, private = root / "tls.pem", root / "tls.key"
            cfg = root / "openssl.cnf"
            cfg.write_text("[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n"
                           "[dn]\nCN=test.invalid\n[v3]\nsubjectAltName=IP:127.0.0.1\n")
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-days", "1", "-config", cfg, "-keyout", private, "-out", pem],
                           check=True, stderr=subprocess.PIPE)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(pem, private)
            ctx = ssl.create_default_context(cafile=str(pem))
            paths, authenticated, methods = [], [], []
            results = {
                "initialize": dict(protocolVersion="2025-11-25", capabilities={"tools": {}},
                                   serverInfo=dict(name="fixture", version="1")),
                "tools/list": dict(tools=[t.model_dump(mode="json", by_alias=True, exclude_none=True)
                                          for t in await bridge.mcp.list_tools()]),
                "tools/call": dict(content=[], structuredContent={"v": 1, "ok": True, "data": {"worker": "running"}}),
            }

            async def handler(reader, writer):
                try:
                    raw = await reader.readuntil(b"\r\n\r\n")
                    paths.append(raw.split(b" ")[1])
                    headers = [line.split(b":", 1) for line in raw.splitlines() if b":" in line]
                    auth = [v.strip() for k, v in headers if k.lower() == b"authorization"]
                    authenticated.append(auth == [("Bearer " + secret).encode()])
                    if code == 200 and authenticated[-1]:
                        length = next(int(v) for k, v in headers if k.lower() == b"content-length")
                        msg = json.loads(await reader.readexactly(length))
                        method = msg["method"]
                        methods.append((method, msg.get("params", {}).get("name")))
                        if method == "notifications/initialized":
                            body, status = b"", "202 Accepted"
                        else:
                            body = json.dumps(dict(jsonrpc="2.0", id=msg["id"], result=results[method])).encode()
                            status = "200 OK"
                        writer.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                                     f"Connection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                        await writer.drain()
                    elif code == 408:
                        await reader.read()
                    else:
                        writer.write(f"HTTP/1.1 {code} Error\r\nLocation: /other\r\n"
                                     "Connection: close\r\nContent-Length: 0\r\n\r\n".encode())
                        await writer.drain()
                finally:
                    writer.close()
            async with await asyncio.start_server(handler, "127.0.0.1", 0, ssl=server) as listener:
                url = f"https://127.0.0.1:{listener.sockets[0].getsockname()[1]}/mcp"
                secret = secrets.token_urlsafe(32)
                for code in (301, 302, 307, 308, 401, 403, 503):
                    paths.clear()
                    async with asyncio.timeout(5) as watchdog:
                        with self.subTest(code=code), self.assertRaises(Exception) as failure:
                            await smoke_http.check(url, secret, ctx)
                        self.assertNotIsInstance(failure.exception, TimeoutError)
                    self.assertFalse(watchdog.expired())
                    self.assertEqual(paths, [b"/mcp"])
                code = 408
                paths.clear()
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(smoke_http.check(url, secret, ctx), 1.5)
                self.assertEqual(paths, [b"/mcp"])
                paths.clear()
                for endpoint, trust in ((url, None), (url.replace("127.0.0.1", "localhost"), ctx)):
                    with self.subTest(endpoint=endpoint), self.assertRaises(Exception) as caught:
                        await asyncio.wait_for(smoke_http.check(endpoint, secret, trust), 3)
                    self.assertIn("CERTIFICATE_VERIFY_FAILED", repr(caught.exception))
                    self.assertEqual(paths, [])
                code = 401
                repo = Path(__file__).resolve().parents[2]
                canonical = repo / "scripts/smoke_http.py"
                legacy = repo / "mcp_bridge/smoke_http.py"
                self.assertEqual(legacy.resolve(strict=True), canonical)
                for code, present, script in ((401, False, canonical), (401, True, canonical), (401, True, legacy),
                                              (200, True, canonical), (200, True, legacy)):
                    methods.clear()
                    authenticated.clear()
                    paths.clear()
                    keyfile = root / "key"
                    if present:
                        keyfile.write_text(secret)
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable, "-B", script, cwd=root,
                        env=dict(os.environ, RATTLE_URL=url, RATTLE_KEY_FILE=str(keyfile), SSL_CERT_FILE=str(pem)),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    out, _ = await asyncio.wait_for(proc.communicate(), 10)
                    self.assertNotIn(secret.encode(), out)
                    self.assertTrue(all(authenticated))
                    if code == 200:
                        self.assertEqual(proc.returncode, 0, out)
                        self.assertIn(b"13 tools, doctor OK", out)
                        self.assertEqual(paths, [b"/mcp"] * 4)
                        self.assertEqual(methods, [("initialize", None), ("notifications/initialized", None),
                                                   ("tools/list", None), ("tools/call", "rattle_doctor")])
                        continue
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(b"MCP check failed", out)
                    self.assertEqual(paths, [b"/mcp"] if present else [])


class StdioProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_revision_tools(self):
        import tempfile
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as state:
            env = dict(PATH=str(repo) + os.pathsep + os.environ["PATH"], RATTLE_STATE=state)
            server = StdioServerParameters(command=sys.executable, args=["-B", str(repo / "mcp_bridge/bridge.py")],
                                          env=env)
            async with stdio_client(server) as pipes, ClientSession(*pipes) as client:
                await client.initialize()
                tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                for name in ("rattle_version", "rattle_upstream_status"):
                    self.assertTrue(tools[name].annotations.readOnlyHint)
                    self.assertEqual(tools[name].inputSchema["properties"], {})
                    result = await client.call_tool(name, {})
                    self.assertFalse(result.isError)
                    data = result.structuredContent["data"]
                    self.assertIn("pinned_sha", data)
                    if name == "rattle_version":
                        self.assertIn("installed_sha", data)
                    else:
                        self.assertEqual(data["state"], "never_checked")

    async def test_duplicate_tool_rejected_before_doctor(self):
        from unittest.mock import AsyncMock, MagicMock
        import smoke_stdio
        tools = await bridge.mcp.list_tools()
        client = AsyncMock()
        from mcp.types import ListToolsResult
        client.list_tools.return_value = ListToolsResult(tools=[*tools, tools[0]])
        with patch.object(smoke_stdio, "stdio_client", return_value=MagicMock()) as transport, \
                patch.object(smoke_stdio, "ClientSession", return_value=MagicMock()) as session:
            transport.return_value.__aenter__.return_value = (None, None)
            session.return_value.__aenter__.return_value = client
            with self.assertRaisesRegex(RuntimeError, "tool count"):
                await smoke_stdio.smoke()
            for replacement in ("rattle_doctor", "unexpected_tool"):
                broken = [t.model_copy(update={"name": replacement}) if t.name == "rattle_verify" else t
                          for t in tools]
                client.list_tools.return_value = ListToolsResult(tools=broken)
                with self.assertRaisesRegex(RuntimeError, "tool mismatch"):
                    await smoke_stdio.smoke()
                client.call_tool.assert_not_called()
            client.list_tools.return_value = ListToolsResult(tools=tools, nextCursor="more")
            with self.assertRaisesRegex(RuntimeError, "paginated"):
                await smoke_stdio.smoke()
            broken = [t.model_copy(update={"outputSchema": None}) if t.name == "rattle_verify" else t
                      for t in tools]
            client.list_tools.return_value = ListToolsResult(tools=broken)
            with self.assertRaisesRegex(RuntimeError, "schema"):
                await smoke_stdio.smoke()
        client.call_tool.assert_not_called()

    def test_stdio_entrypoints_from_unrelated_directory(self):
        import tempfile
        repo = Path(__file__).resolve().parents[2]
        canonical = repo / "scripts/smoke_stdio.py"
        legacy = repo / "mcp_bridge/smoke.py"
        self.assertEqual(legacy.resolve(strict=True), canonical)
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "rattlectl"
            for worker in ("running", "offline"):
                response = json.dumps({"v": 1, "ok": True, "data": {"worker": worker}})
                calls = Path(tmp) / "calls"
                cli.write_text(f"#!{sys.executable}\n" + """
import json, sys
with open("calls", "a") as log:
    print(json.dumps([sys.argv[1:], json.load(sys.stdin)]), file=log)
""" + f"print({response!r})\n")
                cli.chmod(0o700)
                for script in (canonical, legacy):
                    with self.subTest(script=script, worker=worker):
                        calls.write_text("")
                        proc = subprocess.run([sys.executable, "-B", script], cwd=tmp,
                                              env={"PATH": tmp + os.pathsep + os.defpath},
                                              capture_output=True, text=True, timeout=20)
                        self.assertEqual([json.loads(line) for line in calls.read_text().splitlines()],
                                         [[[], {"v": 1, "op": "doctor"}]])
                        if worker == "running":
                            self.assertEqual(proc.returncode, 0, proc.stderr)
                            self.assertIn("13 tools, doctor OK", proc.stdout)
                        else:
                            self.assertNotEqual(proc.returncode, 0)
                            self.assertIn("worker not running", proc.stderr)

    def test_stdio_delegation_never_falls_back_to_operator(self):
        import tempfile
        from itertools import product
        repo = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key, calls = root / "key", root / "calls"
            local = dict(PATH=tmp + os.pathsep + os.defpath, RATTLE_KEY_FILE=str(key))
            for tool in ("ssh", "rattlectl"):
                cli = root / tool
                cli.write_text(f"#!{sys.executable}\n" + """
import json, sys
from pathlib import Path
root = Path(__file__).parent
with (root / "calls").open("a") as f:
    print(Path(sys.argv[0]).name, file=f)
expected = ["--gateway"]
if Path(sys.argv[0]).name == "ssh":
    expected = ["-T", "-oBatchMode=yes", "-oConnectTimeout=8", "-oStrictHostKeyChecking=yes",
                "--", "test.invalid", "rattlectl", *expected]
if sys.argv[1:] != expected:
    sys.exit(1)
if json.load(sys.stdin) != {"v": 1, "op": "doctor", "key": (root / "key").read_text().strip()}:
    sys.exit(2)
print(json.dumps({"v": 1, "ok": True, "data": {"worker": "running"}}))
""")
                cli.chmod(0o700)
            scripts = (repo / "scripts/smoke_stdio.py", repo / "mcp_bridge/smoke.py")
            for script, tool, case in product(scripts, ("rattlectl", "ssh"), ("missing", "empty", "valid")):
                with self.subTest(script=script, tool=tool, case=case):
                    env = dict(local, RATTLE_SSH="test.invalid") if tool == "ssh" else local
                    present = case == "valid"
                    if case == "empty":
                        env = dict(env, RATTLE_KEY_FILE="")
                    calls.write_text("")
                    key.unlink(missing_ok=True)
                    secret = secrets.token_urlsafe(32)
                    if present:
                        key.write_text(secret)
                    proc = subprocess.run([sys.executable, "-B", script], cwd=tmp, env=env,
                                          capture_output=True, text=True, timeout=20)
                    self.assertNotIn(secret, proc.stdout + proc.stderr)
                    self.assertEqual(calls.read_text().splitlines(), [tool] if present else [])
                    self.assertEqual(proc.returncode == 0, present, proc.stderr)
                    if not present:
                        self.assertIn("doctor call failed", proc.stderr)

            for script, destination in product(scripts, ("", "invalid destination")):
                with self.subTest(script=script, destination=destination):
                    key.write_text(secrets.token_urlsafe(32))
                    calls.write_text("")
                    proc = subprocess.run([sys.executable, "-B", script], cwd=tmp,
                                          env=dict(local, RATTLE_SSH=destination),
                                          capture_output=True, text=True, timeout=20)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(calls.read_text(), "")
                    self.assertIn("doctor call failed", proc.stderr)
