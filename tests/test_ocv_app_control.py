"""AI 启动 OCV 与共用权限设置：全部打桩，不真正启动任何进程。Run with runtime/ocv_mcp Python."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
from ocv_mcp import server as app  # noqa: E402  (app start lives in server.py)
from ocv_mcp.contracts import MCP_TOOL_NAMES  # noqa: E402
from ocv_mcp.server import TOOLS  # noqa: E402
from ocv_mcp.server import app_settings  # noqa: E402


class AppControlTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn('ocv_start_app', {t.name for t in TOOLS})
        self.assertIn('ocv_start_app', MCP_TOOL_NAMES)

    def test_running_ocv_is_left_alone(self):
        with patch.object(app, '_health', return_value={'ok': True}), patch.object(app, '_listening', return_value=True), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'):
            result = app.app_start()
        self.assertFalse(result['started'])
        popen.assert_not_called()

    def test_stopped_ocv_is_started_once_and_waited_for(self):
        answers = iter([None, None, {'ok': True}])
        with patch.object(app, '_health', side_effect=lambda *_: next(answers, {'ok': True})), \
                patch.object(app, '_listening', return_value=False), patch.object(app.time, 'sleep'), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'), \
                patch.object(app, 'LOG', Path(tempfile.mkdtemp()) / 'ai_start.log'):
            result = app.app_start()
        self.assertTrue(result['started'] and result['ocv_running'])
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][-1], str(app.START_SCRIPT))

    def test_busy_port_never_launches_second_copy(self):
        with patch.object(app, '_health', return_value=None), patch.object(app, '_listening', return_value=True), \
                patch.object(app.time, 'sleep'), patch.object(app.time, 'time', side_effect=[0, 0, 100]), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'):
            result = app.app_start()
        popen.assert_not_called()
        self.assertFalse(result['started'])


class WatchOcvTests(unittest.TestCase):
    def test_exits_only_after_backend_gone_for_several_checks(self):
        from ocv_mcp import server
        seen = []
        states = iter([True, False, False, True, False, False, False])
        with patch.object(server, '_listening', side_effect=lambda port: next(states)), \
                patch('os._exit', side_effect=lambda code: seen.append(code) or (_ for _ in ()).throw(SystemExit)), \
                patch('time.sleep'), patch('threading.Thread') as thread:
            server.watch_ocv('http://127.0.0.1:8010', misses_allowed=3)
            loop = thread.call_args.kwargs['target']
            with self.assertRaises(SystemExit):
                loop()
        self.assertEqual(seen, [0])  # a brief gap (restart) did not close it; three misses in a row did


class AppSettingsTests(unittest.TestCase):
    def test_reads_saved_permissions_and_ignores_bad_entries(self):
        import json
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'workspace/settings').mkdir(parents=True)
        (tmp / 'workspace/settings/ocv_mcp_endpoint.json').write_text(json.dumps(
            {'allow_generation': True, 'upload_roots': [str(tmp / 'media'), 'relative', str(tmp / 'missing')]}), encoding='utf-8')
        (tmp / 'media').mkdir()
        saved = app_settings(tmp)
        self.assertTrue(saved['allow_generation'])
        self.assertEqual(saved['upload_roots'], [(tmp / 'media').resolve()])

    def test_rejects_drive_home_and_ocv_root_like_settings_page(self):
        import json
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'workspace/settings').mkdir(parents=True)
        drive = Path(tmp.anchor)
        (tmp / 'ok').mkdir()
        (tmp / 'workspace/settings/ocv_mcp_endpoint.json').write_text(json.dumps(
            {'allow_generation': 'yes', 'upload_roots': [str(drive), str(Path.home()), str(tmp), str(tmp / 'ok'), str(tmp / 'ok'), 5]}), encoding='utf-8')
        saved = app_settings(tmp)
        self.assertFalse(saved['allow_generation'])  # only a real boolean true grants generation
        self.assertEqual(saved['upload_roots'], [(tmp / 'ok').resolve()])

    def test_broken_file_allows_nothing(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'workspace/settings').mkdir(parents=True)
        (tmp / 'workspace/settings/ocv_mcp_endpoint.json').write_text('[1, 2]', encoding='utf-8')
        self.assertEqual(app_settings(tmp), {'allow_generation': False, 'upload_roots': []})

    def test_missing_file_allows_nothing(self):
        self.assertEqual(app_settings(Path(tempfile.mkdtemp())), {'allow_generation': False, 'upload_roots': []})


if __name__ == '__main__':
    unittest.main()
