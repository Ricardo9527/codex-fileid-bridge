import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import zstandard

import bridge


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_decoder_preserves_unicode_and_large_integers(self):
        payload = {'input': [{'role': 'user', 'content': [
            {'type': 'input_text', 'text': '中文🙂'}]}],
            'metadata': {'integer': 2**64 + 1, 'huge_integer': 10**100,
                         'fraction': 1.25, 'empty': None, 'enabled': True}}
        body, ids = await self.b.rewrite(
            json.dumps(payload, ensure_ascii=False).encode(), self.headers, 'test')
        self.assertEqual(json.loads(body), payload)
        self.assertEqual(ids, set())

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.calls = []
        async def upload(data, mime, headers, digest):
            self.calls.append((data, mime))
            await asyncio.sleep(0.1 if data == b"renew" else 0.01)
            return "file_test_" + str(len(self.calls))
        self.b.upload = upload
        self.b.file_presence = AsyncMock(return_value="missing")
        self.headers = CIMultiDict({"Authorization": "Bearer synthetic", "ChatGPT-Account-Id": "test-account"})

    async def asyncTearDown(self):
        self.b.db.close()
        self.temp.cleanup()

    def image(self, data=b"synthetic image"):
        return {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(data).decode(), "detail": "original"}

    async def test_rejected_handshake_logs_body_headers_and_redacts_credentials(self):
        async def rejected(request):
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            response = web.StreamResponse(status=403, headers={
                "Content-Type": "text/html", "CF-Ray": "fixture-ray", "CF-Mitigated": "challenge",
                "Set-Cookie": "private-cookie", "Retry-After": "30"})
            await response.prepare(request)
            await response.write(b"<title>Access denied</title>")
            await asyncio.sleep(0.01)
            await response.write(b" Bearer synthetic test-account https://example.test/?token=secret")
            await response.write(b"x" * bridge.HANDSHAKE_LOG_LIMIT)
            return response

        upstream = web.Application()
        upstream.router.add_get(bridge.PREFIX + "/responses", rejected)
        events = []
        async with TestServer(upstream) as server:
            with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")), \
                 patch.object(bridge, "emit", side_effect=lambda event, **data: events.append((event, data))):
                async with TestClient(TestServer(bridge.make_app(Path(self.temp.name) / "runtime", None))) as client:
                    response = await client.get(bridge.PREFIX + "/responses", headers={
                        **self.headers, "Connection": "Upgrade", "Upgrade": "websocket",
                        "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "synthetic-key"})
                    self.assertEqual(response.status, 403)
                    self.assertEqual(response.headers["Retry-After"], "30")
                    await response.read()
        details = next(data for event, data in events if event == "websocket_handshake_response")
        self.assertIn("Access denied", details["body"])
        self.assertTrue(details["body_truncated"])
        self.assertIsNone(details["body_read_error"])
        self.assertEqual(details["headers"]["CF-Ray"], "fixture-ray")
        self.assertEqual(details["headers"]["CF-Mitigated"], "challenge")
        logged = json.dumps(details)
        for secret in ("synthetic", "test-account", "private-cookie", "token=secret"):
            self.assertNotIn(secret, logged)

    async def test_successful_handshake_is_not_read_or_logged(self):
        async def accepted(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                await ws.send_str(message.data)
            return ws
        upstream = web.Application()
        upstream.router.add_get(bridge.PREFIX + "/responses", accepted)
        events = []
        async with TestServer(upstream) as server:
            with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")), \
                 patch.object(bridge, "emit", side_effect=lambda event, **data: events.append((event, data))):
                async with TestClient(TestServer(bridge.make_app(Path(self.temp.name) / "runtime", None))) as client:
                    async with client.ws_connect(bridge.PREFIX + "/responses") as ws:
                        await ws.send_str('{"type":"fixture"}')
                        message = await asyncio.wait_for(ws.receive(), timeout=2)
                        self.assertEqual(json.loads(message.data)["type"], "fixture")
        self.assertFalse(any(event == "websocket_handshake_response" for event, _ in events))

    async def test_duplicates_history_tool_images_and_account_isolation(self):
        source = {"input": [{"role": "user", "content": [self.image()]},
                            {"type": "function_call_output", "output": [self.image()]}],
                  "instructions": "preserve this", "previous_response_id": "resp_123"}
        body, ids = await self.b.rewrite(json.dumps(source).encode(), self.headers, "test")
        result = json.loads(body)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(ids), 1)
        self.assertEqual(result["previous_response_id"], "resp_123")
        self.assertEqual(result["input"][0]["content"][0], {"type": "input_image", "file_id": "file_test_1", "detail": "original"})
        await self.b.rewrite(json.dumps(source).encode(), self.headers, "test")
        self.assertEqual(len(self.calls), 1)
        self.headers["chatgpt-account-id"] = "another-account"
        await self.b.rewrite(json.dumps(source).encode(), self.headers, "test")
        self.assertEqual(len(self.calls), 2)

    async def test_invalid_remote_file_invalidates_cache(self):
        raw = json.dumps({"input": [self.image()]}).encode()
        _, ids = await self.b.rewrite(raw, self.headers, "test")
        await self.b.handle_file_error({"error":{"message":"Failed to download file. File URL is invalid."}}, ids, self.headers)
        await self.b.rewrite(raw, self.headers, "test")
        self.assertEqual(len(self.calls), 2)

    async def test_normal_text_does_not_invalidate_cache(self):
        raw = json.dumps({"input": [self.image()]}).encode()
        _, ids = await self.b.rewrite(raw, self.headers, "test")
        self.b.invalidate_error({"type": "response.output_text.delta", "delta": "Failed to download file"}, ids)
        await self.b.rewrite(raw, self.headers, "test")
        self.assertEqual(len(self.calls), 1)

    async def test_http_200_file_error_without_sse_content_type_refreshes_next_request(self):
        error_frame = (b'event: error\ndata: {"type":"error","error":'
                       b'{"message":"Invalid input: Unknown `file_id` in input content.",'
                       b'"type":"invalid_request_error","param":"input","code":null}}\n\n')
        completed = b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
        content_type = None
        received = []

        async def upstream(request):
            obj = await request.json()
            received.append(obj['input'][0]['file_id'])
            headers = {} if content_type is None else {'Content-Type': content_type}
            return web.Response(body=error_frame if len(received) == 1 else completed,
                                headers=headers)

        async def prepare(request, response):
            if content_type is None:
                response.headers.pop('Content-Type', None)

        target = web.Application()
        target.router.add_post(bridge.PREFIX + '/responses', upstream)
        target.on_response_prepare.append(prepare)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.addAsyncCleanup(self.b.session.close)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        async with TestServer(target) as server, TestClient(TestServer(app)) as client:
            with patch.object(bridge, 'ROOT', str(server.make_url('')).rstrip('/')):
                for content_type in (None, 'application/octet-stream'):
                    with self.subTest(content_type=content_type):
                        received.clear()
                        response = await client.post(bridge.PREFIX + '/responses',
                            headers=self.headers, json={'input': [self.image()]})
                        self.assertEqual(response.status, 200)
                        self.assertEqual(await response.read(), error_frame)
                        self.assertEqual(self.b.db.execute('SELECT count(*) FROM files').fetchone()[0], 0)
                        # Codex owns retry after a streamed response has started.
                        response = await client.post(bridge.PREFIX + '/responses',
                            headers=self.headers, json={'input': [self.image()]})
                        self.assertEqual(await response.read(), completed)
                        self.assertNotEqual(received[0], received[1])

    async def test_unknown_file_id_structured_errors_and_scope(self):
        raw = json.dumps({"input": [self.image()]}).encode()
        _, unrelated = await self.b.rewrite(json.dumps({"input": [self.image(b"unrelated")]}).encode(), self.headers, "test")
        message = "Invalid input: Unknown `file_id` in input content."
        for event in [{"error": {"message": message}},
                      {"type": "error", "error": {"message": message}},
                      {"type": "response.failed", "response": {"error": {"message": message}}}]:
            _, ids = await self.b.rewrite(raw, self.headers, "test")
            old = set(ids)
            for non_error in [{"type": "response.output_text.delta", "delta": message},
                              {"error": {"message": None}},
                              {"error": {"message": "Unknown model"}}]:
                self.b.invalidate_error(non_error, ids)
                self.assertEqual(ids, old)
            await self.b.handle_file_error(event, ids, self.headers)
            self.assertFalse(ids)
            _, new = await self.b.rewrite(raw, self.headers, "test")
            self.assertTrue(old.isdisjoint(new))
            remaining = {r[0] for r in self.b.db.execute("SELECT file_id FROM files")}
            self.assertTrue(unrelated <= remaining)

    async def test_http_file_errors_ignore_content_type_and_retry_reuploads(self):
        unknown = b"Invalid input: Unknown `file_id` in input content."
        download = json.dumps({"error": {"message": "Failed to download file. File URL is invalid."}}).encode()
        cases = [(404, "text/plain", unknown), (404, "application/octet-stream", unknown),
                 (400, "application/octet-stream", download),
                 (404, "application/json", json.dumps({"error": {"message": unknown.decode()}}).encode())]
        received = []
        failure = None
        async def upstream(request):
            received.append((await request.json())["input"][0]["file_id"])
            if failure:
                status, content_type, body = failure
                return web.Response(status=status, body=body, content_type=content_type,
                                    headers={"x-request-id": "fixture-request", "cf-ray": "fixture-ray"})
            return web.Response(text='data: {"type":"response.completed"}\n\n', content_type="text/event-stream")
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", upstream)
        proxy = web.Application()
        proxy.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        try:
            async with TestServer(app) as server, TestClient(TestServer(proxy)) as client:
                with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                    for case in cases:
                        payload = {"input": [self.image()]}
                        _, ids = await self.b.rewrite(json.dumps(payload).encode(), self.headers, "test")
                        stale = next(iter(ids))
                        uploads_before = len(self.calls)
                        failure = case
                        response = await client.post(bridge.PREFIX + "/responses", json=payload, headers=self.headers)
                        self.assertEqual(response.status, case[0])
                        self.assertEqual(await response.read(), case[2])
                        self.assertEqual(response.headers["x-request-id"], "fixture-request")
                        self.assertEqual(response.headers["cf-ray"], "fixture-ray")
                        self.assertEqual(received[-2], stale)
                        self.assertNotEqual(received[-1], stale)
                        self.assertEqual(len(self.calls), uploads_before + 1)
                        self.assertIsNone(self.b.db.execute("SELECT 1 FROM files WHERE file_id=?", (stale,)).fetchone())
                        failure = None
                        response = await client.post(bridge.PREFIX + "/responses", json=payload, headers=self.headers)
                        self.assertEqual(response.status, 200)
                        self.assertIn(b"response.completed", await response.read())
                        self.assertNotEqual(received[-1], stale)
                        self.assertEqual(len(self.calls), uploads_before + 2)
        finally:
            await self.b.session.close()

    async def test_websocket_unknown_id_replay_reuploads(self):
        message = {"type": "response.failed", "response": {"error": {"message": "Unknown `file_id` in input content."}}}
        seen = []
        async def upstream(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for msg in ws:
                seen.append(json.loads(msg.data)["input"][0]["file_id"])
                await ws.send_json(message if len(seen) == 1 else {"type": "response.completed"})
            return ws
        app = web.Application()
        app.router.add_get(bridge.PREFIX + "/responses", upstream)
        proxy = web.Application()
        proxy.router.add_get(bridge.PREFIX + "/responses", self.b.route)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        try:
            async with TestServer(app) as server, TestClient(TestServer(proxy)) as client:
                with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                    for attempt in range(2):
                        async with client.ws_connect(bridge.PREFIX + "/responses", headers=self.headers) as ws:
                            await ws.send_json({"type": "response.create", "input": [self.image()]})
                            result = await ws.receive_json()
                            self.assertEqual(result, message if attempt == 0 else {"type": "response.completed"})
            self.assertNotEqual(seen[0], seen[1])
            self.assertEqual(len(self.calls), 2)
        finally:
            await self.b.session.close()

    async def test_http_unknown_file_recovers_once_without_user_retry(self):
        seen = []
        async def upstream(request):
            seen.append((await request.json())["input"][0]["file_id"])
            if len(seen) == 1:
                return web.Response(status=404, text="Invalid input: Unknown `file_id` in input content.")
            return web.Response(text='data: {"type":"response.completed"}\n\n', content_type="text/event-stream")
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", upstream)
        proxy = web.Application()
        proxy.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        try:
            async with TestServer(app) as server, TestClient(TestServer(proxy)) as client:
                with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                    result = await client.post(bridge.PREFIX + "/responses", json={"input": [self.image()]}, headers=self.headers)
                    self.assertEqual(result.status, 200)
                    self.assertIn(b"response.completed", await result.read())
            self.assertEqual(len(seen), 2)
            self.assertNotEqual(seen[0], seen[1])
        finally:
            await self.b.session.close()

    async def test_broken_http_stream_closes_without_second_response(self):
        async def upstream(request):
            await request.read()
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b'data: {"type":"response.created"}\n\n')
            request.transport.close()
            return response
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", upstream)
        proxy = web.Application()
        proxy.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        try:
            async with TestServer(app) as server, TestServer(proxy) as client:
                with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                    reader, writer = await asyncio.open_connection(client.host, client.port)
                    try:
                        writer.write((f"POST {bridge.PREFIX}/responses HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n").encode())
                        await writer.drain()
                        wire = await asyncio.wait_for(reader.read(), timeout=2)
                        self.assertIn(b"HTTP/1.1 200", wire)
                        self.assertEqual(wire.count(b"HTTP/1.1 "), 1, "a second response was appended to an already-started stream")
                        self.assertNotIn(b"response.completed", wire)
                        self.assertFalse(wire.endswith(b"0\r\n\r\n"), "broken stream was marked as cleanly ended")
                    finally:
                        writer.close()
                        await writer.wait_closed()
        finally:
            await self.b.session.close()

    async def test_existing_file_refs_urls_and_text_are_unchanged(self):
        obj = {"input": [{"type": "input_image", "file_id": "file_existing"},
                         {"type": "input_image", "image_url": "https://example.com/image.png"},
                         {"type": "input_text", "text": "data:image/png;base64,..."}]}
        body, ids = await self.b.rewrite(json.dumps(obj).encode(), self.headers, "test")
        self.assertEqual(json.loads(body), obj)
        self.assertEqual(ids, {"file_existing"})
        self.assertEqual(self.calls, [])

    async def test_upload_failure_is_not_cached(self):
        async def fail(*args):
            raise bridge.UploadError("create_file: HTTP 429")
        self.b.upload = fail
        with self.assertRaisesRegex(bridge.UploadError, "429"):
            await self.b.rewrite(json.dumps({"input": [self.image()]}).encode(), self.headers, "test")
        self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)

    async def test_upload_bytes_preserves_status_and_retry_headers(self):
        for status in (401, 403, 429):
            response = SimpleNamespace(status=status, headers={"Retry-After": "9", "WWW-Authenticate": "Bearer"},
                                       read=AsyncMock(return_value=b"upload rejected"))
            context = AsyncMock()
            context.__aenter__.return_value = response
            self.b.session = SimpleNamespace(request=Mock(return_value=context))
            self.b.api_json = AsyncMock(return_value={"file_id": "file_fixture", "upload_url": "https://test.oaiusercontent.com/blob"})
            with self.assertRaises(bridge.UploadError) as failure:
                await bridge.Bridge.upload(self.b, b"image", "image/png", self.headers, "digest")
            self.assertEqual(failure.exception.status, status)
            self.assertEqual(failure.exception.headers["Retry-After"], "9")
            self.assertEqual(failure.exception.headers["WWW-Authenticate"], "Bearer")
            self.assertEqual(self.b.api_json.await_count, 1)

    async def test_failed_batch_cancels_other_uploads_before_returning(self):
        started = asyncio.Event()
        stopped = asyncio.Event()
        release = asyncio.Event()
        async def upload(data, *args):
            if data == b"fail":
                await started.wait()
                raise bridge.UploadError("fixture upload rejected", 429)
            started.set()
            try:
                await release.wait()
                return "file_late_upload"
            finally:
                stopped.set()
        self.b.upload = upload
        raw = json.dumps({"input": [self.image(b"slow"), self.image(b"fail")]}).encode()
        try:
            with self.assertRaisesRegex(bridge.UploadError, "fixture upload rejected"):
                await self.b.rewrite(raw, self.headers, "test")
            self.assertTrue(stopped.is_set(), "the failed request left an upload running")
            self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
        finally:
            release.set()
            await asyncio.sleep(0.01)

    async def test_http_structured_errors_and_fragmented_sse(self):
        error = {"error": {"message": "Failed to download file. File URL is invalid.", "code": "invalid_value"}}
        async def upstream(request):
            await request.read()
            mode = request.headers.get("X-Test-Mode", "normal")
            if mode == "json_error":
                return web.json_response(error, status=400)
            event = {"type": "error", **error} if mode == "sse_error" else {"type": "response.output_text.delta", "delta": "Failed to download file is an error message."}
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            raw = b"data: " + json.dumps(event).encode() + b"\r\n\r\n"
            for part in (raw[:30], raw[30:-3], raw[-3:]):
                await response.write(part)
                await asyncio.sleep(0.01)
            await response.write_eof()
            return response
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", upstream)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        proxy = web.Application()
        proxy.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        try:
            async with TestServer(app) as upstream_server, TestClient(TestServer(proxy)) as client:
                with patch.object(bridge, "ROOT", str(upstream_server.make_url("")).rstrip("/")):
                    for mode, uploads in [("normal", 1), ("normal", 1), ("sse_error", 1), ("normal", 2), ("json_error", 3), ("normal", 4)]:
                        response = await client.post(bridge.PREFIX + "/responses", json={"input": [self.image()]},
                                                     headers={**self.headers, "X-Test-Mode": mode})
                        await response.read()
                        self.assertEqual(response.status, 400 if mode == "json_error" else 200)
                        self.assertEqual(len(self.calls), uploads)
                    async def reject(*args):
                        raise bridge.UploadError("create_file: HTTP 429", 429, {"Retry-After": "7"})
                    self.b.upload = reject
                    response = await client.post(bridge.PREFIX + "/responses", json={"input": [self.image(b"uncached")]}, headers=self.headers)
                    self.assertEqual(response.status, 429)
                    self.assertEqual(response.headers["Retry-After"], "7")
                    await response.read()
        finally:
            await self.b.session.close()

    async def test_real_http_zstd_stream_and_large_websocket(self):
        received = []
        expiry_connections = 0
        async def fake_upstream(request):
            nonlocal expiry_connections
            if request.headers.get("X-Auth-Failure"):
                return web.json_response({"error": {"message": "expired"}}, status=401,
                                         headers={"WWW-Authenticate": "Bearer", "Retry-After": "3"})
            if request.headers.get("Upgrade", "").lower() == "websocket":
                ws = web.WebSocketResponse()
                await ws.prepare(request)
                if request.headers.get("X-Expire-Once"):
                    expiry_connections += 1
                    if expiry_connections == 1:
                        await asyncio.sleep(0.03)
                        await ws.close(code=1001, message=b"idle timeout")
                        return ws
                async for msg in ws:
                    if json.loads(msg.data).get("test_close"):
                        await ws.close(code=1009, message=b"message too big")
                        break
                    received.append(msg.data.encode())
                    await ws.send_json({"type": "response.completed"})
                return ws
            received.append(await request.read())
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b'data: {"type":"response.completed"}\n\n')
            await response.write_eof()
            return response
        upstream_app = web.Application()
        upstream_app.router.add_route("*", "/{path:.*}", fake_upstream)
        upstream_runner = web.AppRunner(upstream_app)
        await upstream_runner.setup()
        upstream_site = web.TCPSite(upstream_runner, "127.0.0.1", 0)
        await upstream_site.start()
        upstream_port = upstream_site._server.sockets[0].getsockname()[1]
        app = web.Application(client_max_size=bridge.LIMIT)
        # This test owns the database outside the app lifecycle.
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        self.b.websocket_session = self.b.session  # Manually owned test sessions.
        app.router.add_route("*", bridge.PREFIX + "/{path:.*}", self.b.route)
        runner = web.AppRunner(app, auto_decompress=False)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        url = f"http://127.0.0.1:{port}{bridge.PREFIX}/responses"
        raw = json.dumps({"input": [self.image(b"X" * 13_000_000)]}).encode()
        self.assertGreater(len(raw), 16_777_216)
        try:
            with patch.object(bridge, "ROOT", f"http://127.0.0.1:{upstream_port}"):
                async with aiohttp.ClientSession() as client:
                    with self.assertRaises(aiohttp.WSServerHandshakeError) as failure:
                        await client.ws_connect(url, headers={"X-Auth-Failure": "true"})
                    self.assertEqual(failure.exception.status, 401)
                    self.assertEqual(failure.exception.headers["WWW-Authenticate"], "Bearer")
                    async with client.post(url, data=zstandard.ZstdCompressor().compress(raw), headers={**self.headers, "Content-Type": "application/json", "Content-Encoding": "zstd"}) as response:
                        self.assertEqual(response.status, 200)
                        self.assertIn(b"response.completed", await response.read())
                    async with client.ws_connect(url) as ws:
                        # Missing account credentials must surface as an error.
                        await ws.send_str(raw.decode())
                        self.assertIn("file_id_bridge_error", (await ws.receive()).data)
                    async with client.ws_connect(url, headers=self.headers) as ws:
                        await ws.send_str(raw.decode())
                        self.assertIn("response.completed", (await ws.receive()).data)
                    async with client.ws_connect(url, headers=self.headers) as ws:
                        await ws.send_json({"test_close": True})
                        close = await ws.receive()
                        self.assertEqual(close.type, aiohttp.WSMsgType.CLOSE)
                        self.assertEqual(close.data, 1009)
                        self.assertEqual(close.extra, "message too big")
                    async with client.ws_connect(url, headers={**self.headers, "X-Expire-Once": "true"}) as ws:
                        await ws.send_json({"input": [self.image(b"renew")]})
                        close = await ws.receive()
                        self.assertEqual(close.type, aiohttp.WSMsgType.CLOSE)
                        self.assertEqual(close.data, 1001)
                    # Only the client reconnects. The cancelled upload is retried
                    # from the client's full input, while completed cache entries survive.
                    async with client.ws_connect(url, headers={**self.headers, "X-Expire-Once": "true"}) as ws:
                        await ws.send_json({"input": [self.image(b"renew")]})
                        self.assertIn("response.completed", (await ws.receive()).data)
            self.assertEqual(expiry_connections, 2)
            self.assertEqual(len(received), 3)
            self.assertTrue(all(len(body) < 200 for body in received))
            self.assertEqual(len(self.calls), 3)
        finally:
            await runner.cleanup()
            await self.b.session.close()
            await upstream_runner.cleanup()


if __name__ == "__main__":
    unittest.main()
