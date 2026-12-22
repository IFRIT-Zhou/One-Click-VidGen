"""OCV MCP 入口和升级：临时用户目录，模拟服务，仅升级测试可调用打包 CLI；不启动真实 MCP、不连 OCV。"""
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import local_access, ocv_mcp_endpoint as ep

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
        for m in (patch.dict(os.environ, {'USERPROFILE': str(root)}),
                  patch.object(ep, 'MCP_DIR', root / 'mcp'), patch.object(ep, 'PYTHON', Path(sys.executable)),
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


class UploadUpgradeTests(unittest.TestCase):
    url = '/api/ocv-mcp-endpoint/upgrade-uploads'
    headers = {'X-OCV-Upgrade': '1', 'Sec-Fetch-Site': 'same-origin'}
    body = {'client': 'codex', 'dry_run': False}

    def setUp(self):
        self.local = True
        for p in (patch.object(ep, 'PYTHON', Path(sys.executable)), patch.object(ep, 'SERVER', Path(__file__)),
                  patch.object(ep, 'require_user', return_value={'id': 1}),
                  patch.object(ep, 'local_auth_enabled', side_effect=lambda: self.local),
                  patch.object(local_access, 'local_auth_enabled', side_effect=lambda: self.local)):
            p.start()
            self.addCleanup(p.stop)
        mock_run = patch.object(ep.subprocess, 'run')
        self.run_command = mock_run.start()
        self.addCleanup(mock_run.stop)
        app = FastAPI()
        app.middleware('http')(local_access.local_request_boundary)
        app.include_router(ep.router)
        self.client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 1234))
        self.addCleanup(self.client.close)

    def test_preview_and_apply_only_selected_client(self):
        self.assertNotIn(self.url, self.client.app.openapi()['paths'])
        for client, label in (('codex', 'Codex'), ('workbuddy', 'WorkBuddy'), ('cursor', 'Cursor'),
                              ('claude-desktop', 'Claude 桌面版')):
            for dry_run, status in ((True, 'would_upgrade'), (False, 'upgraded'),
                                    (True, 'skipped'), (False, 'already_live')):
                with self.subTest(client=client, status=status):
                    result = {'client': label, 'status': status, 'reason': '检查结果'}
                    output = {**result, 'backup': '备份路径', 'args': ['private'], 'config': 'private'}
                    self.run_command.return_value.stdout = json.dumps(output, ensure_ascii=False).encode()
                    self.run_command.reset_mock()
                    reply = self.client.post(self.url, headers=self.headers, json={'client': client, 'dry_run': dry_run})
                    self.assertEqual(reply.status_code, 200, reply.text)
                    self.assertEqual(reply.headers.get('cache-control'), 'no-store')
                    if status == 'upgraded':
                        result['backup'] = '备份路径'
                    self.assertEqual(reply.json(), result)
                    self.run_command.assert_called_once()
                    args, kwargs = self.run_command.call_args
                    expected = [str(ep.PYTHON), str(ep.SERVER), '--upgrade-uploads', client, '--json']
                    self.assertEqual(args, (expected + (['--dry-run'] if dry_run else []),))
                    self.assertTrue(kwargs['check'])
                    self.assertEqual(kwargs['stdin'], subprocess.DEVNULL)

    def test_only_explicit_local_requests(self):
        for headers in ({}, {'X-OCV-Upgrade': '0'}, {**self.headers, 'Origin': 'https://example.com'},
                        {**self.headers, 'Sec-Fetch-Site': 'cross-site'}, {**self.headers, 'Sec-Fetch-Site': 'same-site'},
                        {**self.headers, 'Host': 'example.com'}, {**self.headers, 'X-Forwarded-For': '192.0.2.2'}):
            self.assertEqual(self.client.post(self.url, json=self.body, headers=headers).status_code, 403)
        remote = TestClient(self.client.app, base_url='http://127.0.0.1', client=('192.0.2.2', 1234))
        self.addCleanup(remote.close)
        self.assertEqual(remote.post(self.url, json=self.body, headers=self.headers).status_code, 403)
        self.local = False
        self.assertEqual(self.client.post(self.url, json=self.body, headers=self.headers).status_code, 409)
        self.run_command.assert_not_called()

    def test_no_extra_arguments_or_implicit_write(self):
        for data in ([], {}, {'client': 'codex'}, {'dry_run': False}, {**self.body, 'dry_run': 'false'},
                     {**self.body, 'dry_run': 0}, {**self.body, 'client': ['codex', 'cursor']},
                     {**self.body, 'client': '--register'}, {**self.body, 'client': 'claude-code'},
                     {**self.body, 'path': 'private'}, {**self.body, 'args': ['--allow-generation']}):
            reply = self.client.post(self.url, json=data, headers=self.headers)
            self.assertEqual(reply.status_code, 400)
            self.assertNotIn('private', reply.text)
        self.assertEqual(self.client.post(self.url + '?client=cursor', json=self.body, headers=self.headers).status_code, 400)
        self.run_command.assert_not_called()

    def test_errors_and_inconsistent_reports_are_not_forwarded(self):
        for output in (b'private', b'[]', b'{"client":"Codex","status":"would_upgrade","reason":"private"}',
                       b'{"client":"Cursor","status":"upgraded","reason":"private"}', PermissionError('private'),
                       subprocess.TimeoutExpired('private', 30), subprocess.CalledProcessError(1, 'private')):
            self.run_command.side_effect = output if isinstance(output, Exception) else None
            self.run_command.return_value.stdout = output
            reply = self.client.post(self.url, json=self.body, headers=self.headers)
            self.assertEqual(reply.status_code, 409)
            self.assertNotIn('private', reply.text)

    def test_registration_stays_separate_and_keeps_partial_reports(self):
        report = {'clients': [{'client': 'Cursor', 'status': 'failed'}]}
        self.run_command.return_value.stdout = json.dumps(report).encode()
        self.assertEqual(self.client.post('/api/ocv-mcp-endpoint/register-clients').json(), report)
        args, kwargs = self.run_command.call_args
        self.assertEqual(args, ([str(ep.PYTHON), str(ep.SERVER), '--register', '--json'],))
        self.assertFalse(kwargs['check'])


@unittest.skipUnless(ep.PYTHON.is_file() and ep.SERVER.is_file(), '未安装打包 MCP 运行环境')
class PackagedUpgradeTests(unittest.TestCase):
    def test_upgrade_only_temporary_codex_using_connector_cli(self):
        app = FastAPI()
        app.middleware('http')(local_access.local_request_boundary)
        app.include_router(ep.router)
        client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 1234))
        self.addCleanup(client.close)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'USERPROFILE': tmp, 'CODEX_HOME': tmp, 'PYTHONDONTWRITEBYTECODE': '1'}), \
                patch.object(local_access, 'local_auth_enabled', return_value=True), \
                patch.object(ep, 'local_auth_enabled', return_value=True), \
                patch.object(ep, 'require_user', return_value={'id': 1}):
            config = Path(tmp) / 'config.toml'
            original = ep.local_client_config()['codex'].replace('--use-app-settings', '--allow-generation').encode()
            config.write_bytes(original)

            def submit(dry_run):
                reply = client.post(UploadUpgradeTests.url, headers=UploadUpgradeTests.headers,
                                    json={'client': 'codex', 'dry_run': dry_run})
                self.assertEqual(reply.status_code, 200, reply.text)
                return reply.json()

            self.assertEqual(submit(True)['status'], 'would_upgrade')
            self.assertEqual(list(Path(tmp).iterdir()), [config])
            self.assertEqual(config.read_bytes(), original)
            result = submit(False)
            self.assertEqual(result['status'], 'upgraded')
            backup = Path(result['backup'])
            self.assertEqual(backup.parent, config.parent)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(config.read_bytes(), original.replace(b'"--allow-generation"', b'"--use-app-uploads", "--allow-generation"'))


if __name__ == '__main__':
    unittest.main()
