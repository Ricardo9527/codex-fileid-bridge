import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bridge


class DisconnectCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = bridge.Bridge(Path(self.temp.name), None)
        with patch.object(bridge, "Bridge", return_value=self.service):
            self.app = bridge.make_app(Path(self.temp.name), None)
        self.headers = {"Authorization": "Bearer synthetic", "ChatGPT-Account-Id": "test-account"}

    async def asyncTearDown(self):
        self.service.db.close()
        self.temp.cleanup()

    async def open_upgrade(self, server):
        reader, writer = await asyncio.open_connection(server.host, server.port)
        writer.write((f"GET {bridge.PREFIX}/responses HTTP/1.1\r\nHost: localhost\r\n"
                      "Connection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\n"
                      "Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n\r\n").encode())
        await writer.drain()
        return reader, writer

    async def test_cancelled_queue_entries_never_connect_but_live_waiter_does(self):
        accepted = []
        async def upstream(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            accepted.append(ws)
            async for msg in ws:
                await ws.send_str(msg.data)
            return ws
        app = web.Application()
        app.router.add_get(bridge.PREFIX + "/responses", upstream)
        async with TestServer(app) as remote:
            with patch.object(bridge, "ROOT", str(remote.make_url("")).rstrip("/")):
                async with TestClient(TestServer(self.app)) as client:
                    connector = self.service.websocket_session.connector
                    connector._limit = 1  # Same production queue, smaller fixture.
                    holder = await client.ws_connect(bridge.PREFIX + "/responses")
                    writers = []
                    live = None
                    try:
                        for _ in range(7):
                            _, writer = await self.open_upgrade(client.server)
                            writers.append(writer)
                        live = asyncio.create_task(client.ws_connect(bridge.PREFIX + "/responses"))
                        async with asyncio.timeout(2):
                            while sum(len(q) for q in connector._waiters.values()) != 8:
                                await asyncio.sleep(.01)
                        for writer in writers:
                            writer.close()
                            await writer.wait_closed()
                        async with asyncio.timeout(2):
                            while sum(len(q) for q in connector._waiters.values()) != 1:
                                await asyncio.sleep(.01)
                        self.assertEqual(len(accepted), 1)
                        await holder.close()
                        ws = await asyncio.wait_for(live, 2)
                        await ws.send_json({"input": [], "fixture": "live"})
                        self.assertEqual((await ws.receive_json())["fixture"], "live")
                        await ws.close()
                        self.assertEqual(len(accepted), 2)
                    finally:
                        for writer in writers:
                            writer.close()
                        await holder.close()
                        if live is not None and not live.done():
                            live.cancel()
                            await asyncio.gather(live, return_exceptions=True)

    async def test_disconnect_cancels_handshake_already_waiting_on_upstream(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def upstream(request):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        app = web.Application(handler_args={"handler_cancellation": True})
        app.router.add_get(bridge.PREFIX + "/responses", upstream)
        async with TestServer(app) as remote:
            with patch.object(bridge, "ROOT", str(remote.make_url("")).rstrip("/")):
                async with TestServer(self.app) as server:
                    _, writer = await self.open_upgrade(server)
                    await asyncio.wait_for(started.wait(), 2)
                    writer.close()
                    await writer.wait_closed()
                    await asyncio.wait_for(cancelled.wait(), 2)
                    self.assertEqual(len(self.service.websocket_session.connector._acquired), 0)

    async def test_http_disconnect_cancels_upload_without_losing_existing_cache(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def upload(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.service.upload = upload
        self.service.db.execute("INSERT INTO files VALUES ('other','digest','file_keep',0)")
        self.service.db.commit()
        body = json.dumps({"input": [{"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(b"fixture").decode()}]}).encode()
        async with TestServer(self.app) as server:
            _, writer = await asyncio.open_connection(server.host, server.port)
            writer.write((f"POST {bridge.PREFIX}/responses HTTP/1.1\r\nHost: localhost\r\n"
                          f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                          "Authorization: Bearer synthetic\r\nChatGPT-Account-Id: test-account\r\n\r\n").encode() + body)
            await writer.drain()
            await asyncio.wait_for(started.wait(), 2)
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(cancelled.wait(), 2)
            self.assertEqual(self.service.db.execute("SELECT file_id FROM files").fetchall(), [("file_keep",)])

    async def test_websocket_disconnect_cancels_in_progress_upload(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        async def upload(*args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.service.upload = upload
        async def upstream(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                self.fail("Cancelled upload must not reach the model")
            return ws
        app = web.Application()
        app.router.add_get(bridge.PREFIX + "/responses", upstream)
        async with TestServer(app) as remote:
            with patch.object(bridge, "ROOT", str(remote.make_url("")).rstrip("/")):
                async with TestClient(TestServer(self.app)) as client:
                    ws = await client.ws_connect(bridge.PREFIX + "/responses", headers=self.headers)
                    await ws.send_json({"input": [{"type": "input_image", "image_url": "data:image/png;base64,Zml4dHVyZQ=="}]})
                    await asyncio.wait_for(started.wait(), 2)
                    ws._response.connection.transport.abort()
                    await asyncio.wait_for(cancelled.wait(), 2)
                    self.assertEqual(self.service.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
                    await ws.close()


if __name__ == "__main__":
    unittest.main()
