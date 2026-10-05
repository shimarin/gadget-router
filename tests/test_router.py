import asyncio
import gzip
from pathlib import Path
import socket
import tempfile
import unittest

from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer
from yarl import URL

from gadget_router import create_app


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="gr-")
        self.directory = Path(self.temp.name)
        self.runners = []
        self.router = TestServer(create_app(self.directory))
        await self.router.start_server()
        self.client = ClientSession(auto_decompress=False)

    async def asyncTearDown(self):
        await self.client.close()
        await self.router.close()
        for runner in self.runners:
            await runner.cleanup()
        self.temp.cleanup()

    async def gadget(self, name, handler):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        self.runners.append(runner)
        path = self.directory / (name + ".sock")
        path.unlink(missing_ok=True)
        await web.UnixSite(runner, str(path)).start()
        return runner

    def url(self, path):
        return URL(str(self.router.make_url("/"))[:-1] + path, encoded=True)

    async def test_multiple_gadgets_methods_paths_headers_and_concurrency(self):
        async def echo(request):
            return web.json_response({
                "path": request.raw_path, "method": request.method,
                "body": (await request.read()).decode(),
                "prefix": request.headers["X-Forwarded-Prefix"],
                "conditional": request.headers.get("If-None-Match"),
                "hop": request.headers.get("X-Hop"),
            }, headers={"Cache-Control": "public", "ETag": '"x"'})
        await self.gadget("one", echo)
        await self.gadget("two-uuid", echo)

        async def check(name):
            async with self.client.post(self.url(f"/{name}/a%2Fb?q=%2F"), data="payload",
                                        headers={"If-None-Match": '"x"', "Connection": "X-Hop", "X-Hop": "remove"}) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("no-store", response.headers["Cache-Control"])
                self.assertNotIn("ETag", response.headers)
                data = await response.json()
                self.assertEqual(data, {"path": "/a%2Fb?q=%2F", "method": "POST", "body": "payload",
                                        "prefix": "/" + name, "conditional": None, "hop": None})
        await asyncio.gather(*(check(name) for name in ["one", "two-uuid"] * 5))

    async def test_missing_stale_socket_and_recovery(self):
        path = self.directory / "late.sock"
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(str(path))
        for name in ("missing", "late"):
            async with self.client.get(self.url(f"/{name}/")) as response:
                self.assertEqual(response.status, 503)
                text = await response.text()
                self.assertIn('name="gadget-router-error"', text)
                self.assertIn("sessionStorage", text)
                self.assertIn("Math.min(30", text)
        self.assertTrue(path.exists())

        async def ok(request):
            return web.Response(text="started")
        runner = await self.gadget("late", ok)
        async with self.client.get(self.url("/late/")) as response:
            self.assertEqual(await response.text(), "started")
        await runner.cleanup()
        await self.gadget("late", ok)
        async with self.client.get(self.url("/late/")) as response:
            self.assertEqual(response.status, 200)

    async def test_redirects_validation_and_upstream_errors(self):
        async def redirect(request):
            if request.path == "/fail":
                return web.Response(status=500, text="gadget error")
            raise web.HTTPFound(location="/destination?q=1")
        await self.gadget("one", redirect)
        for path, status, location in (("/one?q=1", 308, "/one/?q=1"),
                                       ("/one/", 302, "/one/destination?q=1")):
            async with self.client.get(self.url(path), allow_redirects=False) as response:
                self.assertEqual(response.status, status)
                self.assertEqual(response.headers["Location"], location)
        for path in ("/../", "/%2e%2e/", "/a%2Fb/", "/a..b/", "/" + "a" * 120 + "/"):
            async with self.client.get(self.url(path)) as response:
                self.assertEqual(response.status, 400, path)
        async with self.client.get(self.url("/one/fail")) as response:
            self.assertEqual(response.status, 500)
            self.assertEqual(await response.text(), "gadget error")

    async def test_compressed_response_and_head(self):
        payload = gzip.compress(b"hello" * 100)
        async def compressed(request):
            return web.Response(body=payload, headers={"Content-Encoding": "gzip"})
        await self.gadget("compressed", compressed)
        async with self.client.get(self.url("/compressed/")) as response:
            self.assertEqual(await response.read(), payload)
            self.assertEqual(response.headers["Content-Encoding"], "gzip")
        async with self.client.head(self.url("/compressed/")) as response:
            self.assertEqual(await response.read(), b"")
            self.assertEqual(int(response.headers["Content-Length"]), len(payload))

    async def test_streaming_without_waiting_for_end(self):
        first = asyncio.Event()
        finish = asyncio.Event()
        async def stream(request):
            response = web.StreamResponse()
            await response.prepare(request)
            await response.write(b"first")
            first.set()
            await finish.wait()
            await response.write(b"last")
            return response
        await self.gadget("stream", stream)
        async with self.client.get(self.url("/stream/")) as response:
            await asyncio.wait_for(first.wait(), 2)
            self.assertEqual(await asyncio.wait_for(response.content.readexactly(5), 2), b"first")
            finish.set()
            self.assertEqual(await response.read(), b"last")

    async def test_websocket_text_binary_subprotocol_and_close(self):
        async def websocket(request):
            self.assertEqual(request.path, "/ws")
            ws = web.WebSocketResponse(protocols=["gadget.v1"])
            await ws.prepare(request)
            await ws.send_str("welcome")
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    if message.data == "close":
                        await ws.close(code=1001)
                    else:
                        await ws.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await ws.send_bytes(message.data)
            return ws
        await self.gadget("ws", websocket)
        async with self.client.ws_connect(self.url("/ws/ws"), protocols=["gadget.v1"]) as ws:
            self.assertEqual(ws.protocol, "gadget.v1")
            self.assertEqual((await ws.receive(timeout=2)).data, "welcome")
            await ws.send_str("hello")
            self.assertEqual((await ws.receive(timeout=2)).data, "hello")
            await ws.send_bytes(b"\x00\xff")
            self.assertEqual((await ws.receive(timeout=2)).data, b"\x00\xff")
            await ws.send_str("close")
            self.assertEqual((await ws.receive(timeout=2)).type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 1001)

    async def test_service_index_lists_only_valid_sockets_including_stale(self):
        async with self.client.get(self.url("/")) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("サービスはありません", await response.text())
            self.assertIn("no-store", response.headers["Cache-Control"])

        async def ok(request):
            return web.Response(text="ok")
        await self.gadget("z-live", ok)
        for name in ("a-stale", "bad..name", "_invalid"):
            with socket.socket(socket.AF_UNIX) as dead:
                dead.bind(str(self.directory / (name + ".sock")))
        (self.directory / "regular.sock").touch()
        (self.directory / "directory.sock").mkdir()
        async with self.client.get(self.url("/?debug=1")) as response:
            self.assertEqual(response.status, 200)
            text = await response.text()
            self.assertIn('<a href="/a-stale/">a-stale</a>', text)
            self.assertIn('<a href="/z-live/">z-live</a>', text)
            self.assertLess(text.index("a-stale"), text.index("z-live"))
            for excluded in ("bad..name", "_invalid", "regular", "directory"):
                self.assertNotIn(excluded, text)
        async with self.client.head(self.url("/")) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), b"")

    async def test_debug_cors(self):
        async with self.client.options(self.url("/missing/")) as response:
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        debug = TestServer(create_app(self.directory, debug_cors=True))
        await debug.start_server()
        try:
            async with self.client.options(debug.make_url("/missing/"),
                                           headers={"Access-Control-Request-Headers": "X-Debug"}) as response:
                self.assertEqual(response.status, 204)
                self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
                self.assertEqual(response.headers["Access-Control-Allow-Headers"], "X-Debug")
        finally:
            await debug.close()
