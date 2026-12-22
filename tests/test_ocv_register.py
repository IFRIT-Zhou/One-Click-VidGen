"""Auto-registration with local AI tools: temp home folders only, no real configs, no real CLIs. Run with runtime/ocv_mcp Python."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
from ocv_mcp import server as reg  # noqa: E402  (registration lives in server.py)


class RegisterTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        env = {'USERPROFILE': str(self.home), 'CODEX_HOME': ''}
        for p in (patch.dict(os.environ, env), patch.object(reg.shutil, 'which', return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def status(self, result, client):
        return next(r for r in result['clients'] if r['client'] == client)['status']

    def test_nothing_installed_changes_nothing(self):
        result = reg.register_clients()
        self.assertTrue(all(r['status'] == 'not_installed' for r in result['clients']))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_codex_appends_section_once_and_backs_up(self):
        cfg = self.home / '.codex' / 'config.toml'
        cfg.parent.mkdir()
        cfg.write_text('model = "x"\n[mcp_servers.other]\ncommand = "a"\n', encoding='utf-8')
        self.assertEqual(self.status(reg.register_clients(), 'Codex'), 'registered')
        text = cfg.read_text(encoding='utf-8')
        self.assertIn('[mcp_servers.other]', text)
        self.assertEqual(text.count('[mcp_servers.ocv]'), 1)
        self.assertIn('--use-app-settings', text)
        self.assertEqual(len(list(cfg.parent.glob('config.toml.ocv-backup-*'))), 1)
        self.assertEqual(self.status(reg.register_clients(), 'Codex'), 'already_registered')
        self.assertEqual(cfg.read_text(encoding='utf-8').count('[mcp_servers.ocv]'), 1)

    def test_existing_custom_ocv_entry_is_kept(self):
        cfg = self.home / '.codex' / 'config.toml'
        cfg.parent.mkdir()
        original = '[mcp_servers.ocv]\ncommand = "custom"\n'
        cfg.write_text(original, encoding='utf-8')
        self.assertEqual(self.status(reg.register_clients(), 'Codex'), 'already_registered')
        self.assertEqual(cfg.read_text(encoding='utf-8'), original)

    def test_json_clients_merge_without_touching_other_servers(self):
        (self.home / '.cursor').mkdir()
        cursor = self.home / '.cursor' / 'mcp.json'
        cursor.write_text(json.dumps({'mcpServers': {'keep': {'command': 'k'}}, 'other': 1}), encoding='utf-8')
        desktop_dir = self.home / 'AppData' / 'Roaming' / 'Claude'
        desktop_dir.mkdir(parents=True)
        result = reg.register_clients()
        self.assertEqual(self.status(result, 'Cursor'), 'registered')
        self.assertEqual(self.status(result, 'Claude 桌面版'), 'registered')
        data = json.loads(cursor.read_text(encoding='utf-8'))
        self.assertEqual(set(data['mcpServers']), {'keep', 'ocv'})
        self.assertEqual(data['other'], 1)
        self.assertIn('ocv', json.loads((desktop_dir / 'claude_desktop_config.json').read_text(encoding='utf-8'))['mcpServers'])

    def test_workbuddy_user_scope_only_and_dry_run(self):
        # A project's .workbuddy or the CodeBuddy IDE is not the WorkBuddy user profile.
        (self.home / '.codebuddy').mkdir()
        project = self.home / '示例 工作区'
        (project / '.workbuddy').mkdir(parents=True)
        self.assertEqual(self.status(reg.register_clients(project), 'WorkBuddy'), 'not_installed')
        config = self.home / '.workbuddy' / 'mcp.json'
        config.parent.mkdir()
        self.assertEqual(self.status(reg.register_clients(project, dry_run=True), 'WorkBuddy'), 'would_register')
        self.assertFalse(config.exists())
        result = reg.register_clients(project)
        self.assertEqual(self.status(result, 'WorkBuddy'), 'registered')
        self.assertIn('ocv_connection', result['next_step'])
        server = json.loads(config.read_text(encoding='utf-8'))['mcpServers']['ocv']
        self.assertEqual(server, {'command': result['command'], 'args': [str(project / 'plugins/codex_bridge/mcp_server.py'), '--use-app-settings']})
        self.assertEqual(list((project / '.workbuddy').iterdir()), [])
        self.assertEqual(list((self.home / '.codebuddy').iterdir()), [])

    def test_workbuddy_backup_merge_and_moved_install(self):
        config = self.home / '.workbuddy' / 'mcp.json'
        config.parent.mkdir()
        original = b'{"mcpServers":{"other":{"command":"keep"}},"option":true}'
        config.write_bytes(original)
        args = ['--read-only']
        result = reg.register_clients(self.home / 'OCV', extra_args=args)
        row = next(item for item in result['clients'] if item['client'] == 'WorkBuddy')
        self.assertEqual(Path(row['backup']).read_bytes(), original)
        saved = config.read_bytes()
        data = json.loads(saved)
        self.assertEqual(data['mcpServers']['other'], {'command': 'keep'})
        self.assertTrue(data['option'])
        self.assertIn('--read-only', data['mcpServers']['ocv']['args'])
        self.assertEqual(self.status(reg.register_clients(self.home / 'OCV', extra_args=args), 'WorkBuddy'), 'already_registered')
        moved = reg.register_clients(self.home / 'new', extra_args=args)
        self.assertTrue(next(item for item in moved['clients'] if item['client'] == 'WorkBuddy')['unverified'])
        self.assertNotIn('已登记到', moved['next_step'])
        self.assertEqual(config.read_bytes(), saved)
        self.assertEqual(len(list(config.parent.glob('*.ocv-backup-*'))), 1)

    def test_workbuddy_unknown_file_or_custom_entry_never_replaced(self):
        config = self.home / '.workbuddy' / 'mcp.json'
        config.parent.mkdir()
        for raw, status in [('{"mcpServers":[]}', 'skipped'), ('{ /* note */ }', 'skipped'),
                            ('{"mcpServers":{"ocv":{"url":"http://localhost/"}}}', 'already_registered')]:
            config.write_text(raw, encoding='utf-8')
            self.assertEqual(self.status(reg.register_clients(), 'WorkBuddy'), status)
            self.assertEqual(config.read_text(encoding='utf-8'), raw)

    def test_broken_json_is_not_overwritten(self):
        (self.home / '.cursor').mkdir()
        cursor = self.home / '.cursor' / 'mcp.json'
        cursor.write_text('{broken', encoding='utf-8')
        self.assertEqual(self.status(reg.register_clients(), 'Cursor'), 'skipped')
        self.assertEqual(cursor.read_text(encoding='utf-8'), '{broken')

    def test_dry_run_edits_nothing(self):
        (self.home / '.codex').mkdir()
        result = reg.register_clients(dry_run=True)
        self.assertEqual(self.status(result, 'Codex'), 'would_register')
        self.assertFalse((self.home / '.codex' / 'config.toml').exists())
        self.assertIn('演练', result['next_step'])

    def test_setup_permissions_are_kept_in_registration(self):
        (self.home / '.codex').mkdir()
        (self.home / '.cursor').mkdir()
        reg.register_clients(extra_args=['--read-only', '--allow-upload-root', 'D:/media'])
        codex = (self.home / '.codex' / 'config.toml').read_text(encoding='utf-8')
        self.assertIn('"--read-only"', codex)
        self.assertIn('"D:/media"', codex)
        cursor = json.loads((self.home / '.cursor' / 'mcp.json').read_text(encoding='utf-8'))
        self.assertIn('--read-only', cursor['mcpServers']['ocv']['args'])

    def test_existing_entry_with_other_permissions_is_reported_not_rewritten(self):
        cfg = self.home / '.codex' / 'config.toml'
        cfg.parent.mkdir()
        original = '[mcp_servers.ocv]\ncommand = "py"\nargs = ["server.py", "--use-app-settings"]\n'
        cfg.write_text(original, encoding='utf-8')
        row = next(r for r in reg.register_clients(extra_args=['--read-only'])['clients'] if r['client'] == 'Codex')
        self.assertTrue(row.get('differs'))
        self.assertEqual(cfg.read_text(encoding='utf-8'), original)
        same = next(r for r in reg.register_clients()['clients'] if r['client'] == 'Codex')
        self.assertFalse(same.get('differs'))

    def test_narrowing_upload_folder_is_reported(self):
        (self.home / '.codex').mkdir()
        reg.register_clients(extra_args=['--allow-upload-root', 'D:/all'])
        cfg = (self.home / '.codex' / 'config.toml').read_text(encoding='utf-8')
        result = reg.register_clients(extra_args=['--allow-upload-root', 'D:/one-project'])
        row = next(r for r in result['clients'] if r['client'] == 'Codex')
        self.assertTrue(row.get('differs'))
        self.assertIn('旧权限仍然有效', row['reason'])
        self.assertTrue(result['attention'])
        self.assertNotIn('已登记到', result['next_step'])
        self.assertEqual((self.home / '.codex' / 'config.toml').read_text(encoding='utf-8'), cfg)
        same = next(r for r in reg.register_clients(extra_args=['--allow-upload-root', 'D:\\all\\'])['clients'] if r['client'] == 'Codex')
        self.assertFalse(same.get('differs'))  # same folder written differently is not a change

    def test_unreadable_existing_entry_is_unverified(self):
        cfg = self.home / '.codex' / 'config.toml'
        cfg.parent.mkdir()
        cfg.write_text("[mcp_servers.ocv]\ncommand = 'py'\nargs = 'server.py'\n", encoding='utf-8')  # not a list
        row = next(r for r in reg.register_clients(extra_args=['--read-only'])['clients'] if r['client'] == 'Codex')
        self.assertTrue(row.get('unverified'))
        self.assertIn('原权限未核实', row['reason'])

    def codex_file(self, text):
        cfg = self.home / '.codex' / 'config.toml'
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_bytes(text.encode('utf-8'))
        return cfg

    def test_codex_upload_upgrade_is_surgical_explicit_and_idempotent(self):
        command, (script, _) = reg.server_command()
        # Other server uses exactly the same script. Leave it, tool policy, BOM and CRLF alone.
        script = "'" + Path(script).as_posix() + "'"
        entry = (f"command = '{Path(command).as_posix()}'\r\nargs = [ # 旧配置\r\n  {script},\r\n"
                 f"  '--allow-generation', '--allow-upload-file', '{self.home / '一.wav'}',\r\n"
                 f"  '--allow-upload-root', '{self.home}',\r\n]\r\n")
        before = '\ufeff[mcp_servers.other]\r\n' + entry + '[mcp_servers.ocv]\r\n'
        after = '[mcp_servers.ocv.tools.ocv_commit]\r\napproval = "ask"\r\n'
        cfg = self.codex_file(before + entry + after)
        initial = cfg.read_bytes()
        self.assertIn('固定模式', str(reg.register_clients()['attention']))
        self.assertEqual(reg.upgrade_uploads('codex', dry_run=True)['status'], 'would_upgrade')
        self.assertEqual(cfg.read_bytes(), initial)
        self.assertEqual(list(cfg.parent.iterdir()), [cfg])
        row = reg.upgrade_uploads('codex', dry_run=False)
        self.assertEqual(row['status'], 'upgraded', row)
        self.assertEqual(Path(row['backup']).read_bytes(), initial)
        expected = before + entry.replace(script, script + ', "--use-app-uploads"') + after
        self.assertEqual(cfg.read_bytes(), expected.encode())
        self.assertEqual(reg.upgrade_uploads('codex', dry_run=False)['status'], 'already_live')
        self.assertEqual(len(list(cfg.parent.iterdir())), 2)
        self.assertEqual(cfg.read_bytes(), expected.encode())

    def test_upgrade_only_the_selected_client_preserves_no_generation(self):
        command, (script, _) = reg.server_command()
        data = {'mcpServers': {'other': {'args': [script]}, 'ocv': {'command': command, 'args': [script]}}}
        original = json.dumps(data).encode()
        for client in ('cursor', 'workbuddy', 'claude-desktop'):
            cfg = reg.UPLOAD_CLIENTS[client][1]()
            cfg.parent.mkdir(parents=True)
            cfg.write_bytes(original)
        for client in ('cursor', 'workbuddy', 'claude-desktop'):
            cfg = reg.UPLOAD_CLIENTS[client][1]()
            self.assertEqual(cfg.read_bytes(), original)
            self.assertEqual(reg.upgrade_uploads(client, dry_run=False)['status'], 'upgraded')
            changed = json.loads(cfg.read_bytes())
            self.assertEqual(changed['mcpServers']['ocv']['args'].pop(), '--use-app-uploads')
            self.assertEqual(changed, data)
            self.assertEqual(reg.upgrade_uploads(client, dry_run=True)['status'], 'already_live')

    def test_custom_or_ambiguous_connections_skipped_without_writes(self):
        command, (script, _) = reg.server_command()
        cfg = self.home / '.cursor' / 'mcp.json'
        cfg.parent.mkdir()
        for fields in ({'command': 'other'}, {'args': ['other']}, {'type': 'http'}, {'enabled': False},
                       {'disabled': True}, {'url': 'x'}, {'args': [script, '--allow-upload-file']},
                       {'args': [script, '--read-only']}, {'args': [script, '--cookie-file', 'x']},
                       {'args': [script, '--base-url', 'http://localhost:8010']}, {'env': {'X': 'secret'}},
                       {'args': [script, '--custom']}, {'args': [script, '--allow-upload-root', '--read-only']}):
            payload = {'command': command, 'args': [script], **fields}
            raw = json.dumps({'mcpServers': {'ocv': payload}}).encode()
            for original in (raw, raw.replace(b'"ocv":', b'"ocv": {}, "ocv":')):
                cfg.write_bytes(original)
                response = reg.upgrade_uploads('cursor', dry_run=False)
                self.assertEqual(response['status'], 'skipped', fields)
                self.assertNotIn('secret', str(response))
                self.assertEqual(cfg.read_bytes(), original)
                self.assertEqual(list(cfg.parent.iterdir()), [cfg])

    def test_upload_upgrade_conflicting_edit_or_link_not_overwritten(self):
        command, (script, _) = reg.server_command()
        cfg = self.codex_file(f"[mcp_servers.ocv]\ncommand = '{command}'\nargs = ['{script}']\n")
        original = cfg.read_bytes()
        backup = reg._backup
        def edit(path):
            saved = backup(path)
            path.write_bytes(original + b'# external edit')
            return saved
        with patch.object(reg, '_backup', side_effect=edit):
            self.assertEqual(reg.upgrade_uploads('codex', dry_run=False)['status'], 'skipped')
        self.assertEqual(cfg.read_bytes(), original + b'# external edit')
        os.link(cfg, self.home / 'link')
        self.assertEqual(reg.upgrade_uploads('codex', dry_run=False)['status'], 'skipped')
        self.assertEqual(cfg.read_bytes(), original + b'# external edit')

    def test_cli_upload_upgrade_not_global_registration_or_generation(self):
        import io
        command, (script, _) = reg.server_command()
        cfg = self.codex_file(f"[mcp_servers.ocv]\ncommand = '{command}'\nargs = ['{script}']\n")
        with patch.object(reg, 'register_clients') as register, patch.object(reg, 'Adapter') as adapter:
            for flags, expected in [(['--dry-run'], 'would_upgrade'), ([], 'upgraded'), ([], 'already_live')]:
                with patch.object(sys, 'argv', ['mcp_server.py', '--upgrade-uploads', 'codex', '--json', *flags]), \
                        patch('sys.stdout', new_callable=io.StringIO) as output:
                    reg.main()
                self.assertEqual(json.loads(output.getvalue())['status'], expected)
            register.assert_not_called()
            adapter.assert_not_called()
            args = reg._toml.loads(cfg.read_text(encoding='utf-8'))['mcp_servers']['ocv']['args']
            with patch.object(sys, 'argv', [*args, '--check']), \
                    patch.object(reg, 'app_settings', return_value={'allow_generation': True, 'upload_roots': [self.home]}), \
                    patch('sys.stdout', new_callable=io.StringIO):
                adapter.return_value.status.return_value = {}
                reg.main()
                self.assertEqual(adapter.call_args.kwargs['app_uploads'](), [self.home])
            self.assertFalse(adapter.call_args.kwargs['allow_generation'])
            self.assertFalse(adapter.call_args.kwargs['allow_delete'])
            self.assertEqual(reg.server_command(extra_args=['--use-app-uploads'])[1], args)

    def test_other_legal_spellings_of_existing_ocv_are_recognised_and_left_byte_identical(self):
        for text in ("[mcp_servers.'ocv']\ncommand = 'py'\nargs = ['server.py', '--use-app-settings']\n",
                     '[mcp_servers]\nocv = { command = "py", args = ["server.py", "--use-app-settings"] }\n',
                     'mcp_servers.ocv.command = "py"\nmcp_servers.ocv.args = ["server.py", "--use-app-settings"]\n',
                     '[mcp_servers.ocv.tools.ocv_commit]\napproval = "ask"\n'):
            cfg = self.codex_file(text)
            row = next(r for r in reg.register_clients()['clients'] if r['client'] == 'Codex')
            self.assertEqual(row['status'], 'already_registered', text)
            self.assertEqual(cfg.read_bytes(), text.encode('utf-8'))
            self.assertEqual(list(cfg.parent.glob('*.ocv-backup-*')), [])

    def test_unparseable_or_unsafe_codex_config_is_never_written(self):
        for text in ('this is [not toml\n',
                     'mcp_servers = { other = { command = "x" } }\n'):  # appending a table here would break the file
            cfg = self.codex_file(text)
            row = next(r for r in reg.register_clients()['clients'] if r['client'] == 'Codex')
            self.assertEqual(row['status'], 'skipped', text)
            self.assertEqual(cfg.read_bytes(), text.encode('utf-8'))

    def test_vendored_toml_parser_works_without_installed_tomli(self):
        import builtins
        import sys as _sys
        real_import = builtins.__import__

        def no_toml(name, *args, **kwargs):
            if name in ('tomllib', 'tomli'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)
        saved = _sys.modules.pop('tomli', None)
        try:
            with patch('builtins.__import__', side_effect=no_toml):
                parser = reg._load_toml()
            self.assertIsNotNone(parser)
            self.assertIn('backend/vendor/tomli', parser.__file__.replace('\\', '/'))
            self.assertEqual(parser.loads("[mcp_servers.'ocv']\nargs = ['a']\n")['mcp_servers']['ocv']['args'], ['a'])
        finally:
            _sys.modules.pop('tomli', None)
            if saved is not None:
                _sys.modules['tomli'] = saved

    def test_missing_toml_parser_writes_nothing(self):
        cfg = self.codex_file('model = "x"\n')
        with patch.object(reg, '_toml', None):
            row = next(r for r in reg.register_clients()['clients'] if r['client'] == 'Codex')
        self.assertEqual(row['status'], 'skipped')
        self.assertEqual(cfg.read_text(encoding='utf-8'), 'model = "x"\n')

    def test_cli_passes_setup_flags_and_read_only_wins_over_app_settings(self):
        from ocv_mcp import server
        with patch.object(sys, 'argv', ['mcp_server.py', '--use-app-settings', '--read-only', '--register']), \
                patch.object(reg, 'register_clients', return_value={'clients': [], 'next_step': '', 'not_covered': ''}) as called:
            with self.assertRaises(SystemExit):
                server.main()
        self.assertEqual(called.call_args.kwargs['extra_args'], ['--read-only'])
        with patch.object(sys, 'argv', ['mcp_server.py', '--use-app-settings', '--read-only', '--check']), \
                patch.object(server, 'app_settings', return_value={'allow_generation': True, 'upload_roots': []}), \
                patch.object(server, 'Adapter') as adapter:
            adapter.return_value.status.return_value = {}
            server.main()
        kwargs = adapter.call_args.kwargs
        self.assertTrue(kwargs['read_only'])  # the adapter then refuses every edit and generation

    def test_claude_code_uses_official_cli(self):
        calls = []

        class Done:
            def __init__(self, code):
                self.returncode, self.stdout, self.stderr = code, '', ''

        def fake_run(cmd, **kw):
            calls.append(cmd[1:3])
            return Done(1 if cmd[2] == 'get' else 0)
        with patch.object(reg.shutil, 'which', side_effect=lambda n: 'claude.exe' if n == 'claude' else None), \
                patch.object(reg.subprocess, 'run', side_effect=fake_run):
            self.assertEqual(self.status(reg.register_clients(), 'Claude Code'), 'registered')
        self.assertEqual(calls, [['mcp', 'get'], ['mcp', 'add']])

    def test_claude_code_existing_entry_is_never_assumed_equal(self):
        class Done:
            returncode, stdout, stderr = 0, 'ocv:\n  Args: server.py --use-app-settings', ''
        with patch.object(reg.shutil, 'which', side_effect=lambda n: 'claude.exe' if n == 'claude' else None), \
                patch.object(reg.subprocess, 'run', return_value=Done()):
            row = next(r for r in reg.register_clients()['clients'] if r['client'] == 'Claude Code')
        self.assertTrue(row.get('unverified'))


if __name__ == '__main__':
    unittest.main()
