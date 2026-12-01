"""OCV MCP 入口开关：隔离的临时目录 + 假的 mcp_server.py（只监听端口），不启动真实 MCP、不连 OCV。"""
from pathlib import Path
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
p.add_argument('--http-token-file'); p.add_argument('--state-dir'); p.add_argument('--allow-generation', action='store_true'); p.add_argument('--allow-upload-root', action='append')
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
        self.assertEqual(cmd[cmd.index('--allow-upload-root') + 1], str(folder.resolve()))

    def test_login_start_writes_and_removes_startup_launcher(self):
        startup = Path(tempfile.mkdtemp())
        (ep.ROOT / 'runtime' / 'python').mkdir(parents=True)
        (ep.ROOT / 'runtime' / 'python' / 'pythonw.exe').write_text('')
        (ep.ROOT / 'tools').mkdir()
        (ep.ROOT / 'tools' / 'ocv_mcp_autostart.py').write_text('')
        with patch.object(ep, '_startup_dir', return_value=startup):
            r = self.client.put('/api/ocv-mcp-endpoint', json={'port': self.port, 'start_at_login': True})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertTrue(r.json()['login_start_installed'])
            text = (startup / ep.STARTUP_NAME).read_text(encoding='utf-16')
            self.assertIn('ocv_mcp_autostart.py', text)
            self.assertIn('pythonw.exe', text)
            r = self.client.put('/api/ocv-mcp-endpoint', json={'port': self.port, 'start_at_login': False})
            self.assertFalse(r.json()['login_start_installed'])
            self.assertFalse((startup / ep.STARTUP_NAME).exists())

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
