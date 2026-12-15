"""Independent red-team fixtures: synthetic data and loopback only."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock, Mock
from types import SimpleNamespace
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDict
import zstandard
import bridge

class DataRedTeam(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bridge-redteam-data-")
        self.b = bridge.Bridge(Path(self.temp.name), None)
        self.uploads = []
        self.headers = CIMultiDict({"Authorization": "Bearer SYNTHETIC-SECRET-REDTEAM", "ChatGPT-Account-Id": "synthetic-account"})
        async def upload(data, mime, headers, digest):
            self.uploads.append(data)
            return "file_synthetic_" + str(len(self.uploads))
        self.b.upload = upload
        self.b.file_presence = AsyncMock(return_value="missing")
    async def asyncTearDown(self):
        if self.b.session is not None:
            await self.b.session.close()
        self.b.db.close()
        self.temp.cleanup()
    def image(self):
        return {"type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(b"synthetic").decode()}
    async def test_tool_schema_example_is_not_an_input_image(self):
        payload = {"input": [{"role": "user", "content": [{"type": "input_text", "text": "Describe the tool schema"}]}],
                   "tools": [{"type": "function", "name": "make_image_item", "parameters": {
                       "type": "object", "properties": {"item": {"type": "object", "default": self.image()}}}}]}
        encoded, _ = await self.b.rewrite(json.dumps(payload).encode(), self.headers, "redteam")
        self.assertEqual(json.loads(encoded)["tools"], payload["tools"], "Tool schema data must not be uploaded or rewritten")
        self.assertEqual(self.uploads, [])
    async def test_upload_error_does_not_log_client_bearer(self):
        async def upstream(request):
            return web.json_response({"error": "Rejected authorization: " + request.headers["Authorization"]}, status=401)
        target = web.Application()
        target.router.add_post("/files", upstream)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        events = []
        async with TestServer(target) as server:
            async def rejected(*args):
                return await self.b.api_json("create_file", str(server.make_url("/files")), self.headers, {})
            self.b.upload = rejected
            with patch.object(bridge, "emit", side_effect=lambda event, **fields: events.append((event, fields))):
                async with TestClient(TestServer(app)) as client:
                    r = await client.post(bridge.PREFIX + "/responses", headers=self.headers, json={"input": [self.image()]})
                    await r.read()
                    self.assertEqual(r.status, 401)
        self.assertNotIn("SYNTHETIC-SECRET-REDTEAM", json.dumps(events), "No bearer credential should reach a log")
    async def test_sse_cr_delimiter_invalidates_expired_reference(self):
        event = {"type": "error", "error": {"message": "Unknown file_id file_synthetic_1"}}
        frame = b"data: " + json.dumps(event).encode() + b"\r\r"
        async def upstream(request):
            await request.read()
            return web.Response(body=frame, headers={"Content-Type": "text/event-stream"})
        target = web.Application()
        target.router.add_post(bridge.PREFIX + "/responses", upstream)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        async with TestServer(target) as server, TestClient(TestServer(app)) as client:
            with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                r = await client.post(bridge.PREFIX + "/responses", headers=self.headers, json={"input": [self.image()]})
                self.assertEqual(await r.read(), frame)
        self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0,
                         "A valid CR-delimited SSE error must invalidate the stale cache")
    async def test_account_isolation_and_completed_upload_dedup(self):
        payload = json.dumps({"input": [self.image(), self.image()]}).encode()
        account_b = CIMultiDict(self.headers)
        account_b["ChatGPT-Account-Id"] = "synthetic-account-b"
        outputs = await asyncio.gather(self.b.rewrite(payload, self.headers, "redteam"), self.b.rewrite(payload, account_b, "redteam"))
        self.assertEqual(len(self.uploads), 2)
        self.assertFalse(outputs[0][1] & outputs[1][1])
    async def test_sse_mixed_and_fragmented_line_endings(self):
        endings = [b"\r\n\r\n", b"\r\n\n", b"\r\n\r", b"\n\r\n", b"\n\n", b"\n\r", b"\r\r\n", b"\r\r"]
        ending = b""
        async def upstream(request):
            await request.read()
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(b'data: {"type":"error","error":{"message":"Unknown file_id synthetic"}}')
            for byte in ending:
                await response.write(bytes([byte]))
                await asyncio.sleep(0.005)
            await response.write_eof()
            return response
        target = web.Application()
        target.router.add_post(bridge.PREFIX + "/responses", upstream)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        async with TestServer(target) as server, TestClient(TestServer(app)) as client:
            with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")):
                for ending in endings:
                    with self.subTest(ending=repr(ending)):
                        self.b.db.execute("DELETE FROM files")
                        self.b.db.commit()
                        r = await client.post(bridge.PREFIX + "/responses", headers=self.headers, json={"input": [self.image()]})
                        await r.read()
                        self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
    async def test_zstd_expansion_is_bounded_before_image_processing(self):
        packed = zstandard.ZstdCompressor().compress(b"x" * 2048)
        request = SimpleNamespace(read=AsyncMock(return_value=packed), content_type="application/json",
                                  headers=CIMultiDict({"Content-Encoding": "zstd"}))
        with patch.object(bridge, "LIMIT", 64):
            with self.assertRaisesRegex(bridge.UploadError, "Decompressed request exceeds"):
                await self.b.http(request)
        self.assertEqual(self.uploads, [])
    async def test_single_crlf_does_not_end_fragmented_multiline_json_event(self):
        gate = asyncio.Event()
        partial_sent = asyncio.Event()
        first = b'data: {"type":"error",\r\n'
        second = b'data: "error":{"message":"Unknown file_id synthetic"}}\r\n\r\n'
        async def upstream(request):
            await request.read()
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
            await response.prepare(request)
            await response.write(first[:-1])
            await asyncio.sleep(0.005)
            await response.write(first[-1:])
            partial_sent.set()
            await gate.wait()
            await response.write(second[:-3])
            for byte in second[-3:]:
                await asyncio.sleep(0.005)
                await response.write(bytes([byte]))
            await response.write_eof()
            return response
        target = web.Application()
        target.router.add_post(bridge.PREFIX + "/responses", upstream)
        self.b.session = aiohttp.ClientSession(auto_decompress=False)
        app = web.Application()
        app.router.add_post(bridge.PREFIX + "/responses", self.b.route)
        events = []
        async with TestServer(target) as server, TestClient(TestServer(app)) as client:
            with patch.object(bridge, "ROOT", str(server.make_url("")).rstrip("/")), \
                 patch.object(bridge, "emit", side_effect=lambda event, **fields: events.append(event)):
                r = await client.post(bridge.PREFIX + "/responses", headers=self.headers, json={"input": [self.image()]})
                await asyncio.wait_for(partial_sent.wait(), 2)
                try:
                    self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 1)
                    self.assertNotIn("upstream_sse_event_unparsed", events)
                finally:
                    gate.set()
                self.assertEqual(await asyncio.wait_for(r.read(), 2), first + second)
        self.assertEqual(self.b.db.execute("SELECT COUNT(*) FROM files").fetchone()[0], 0)
        self.assertNotIn("upstream_sse_event_unparsed", events)
    async def test_create_file_cannot_redirect_upload_to_external_host(self):
        self.b.api_json = AsyncMock(return_value={"file_id": "synthetic-file", "upload_url": "https://chatgpt.com.attacker.invalid/estuary/upload_content_bytes"})
        self.b.session = Mock()
        self.b.session.close = AsyncMock()
        with self.assertRaisesRegex(bridge.UploadError, "unrecognized upload destination"):
            await bridge.Bridge.upload(self.b, b"synthetic", "image/png", self.headers, "00")
        self.b.session.request.assert_not_called()
if __name__ == "__main__":
    unittest.main()
