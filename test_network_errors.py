"""Network boundary messages: proxy reachability versus upstream route failure."""
import asyncio
import socket
import ssl
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import bridge


class NetworkErrors(unittest.IsolatedAsyncioTestCase):
    def connector(self, cause):
        key = SimpleNamespace(host='chatgpt.com', port=443, ssl=True, is_ssl=True)
        return aiohttp.ClientConnectorError(key, cause)

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.b = bridge.Bridge(Path(self.temp.name), 'http://127.0.0.1:7897')

    async def asyncTearDown(self):
        if self.b.websocket_session:
            await self.b.websocket_session.close()
        self.b.db.close()
        self.temp.cleanup()

    async def test_observed_connection_reset_returns_explanatory_502(self):
        self.b.http = AsyncMock(side_effect=self.connector(ConnectionResetError()))
        app = web.Application(); app.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        async with TestClient(TestServer(app)) as client:
            response = await client.post(bridge.PREFIX + '/responses', json={})
            result = (await response.json())['error']
        self.assertEqual(response.status, 502)
        self.assertEqual(result['type'], 'upstream_network_error')
        for expected in ['经代理 127.0.0.1:7897', 'chatgpt.com:443', '连接被重置', '切换当前代理节点']:
            self.assertIn(expected, result['message'])
        self.assertNotIn('[None]', result['message'])
        self.assertNotIn('代理连接失败', result['message'])

    async def test_unreachable_proxy_is_identified_before_websocket_upgrade(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        self.b.proxy = f'http://127.0.0.1:{port}'
        self.b.websocket_session = aiohttp.ClientSession()
        app = web.Application(); app.router.add_get(bridge.PREFIX + '/responses', self.b.route)
        async with TestClient(TestServer(app)) as client:
            response = await client.get(bridge.PREFIX + '/responses', headers={'Upgrade': 'websocket'})
            result = (await response.json())['error']
        self.assertEqual(response.status, 502)
        self.assertIn('代理连接失败', result['message'])
        self.assertIn(str(port), result['message'])
        self.assertIn('代理软件是否运行', result['message'])
        self.assertEqual(self.b.websocket_slots_used, 0)

    async def test_direct_connection_does_not_suggest_a_proxy_node(self):
        message = bridge.connection_failure_message(self.connector(ConnectionResetError()), None)
        self.assertIn('直连', message)
        self.assertNotIn('代理', message)

    async def test_local_data_error_remains_a_bridge_error(self):
        self.b.http = AsyncMock(side_effect=ValueError('invalid JSON fixture'))
        app = web.Application(); app.router.add_post(bridge.PREFIX + '/responses', self.b.route)
        async with TestClient(TestServer(app)) as client:
            response = await client.post(bridge.PREFIX + '/responses', json={})
            result = (await response.json())['error']
        self.assertEqual(result['type'], 'file_id_bridge_error')
        self.assertNotIn('代理', result['message'])

    async def test_certificate_error_has_precise_reason(self):
        key = SimpleNamespace(host='chatgpt.com', port=443, ssl=True, is_ssl=True)
        error = aiohttp.ClientConnectorCertificateError(key, ssl.CertificateError('fixture cert'))
        message = bridge.connection_failure_message(error, self.b.proxy)
        self.assertIn('TLS证书校验失败', message)
        self.assertNotIn('连接被重置', message)

    async def test_dns_failure_reports_the_target_and_resolution_stage(self):
        key = SimpleNamespace(host='chatgpt.com', port=443, ssl=True, is_ssl=True)
        error = aiohttp.ClientConnectorDNSError(key, socket.gaierror(socket.EAI_NONAME, 'fixture'))
        message = bridge.connection_failure_message(error, self.b.proxy)
        self.assertIn('chatgpt.com:443', message)
        self.assertIn('DNS解析失败', message)

    async def test_proxy_tunnel_auth_failure_is_distinct_from_upstream_auth(self):
        error = aiohttp.ClientHttpProxyError(None, (), status=407, message='fixture')
        message = bridge.connection_failure_message(error, self.b.proxy)
        self.assertIn('代理隧道建立失败', message)
        self.assertIn('HTTP 407', message)
        self.assertIn('代理认证配置', message)

    async def test_upload_failure_context_hides_proxy_and_signed_url_secrets(self):
        self.b.proxy = 'http://username:password@127.0.0.1:7897/?token=proxy-secret'
        result = self.b.upload_transport_error('upload_bytes', TimeoutError(),
            target='https://sdmnt.example.oaiusercontent.com/private/file?sig=signed-secret')
        text = str(result)
        self.assertIn('upload_bytes', text)
        self.assertIn('sdmnt.example.oaiusercontent.com:443', text)
        self.assertIn('连接超时', text)
        for secret in ['username', 'password', 'proxy-secret', 'signed-secret', '/private/file']:
            self.assertNotIn(secret, text)

    async def test_non_connect_timeouts_keep_their_actual_stage(self):
        self.assertIsNone(bridge.connection_failure_message(bridge.HttpUpstreamTimeout('JSON response body'), self.b.proxy))
        self.assertIsNone(bridge.connection_failure_message(bridge.DownstreamWriteTimeout('client stopped reading'), self.b.proxy))
        self.assertIn('经代理', bridge.connection_failure_message(aiohttp.ConnectionTimeoutError(), self.b.proxy))
