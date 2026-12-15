import ast
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

import bridge
import test_pool_isolation as fixtures

THREAD = '00000000-0000-4000-8000-000000000001'
PARENT = '00000000-0000-4000-8000-000000000002'
SECRET = 'DO_NOT_LOG_CREDENTIAL_OR_CONTENT_9248'


class DiagnosticIntegrationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PoolIsolationTests.asyncSetUp
    asyncTearDown = fixtures.PoolIsolationTests.asyncTearDown
    wait_released = fixtures.PoolIsolationTests.wait_released

    async def test_linkage_counts_and_no_sensitive_content_or_query(self):
        headers = {'thread-id': THREAD, 'session_id': PARENT,
                   'x-codex-guardian': 'classifier', 'Authorization': 'Bearer ' + SECRET,
                   'Cookie': SECRET, 'x-arbitrary-secret': SECRET}
        message = {'input': [{'role': 'user', 'content': SECRET}],
                   'client_metadata': {'prediction_source_thread_id': PARENT,
                     'x-codex-turn-metadata': json.dumps({'thread_id': THREAD,
                       'parent_thread_id': PARENT, 'thread_source': 'composer_predictions',
                       'request_kind': 'prewarm', 'ignored_secret': SECRET})}}
        ws = await self.client.ws_connect(bridge.PREFIX + '/responses?secret=' + SECRET, headers=headers)
        await ws.send_json(message)
        self.assertEqual(await ws.receive_json(), message)
        await ws.close()
        await self.wait_released()
        text = (Path(self.temp.name) / 'trace.jsonl').read_text()
        self.assertNotIn(SECRET, text)
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual(len({r['connection_id'] for r in rows}), 1)
        self.assertEqual(rows[0]['event'], 'accepted')
        self.assertEqual(rows[0]['role'], 'guardian_classifier')
        last = rows[-1]
        self.assertEqual(last['event'], 'closed')
        self.assertEqual(last['category'], 'prediction')
        self.assertEqual(last['thread_id'], THREAD)
        self.assertEqual(last['parent_thread_id'], PARENT)
        self.assertEqual(last['client_to_upstream'], 1)
        self.assertEqual(last['upstream_to_client'], 1)

    async def test_diagnostic_write_failure_does_not_interrupt_forwarding(self):
        ws = await self.client.ws_connect(bridge.PREFIX + '/responses')
        original = self.diagnostics.logger.info
        self.diagnostics.logger.info = Mock(side_effect=OSError(SECRET))
        try:
            data = {'input': [], 'fixture': 'still-works'}
            await ws.send_json(data)
            self.assertEqual(await ws.receive_json(), data)
            await ws.close()
            await self.wait_released()
        finally:
            self.diagnostics.logger.info = original


class DiagnosticUnitTests(unittest.TestCase):
    def test_unknown_values_are_not_recorded_and_only_own_log_rotates(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            evidence = root / 'bridge-v2.log'
            evidence.write_text('existing evidence')
            diagnostics = bridge.ConnectionDiagnostics(root / 'trace.jsonl', max_bytes=2200, backup_count=2)
            try:
                for _ in range(15):
                    trace = diagnostics.start({'thread-id': SECRET, 'x-codex-guardian': SECRET})
                    bridge.trace_call(trace, 'observe', {'client_metadata': {
                        'parent_thread_id': SECRET, 'thread_source': SECRET,
                        'x-codex-turn-metadata': SECRET}})
                    bridge.trace_call(trace, 'closed')
                files = list(root.glob('trace.jsonl*'))
                self.assertLessEqual(len(files), 3)
                self.assertGreater(len(files), 1)
                for path in files:
                    text = path.read_text()
                    self.assertNotIn(SECRET, text)
                    for line in text.splitlines():
                        row = json.loads(line)
                        self.assertEqual(row['thread_id'], 'unknown')
                        self.assertEqual(row['category'], 'unknown')
                self.assertEqual(evidence.read_text(), 'existing evidence')
            finally:
                diagnostics.handler.close()

    def test_fd_setup_and_connection_limits_unchanged(self):
        tree = ast.parse(Path(bridge.__file__).read_text())
        function = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                        and n.name == 'configure_file_limit')
        fingerprint = hashlib.sha256(ast.dump(function).encode()).hexdigest()
        self.assertEqual(fingerprint, '3953e9451aec2b8f672012831badfa8aa52386923dde9aae865c89ce4ac96510')
        self.assertEqual(bridge.HTTP_CONNECTION_LIMIT, 0)
        self.assertEqual(bridge.WEBSOCKET_CONNECTION_LIMIT, 0)


if __name__ == '__main__':
    unittest.main()
