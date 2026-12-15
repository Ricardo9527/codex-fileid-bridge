"""Control-frame reference scope and accurate HTTP failure attribution."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import bridge


class ReviewBoundaries(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)

    async def asyncTearDown(self):
        await self.b.session.close()
        self.b.db.close()
        self.temp.cleanup()

    async def test_interrupt_retains_refs_for_following_incremental_request(self):
        refs = bridge.FileReferences()
        full = {'type': 'response.create', 'input': [{'type': 'input_image', 'file_id': 'file_old'}]}
        await self.b.rewrite(json.dumps(full).encode(), {}, 'test', references=refs)
        control = {'type': 'response.interrupt', 'response_id': 'resp_active', 'mode': 'discard_partial_items'}
        wire, _ = await self.b.rewrite(json.dumps(control).encode(), {}, 'test', references=refs)
        self.assertEqual(json.loads(wire), control)
        self.assertEqual(refs, {'file_old'})
        delta = {'type': 'response.create', 'previous_response_id': 'resp_active',
                 'input': [{'type': 'input_image', 'file_id': 'file_new'}]}
        await self.b.rewrite(json.dumps(delta).encode(), {}, 'test', references=refs)
        self.assertEqual(refs, {'file_old', 'file_new'})
        await self.b.rewrite(json.dumps(full).encode(), {}, 'test', references=refs)
        self.assertEqual(refs, {'file_old'})

    async def test_incomplete_failed_event_does_not_crash_error_inspector(self):
        for value in [None, [], 'unavailable']:
            self.assertIsNone(self.b.file_error({'type': 'response.failed', 'response': value}))

    async def test_json_body_stall_is_not_reported_as_connect_timeout(self):
        async def remote(request):
            await request.read()
            response = web.StreamResponse(headers={'Content-Type': 'application/json'})
            await response.prepare(request)
            await response.write(b'{')
            await asyncio.Event().wait()
        upstream = web.Application(handler_args={'handler_cancellation': True})
        upstream.router.add_post(bridge.PREFIX + '/responses', remote)
        local = web.Application(); local.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')), \
                 patch.object(bridge, 'HTTP_READ_IDLE_TIMEOUT', .05):
                async with asyncio.timeout(1):
                    response = await client.post(bridge.PREFIX + '/responses',
                        json={'input': [{'type': 'input_image', 'file_id': 'file_fixture'}]})
                    self.assertEqual(response.status, 504)
                    self.assertIn('JSON response body', (await response.json())['error']['message'])

    async def test_failed_progress_write_is_attributed_to_downstream(self):
        async def remote(request):
            await request.read()
            return web.Response(body=b'data: {"type":"error","error":{"message":"Unknown file_id"}}\n\n',
                                content_type='text/event-stream')
        async def presence(*args, **kwargs):
            await asyncio.sleep(.1)
            return 'present'
        self.b.file_presence = presence
        upstream = web.Application(); upstream.router.add_post(bridge.PREFIX + '/responses', remote)
        local = web.Application(); local.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        original = web.StreamResponse.write
        async def stalled_write(response, data):
            if b'codex.file_reference_check.progress' in data:
                raise TimeoutError('fixture downstream write stall')
            return await original(response, data)
        events = []
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')), \
                 patch.object(bridge, 'WS_HEARTBEAT_INTERVAL', .01), \
                 patch.object(web.StreamResponse, 'write', stalled_write), \
                 patch.object(bridge, 'emit', side_effect=lambda name, **fields: events.append(name)):
                response = await client.post(bridge.PREFIX + '/responses',
                    json={'input': [{'type': 'input_image', 'file_id': 'file_fixture'}]})
                with self.assertRaises(aiohttp.ClientPayloadError):
                    await response.read()
        self.assertIn('downstream_write_timeout', events)
        self.assertNotIn('upstream_http_timeout', events)
