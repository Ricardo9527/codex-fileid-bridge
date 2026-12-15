"""Isolated regressions: mixed valid/missing references, prediction isolation and wire errors."""
import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import bridge


class TargetedRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.headers = CIMultiDict({'Authorization': 'Bearer synthetic', 'ChatGPT-Account-Id': 'fixture'})
        self.uploads = []
        async def upload(data, *args):
            self.uploads.append(data)
            return 'file_fixture_' + str(len(self.uploads))
        self.b.upload = upload

    async def asyncTearDown(self):
        if self.b.session:
            await self.b.session.close()
        if self.b.websocket_session:
            await self.b.websocket_session.close()
        self.b.db.close()
        self.temp.cleanup()

    def payload(self, *images, prediction=False, previous=False):
        obj = {'input': [{'type': 'input_image', 'image_url': 'data:image/png;base64,' +
                          base64.b64encode(x).decode()} for x in images]}
        if prediction:
            obj['client_metadata'] = {'x-codex-turn-metadata': json.dumps({'thread_source': 'composer_predictions'})}
        if previous:
            obj['previous_response_id'] = 'resp_fixture'
        return json.dumps(obj).encode()

    def error(self, message='Unknown `file_id` in input content.'):
        return {'type': 'error', 'error': {'message': message, 'code': None}}

    def cached_ids(self):
        return {r[0] for r in self.b.db.execute('SELECT file_id FROM files')}

    async def seed(self):
        raw = self.payload(b'good1', b'bad', b'good2')
        body, refs = await self.b.rewrite(raw, self.headers, 'test')
        self.ids = [x['file_id'] for x in json.loads(body)['input']]
        return raw, refs

    async def test_named_error_only_reuploads_named_image(self):
        raw, refs = await self.seed()
        self.b.file_presence = AsyncMock(side_effect=AssertionError('No probe for a named ID'))
        event = self.error('Unknown file_id: ' + self.ids[1])
        self.assertIs(await self.b.handle_file_error(event, refs, self.headers), event)
        self.assertEqual(self.cached_ids(), {self.ids[0], self.ids[2]})
        await self.b.rewrite(raw, self.headers, 'test')
        self.assertEqual(self.uploads, [b'good1', b'bad', b'good2', b'bad'])

    async def test_generic_error_probes_and_only_reuploads_confirmed_missing(self):
        raw, refs = await self.seed()
        async def presence(fid, headers, **kwargs):
            return 'missing' if fid == self.ids[1] else 'present'
        self.b.file_presence = AsyncMock(side_effect=presence)
        event = self.error()
        self.assertIs(await self.b.handle_file_error(event, refs, self.headers), event)
        self.assertEqual(self.b.file_presence.await_count, 3)
        await self.b.rewrite(raw, self.headers, 'test')
        self.assertEqual(self.uploads[-1], b'bad')
        self.assertEqual(len(self.uploads), 4)
        self.assertTrue({self.ids[0], self.ids[2]} <= self.cached_ids())

    async def test_generic_single_id_requires_probe_too(self):
        _, refs = await self.b.rewrite(self.payload(b'good'), self.headers, 'test')
        self.b.file_presence = AsyncMock(return_value='present')
        handled = await self.b.handle_file_error(self.error(), refs, self.headers)
        self.assertEqual(handled['response']['error']['code'], 'invalid_prompt')
        self.assertEqual(len(self.cached_ids()), 1)
        self.b.file_presence.assert_awaited_once()

    async def test_ambiguous_or_failed_checks_keep_unconfirmed_cache(self):
        for result in ['present', 'unknown']:
            _, refs = await self.seed()
            before = self.cached_ids()
            self.b.file_presence = AsyncMock(return_value=result)
            handled = await self.b.handle_file_error(self.error(), refs, self.headers)
            self.assertEqual(handled['response']['error']['code'], 'invalid_prompt')
            self.assertEqual(self.cached_ids(), before)

    async def test_user_error_and_logs_share_incident_and_specific_failure_counts(self):
        _, refs = await self.seed()
        self.b.file_presence = AsyncMock(side_effect=['present', 'timeout', 'http_403'])
        events = []
        with patch.object(bridge, 'emit', side_effect=lambda name, **fields: events.append((name, fields))):
            result = await self.b.handle_file_error(self.error(), refs, self.headers)
        diagnostic = next(fields for name, fields in events if name == 'file_reference_resolution_failed')
        text = result['response']['error']['message']
        self.assertIn('1 项查询超时', text)
        self.assertIn('1 项查询接口返回 HTTP 403', text)
        self.assertIn('已检查 3/3', text)
        self.assertIn(diagnostic['incident_id'], text)
        self.assertEqual(diagnostic['stage'], 'metadata_query')
        self.assertEqual(diagnostic['failure_reasons'], {'timeout': 1, 'http_403': 1})
        self.assertEqual(diagnostic['present'], 1)
        self.assertEqual(len(diagnostic['failed_references']), 2)
        self.assertEqual(len(self.cached_ids()), 3)
        self.assertEqual(diagnostic['upstream_error']['message'], self.error()['error']['message'])

    async def test_all_present_reports_model_rejection_without_claiming_check_failure(self):
        _, refs = await self.seed()
        self.b.file_presence = AsyncMock(return_value='present')
        events = []
        with patch.object(bridge, 'emit', side_effect=lambda name, **fields: events.append((name, fields))):
            result = await self.b.handle_file_error(self.error(), refs, self.headers)
        diagnostic = next(fields for name, fields in events if name == 'file_reference_resolution_failed')
        text = result['response']['error']['message']
        self.assertIn('模型接口拒绝', text)
        self.assertIn('3/3 项文件均可查询', text)
        self.assertNotIn('无法判定', text)
        self.assertEqual(diagnostic['stage'], 'model_reference_rejection')
        self.assertEqual(diagnostic['failure_reasons'], {})
        self.assertEqual(len(self.cached_ids()), 3)

    async def test_html_http_403_keeps_status_and_incident_in_diagnostics(self):
        async def blocked(request):
            return web.Response(status=403, text='<html>denied</html>', content_type='text/html',
                                headers={'x-request-id': 'fixture-request'})
        app = web.Application()
        app.router.add_get('/backend-api/files/file_check', blocked)
        self.b.session = aiohttp.ClientSession()
        events = []
        async with TestServer(app) as server:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')), \
                 patch.object(bridge, 'emit', side_effect=lambda name, **fields: events.append(fields)):
                status = await self.b.file_presence('file_check', self.headers,
                    diagnostic={'incident_id': 'fixture-incident', 'reference_hash': 'fixture-hash'})
        self.assertEqual(status, 'http_403')
        self.assertEqual(events[0]['incident_id'], 'fixture-incident')
        self.assertEqual(events[0]['status'], 403)
        self.assertEqual(events[0]['upstream_request_id'], 'fixture-request')

    async def test_named_id_token_does_not_match_prefix_or_foreign_id(self):
        refs = {'file_1', 'file_10'}
        self.assertEqual(self.b.invalidation_targets(self.error('Unknown file_id file_10')['error'], refs), {'file_10'})
        self.assertEqual(self.b.invalidation_targets(self.error('Unknown file_id file_other')['error'], refs), set())

    async def test_prediction_never_uploads_checks_or_invalidates(self):
        raw, _ = await self.seed()
        _, refs = await self.b.rewrite(self.payload(b'good1', b'bad', prediction=True), self.headers, 'test')
        self.b.file_presence = AsyncMock(side_effect=AssertionError('Prediction may not probe'))
        before = self.cached_ids()
        handled = await self.b.handle_file_error(self.error('Unknown file_id ' + self.ids[1]), refs, self.headers)
        self.assertEqual(handled['response']['error']['code'], 'invalid_prompt')
        self.assertEqual(before, self.cached_ids())
        with self.assertRaises(bridge.FileReferenceError):
            await self.b.rewrite(self.payload(b'new', prediction=True), self.headers, 'test')
        self.assertEqual(len(self.uploads), 3)
        await self.b.rewrite(raw, self.headers, 'test')
        self.assertEqual(len(self.uploads), 3)

    async def test_prediction_header_and_sticky_incremental_context(self):
        self.headers['x-codex-turn-metadata'] = json.dumps({'thread_source': 'composer_predictions'})
        refs = bridge.FileReferences()
        await self.b.rewrite(self.payload(), self.headers, 'test', references=refs)
        del self.headers['x-codex-turn-metadata']
        with self.assertRaises(bridge.FileReferenceError):
            await self.b.rewrite(self.payload(b'new', previous=True), self.headers, 'test', references=refs)
        self.assertFalse(self.uploads)

    async def test_full_request_replaces_scope_incremental_preserves_it(self):
        refs = bridge.FileReferences()
        await self.b.rewrite(self.payload(b'a'), self.headers, 'test', references=refs)
        first = set(refs)
        await self.b.rewrite(self.payload(b'b', previous=True), self.headers, 'test', references=refs)
        self.assertEqual(len(refs), 2)
        await self.b.rewrite(self.payload(b'c'), self.headers, 'test', references=refs)
        self.assertEqual(len(refs), 1)
        self.assertTrue(first.isdisjoint(refs))
        self.assertEqual(len(self.cached_ids()), 3)

    async def test_probe_cancellation_cleans_all_children_and_preserves_cache(self):
        _, refs = await self.seed()
        active = set()
        ready = asyncio.Event()
        async def wait(fid, headers, **kwargs):
            active.add(fid)
            if len(active) == 3:
                ready.set()
            try:
                await asyncio.Event().wait()
            finally:
                active.remove(fid)
        self.b.file_presence = wait
        task = asyncio.create_task(self.b.handle_file_error(self.error(), refs, self.headers))
        await asyncio.wait_for(ready.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(active)
        self.assertEqual(len(self.cached_ids()), 3)

    async def test_presence_http_contract_only_precise_404_is_missing(self):
        responses = [(404, {'detail': 'File not found'}, 'missing'),
                     (404, {'detail': 'Not Found'}, 'http_404'),
                     (403, {'detail': 'File not found'}, 'http_403'),
                     (200, {'id': 'file_check', 'state': 'ready'}, 'present'),
                     (200, {'id': 'file_other'}, 'invalid_response')]
        selected = None
        async def metadata(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer synthetic')
            self.assertEqual(request.headers['ChatGPT-Account-Id'], 'fixture')
            return web.json_response(selected[1], status=selected[0])
        app = web.Application()
        app.router.add_get('/backend-api/files/file_check', metadata)
        self.b.session = aiohttp.ClientSession()
        async with TestServer(app) as server:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                for selected in responses:
                    self.assertEqual(await self.b.file_presence('file_check', self.headers), selected[2])

    async def test_57_checks_survive_queueing_and_preserve_valid_cache(self):
        await self.many_checks()

    async def test_busy_upload_slots_do_not_block_metadata_checks(self):
        await self.b.rewrite(self.payload(*(str(i).encode() for i in range(57))), self.headers, 'test')
        for _ in range(3):
            await self.b.upload_slots.acquire()
        try:
            await self.many_checks()
        finally:
            for _ in range(3):
                self.b.upload_slots.release()

    async def test_one_query_timeout_preserves_other_completed_results(self):
        await self.many_checks(one_timeout=True)

    async def many_checks(self, one_timeout=False):
        raw = self.payload(*(str(i).encode() for i in range(57)))
        _, refs = await self.b.rewrite(raw, self.headers, 'test')
        bad = 'file_fixture_2'
        slow = 'file_fixture_57'
        seen = set()
        active = 0
        peak = 0
        async def metadata(request):
            nonlocal active, peak
            fid = request.match_info['fid']
            seen.add(fid)
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(.4 if one_timeout and fid == slow else .025)
                if fid == bad:
                    return web.json_response({'detail': 'File not found'}, status=404)
                return web.json_response({'id': fid})
            finally:
                active -= 1
        app = web.Application()
        app.router.add_get('/backend-api/files/{fid}', metadata)
        self.b.session = aiohttp.ClientSession()
        progress = []
        async def notify(event):
            progress.append(event)
        async with TestServer(app) as server:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')), \
                 patch.object(bridge, 'CONNECT_TIMEOUT', .2), \
                 patch.object(bridge, 'WS_HEARTBEAT_INTERVAL', .05):
                original = self.error()
                result = await asyncio.wait_for(self.b.handle_file_error(
                    original, refs, self.headers, on_progress=notify), 3)
        self.assertEqual(len(seen), 57)
        self.assertLessEqual(peak, 3)
        self.assertEqual(len(self.cached_ids()), 56)
        self.assertNotIn(bad, self.cached_ids())
        self.assertIn(slow, self.cached_ids())
        self.assertTrue(progress)
        self.assertEqual(progress[0]['total'], 57)
        self.assertTrue(any(p['completed'] > 0 for p in progress))
        if one_timeout:
            self.assertEqual(result['response']['error']['code'], 'invalid_prompt')
            self.assertIn('1 项查询超时', result['response']['error']['message'])
            self.assertIn('1 项确认不存在', result['response']['error']['message'])
        else:
            self.assertIs(result, original)

    async def test_http_fragmented_sse_and_json_surface_terminal_error_without_deletion(self):
        raw, _ = await self.seed()
        self.b.file_presence = AsyncMock(return_value='present')
        error = self.error()
        content_type = None
        async def remote(request):
            await request.read()
            body = json.dumps(error).encode()
            if content_type != 'application/json':
                body = b'data: ' + body + b'\n\n'
            r = web.StreamResponse(headers={'Content-Type': content_type})
            await r.prepare(request)
            for pos in range(0, len(body), 7):
                await r.write(body[pos:pos + 7])
            await r.write_eof()
            return r
        upstream = web.Application(); upstream.router.add_post(bridge.PREFIX + '/responses', remote)
        local = web.Application(); local.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                for content_type in ['application/octet-stream', 'text/event-stream', 'application/json']:
                    r = await client.post(
                        bridge.PREFIX + '/responses', headers={**self.headers, 'Content-Type': 'application/json'}, data=raw)
                    body = await r.read()
                    event = json.loads(body if content_type == 'application/json' else body[6:].strip())
                    self.assertEqual((event.get('response') or event)['error']['code'], 'invalid_prompt')
                    self.assertEqual(len(self.cached_ids()), 3)

    async def test_websocket_prediction_cache_miss_is_terminal_and_does_not_upload(self):
        await self.ws_error_case(prediction=True)

    async def test_websocket_ambiguous_error_is_terminal_and_keeps_cache(self):
        await self.ws_error_case(prediction=False)

    async def test_websocket_error_and_immediate_close_deliver_checked_error(self):
        await self.ws_error_case(prediction=False, close_after_error=True)

    async def test_upstream_close_during_checks_keeps_progress_until_results(self):
        with patch.object(bridge, 'CONNECT_TIMEOUT', .05), \
             patch.object(bridge, 'WS_CLOSE_TIMEOUT', .05), \
             patch.object(bridge, 'WS_HEARTBEAT_INTERVAL', .03):
            await self.ws_error_case(prediction=False, close_after_error=True)

    async def test_http_checks_stream_progress_then_explicit_result(self):
        raw, _ = await self.seed()
        async def presence(*args, **kwargs):
            await asyncio.sleep(.15)
            return 'present'
        self.b.file_presence = presence
        async def remote(request):
            await request.read()
            return web.Response(body=b'data: ' + json.dumps(self.error()).encode() + b'\n\n',
                                content_type='text/event-stream')
        upstream = web.Application()
        upstream.router.add_post(bridge.PREFIX + '/responses', remote)
        local = web.Application()
        local.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        self.b.session = aiohttp.ClientSession()
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')), \
                 patch.object(bridge, 'WS_HEARTBEAT_INTERVAL', .03):
                r = await client.post(bridge.PREFIX + '/responses',
                    headers={**self.headers, 'Content-Type': 'application/json'}, data=raw)
                first = await asyncio.wait_for(r.content.readuntil(b'\n\n'), .1)
                self.assertEqual(json.loads(first[6:])['type'], 'codex.file_reference_check.progress')
                rest = await r.read()
                final = json.loads(rest.strip().split(b'\n\n')[-1][6:])
                self.assertEqual(final['response']['error']['code'], 'invalid_prompt')
                self.assertEqual(len(self.cached_ids()), 3)

    async def ws_error_case(self, prediction, close_after_error=False):
        raw, _ = await self.seed()
        async def presence(*args, **kwargs):
            if close_after_error:
                await asyncio.sleep(2.1)
            return 'present'
        self.b.file_presence = presence
        async def remote(request):
            ws = web.WebSocketResponse(); await ws.prepare(request)
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await ws.send_json(self.error())
                    if close_after_error:
                        await ws.close()
                        break
            return ws
        upstream = web.Application(); upstream.router.add_get(bridge.PREFIX + '/responses', remote)
        local = web.Application(); local.router.add_get(bridge.PREFIX + '/responses', self.b.route)
        self.b.session = aiohttp.ClientSession()
        self.b.websocket_session = aiohttp.ClientSession()
        async with TestServer(upstream) as server, TestClient(TestServer(local)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                async with client.ws_connect(bridge.PREFIX + '/responses', headers=self.headers) as ws:
                    await ws.send_str((self.payload(b'new', prediction=True) if prediction else raw).decode())
                    while True:
                        event = await ws.receive_json(timeout=4)
                        if event['type'] != 'codex.file_reference_check.progress':
                            break
                    self.assertEqual((event.get('response') or event)['error']['code'], 'invalid_prompt')
        self.assertEqual(len(self.uploads), 3)
        self.assertEqual(len(self.cached_ids()), 3)
