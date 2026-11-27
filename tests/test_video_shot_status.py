"""轻量各镜状态接口：隔离临时项目，不启动后台、不调用模型。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import video_studio as studio


class ShotStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.id = '9' * 32
        project = root / '1' / self.id
        project.mkdir(parents=True)
        big_prompt = '很长的提示词' * 5000
        shots = [
            dict(id='s1', kind='video', start=0, end=5, duration=5, image='a.png', image_status='completed',
                 video_status='failed', video_error='渠道超时', image_prompt=big_prompt,
                 video_generation_options={'backend': 'comfyui'}),
            dict(id='s2', kind='video', start=5, end=9, duration=4, image_status='completed', video_status='completed',
                 video_request={'backend': 'vibe'}, image_prompt=big_prompt),
            dict(id='s3', kind='static', start=9, end=12, duration=3, image_status='failed', image_error='超时' * 200,
                 design_needs_review=True, audio_timing_adjustment={'needs_review': True}, image_prompt=big_prompt),
            dict(id='s4', kind='video', start=12, end=15, duration=3, image_status='completed', video_status='pending',
                 video_queued=True),
        ]
        record = dict(id=self.id, revision=7, status='video_review', updated_at=1.0, shots=shots, scenes=[], logs=['x'] * 100,
                      creation_parameters={'use_cloud_image_pool': True, 'method': 'ican', 'language_route': 'personal',
                                           'video_generation_backend': 'cloud_h3'},
                      export={'status': 'idle'})
        (project / 'record.json').write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        self.full_size = len(json.dumps(record, ensure_ascii=False))
        for m in (patch.object(studio, 'ROOT', root), patch.object(studio, 'require_user', return_value={'id': 1})):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(studio.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.url = f'/api/video-studio/{self.id}/shot-status'

    def test_compact_rows_flags_and_routes(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertLess(len(r.content), self.full_size / 20)
        self.assertFalse(data['unchanged'])
        rows = {s['id']: s for s in data['shots']}
        self.assertEqual(rows['s1']['video_backend'], 'comfyui')
        self.assertEqual(rows['s1']['video_error'], '渠道超时')
        self.assertNotIn('video_progress', rows['s1'])
        self.assertEqual(rows['s2']['adopted'], 'vibe')
        self.assertIsNone(rows['s3']['video_backend'])
        self.assertEqual(rows['s3']['attention'], ['design_needs_review', 'audio_timing_needs_review'])
        self.assertLessEqual(len(rows['s3']['image_error']), 161)
        self.assertEqual(rows['s4']['video_backend'], 'cloud_h3')
        self.assertTrue(rows['s4']['video_queued'])
        self.assertNotIn('image_prompt', rows['s1'])
        self.assertEqual(data['routes'], {'image': 'pool', 'image_method': 'ican', 'image_profile': None,
                                          'language': 'personal', 'video_default': 'cloud_h3'})
        self.assertEqual(data['counts'], {'failed': 1, 'unknown': 1, 'static': 1, 'pending': 1})  # s2 has no clip file: read() marks it unknown

    def test_filter_and_unchanged(self):
        data = self.client.get(self.url, params={'ids': 's2, s9'}).json()
        self.assertEqual([s['id'] for s in data['shots']], ['s2'])
        self.assertEqual(data['missing_ids'], ['s9'])
        revision = self.client.get(self.url).json()['revision']
        same = self.client.get(self.url, params={'since_revision': revision}).json()
        self.assertTrue(same['unchanged'])
        self.assertNotIn('shots', same)
        self.assertFalse(self.client.get(self.url, params={'since_revision': revision - 1}).json()['unchanged'])


if __name__ == '__main__':
    unittest.main()
