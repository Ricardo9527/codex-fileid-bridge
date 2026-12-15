"""Fast-scale reproduction of Codex's data-message idle timeout during upload."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import bridge

class UploadActivity(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.started = asyncio.Event()
        self.finished = asyncio.Event()
        self.release = asyncio.Event()
        self.slow = True
        self.fail = False
        self.upstream_stalls = False
        self.requests = 0
        self.headers = {'Authorization': 'Bearer fixture', 'ChatGPT-Account-Id': 'fixture'}
        async def upload(*args):
            self.started.set()
            try:
                if self.slow:
                    await self.release.wait()
                if self.fail:
                    raise bridge.UploadError('图片上传失败（upload_bytes）：fixture connection reset', 502)
                return 'file_uploaded'
            finally:
                self.finished.set()
        self.b.upload = upload
        async def remote(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self.requests += 1
                    if self.upstream_stalls:
                        continue
                    await ws.send_json({'type': 'response.completed', 'response': {'id': 'resp_fixture'}})
            return ws
        upstream = web.Application(); upstream.router.add_get(bridge.PREFIX + '/responses', remote)
        self.remote = TestServer(upstream); await self.remote.start_server()
        self.patches = [patch.object(bridge, 'ROOT', str(self.remote.make_url('')).rstrip('/')),
                        patch.object(bridge, 'WS_HEARTBEAT_INTERVAL', .025, create=True)]
        for p in self.patches: p.start()
        self.b.session = aiohttp.ClientSession()
        self.b.websocket_session = aiohttp.ClientSession()
        local = web.Application(); local.router.add_get(bridge.PREFIX + '/responses', self.b.route)
        self.client = TestClient(TestServer(local)); await self.client.start_server()

    async def asyncTearDown(self):
        self.release.set()
        await self.client.close()
        await self.remote.close()
        await self.b.session.close()
        await self.b.websocket_session.close()
        self.b.db.close()
        for p in reversed(self.patches): p.stop()
        self.temp.cleanup()

    async def socket(self):
        ws = await self.client.ws_connect(bridge.PREFIX + '/responses', headers=self.headers)
        await ws.send_json({'input': [{'type': 'input_image', 'image_url':
            'data:image/png;base64,' + base64.b64encode(b'fixture').decode()}]})
        return ws

    async def test_slow_upload_exceeds_native_idle_budget_without_false_model_output(self):
        ws = await self.socket()
        deadline = asyncio.get_running_loop().call_later(.32, self.release.set)
        start = time.monotonic(); progress = []
        try:
            while True:
                # aiohttp autoping consumes Ping/Pong just like Codex's pump;
                # the idle timer is reset only by an application data message.
                event = await asyncio.wait_for(ws.receive_json(), .1)
                if event['type'] == 'response.completed': break
                self.assertEqual(event['type'], 'codex.file_upload.progress')
                self.assertEqual(event['completed_image_references'], 0)
                self.assertEqual(event['image_references_total'], 1)
                self.assertNotIn('response', event)
                progress.append(event)
            self.assertGreater(time.monotonic() - start, .3)
            self.assertGreaterEqual(len(progress), 2)
            self.assertEqual(self.requests, 1)
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.receive_json(), .1)
        finally:
            deadline.cancel(); await ws.close()

    async def test_cached_images_emit_no_upload_activity(self):
        self.slow = False
        ws = await self.socket()
        self.assertEqual((await ws.receive_json())['type'], 'response.completed')
        await ws.close()
        self.slow = True
        ws = await self.socket()
        self.assertEqual((await ws.receive_json())['type'], 'response.completed')
        await ws.close()

    async def test_upstream_stall_after_upload_is_not_kept_alive(self):
        self.slow = False; self.upstream_stalls = True
        ws = await self.socket()
        try:
            with self.assertRaises(TimeoutError):
                await asyncio.wait_for(ws.receive_json(), .1)
            self.assertEqual(self.requests, 1)
        finally: await ws.close()

    async def test_client_cancel_after_progress_cancels_upload(self):
        ws = await self.socket()
        self.assertEqual((await ws.receive_json(timeout=.2))['type'], 'codex.file_upload.progress')
        await ws.close()
        await asyncio.wait_for(self.finished.wait(), .2)
        self.assertEqual(self.requests, 0)
        self.assertEqual(self.b.db.execute('select count(*) from files').fetchone()[0], 0)

    async def test_upload_failure_after_progress_is_explicit(self):
        self.fail = True
        ws = await self.socket()
        self.assertEqual((await ws.receive_json(timeout=.2))['type'], 'codex.file_upload.progress')
        self.release.set()
        event = await ws.receive_json(timeout=.2)
        self.assertEqual(event['type'], 'response.failed')
        self.assertEqual(event['response']['error']['code'], 'file_upload_failed')
        self.assertIn('upload_bytes', event['response']['error']['message'])
        self.assertEqual(self.requests, 0)
        await ws.close()

    async def test_transport_failure_keeps_stage_and_safe_cause(self):
        events = []
        error = aiohttp.ClientConnectionError('network failed')
        with patch.object(bridge, 'emit', side_effect=lambda event, **kw: events.append((event, kw))):
            result = self.b.upload_transport_error('upload_bytes', error)
        self.assertEqual(result.status, 502)
        self.assertIn('upload_bytes', str(result))
        self.assertEqual(events[0][1]['error_type'], 'ClientConnectionError')
        self.assertEqual(self.b.upload_transport_error('finalize_file', TimeoutError()).status, 504)
