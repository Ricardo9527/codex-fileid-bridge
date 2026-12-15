"""Regression for aio-libs/aiohttp#13274: control frames before compressed data."""
import asyncio
import unittest

import aiohttp
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestServer


class WebSocketHeartbeatTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_accepts_compressed_response_after_pong(self):
        async def upstream(request):
            ws = web.WebSocketResponse(compress=True, autoping=False)
            await ws.prepare(request)
            ping = await ws.receive()
            self.assertEqual(ping.type, WSMsgType.PING)
            await ws.pong(ping.data)
            await ws.send_str("first compressed response")
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/", upstream)
        async with asyncio.timeout(3), TestServer(app) as server, aiohttp.ClientSession() as client:
            async with client.ws_connect(server.make_url("/"), compress=15, autoping=False) as ws:
                await ws.ping(b"heartbeat")
                self.assertEqual((await ws.receive()).type, WSMsgType.PONG)
                message = await ws.receive()
                self.assertEqual(message.type, WSMsgType.TEXT, str(message.data))
                self.assertEqual(message.data, "first compressed response")

    async def test_server_accepts_compressed_request_after_pong(self):
        received = asyncio.get_running_loop().create_future()

        async def downstream(request):
            ws = web.WebSocketResponse(compress=True, autoping=False)
            await ws.prepare(request)
            await ws.ping(b"heartbeat")
            self.assertEqual((await ws.receive()).type, WSMsgType.PONG)
            received.set_result(await ws.receive())
            await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/", downstream)
        async with asyncio.timeout(3), TestServer(app) as server, aiohttp.ClientSession() as client:
            async with client.ws_connect(server.make_url("/"), compress=15, autoping=False) as ws:
                ping = await ws.receive()
                self.assertEqual(ping.type, WSMsgType.PING)
                await ws.pong(ping.data)
                await ws.send_str("first compressed request")
                message = await received
                self.assertEqual(message.type, WSMsgType.TEXT, str(message.data))
                self.assertEqual(message.data, "first compressed request")


if __name__ == "__main__":
    unittest.main()
