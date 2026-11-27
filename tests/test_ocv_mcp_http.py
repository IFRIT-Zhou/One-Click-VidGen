import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/codex_bridge'))
from ocv_mcp.http_transport import create_http_app
from ocv_mcp.server import create_server
from starlette.testclient import TestClient


class HttpTests(unittest.TestCase):
    def test_auth_and_initialize(self):
        # Guide/initialization must work without contacting the production backend.
        token = 'x' * 48
        with TestClient(create_http_app(create_server(None), token)) as client:
            self.assertEqual(client.post('/mcp', json={}).status_code, 401)
            headers = {'Authorization': 'Bearer ' + token,
                       'Accept': 'application/json, text/event-stream'}
            self.assertEqual(client.post('/mcp', headers={**headers, 'Origin': 'https://evil.example'}, json={}).status_code, 403)
            result = client.post('/mcp', headers=headers, json={
                'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                    'protocolVersion': '2025-03-26', 'capabilities': {},
                    'clientInfo': {'name': 'test', 'version': '1'}}})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertIn('serverInfo', result.json()['result'])

    def test_weak_token_rejected(self):
        with self.assertRaises(ValueError):
            create_http_app(create_server(None), 'short')
