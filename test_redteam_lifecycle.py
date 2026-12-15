"""Isolated red-team probes: loopback only; no real accounts or endpoints."""
import asyncio
import base64
import json
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import bridge


class RedteamLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.upload_started, self.upload_cancelled = asyncio.Event(), asyncio.Event()
        self.upstream_closed = asyncio.Event()
        self.upload_release = asyncio.Event()
        self.remote_ws = None
        self.upstream_frames = []
        self.logs = []
        self.transport = None

        async def upload(*args):
            self.upload_started.set()
            try:
                await self.upload_release.wait()
                return 'file_fixture'
            finally:
                self.upload_cancelled.set()
        self.b.upload = upload

        async def upstream(request):
            if request.headers.get('Upgrade', '').lower() != 'websocket':
                response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
                try:
                    await response.prepare(request)
                    await response.write(b'data: first\n\n')
                    await asyncio.Event().wait()
                finally:
                    self.upstream_closed.set()
                return response
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.remote_ws = ws
            try:
                async for msg in ws:
                    self.upstream_frames.append(msg)
            finally:
                self.upstream_closed.set()
            return ws
        app = web.Application(handler_args={'handler_cancellation': True})
        app.router.add_route('*', '/{path:.*}', upstream)
        self.remote = TestServer(app)
        await self.remote.start_server()
        self.patches = [patch.object(bridge, 'ROOT', str(self.remote.make_url('')).rstrip('/')),
                        patch.object(bridge, 'emit', side_effect=lambda e, **kw: self.logs.append((e, kw)))]
        for p in self.patches:
            p.start()
        with patch.object(bridge, 'Bridge', return_value=self.b):
            app = bridge.make_app(Path(self.temp.name), None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        if self.transport is not None:
            self.transport.abort()
        await self.client.close()
        await self.remote.close()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    async def start_upload(self):
        self.ws = await self.client.ws_connect(bridge.PREFIX + '/responses',
            headers={'Authorization': 'Bearer fixture', 'ChatGPT-Account-Id': 'fixture'})
        self.transport = self.ws._response.connection.transport
        await self.ws.send_json({'input': [{'type': 'input_image',
            'image_url': 'data:image/png;base64,' + base64.b64encode(b'fixture').decode()}]})
        await asyncio.wait_for(self.upload_started.wait(), 1)

    async def test_graceful_client_close_cancels_image_upload_promptly(self):
        await self.start_upload()
        # A masked CLOSE frame with TCP kept alive for the CLOSE acknowledgment.
        await self.ws._writer.close(1000, b'user leaving')
        try:
            await asyncio.wait_for(self.upload_cancelled.wait(), .5)
        except TimeoutError:
            self.fail('Client CLOSE frame was ignored for 0.5 s while rewrite awaited upload; '
                      f'upload_cancelled={self.upload_cancelled.is_set()}, '
                      f'upstream_closed={self.upstream_closed.is_set()}, '
                      f'slots={self.b.websocket_slots_used}')
        await asyncio.wait_for(self.upstream_closed.wait(), .5)
        self.assertEqual(self.upstream_frames, [])

    async def test_client_close_during_upload_must_not_forward_late_model_request(self):
        await self.start_upload()
        await self.ws._writer.close(1000, b'user leaving')
        await asyncio.sleep(.03)
        self.upload_release.set()
        await asyncio.wait_for(self.upstream_closed.wait(), 1)
        self.assertEqual(self.upstream_frames, [],
                         'A new model request was forwarded after the client CLOSE frame')

    async def test_upstream_protocol_error_cancels_upload_before_client_close_ack(self):
        await self.start_upload()
        await self.remote_ws.send_str('not valid JSON')
        # Read the explicit error notification but do not acknowledge CLOSE yet.
        # Resource cancellation must not depend on the client close handshake.
        msg = await asyncio.wait_for(self.ws.receive(), 1)
        self.assertEqual(msg.type, aiohttp.WSMsgType.TEXT)
        self.assertIn('file_id_bridge_error', msg.data)
        try:
            await asyncio.wait_for(self.upload_cancelled.wait(), .5)
        except TimeoutError:
            self.fail('Upstream protocol error left upload running while waiting for downstream CLOSE ack')

    async def test_two_client_messages_keep_order_across_slow_upload(self):
        await self.start_upload()
        await self.ws.send_json({'type': 'response.create', 'marker': 'second'})
        await asyncio.sleep(.03)
        self.assertEqual(self.upstream_frames, [])
        self.upload_release.set()
        async with asyncio.timeout(1):
            while len(self.upstream_frames) < 2:
                await asyncio.sleep(.005)
        payloads = [json.loads(frame.data) for frame in self.upstream_frames]
        self.assertEqual(payloads, [
            {'input': [{'type': 'input_image', 'file_id': 'file_fixture'}]},
            {'type': 'response.create', 'marker': 'second'},
        ])
        await self.ws.close()
        await asyncio.wait_for(self.upstream_closed.wait(), 1)

    async def test_http_client_abort_during_body_releases_upstream(self):
        response = await self.client.get(bridge.PREFIX + '/responses')
        self.assertEqual(await response.content.readexactly(13), b'data: first\n\n')
        response.connection.transport.abort()
        await asyncio.wait_for(self.upstream_closed.wait(), .5)
        self.assertEqual(len(self.b.session.connector._acquired), 0)

    async def test_unicode_input_uses_compact_utf8_queue_budget(self):
        await self.start_upload()
        payload = {'type': 'response.create', 'marker': 'x' * 220 + '🙂'}
        text = json.dumps(payload, ensure_ascii=False)
        self.assertGreater(sys.getsizeof(text), 600)
        self.assertLess(sys.getsizeof(text.encode()), 400)
        with patch.object(bridge, 'LIMIT', 600):
            await self.ws.send_str(text)
            self.upload_release.set()
            async with asyncio.timeout(1):
                while len(self.upstream_frames) < 2:
                    await asyncio.sleep(.005)
        self.assertEqual(json.loads(self.upstream_frames[1].data), payload)
        await self.ws.close()

    async def test_queue_overflow_cancels_upload_and_reports_413(self):
        await self.start_upload()
        # Lower only the dynamic pending-input budget, after handshake, so
        # a small aggregate of individually valid frames exercises overflow.
        with patch.object(bridge, 'LIMIT', 600):
            await self.ws.send_json({'marker': 'x' * 450})
            msg = await asyncio.wait_for(self.ws.receive(), 1)
            self.assertEqual(msg.type, aiohttp.WSMsgType.TEXT)
            self.assertEqual(json.loads(msg.data)['status'], 413)
            await asyncio.wait_for(self.upload_cancelled.wait(), .5)
            await asyncio.wait_for(self.upstream_closed.wait(), .5)
            close = await asyncio.wait_for(self.ws.receive(), 1)
            self.assertEqual(close.type, aiohttp.WSMsgType.CLOSE)
            self.assertEqual(close.data, 1009)
            await self.ws.close()
        self.assertEqual(self.upstream_frames, [])

    async def test_client_close_cancels_pending_queue_as_well_as_active_upload(self):
        await self.start_upload()
        await self.ws.send_json({'marker': 'queued'})
        await self.ws._writer.close(1000, b'cancel all')
        await asyncio.wait_for(self.upload_cancelled.wait(), .5)
        self.upload_release.set()
        await asyncio.wait_for(self.upstream_closed.wait(), .5)
        self.assertEqual(self.upstream_frames, [])

    async def test_queue_budget_returns_after_each_processed_message(self):
        await self.start_upload()
        self.upload_release.set()
        async with asyncio.timeout(1):
            while len(self.upstream_frames) < 1:
                await asyncio.sleep(.005)
        with patch.object(bridge, 'LIMIT', 600):
            for count in range(2, 5):
                await self.ws.send_json({'marker': 'x' * 350, 'count': count})
                async with asyncio.timeout(1):
                    while len(self.upstream_frames) < count:
                        await asyncio.sleep(.005)
        self.assertEqual(len(self.upstream_frames), 4)
        await self.ws.close()

    async def test_tcp_abort_cancels_image_upload_promptly(self):
        await self.start_upload()
        self.transport.abort()
        await asyncio.wait_for(self.upload_cancelled.wait(), .5)
        await asyncio.wait_for(self.upstream_closed.wait(), .5)
        self.assertEqual(self.upstream_frames, [])


if __name__ == '__main__':
    unittest.main()
