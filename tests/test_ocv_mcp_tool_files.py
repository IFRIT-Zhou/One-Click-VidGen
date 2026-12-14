"""MCP file boundaries for the standalone tools. Run with runtime/ocv_mcp Python; no OCV needed.

- uploads from OCV's AI work folder are trusted only inside the signed-in user's own folder;
- downloads larger than the 8 MB inline preview can be fetched in full over HTTP, own assets only."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'plugins/codex_bridge'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from starlette.testclient import TestClient  # noqa: E402

from ocv_mcp.adapter import Adapter  # noqa: E402
from ocv_mcp.server import create_http_app, create_server  # noqa: E402
from test_ocv_mcp import FakeBackend, application_schema  # noqa: E402

TOKEN = 't' * 48


class ToolFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = application_schema()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.backend = FakeBackend(self.schema)
        self.adapter = Adapter('http://127.0.0.1:8010', self.folder / 'state', transport_factory=lambda: self.backend)
        self.adapter.work_root = self.folder / 'agent_work'

    def file(self, relative, size=16):
        path = self.folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\x89PNG' + b'0' * size)
        return path

    def test_only_the_current_users_work_folder_is_trusted(self):
        own = self.file('agent_work/1/tools/video/vid_x/frame.png')
        other = self.file('agent_work/2/tools/video/vid_y/frame.png')
        loose = self.file('agent_work/frame.png')
        self.assertTrue(self.adapter.upload_preflight(str(own))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(other))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(loose))['allowed'])
        self.backend.user = 2  # another account signs in on the same OCV
        self.assertTrue(self.adapter.upload_preflight(str(other))['allowed'])
        self.assertFalse(self.adapter.upload_preflight(str(own))['allowed'])


    def test_own_downloaded_asset_can_be_uploaded_again(self):
        client, owner = self.adapter.connect()
        folder = self.adapter.state.folder / 'assets' / owner
        folder.mkdir(parents=True, exist_ok=True)
        image = folder / 'studio.png'
        image.write_bytes(b'\x89PNG' + b'0' * 32)
        asset = self.adapter.state.add_asset(owner, image, 'image/png')
        self.assertEqual(self.adapter.upload_file({'local_path': asset['uri']}), image.resolve())
        self.assertTrue(self.adapter.upload_preflight(asset['uri'])['allowed'])
        self.backend.user = 2  # someone else's session cannot reuse it
        self.assertFalse(self.adapter.upload_preflight(asset['uri'])['allowed'])
        self.assertFalse(self.adapter.upload_preflight('ocv://assets/' + 'f' * 32)['allowed'])


    def test_tts_resume_is_priced_from_the_task_itself(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder / 'gen', transport_factory=lambda: self.backend,
                          allow_generation=True)
        task = {'engine': 'qwen', 'resume_kind': 'continue', 'status': 'unknown', 'resume_available': True}
        original = self.backend.call

        def call(method, path, **kwargs):
            if path.startswith('/api/agent/tools/tts/'):
                return dict(task)
            return original(method, path, **kwargs)
        self.backend.call = call
        args = {'path': {'task_id': 'tts_0123456789abcdef'}, 'body': {'start_generation': True}}
        with self.assertRaisesRegex(ValueError, 'start_generation'):
            adapter.prepare('ocv_agent_tts_resume', args, 'request_wrong_engine')
        task.update(engine='cluster', resume_kind='first_submit')
        plan = adapter.prepare('ocv_agent_tts_resume', args, 'request_first_submit')
        self.assertIn('第一次付费提交', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        with self.assertRaisesRegex(ValueError, '不能同时'):
            adapter.prepare('ocv_agent_tts_resume', {**args, 'body': {'start_generation': True, 'resend_unknown': True}},
                            'request_both_flags')

    def big_asset(self):
        client, owner = self.adapter.connect()
        folder = self.adapter.state.folder / 'assets' / owner
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'clip.mp4'
        path.write_bytes(b'v' * (9 * 1024 * 1024))
        return self.adapter.state.add_asset(owner, path, 'video/mp4')

    def test_large_asset_full_download_over_http(self):
        asset = self.big_asset()
        self.assertEqual(asset['http_download'], f"/assets/{asset['asset_id']}")
        with self.assertRaisesRegex(ValueError, '8 MB'):
            self.adapter.asset(asset['asset_id'])
        with TestClient(create_http_app(create_server(self.adapter), TOKEN, self.adapter)) as client:
            self.assertEqual(client.get(asset['http_download']).status_code, 401)
            self.assertEqual(client.get(asset['http_download'], headers={
                'Authorization': 'Bearer ' + TOKEN, 'Origin': 'https://evil.example'}).status_code, 403)
            response = client.get(asset['http_download'], headers={'Authorization': 'Bearer ' + TOKEN})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.content), 9 * 1024 * 1024)
            self.backend.user = 2  # another OCV account cannot fetch it
            self.assertEqual(client.get(asset['http_download'],
                                        headers={'Authorization': 'Bearer ' + TOKEN}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
