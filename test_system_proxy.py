import unittest
from contextlib import ExitStack
from unittest.mock import patch
import tempfile
from pathlib import Path
import asyncio
import aiohttp
import bridge
from system_proxy import parse_windows, resolve

class Routing(unittest.IsolatedAsyncioTestCase):
    def test_windows(self):
        prefs = parse_windows('http=127.0.0.1:9000;https=127.0.0.1:9001','<local>;*.example.org')
        self.assertEqual(resolve('wss://chatgpt.com',prefs),'http://127.0.0.1:9001')
        self.assertIsNone(resolve('https://images.example.org',prefs))
        self.assertIsNone(resolve('http://localhost:18766',prefs))
        self.assertIsNone(resolve('https://intranet',prefs))
        self.assertEqual(resolve('https://files.oaiusercontent.com',parse_windows('localhost:8000','')),'http://localhost:8000')

    def test_settings(self):
        self.assertIsNone(resolve(bridge.ROOT,({}, [], False)))
        self.assertEqual(resolve(bridge.ROOT,({'http':'http://[::1]:9000'}, [], False)),'http://[::1]:9000')
        for p in [{'socks':'localhost:9000'}, {'http':'http://user:pwd@localhost:8000'}]:
            with self.assertRaises(ValueError):
                resolve(bridge.ROOT,(p,[],False))

    async def test_new_connections_follow_changed_port(self):
        seen = []
        async def fake(reader,writer):
            data = await reader.readuntil(b'\r\n\r\n')
            seen.append((writer.get_extra_info('sockname')[1], data.splitlines()[0]))
            writer.write(b'HTTP/1.1 502 Unavailable\r\nContent-Length: 0\r\n\r\n')
            await writer.drain()
            writer.close()
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as cleanup:
            b=bridge.Bridge(Path(tmp),'system')
            cleanup.callback(b.db.close)
            async with aiohttp.ClientSession() as session:
                b.session=b.websocket_session=session
                for _ in range(2):
                    async with await asyncio.start_server(fake,'127.0.0.1',0) as server:
                        port=server.sockets[0].getsockname()[1]
                        with patch('bridge.system_proxy',return_value=f'http://127.0.0.1:{port}'):
                            with self.assertRaises(bridge.UploadError):
                                await b.api_json('create_file',bridge.ROOT+'/backend-api/files',{}, {})
                            self.assertEqual(seen[-1],(port,b'CONNECT chatgpt.com:443 HTTP/1.1'))
                            with self.assertRaises(aiohttp.ClientHttpProxyError):
                                await b.relay_websocket(type('Req',(),dict(headers={}, raw_path='/backend-api/codex/responses'))())
                            self.assertEqual(seen[-1][0],port)
            self.assertEqual(len(seen),4)
            with patch('bridge.system_proxy',side_effect=AssertionError):
                b.proxy=None
                self.assertIsNone(b.proxy_for(bridge.ROOT))
                b.proxy='http://manual:123'
                self.assertEqual(b.proxy_for(bridge.ROOT),b.proxy)
