"""Passive repair advice must survive both transports without exposing user data."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import bridge


class ProtocolRepair(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = bridge.Bridge(Path(self.tmp.name), None)
        self.addCleanup(self.service.db.close)
        self.headers = {'Authorization': 'Bearer synthetic', 'ChatGPT-Account-Id': 'fixture'}
        self.payload = {'input': [{'type': 'input_image', 'image_url': 'data:image/png;base64,YQ=='}]}

    def check_advice(self, message, stage):
        self.assertIn('https://github.com/Ricardo9527/codex-fileid-bridge', message)
        self.assertIn('MAINTENANCE.md', message)
        self.assertNotIn('private_fixture', message)
        incident = re.search(r'诊断编号 ([a-f0-9]{12})', message).group(1)
        row = self.service.db.execute('SELECT stage, reason, revision FROM repair_incidents WHERE id=?',
                                      (incident,)).fetchone()
        self.assertEqual(row[0], stage)
        self.assertEqual(row[2], bridge.REVISION)
        self.assertNotIn('private_fixture', str(row))

    async def test_changed_creation_schema_on_http_and_websocket(self):
        async def remote(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for _ in ws:
                self.fail('Invalid response reached upstream')
            return ws

        self.service.api_json = AsyncMock(return_value={'file_id': 'private_fixture'})
        self.service.websocket_session = aiohttp.ClientSession()
        self.addAsyncCleanup(self.service.websocket_session.close)
        upstream = web.Application()
        local = web.Application()
        path = bridge.PREFIX + '/responses'
        upstream.router.add_get(path, remote)
        local.router.add_route('*', path, self.service.route)
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                response = await client.post(path, headers=self.headers, json=self.payload)
                self.assertEqual(response.status, 400)
                self.check_advice((await response.json())['error']['message'], 'create_file')
                async with client.ws_connect(path, headers=self.headers) as ws:
                    await ws.send_json(self.payload)
                    result = await ws.receive_json(timeout=2)
                    self.assertEqual(result['type'], 'response.failed')
                    self.check_advice(result['response']['error']['message'], 'create_file')
        self.assertEqual(self.service.db.execute('SELECT count(*) FROM files').fetchone()[0], 0)

    async def test_malformed_upload_envelope_has_no_signed_url_in_advice(self):
        self.service.api_json = AsyncMock(return_value={
            'file_id': 'file_fixture', 'upload_url': '/estuary/link?token=private_fixture'})
        with self.assertRaises(bridge.ProtocolMismatch) as error:
            await self.service.upload(b'a', 'image/png', self.headers, 'digest')
        self.check_advice(str(error.exception), 'create_file')

    async def test_reference_field_rejection_is_distinct_from_expiry(self):
        ids = bridge.FileReferences()
        ids.add('file_fixture')
        self.service.file_presence = AsyncMock(return_value='present')
        for code in ['unknown_parameter', 'unsupported_parameter']:
            event = {'type': 'response.failed', 'response': {'error': {
                'message': 'private_fixture', 'code': code, 'param': 'input[0].content[0].file_id'}}}
            result = await self.service.handle_file_error(event, ids, self.headers)
            self.check_advice(result['response']['error']['message'], 'input_image')
        self.service.file_presence.assert_not_awaited()
        self.assertEqual(ids, {'file_fixture'})
        for error in [{'message': 'Unknown file_id in input content.'},
                      {'message': 'Invalid file', 'code': 'unsupported_value', 'param': 'file_id'},
                      {'message': 'Unknown parameter', 'code': 'unknown_parameter', 'param': 'tools'}]:
            result = await self.service.handle_file_error({'type': 'error', 'error': error}, ids, self.headers)
            self.assertNotIn('MAINTENANCE.md', json.dumps(result))

    async def test_structured_parameter_error_requires_matching_http_status(self):
        event = {'error': {'code': 'unknown_parameter', 'param': 'file_id'}}
        ids = {'file_fixture'}
        for status in [401, 403, 429, 500, 502]:
            result = await self.service.handle_file_error(event, ids, {}, http_status=status)
            self.assertIs(result, event)
        result = await self.service.handle_file_error(event, ids, {}, http_status=400)
        self.check_advice(result['response']['error']['message'], 'input_image')

    async def test_upload_service_errors_keep_their_original_category(self):
        async def remote(request):
            return web.Response(status=status, text='<html>temporary failure</html>')
        app = web.Application()
        app.router.add_post('/files', remote)
        async with TestServer(app) as server, aiohttp.ClientSession() as self.service.session:
            for status in [200, 401, 403, 429, 500, 502]:
                with self.assertRaises(bridge.UploadError) as failure:
                    await self.service.api_json('create_file', str(server.make_url('/files')), {}, {})
                self.assertNotIsInstance(failure.exception, bridge.ProtocolMismatch)
                if status != 200:
                    self.assertEqual(failure.exception.status, status)

    async def test_no_checks_or_diagnostics_for_normal_requests(self):
        body, refs = await self.service.rewrite(b'{"input":[]}', {}, 'http')
        self.assertEqual(json.loads(body), {'input': []})
        self.assertFalse(refs)
        self.assertIsNone(self.service.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='repair_incidents'").fetchone())
