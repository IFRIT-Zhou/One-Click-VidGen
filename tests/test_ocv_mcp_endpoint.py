"""OCV MCP 入口开关：隔离的临时目录 + 假的 mcp_server.py（只监听端口），不启动真实 MCP、不连 OCV。"""
from pathlib import Path
import json
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import ocv_mcp_endpoint as ep

FAKE = '''import argparse, socket, time
p = argparse.ArgumentParser(); p.add_argument('--transport'); p.add_argument('--http-port', type=int)
p.add_argument('--http-token-file'); p.add_argument('--state-dir'); p.add_argument('--allow-generation', action='store_true'); p.add_argument('--use-app-uploads', action='store_true'); p.add_argument('--exit-with-ocv', action='store_true')
a = p.parse_args(); s = socket.socket(); s.bind(('127.0.0.1', a.http_port)); s.listen(); time.sleep(120)
'''


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


class EndpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'mcp').mkdir()
        server = root / 'mcp_server.py'
        server.write_text(FAKE, encoding='utf-8')
        self.local = True
        for m in (patch.object(ep, 'MCP_DIR', root / 'mcp'), patch.object(ep, 'PYTHON', Path(sys.executable)),
                  patch.object(ep, 'SERVER', server), patch.object(ep, 'TOKEN', root / 'mcp' / 'token.txt'),
                  patch.object(ep, 'SETTINGS', root / 'settings.json'), patch.object(ep, 'ROOT', root),
                  patch.object(ep, 'require_user', return_value={'id': 1}),
                  patch.object(ep, 'local_auth_enabled', side_effect=lambda: self.local)):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(ep.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.port = free_port()
        self.addCleanup(lambda: self.client.post('/api/ocv-mcp-endpoint/stop'))

    def test_save_start_copy_stop(self):
        r = self.client.put('/api/ocv-mcp-endpoint', json={'auto_start': True, 'port': self.port, 'allow_generation': True})
        self.assertEqual(r.json()['settings']['port'], self.port)
        self.assertFalse(r.json()['running'])
        r = self.client.post('/api/ocv-mcp-endpoint/start')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['running'])
        entry = next(e for e in r.json()['entries'] if e['port'] == self.port)
        self.assertTrue(entry['allow_generation'])
        info = self.client.post('/api/ocv-mcp-endpoint/connection-info').json()
        self.assertEqual(info['url'], f'http://127.0.0.1:{self.port}/mcp')
        self.assertTrue(info['value'].startswith('Bearer ') and len(info['value']) > 40)
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/start').status_code, 200)  # already running: no second process
        self.assertEqual(sum(e['port'] == self.port for e in ep._entries()), 1)
        r = self.client.post('/api/ocv-mcp-endpoint/stop').json()
        self.assertEqual(r['stopped'], 1)
        for _ in range(20):
            if not ep._listening(self.port):
                break
            time.sleep(0.1)
        self.assertFalse(ep._listening(self.port))

    def test_refuses_a_port_used_by_another_program(self):
        other = socket.socket()
        other.bind(('127.0.0.1', self.port))
        other.listen()
        self.addCleanup(other.close)
        self.client.put('/api/ocv-mcp-endpoint', json={'auto_start': False, 'port': self.port, 'allow_generation': False})
        r = self.client.post('/api/ocv-mcp-endpoint/start')
        self.assertEqual(r.status_code, 409)
        self.assertIn('占用', r.json()['detail'])
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/stop').json()['stopped'], 0)

    def test_upload_roots_validated_and_passed(self):
        folder = ep.ROOT / 'refs'
        folder.mkdir()
        bad = self.client.put('/api/ocv-mcp-endpoint', json={'auto_start': False, 'port': self.port, 'allow_generation': False,
                                                             'upload_roots': [str(Path(folder.anchor))]})
        self.assertEqual(bad.status_code, 422)
        missing = self.client.put('/api/ocv-mcp-endpoint', json={'port': self.port, 'upload_roots': [str(folder / 'nope')]})
        self.assertEqual(missing.status_code, 422)
        ok = self.client.put('/api/ocv-mcp-endpoint', json={'port': self.port, 'upload_roots': [str(folder), str(folder), '']})
        self.assertEqual(ok.json()['settings']['upload_roots'], [str(folder.resolve())])
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/start').status_code, 200)
        import psutil
        entry = next(e for e in ep._entries() if e['port'] == self.port)
        cmd = psutil.Process(entry['pid']).cmdline()
        self.assertIn('--use-app-uploads', cmd)
        self.assertTrue(entry['live_uploads'])
        self.assertNotIn('--allow-upload-root', cmd)
        self.assertNotIn(str(folder.resolve()), cmd)

    def test_missing_saved_folder_does_not_hide_other_grants_or_reset_settings(self):
        url = '/api/ocv-mcp-endpoint'
        available, offline = ep.ROOT / 'refs', ep.ROOT / 'removable'
        available.mkdir()
        offline.mkdir()
        settings = {'auto_start': True, 'port': self.port, 'allow_generation': True,
                    'upload_roots': [str(available.resolve()), str(offline.resolve())]}
        self.assertEqual(self.client.put(url, json=settings).status_code, 200)
        offline.rmdir()
        self.assertEqual(self.client.get(url).json()['settings'], settings)
        # Showing a disconnected drive is not permission to save it again.
        self.assertEqual(self.client.put(url, json=settings).status_code, 422)
        self.assertEqual(ep._settings(), settings)
        cleared = {**settings, 'upload_roots': []}
        self.assertEqual(self.client.put(url, json=cleared).json()['settings'], cleared)
        offline.mkdir()
        self.assertEqual(self.client.get(url).json()['settings'], cleared)

    def test_retired_login_option_is_tolerated_and_local_config_offered(self):
        ep.SETTINGS.write_text('{"port": %d, "allow_generation": true, "start_at_login": true}' % self.port, encoding='utf-8')
        body = self.client.get('/api/ocv-mcp-endpoint').json()
        self.assertTrue(body['settings']['allow_generation'])
        self.assertNotIn('start_at_login', body['settings'])
        local = body['local_client']
        self.assertEqual(local['args'][-1], '--use-app-settings')
        self.assertIn('claude mcp add', local['claude_code'])
        self.assertIn('[mcp_servers.ocv]', local['codex'])
        self.assertEqual(json.loads(local['json']), {'mcpServers': {'ocv': {
            'command': str(ep.PYTHON), 'args': [str(ep.SERVER), '--use-app-settings']}}})

    def test_entry_is_told_to_close_with_ocv(self):
        ep._save({'auto_start': False, 'port': self.port, 'allow_generation': False})
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/start').status_code, 200)
        import psutil
        entry = next(e for e in ep._entries() if e['port'] == self.port)
        self.assertIn('--exit-with-ocv', psutil.Process(entry['pid']).cmdline())

    def test_cleanup_failure_does_not_block_auto_start(self):
        ep._save({'auto_start': True, 'port': self.port, 'allow_generation': False})
        with patch.object(ep, '_remove_login_launcher', side_effect=PermissionError('locked')), \
                patch.object(ep.threading, 'Timer', lambda delay, fn: type('T', (), {'start': lambda self: fn()})()):
            ep._startup()
        self.assertTrue(ep._listening(self.port))

    def test_non_object_settings_fall_back_to_safe_defaults(self):
        for text in ('null', '[]', '7'):
            ep.SETTINGS.write_text(text, encoding='utf-8')
            settings = self.client.get('/api/ocv-mcp-endpoint').json()['settings']
            self.assertFalse(settings['allow_generation'])
            self.assertEqual(settings['upload_roots'], [])

    def test_account_mode_is_refused(self):
        self.local = False
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/start').status_code, 409)
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/connection-info').status_code, 409)
        self.assertFalse(self.client.get('/api/ocv-mcp-endpoint').json()['local_mode'])

    def test_auto_start_on_backend_startup(self):
        ep._save({'auto_start': True, 'port': self.port, 'allow_generation': False})
        with patch.object(ep.threading, 'Timer', lambda delay, fn: type('T', (), {'start': lambda self: fn()})()):
            ep._startup()
        self.assertTrue(ep._listening(self.port))
        ep._save({'auto_start': False, 'port': self.port, 'allow_generation': False})


if __name__ == '__main__':
    unittest.main()
