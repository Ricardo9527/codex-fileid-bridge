import asyncio
import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bridge


class LifecycleTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.remote_cancelled = asyncio.Event()
        self.upload_started = asyncio.Event()
        self.upload_cancelled = asyncio.Event()
        self.remote_closed = asyncio.Event()
        self.events = []
        self.upload_calls = 0

        async def upstream(request):
            mode = request.query.get('mode')
            if request.headers.get('Upgrade', '').lower() == 'websocket':
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                await self.upload_started.wait()
                if mode == 'abort':
                    request.transport.abort()
                else:
                    await ws.close(code=1001, message=b'upstream retiring')
                self.remote_closed.set()
                return ws
            try:
                if mode == 'headers':
                    await asyncio.Event().wait()
                response = web.StreamResponse(status=400 if mode == 'error_body' else 200,
                    headers={'Content-Type': 'text/event-stream'})
                await response.prepare(request)
                if mode in ('first_byte', 'error_body'):
                    await asyncio.Event().wait()
                if mode == 'idle':
                    await response.write(b'data: first\n\n')
                    await asyncio.Event().wait()
                for _ in range(8):
                    await response.write(b'data: alive\n\n')
                    await asyncio.sleep(.04)
                return response
            finally:
                self.remote_cancelled.set()

        async def upload(*args):
            self.upload_calls += 1
            self.upload_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.upload_cancelled.set()

        self.b.upload = upload
        app = web.Application(handler_args={'handler_cancellation': True})
        app.router.add_route('*', '/{path:.*}', upstream)
        self.remote = TestServer(app)
        await self.remote.start_server()
        self.patches = [patch.object(bridge, 'ROOT', str(self.remote.make_url('')).rstrip('/')),
                        patch.object(bridge, 'HTTP_HEADER_TIMEOUT', .15),
                        patch.object(bridge, 'HTTP_READ_IDLE_TIMEOUT', .15),
                        patch.object(bridge, 'emit', side_effect=lambda e, **kw: self.events.append((e, kw)))]
        for p in self.patches:
            p.start()
        with patch.object(bridge, 'Bridge', return_value=self.b):
            proxy = bridge.make_app(Path(self.temp.name), None)
        self.client = TestClient(TestServer(proxy))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.remote.close()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    async def test_stalled_headers_return_504_and_release_upstream(self):
        async with asyncio.timeout(2):
            response = await self.client.get(bridge.PREFIX + '/responses?mode=headers')
            self.assertEqual(response.status, 504)
            self.assertIn('response headers', (await response.json())['error']['message'])
            await self.remote_cancelled.wait()
        self.assertEqual(len(self.b.session.connector._acquired), 0)

    async def test_stalled_error_body_returns_504(self):
        async with asyncio.timeout(2):
            response = await self.client.get(bridge.PREFIX + '/responses?mode=error_body')
            self.assertEqual(response.status, 504)
            self.assertIn('error response body', (await response.json())['error']['message'])
            await self.remote_cancelled.wait()

    async def check_stream_timeout(self, mode, stage):
        async with asyncio.timeout(2):
            response = await self.client.get(bridge.PREFIX + '/responses?mode=' + mode)
            self.assertEqual(response.status, 200)
            with self.assertRaises(aiohttp.ClientPayloadError):
                await response.read()
            await self.remote_cancelled.wait()
        self.assertIn(('upstream_http_timeout', {'stage': stage}), self.events)
        self.assertEqual(len(self.b.session.connector._acquired), 0)

    async def test_first_byte_stall_terminates_stream(self):
        await self.check_stream_timeout('first_byte', 'first body byte')

    async def test_midstream_stall_terminates_without_second_response(self):
        await self.check_stream_timeout('idle', 'body idle')

    async def test_active_stream_can_exceed_header_and_idle_budget(self):
        response = await self.client.get(bridge.PREFIX + '/responses?mode=active')
        self.assertEqual(await response.read(), b'data: alive\n\n' * 8)
        self.assertFalse(any(e == 'upstream_http_timeout' for e, _ in self.events))

    async def check_upstream_close_during_upload(self, mode):
        self.b.db.execute('INSERT INTO files VALUES (?,?,?,?)', ('account', 'existing', 'file_kept', 0))
        self.b.db.commit()
        async with asyncio.timeout(2):
            ws = await self.client.ws_connect(bridge.PREFIX + '/responses?mode=' + mode,
                headers={'Authorization': 'Bearer fixture', 'ChatGPT-Account-Id': 'fixture'})
            await ws.send_json({'input': [{'type': 'input_image',
                'image_url': 'data:image/png;base64,' + base64.b64encode(b'fixture').decode()}]})
            message = await ws.receive()
            self.assertEqual(message.type, aiohttp.WSMsgType.CLOSE)
            self.assertEqual(message.data, 1001 if mode == 'close' else 1011)
            await self.upload_cancelled.wait()
            await self.remote_closed.wait()
            await ws.close()
            while self.b.websocket_slots_used:
                await asyncio.sleep(.01)
        self.assertEqual(self.upload_calls, 1)
        self.assertEqual(self.b.db.execute('SELECT file_id FROM files').fetchall(), [('file_kept',)])
        self.assertEqual(len(self.b.websocket_session.connector._acquired), 0)

    async def test_upstream_close_cancels_upload_and_preserves_completed_cache(self):
        await self.check_upstream_close_during_upload('close')

    async def test_upstream_abort_cancels_upload(self):
        await self.check_upstream_close_during_upload('abort')


if __name__ == '__main__':
    unittest.main()
