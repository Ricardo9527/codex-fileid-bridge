"""Independent protocol probes. Synthetic inputs, temporary cache, loopback only."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import bridge


class ExpertData20261027(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.uploads = 0
        self.headers = CIMultiDict({'Authorization': 'Bearer fixture',
                                   'ChatGPT-Account-Id': 'fixture-account'})
        async def upload(*args):
            self.uploads += 1
            return 'file_fixture_' + str(self.uploads)
        self.b.upload = upload
        self.b.file_presence = AsyncMock(return_value="missing")
        self.b.session = aiohttp.ClientSession(auto_decompress=False)

    async def asyncTearDown(self):
        await self.b.session.close()
        self.b.db.close()
        self.temp.cleanup()

    def image(self):
        return {'type': 'input_image',
                'image_url': 'data:image/png;base64,' + base64.b64encode(b'fixture').decode()}

    async def relay(self, chunks, *, content_type='text/event-stream', status=200):
        async def upstream(request):
            await request.read()
            response = web.StreamResponse(status=status, headers={'Content-Type': content_type})
            await response.prepare(request)
            for chunk in chunks:
                await response.write(chunk)
                await asyncio.sleep(.002)
            await response.write_eof()
            return response
        remote = web.Application()
        remote.router.add_post(bridge.PREFIX + '/responses', upstream)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        async with TestServer(remote) as server, TestClient(TestServer(app)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                response = await client.post(bridge.PREFIX + '/responses',
                                             headers=self.headers, json={'input': [self.image()]})
                actual = await response.read()
                self.assertEqual(response.status, status)
                self.assertEqual(actual, b''.join(chunks), 'Response body must remain byte-identical')
        return self.b.db.execute('SELECT count(*) FROM files').fetchone()[0]

    def error(self):
        return {'type': 'error', 'error': {'message': 'Invalid input: Unknown `file_id` in input content.',
                                         'type': 'invalid_request_error', 'param': 'input', 'code': None}}

    async def test_utf8_bom_on_first_sse_data_field_invalidates_cache(self):
        frame = b'\xef\xbb\xbfdata: ' + json.dumps(self.error()).encode() + b'\n\n'
        self.assertEqual(await self.relay([frame]), 0)

    async def test_fragmented_bom_on_first_sse_data_field_invalidates_cache(self):
        frame = b'data: ' + json.dumps(self.error()).encode() + b'\n\n'
        self.assertEqual(await self.relay([b'\xef', b'\xbb', b'\xbf', frame]), 0)

    async def test_multiline_error_with_comments_and_crlf_is_recognized(self):
        chunks = [b': keepalive\r\nevent: error\r\ndata: {"type":"error",\r\n',
                  b'data: "error":{"message":"Unknown file_id fixture"}}\r\n\r\n']
        self.assertEqual(await self.relay(chunks, content_type='application/octet-stream'), 0)

    async def test_successful_delta_quoting_file_error_does_not_invalidate(self):
        event = {'type': 'response.output_text.delta', 'delta': 'Unknown file_id is the error we fixed'}
        frame = b'data: ' + json.dumps(event).encode() + b'\n\n'
        frame += b'data: {"type":"response.completed"}\n\n'
        self.assertEqual(await self.relay([frame], content_type='application/octet-stream'), 1)

    async def test_http_200_structured_json_file_error_invalidates_cache(self):
        # Valid HTTP/JSON application error, but not an observed production case.
        body = json.dumps(self.error()).encode()
        self.assertEqual(await self.relay([body], content_type='application/json'), 0)

    async def test_non_file_http_error_body_is_preserved_exactly(self):
        body = b'opaque upstream error\x00\xff\r\n'
        self.assertEqual(await self.relay([body], content_type='application/octet-stream', status=503), 1)

    async def test_unknown_sse_event_fields_do_not_trigger_invalidation(self):
        frame = b'event: note\ncustom: Unknown file_id fixture\ndata: {"type":"response.completed"}\n\n'
        self.assertEqual(await self.relay([frame]), 1)

    async def test_pretty_json_error_with_blank_lines_is_recognized(self):
        body = json.dumps(self.error(), indent=2).encode().replace(b'\n', b'\n\n')
        self.assertEqual(await self.relay([body[:13], body[13:]], content_type='application/json'), 0)

    async def test_normal_json_text_mentioning_file_error_does_not_invalidate(self):
        body = json.dumps({'type': 'response', 'status': 'completed', 'error': None,
                           'output': [{'text': 'Unknown file_id was the earlier issue'}]}, indent=2).encode()
        self.assertEqual(await self.relay([body], content_type='application/json'), 1)

    async def test_non_object_json_error_sample_does_not_invalidate(self):
        body = json.dumps([self.error()]).encode()
        self.assertEqual(await self.relay([body], content_type='application/json'), 1)

    async def test_bom_in_second_sse_event_is_not_treated_as_stream_bom(self):
        frame = b': keepalive\n\n\xef\xbb\xbfdata: ' + json.dumps(self.error()).encode() + b'\n\n'
        self.assertEqual(await self.relay([frame]), 1)


if __name__ == '__main__':
    unittest.main()
