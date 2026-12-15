"""Loopback-only regression: unlimited WebSocket and HTTP pools stay independent."""
import asyncio
import base64
import io
import json
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bridge


class PoolIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.diagnostics = bridge.ConnectionDiagnostics(Path(self.temp.name) / "trace.jsonl")
        self.remote_live = set()
        self.http_started = 0
        self.http_ready = asyncio.Event()
        self.http_release = asyncio.Event()
        self.handshake_started = asyncio.Event()
        self.handshake_cancelled = asyncio.Event()

        async def responses(request):
            if request.headers.get("X-Fixture") == "reject":
                return web.Response(status=401, headers={"WWW-Authenticate": "Bearer"})
            if request.headers.get("X-Fixture") == "hang":
                self.handshake_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    self.handshake_cancelled.set()
            ws = web.WebSocketResponse(compress=True)
            await ws.prepare(request)
            self.remote_live.add(ws)
            try:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        if data.get("fixture") == "error":
                            await ws.send_str("invalid JSON")
                        else:
                            await ws.send_json(data)
            finally:
                self.remote_live.discard(ws)
            return ws

        remote = web.Application(handler_args={"handler_cancellation": True})
        async def models(request):
            if request.headers.get("X-Fixture") == "hold":
                self.http_started += 1
                if self.http_started == 70:
                    self.http_ready.set()
                await self.http_release.wait()
            return web.json_response({"models": ["fixture"]})
        async def echo_http(request):
            return web.json_response(await request.json())
        remote.router.add_get(bridge.PREFIX + "/responses", responses)
        remote.router.add_post(bridge.PREFIX + "/responses", echo_http)
        remote.router.add_get(bridge.PREFIX + "/models", models)
        self.remote = TestServer(remote)
        await self.remote.start_server()
        self.root_patch = patch.object(bridge, "ROOT", str(self.remote.make_url("")).rstrip("/"))
        self.root_patch.start()
        with patch.object(bridge, "Bridge", return_value=self.b):
            app = bridge.make_app(Path(self.temp.name), None, diagnostics=self.diagnostics)
        self.client = TestClient(TestServer(app), connector=aiohttp.TCPConnector(limit=0))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.remote.close()
        self.root_patch.stop()
        self.diagnostics.handler.close()
        self.temp.cleanup()

    async def wait_released(self, expected=0):
        async with asyncio.timeout(4):
            while self.b.websocket_slots_used != expected or len(self.remote_live) != expected:
                await asyncio.sleep(.01)
        self.assertEqual(len(self.b.websocket_session.connector._acquired), expected)
        self.assertFalse(self.b.websocket_session.connector._waiters)

    async def test_over_256_live_sockets_http_and_file_ids_work_without_capacity_rejection(self):
        # Exercise the actual sockets and saturation path, not a mocked counter.
        headers = {"Authorization": "Bearer synthetic", "ChatGPT-Account-Id": "fixture-account"}
        # Avoid overflowing the OS accept backlog when opening both ends of
        # 270 loopback tunnels. All 270 must still be live before testing.
        sockets = []
        try:
            for _ in range(9):
                sockets.extend(await asyncio.gather(*(
                    self.client.ws_connect(bridge.PREFIX + "/responses", compress=15, headers=headers)
                    for _ in range(30)
                )))
            self.assertIsNot(self.b.session.connector, self.b.websocket_session.connector)
            self.assertEqual(len(self.remote_live), 270)
            async with asyncio.timeout(2):
                response = await self.client.get(bridge.PREFIX + "/models")
                self.assertEqual(response.status, 200)
                self.assertEqual((await response.json())["models"], ["fixture"])
            self.assertEqual(self.b.websocket_slots_used, 270)
            self.assertFalse(self.b.websocket_session.connector._waiters)
            # Image uploads keep using the independent HTTP pool.
            # Synthetic upload avoids any cloud request or real image storage.
            self.b.upload = AsyncMock(return_value="file_fixture")
            image = {"input": [{"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(b"X" * 13_000_000).decode()}]}
            raw = json.dumps(image)
            self.assertGreater(len(raw.encode()), 16_777_216)
            # Exercise file ID replacement while 270 sockets remain live.
            for _ in range(2):
                await sockets[0].send_str(raw)
                forwarded = await sockets[0].receive_json()
                self.assertEqual(forwarded["input"][0]["file_id"], "file_fixture")
                self.assertNotIn("image_url", forwarded["input"][0])
            response = await self.client.post(bridge.PREFIX + "/responses", data=io.BytesIO(raw.encode()),
                                              headers={**headers, "Content-Type": "application/json"})
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["input"][0]["file_id"], "file_fixture")
            self.assertEqual(self.b.upload.await_count, 1)
            await asyncio.gather(*(ws.close() for ws in sockets[:20]))
            await self.wait_released(250)
            replacements = await asyncio.gather(*(self.client.ws_connect(bridge.PREFIX + "/responses") for _ in range(20)))
            sockets.extend(replacements)
            await replacements[0].send_json({"input": [], "fixture": "replacement"})
            self.assertEqual((await replacements[0].receive_json())["fixture"], "replacement")
        finally:
            await asyncio.gather(*(ws.close() for ws in sockets))
        await self.wait_released()

    async def test_http_over_64_requests_enter_without_connector_queue(self):
        self.assertEqual(self.b.session.connector.limit, 0)
        self.assertEqual(self.b.websocket_session.connector.limit, 0)
        async def fetch():
            async with self.client.get(bridge.PREFIX + "/models", headers={"X-Fixture": "hold"}) as response:
                return response.status
        tasks = [asyncio.create_task(fetch()) for _ in range(70)]
        try:
            await asyncio.wait_for(self.http_ready.wait(), 4)
            self.assertEqual(self.http_started, 70)
            self.assertFalse(self.b.session.connector._waiters)
        finally:
            self.http_release.set()
            statuses = await asyncio.gather(*tasks)
        self.assertEqual(statuses, [200] * 70)

    async def test_repeated_close_abort_error_and_rejected_handshake_release(self):
        for _ in range(12):
            ws = await self.client.ws_connect(bridge.PREFIX + "/responses", compress=15)
            await ws.send_json({"input": [], "fixture": "compressed"})
            self.assertEqual((await ws.receive_json())["fixture"], "compressed")
            await ws.close()
            ws = await self.client.ws_connect(bridge.PREFIX + "/responses")
            ws._response.connection.transport.abort()
            await ws.close()
            with self.assertRaises(aiohttp.WSServerHandshakeError) as failure:
                await self.client.ws_connect(bridge.PREFIX + "/responses", headers={"X-Fixture": "reject"})
            self.assertEqual(failure.exception.status, 401)
            ws = await self.client.ws_connect(bridge.PREFIX + "/responses")
            await ws.send_json({"fixture": "error"})
            self.assertIn("file_id_bridge_error", (await ws.receive()).data)
            await ws.close()
            await self.wait_released()
        health = await (await self.client.get("/health")).json()
        self.assertEqual(health["websocket_slots_used"], 0)
        self.assertEqual(health["websocket_connection_limit"], 0)

    async def test_handshake_disconnect_releases_admission_and_upstream_socket(self):
        reader, writer = await asyncio.open_connection(self.client.server.host, self.client.server.port)
        writer.write((f"GET {bridge.PREFIX}/responses HTTP/1.1\r\nHost: localhost\r\n"
                      "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                      "Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\nX-Fixture: hang\r\n\r\n").encode())
        await writer.drain()
        await asyncio.wait_for(self.handshake_started.wait(), 2)
        self.assertEqual(self.b.websocket_slots_used, 1)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(self.handshake_cancelled.wait(), 2)
        await self.wait_released()

    async def test_stalled_handshake_times_out_and_frees_slot(self):
        with patch.object(bridge, "CONNECT_TIMEOUT", .05):
            with self.assertRaises(aiohttp.WSServerHandshakeError) as failure:
                await self.client.ws_connect(bridge.PREFIX + "/responses", headers={"X-Fixture": "hang"})
        self.assertEqual(failure.exception.status, 504)
        await asyncio.wait_for(self.handshake_cancelled.wait(), 2)
        await self.wait_released()



@unittest.skipIf(sys.platform == 'win32', 'POSIX file descriptor limits')
class FileLimitTests(unittest.TestCase):
    def test_startup_removes_inherited_256_soft_limit_in_child(self):
        script = """
import os, resource, bridge
_, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
bridge.configure_file_limit()
assert resource.getrlimit(resource.RLIMIT_NOFILE) == (hard, hard)
fds = [os.open('/dev/null', os.O_RDONLY) for _ in range(320)]
assert max(fds) > 255
for fd in fds: os.close(fd)
"""
        subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).parent,
                       check=True, capture_output=True, text=True)


if __name__ == "__main__":
    unittest.main()
