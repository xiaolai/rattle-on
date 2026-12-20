"""Cancellation and saturation tests mixed into the HTTP fixture."""
import asyncio
import gc
import os
import threading
from unittest.mock import patch

import httpx
import http_server as http


class PoolCases:
    async def test_late_submission_after_shutdown(self):
        async def sdk(scope, receive, send):
            self.assertEqual(scope["type"], "lifespan")

        checks, tools = http._Pool(1), http._Pool(1)
        with patch.object(http, "_Pool", side_effect=[checks, tools]):
            app = self.app(sdk)
        await app({"type": "lifespan"}, None, None)
        reply = await self.exchange(app)
        self.assertEqual(reply["status"], 503)
        self.assertEqual(dict(reply["headers"])[b"cache-control"], b"no-store")
        with self.assertRaisesRegex(OSError, "^Server busy$"):
            await tools.run("alice", int)
        self.assertFalse(checks.pending or tools.pending)

    async def test_cumulative_deadline_and_partial_disconnect(self):
        app = self.app(None)
        chunk = dict(type="http.request", body=b"x", more_body=True)
        chunks = iter([chunk] * 8 + [dict(type="http.disconnect")])

        async def drip():
            await asyncio.sleep(.04)
            return next(chunks)

        async def partial():
            return next(chunks)

        with patch.object(http, "BODY_TIMEOUT", .15), patch.object(http, "MAX_PER_OWNER", 1):
            self.assertEqual((await self.exchange(app, receive=drip))["status"], 408)
            for _ in range(2):
                chunks = iter([chunk, dict(type="http.disconnect")])
                self.assertEqual(await self.exchange(app, receive=partial), {})

    async def test_immediate_completion_releases_capacity(self):
        pool = http._Pool(1)
        self.addCleanup(pool.executor.shutdown)
        loop = asyncio.get_running_loop()
        ok, error = loop.create_future(), loop.create_future()
        ok.set_result(42)
        error.set_exception(ValueError("denied"))
        with patch.object(loop, "run_in_executor", side_effect=[ok, error, ok]):
            self.assertEqual(await pool.run("alice", int), 42)
            with self.assertRaisesRegex(ValueError, "denied"):
                await pool.run("alice", int)
            self.assertEqual(await pool.run("alice", int), 42)
            self.assertFalse(pool.pending)

    def catch_late_errors(self):
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        errors = []
        loop.set_exception_handler(lambda _, context: errors.append(context))

        async def check():
            try:
                await asyncio.sleep(0)
                gc.collect()
                await asyncio.sleep(0)
                self.assertEqual(errors, [])
            finally:
                loop.set_exception_handler(previous)

        self.addAsyncCleanup(check)

    async def test_global_tool_saturation(self):
        pool = http._Pool(2)
        self.addCleanup(pool.executor.shutdown)
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def block(started):
            loop.call_soon_threadsafe(started.set)
            return release.wait(5)

        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            ready = [asyncio.Event(), asyncio.Event()]
            workers = [tasks.create_task(pool.run(owner, block, event))
                       for owner, event in zip(("alice", "bob"), ready)]
            try:
                await asyncio.gather(*(event.wait() for event in ready))
                self.assertEqual(pool.pending, {"alice": 1, "bob": 1})
                with patch.object(pool.executor, "submit", wraps=pool.executor.submit) as submit:
                    with self.assertRaisesRegex(OSError, "^Server busy$"):
                        await asyncio.wait_for(pool.run("carol", int), .5)
                    submit.assert_not_called()
            finally:
                release.set()
        self.assertTrue(all(task.result() for task in workers))
        self.assertFalse(pool.pending)
        self.assertEqual(await pool.run("carol", int, "42"), 42)

    async def test_grant_saturation_timeout_and_drain(self):
        self.catch_late_errors()
        release = threading.Event()
        checks, tools = http._Pool(4), http._Pool(32)

        def stall(*args):
            release.wait(5)
            raise OSError("late failure")

        with patch.object(http, "_Pool", side_effect=[checks, tools]):
            app = self.app(None)
        try:
            with patch.object(http.auth, "authenticate", side_effect=stall) as run, \
                    patch.object(http, "AUTH_TIMEOUT", .2):
                replies = await asyncio.gather(*(self.exchange(app) for _ in range(http.MAX_REQUESTS)))
                for reply in replies:
                    self.assertEqual(reply["status"], 503)
                    self.assertEqual(dict(reply["headers"])[b"retry-after"], b"1")
                self.assertEqual(checks.pending.total(), 4)
                release.set()
                async with asyncio.timeout(2):
                    while checks.pending:
                        await asyncio.sleep(.01)
                self.assertEqual(run.call_count, 4)
            self.assertEqual((await self.exchange(app, extra=((b"content-type", b"x"),)))["status"], 415)
        finally:
            release.set()
            checks.executor.shutdown()
            tools.executor.shutdown()

    async def test_cancelled_http_tool_isolation(self):
        self.catch_late_errors()
        checks, tools = http._Pool(4), http._Pool(2)
        with patch.object(http, "_Pool", side_effect=[checks, tools]), patch.dict(os.environ, self.env):
            app = http.create_app("example.test")
        events, replies = asyncio.Queue(), asyncio.Queue()
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()

        def stall(argv, key, *args, **kwargs):
            if key == self.keys["alice"]:
                loop.call_soon_threadsafe(started.set)
                release.wait(5)
                raise RuntimeError("late failure")
            return {"v": 1, "ok": True, "data": {"worker": "running"}}

        async with asyncio.timeout(8), asyncio.TaskGroup() as tasks, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://example.test") as client:
            tasks.create_task(app({"type": "lifespan"}, events.get, replies.put))
            await events.put({"type": "lifespan.startup"})
            self.assertEqual((await replies.get())["type"], "lifespan.startup.complete")

            async def call(owner):
                try:
                    reply = await client.post("/mcp", headers={
                        "Authorization": "Bearer " + self.keys[owner],
                        "Accept": "application/json, text/event-stream",
                    }, json=dict(jsonrpc="2.0", id=1, method="tools/call",
                                 params=dict(name="rattle_doctor", arguments={})))
                    self.assertEqual(reply.status_code, 200)
                    return reply.json()["result"]
                finally:
                    with self.assertRaises(LookupError):
                        http._bearer.get()

            with patch.object(http, "MAX_PER_OWNER", 1), patch.object(http.bridge, "run_cli", stall):
                try:
                    task = tasks.create_task(call("alice"))
                    await started.wait()
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    self.assertEqual(tools.pending["alice"], 1)
                    self.assertTrue((await call("another"))["isError"])
                    self.assertFalse((await call("bob"))["isError"])
                finally:
                    release.set()
                while tools.pending:
                    await asyncio.sleep(.01)
                self.assertFalse((await call("another"))["isError"])
            await events.put({"type": "lifespan.shutdown"})
            self.assertEqual((await replies.get())["type"], "lifespan.shutdown.complete")

    async def test_cancelled_pool_retrieves_late_error(self):
        # Isolate the pool from SDK tasks which can retain traceback references.
        self.catch_late_errors()
        pool = http._Pool(1)
        self.addCleanup(pool.executor.shutdown)
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()

        def fail_late():
            loop.call_soon_threadsafe(started.set)
            release.wait(5)
            raise RuntimeError("late failure")

        async with asyncio.timeout(3):
            task = asyncio.create_task(pool.run("alice", fail_late))
            try:
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertEqual(pool.pending["alice"], 1)
            finally:
                release.set()
            while pool.pending:
                await asyncio.sleep(.01)
