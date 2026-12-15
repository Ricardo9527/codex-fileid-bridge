import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

import bridge


class PublicDefaults(unittest.IsolatedAsyncioTestCase):
    async def test_browser_requests_cannot_start_an_upload(self):
        with tempfile.TemporaryDirectory() as state:
            app = bridge.make_app(Path(state), None)
            async with TestClient(TestServer(app)) as client:
                response = await client.post(bridge.PREFIX + "/responses",
                                             headers={"Origin": "https://example.org"}, json={})
                self.assertEqual(response.status, 403)
                self.assertEqual((await (await client.get("/health")).json())["cached_files"], 0)

    def test_default_logs_exclude_sensitive_fields(self):
        capture = io.StringIO()
        with redirect_stdout(capture):
            bridge.emit("request_failed", status=403, detail="secret",
                        body="secret", headers={"Authorization": "secret"},
                        thread_id="secret", proxy="secret", upstream_error={"message": "secret"})
        self.assertNotIn("secret", capture.getvalue())
        self.assertEqual(json.loads(capture.getvalue())["status"], 403)
