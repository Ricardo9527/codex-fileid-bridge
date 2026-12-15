"""Expert lifecycle probes. Loopback fixtures and temporary caches only."""
import asyncio
import base64
import gc
import json
from pathlib import Path
import tempfile
import unittest
import weakref
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bridge


class ExpertLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.headers = {'Authorization': 'Bearer fixture', 'ChatGPT-Account-Id': 'fixture'}
        self.upload_started = asyncio.Event()
        self.upload_cancelled = asyncio.Event()
        self.upstream_ready = asyncio.Event()
        self.upload_release = asyncio.Event()
        self.remote_ws = None
        self.client = self.remote = None
        self.patches = []
        self.transport = None

    async def asyncTearDown(self):
        if self.transport is not None:
            self.transport.resume_reading()
            self.transport.abort()
        if self.client is not None:
            await self.client.close()
        else:
            self.b.db.close()
        if self.remote is not None:
            await self.remote.close()
        for p in reversed(self.patches):
            p.stop()
        self.temp.cleanup()

    async def start_relay(self):
        async def upload(*args):
            self.upload_started.set()
            try:
                await self.upload_release.wait()
                return 'file_fixture'
            finally:
                self.upload_cancelled.set()
        self.b.upload = upload
        async def upstream(request):
            ws = web.WebSocketResponse(max_msg_size=0, timeout=.1)
            await ws.prepare(request)
            self.remote_ws = ws
            self.upstream_ready.set()
            async for message in ws:
                pass
            return ws
        app = web.Application()
        app.router.add_get(bridge.PREFIX + '/responses', upstream)
        self.remote = TestServer(app)
        await self.remote.start_server()
        self.patches = [patch.object(bridge, 'ROOT', str(self.remote.make_url('')).rstrip('/')),
                        patch.object(bridge, 'emit')]
        for p in self.patches:
            p.start()
        with patch.object(bridge, 'Bridge', return_value=self.b):
            app = bridge.make_app(Path(self.temp.name), None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        ws = await self.client.ws_connect(bridge.PREFIX + '/responses', headers=self.headers,
                                          max_msg_size=0, autoping=False)
        self.transport = ws._response.connection.transport
        await ws.send_json({'input': [{'type': 'input_image',
            'image_url': 'data:image/png;base64,' + base64.b64encode(b'fixture').decode()}]})
        await asyncio.wait_for(self.upload_started.wait(), 1)
        return ws

    async def test_upstream_close_cancels_upload_while_downstream_write_is_blocked(self):
        ws = await self.start_relay()
        self.transport.pause_reading()
        await asyncio.wait_for(self.remote_ws.send_str(json.dumps({
            'type': 'response.output_text.delta', 'delta': 'x' * (16 * 1024 * 1024)})), 3)
        await asyncio.sleep(.05)
        await asyncio.wait_for(self.remote_ws.close(code=1001, message=b'upstream retiring'), 1)
        try:
            try:
                await asyncio.wait_for(self.upload_cancelled.wait(), .5)
            except TimeoutError:
                self.transport.resume_reading()
                # No downstream CLOSE is sent: draining pending bytes alone
                # lets the old incoming coroutine finally consume upstream CLOSE.
                await asyncio.wait_for(self.upload_cancelled.wait(), 1)
                self.fail('Upload was cancelled only after downstream reading resumed; '
                          'upstream had already closed for over 0.5 seconds')
        finally:
            self.transport.resume_reading()
            await ws.close()

    async def test_completed_frame_before_upstream_close_is_delivered_in_order(self):
        ws = await self.start_relay()
        frames = [json.dumps({'type': 'response.output_text.delta', 'delta': 'fixture'}),
                  json.dumps({'type': 'response.completed', 'response': {'id': 'resp_fixture'}})]
        for frame in frames:
            await self.remote_ws.send_str(frame)
        closing = asyncio.create_task(self.remote_ws.close(code=1001, message=b'finished'))
        try:
            received = [(await asyncio.wait_for(ws.receive(), 1)).data for _ in frames]
            self.assertEqual(received, frames)
            close = await asyncio.wait_for(ws.receive(), 1)
            self.assertEqual(close.type, aiohttp.WSMsgType.CLOSE)
            self.assertEqual(close.data, 1001)
            await asyncio.wait_for(self.upload_cancelled.wait(), .5)
            await ws.close()
        finally:
            await closing

    async def test_queued_completed_frame_survives_temporary_downstream_backpressure(self):
        ws = await self.start_relay()
        self.transport.pause_reading()
        delta = json.dumps({'type': 'response.output_text.delta',
                            'delta': 'x' * (16 * 1024 * 1024)})
        completed = json.dumps({'type': 'response.completed',
                                'response': {'id': 'resp_fixture'}})
        await asyncio.wait_for(self.remote_ws.send_str(delta), 3)
        await self.remote_ws.send_str(completed)
        closing = asyncio.create_task(self.remote_ws.close(code=1001, message=b'finished'))
        try:
            await asyncio.wait_for(self.upload_cancelled.wait(), .5)
            self.transport.resume_reading()
            self.assertEqual((await asyncio.wait_for(ws.receive(), 1)).data, delta)
            self.assertEqual((await asyncio.wait_for(ws.receive(), 1)).data, completed)
            close = await asyncio.wait_for(ws.receive(), 1)
            self.assertEqual(close.type, aiohttp.WSMsgType.CLOSE)
            self.assertEqual(close.data, 1001)
            await ws.close()
        finally:
            self.transport.resume_reading()
            await closing

    async def test_upstream_close_with_permanently_blocked_downstream_has_bounded_cleanup(self):
        ws = await self.start_relay()
        self.transport.pause_reading()
        await asyncio.wait_for(self.remote_ws.send_str(json.dumps({
            'type': 'response.output_text.delta', 'delta': 'x' * (16 * 1024 * 1024)})), 3)
        await asyncio.sleep(.05)
        await asyncio.wait_for(self.remote_ws.close(code=1001, message=b'upstream retiring'), 1)
        try:
            # Existing relay close-handshake budget is 2 seconds. Allow a second
            # budget for a bounded output drain and scheduling overhead.
            async with asyncio.timeout(4.5):
                while self.b.websocket_slots_used:
                    await asyncio.sleep(.02)
            self.assertTrue(self.upload_cancelled.is_set())
        finally:
            self.transport.resume_reading()
            await ws.close()

    async def test_failed_uploads_do_not_retain_idle_per_image_locks(self):
        async def fail_upload(*args):
            raise bridge.UploadError('fixture failure', 503)
        self.b.upload = fail_upload
        for number in range(200):
            with self.assertRaises(bridge.UploadError):
                await self.b.reference(f'failed-image-{number}'.encode(), 'image/png', self.headers)
        gc.collect()
        self.assertEqual(self.b.db.execute('SELECT count(*) FROM files').fetchone()[0], 0)
        self.assertEqual(len(self.b.locks), 0,
                         'Completed failed image requests retain permanent lock entries')

    async def test_cancelled_upload_owner_keeps_live_same_image_waiter_working(self):
        calls = 0
        async def upload(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                self.upload_started.set()
                await asyncio.Event().wait()
            return 'file_second_owner'
        self.b.upload = upload
        first = asyncio.create_task(self.b.reference(b'same-image', 'image/png', self.headers))
        await asyncio.wait_for(self.upload_started.wait(), 1)
        second = asyncio.create_task(self.b.reference(b'same-image', 'image/png', self.headers))
        await asyncio.sleep(.01)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(await asyncio.wait_for(second, 1), ('file_second_owner', False))
        self.assertEqual(calls, 2)
        self.assertEqual(await self.b.reference(b'same-image', 'image/png', self.headers),
                         ('file_second_owner', True))

    async def test_weak_lock_registry_deduplicates_waiters_and_releases_idle_locks(self):
        self.b.locks = weakref.WeakValueDictionary()
        calls = 0
        async def upload(*args):
            nonlocal calls
            calls += 1
            self.upload_started.set()
            await self.upload_release.wait()
            return 'file_shared'
        self.b.upload = upload
        first = asyncio.create_task(self.b.reference(b'shared', 'image/png', self.headers))
        await asyncio.wait_for(self.upload_started.wait(), 1)
        waiters = [asyncio.create_task(self.b.reference(b'shared', 'image/png', self.headers))
                   for _ in range(20)]
        await asyncio.sleep(.01)
        waiters[0].cancel()
        self.upload_release.set()
        values = await asyncio.gather(first, *waiters, return_exceptions=True)
        self.assertEqual(calls, 1)
        self.assertEqual(sum(isinstance(x, asyncio.CancelledError) for x in values), 1)
        self.assertTrue(all(x[0] == 'file_shared' for x in values if isinstance(x, tuple)))
        del first, waiters, values
        await asyncio.sleep(0)  # Let gather's completed callbacks drop task references.
        gc.collect()
        self.assertEqual(len(self.b.locks), 0)


if __name__ == '__main__':
    unittest.main()
