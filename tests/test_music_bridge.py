"""Standalone music analysis: actual upload ids, isolated files and no model/service calls."""
import asyncio
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient

from backend.app import agent_tools, editor, music_analysis
from plugins.codex_bridge.ocv_mcp.contracts import bind
from plugins.codex_bridge.ocv_mcp.guidance import read_guide


OP = 'ocv_agent_music_analyze'
URL = '/api/agent/tools/music/analyze'


class MusicToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.start(patch.object(editor, 'PROJECT_ROOT', Path(self.tmp.name).resolve()))
        self.start(patch.object(editor, 'EDITOR_DIR', Path(self.tmp.name) / 'editor'))
        self.start(patch.object(editor, 'record_media_asset'))
        self.user = self.start(patch.object(agent_tools, 'require_user', return_value={'id': 7}))
        app = FastAPI()
        app.include_router(agent_tools.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def start(self, mocked):
        self.addCleanup(mocked.stop)
        return mocked.start()

    def upload(self, name='测试音乐.wav', content=b'invalid'):
        return asyncio.run(editor.save_upload(7, UploadFile(io.BytesIO(content), filename=name)))['id']

    def test_operation_is_read_only_documented_and_requires_a_user_asset(self):
        bound, _ = bind(self.client.app.openapi())
        op, schema = bound[OP]
        self.assertEqual((op.method, op.path, op.access), ('POST', URL, 'read'))
        body = schema['properties']['body']
        self.assertEqual(body['required'], ['audio_id'])
        self.assertFalse(body['additionalProperties'])
        self.assertEqual(body['properties']['duration_s']['maximum'], 300)
        self.assertIn('target_s', body['properties'])
        self.assertNotIn(OP, bind({'paths': {}})[0])
        for topic in ('start', 'capabilities', 'assets'):
            self.assertIn(OP, read_guide(topic)['content'])

    def test_uploaded_audio_uses_clip_relative_time_and_preserves_original(self):
        music = io.BytesIO()
        with wave.open(music, 'wb') as dest:
            dest.setparams((1, 2, 16000, 0, 'NONE', ''))
            dest.writeframes(b'\x00\x00' * 12000 + b'\x00\x50' * 200 + b'\x00\x00' * 3800)
        asset = self.upload(content=music.getvalue())
        response = self.client.post(URL, json={'audio_id': asset, 'fps': 24, 'start_s': .5, 'duration_s': 2})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertAlmostEqual(result['duration_s'], .5, places=3)
        self.assertEqual(result['frame_count'], 12)
        self.assertAlmostEqual(result['events'][0]['time_s'], .25, delta=.03)
        self.assertEqual(result['events'][0]['frame'], 6)
        self.assertNotIn('edit_suggestions', result)
        edited = self.client.post(URL, json={'audio_id': asset, 'start_s': .5, 'target_s': 2})
        self.assertEqual(edited.status_code, 200, edited.text)
        suggestions = edited.json()['edit_suggestions']
        self.assertEqual(suggestions['target_s'], 2)
        self.assertTrue(suggestions['reaches_file_end'])
        self.assertEqual((suggestions['status'], suggestions['candidates']), ('no_match', []))
        self.assertEqual(editor.upload_path(7, asset).read_bytes(), music.getvalue())
        self.assertNotIn(self.tmp.name, response.text)

    def test_motion_example_preserves_every_peak_and_full_energy_curve(self):
        asset = self.upload()
        events = [dict(time_s=i/5, strength=(i % 5 + 1)/5) for i in range(67)]
        expected = dict(events=events, energy_step_s=.5, energy_dbfs=[-20.] * 30, tempo=None)
        with patch.object(music_analysis, 'analyze_music', return_value=expected.copy()):
            response = self.client.post(URL, json={'audio_id': asset, 'duration_s': 15, 'fps': 24})
            self.assertEqual(response.json(), expected)

    def test_does_not_read_paths_other_accounts_or_non_audio(self):
        asset = self.upload()
        image = self.upload(name='photo.png')
        with patch.object(music_analysis, 'analyze_music') as analyze:
            for invalid in (str(editor.upload_path(7, asset)), '../' + asset, '..\\' + asset,
                            'https://example.invalid/audio.wav', 'C:music.wav', 'music.wav:stream.wav', image):
                with self.subTest(invalid=invalid):
                    self.assertEqual(self.client.post(URL, json={'audio_id': invalid}).status_code, 422)
            self.user.return_value = {'id': 8}
            self.assertEqual(self.client.post(URL, json={'audio_id': asset}).status_code, 404)
            self.assertFalse(editor.user_upload_dir(8, create=False).exists())
            analyze.assert_not_called()

    def test_invalid_windows_and_unexpected_fields_are_rejected_before_decoding(self):
        asset = self.upload()
        with patch.object(music_analysis, 'analyze_music') as analyze:
            for invalid in ({'start_s': -1}, {'duration_s': 0}, {'duration_s': 301}, {'fps': 121},
                            {'target_s': .1}, {'target_s': 601}, {'target_s': True}, {'max_events': 8},
                            {'fps': True}, {'local_path': 'a.wav'}):
                self.assertEqual(self.client.post(URL, json={'audio_id': asset, **invalid}).status_code, 422)
            analyze.assert_not_called()

    def test_busy_and_decode_error_leave_the_next_request_available(self):
        body = {'audio_id': self.upload()}
        with agent_tools._MUSIC_LOCK:
            self.assertEqual(self.client.post(URL, json=body).status_code, 429)
        with patch.object(music_analysis, 'analyze_music', side_effect=[ValueError('音频不完整'), {'events': []}]):
            response = self.client.post(URL, json=body)
            self.assertEqual(response.status_code, 422)
            self.assertEqual(response.json()['detail'], '音频不完整')
            self.assertEqual(self.client.post(URL, json=body).json(), {'events': []})
