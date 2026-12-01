"""AI 启动 OCV 与开机自启入口：全部打桩，不真正启动任何进程。Run with runtime/ocv_mcp Python."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
sys.path.insert(0, str(ROOT / 'tools'))
from ocv_mcp import app_control as app  # noqa: E402
from ocv_mcp.contracts import MCP_TOOL_NAMES  # noqa: E402
from ocv_mcp.server import TOOLS  # noqa: E402
import ocv_mcp_autostart as autostart  # noqa: E402


class AppControlTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn('ocv_start_app', {t.name for t in TOOLS})
        self.assertIn('ocv_start_app', MCP_TOOL_NAMES)

    def test_running_ocv_is_left_alone(self):
        with patch.object(app, '_health', return_value={'ok': True}), patch.object(app, '_listening', return_value=True), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'):
            result = app.start()
        self.assertFalse(result['started'])
        popen.assert_not_called()

    def test_stopped_ocv_is_started_once_and_waited_for(self):
        answers = iter([None, None, {'ok': True}])
        with patch.object(app, '_health', side_effect=lambda *_: next(answers, {'ok': True})), \
                patch.object(app, '_listening', return_value=False), patch.object(app.time, 'sleep'), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'), \
                patch.object(app, 'LOG', Path(tempfile.mkdtemp()) / 'ai_start.log'):
            result = app.start()
        self.assertTrue(result['started'] and result['ocv_running'])
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(popen.call_args.args[0][-1], str(app.START_SCRIPT))

    def test_busy_port_never_launches_second_copy(self):
        with patch.object(app, '_health', return_value=None), patch.object(app, '_listening', return_value=True), \
                patch.object(app.time, 'sleep'), patch.object(app.time, 'time', side_effect=[0, 0, 100]), \
                patch.object(app.subprocess, 'Popen') as popen, patch.object(app.os, 'name', 'nt'):
            result = app.start()
        popen.assert_not_called()
        self.assertFalse(result['started'])


class AutostartTests(unittest.TestCase):
    def test_starts_entry_with_saved_settings_unless_port_busy(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / 'mcp' / 'Scripts').mkdir(parents=True)
        (tmp / 'mcp' / 'Scripts' / 'python.exe').write_text('')
        settings = tmp / 'settings.json'
        import json
        settings.write_text(json.dumps({'port': 8099, 'allow_generation': True, 'upload_roots': [str(tmp)]}), encoding='utf-8')
        with patch.object(autostart, 'MCP_DIR', tmp / 'mcp'), patch.object(autostart, 'SETTINGS', settings), \
                patch.object(autostart, 'TOKEN', tmp / 'mcp' / 'token.txt'), patch.object(autostart.subprocess, 'Popen') as popen:
            self.assertEqual(autostart.main(), 0)
            args = popen.call_args.args[0]
            self.assertIn('8099', args)
            self.assertIn('--allow-generation', args)
            self.assertIn('--allow-upload-root', args)
            self.assertTrue((tmp / 'mcp' / 'token.txt').is_file())


if __name__ == '__main__':
    unittest.main()
