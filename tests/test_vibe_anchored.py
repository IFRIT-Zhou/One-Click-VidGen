"""锚定原图动效 integration: isolated temp project, no OCR/RMBG weights, no model or image calls."""
import json
import math
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from backend.app import image_layer_packs as packs, vibe_preview as pre, vibe_adoption as choice, video_studio as studio
from backend.app import vibe_cloud
from backend.app.vibe_anchored import service, analyze as analyzer


def fake_analyze(case: Path):
    shot = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
    with Image.open(case / shot['source']) as im:
        W, H = im.size
    rep = {'tag': shot['tag'], 'canvas': [W, H], 'timings': {}, 'elements': [
        {'id': 'title_1', 'type': 'title', 'box': [20, 10, 140, 34], 'text': '甲组数据', 'size': 24},
        {'id': 'text_1', 'type': 'text', 'box': [20, 50, 120, 66], 'text': '乙组结果', 'size': 16}]}
    (case / 'work' / 'elements.json').write_text(json.dumps(rep, ensure_ascii=False), encoding='utf-8')
    return rep


class AnchoredTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.id = '8' * 32
        self.p = root / '1' / self.id
        self.p.mkdir(parents=True)
        im = Image.new('RGB', (320, 180), '#123456')
        d = ImageDraw.Draw(im)
        d.rectangle([20, 10, 140, 34], fill='#ffffff')
        d.rectangle([20, 50, 120, 66], fill='#ffcc00')
        im.save(self.p / 'card.png')
        with wave.open(str(self.p / 'voice.wav'), 'wb') as f:
            f.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            cycle = struct.pack('<40h', *[round(8000 * math.sin(2 * math.pi * i / 40)) for i in range(40)])
            f.writeframes(cycle * 1600)
        cues = [dict(slide_id='A', text='甲组数据', start=0, end=1.2), dict(slide_id='B', text='乙组结果', start=1.2, end=2.4)]
        shot = dict(id='s1', kind='static', image='card.png', image_status='completed', start=0, end=2.4, duration=2.4,
                    source_subtitles=cues, slide_ids=['A', 'B'], video_prompt='')
        rec = dict(id=self.id, status='image_review', revision=1, shots=[shot], scenes=cues, audio='voice.wav',
                   subtitles='sub.srt', settings={'ratio': '16:9', 'name': 'Synthetic'}, creation_parameters={}, logs=[])
        (self.p / 'record.json').write_text(json.dumps(rec, ensure_ascii=False), encoding='utf-8')
        (self.p / 'sub.srt').write_text('1\n00:00:00,000 --> 00:00:02,400\nA\n', encoding='utf-8')
        for m in (patch.object(studio, 'ROOT', root), patch.object(studio, 'require_user', return_value={'id': 1}),
                  patch.object(packs, 'require_user', return_value={'id': 1}),
                  patch.object(service, 'require_user', return_value={'id': 1}),
                  patch.object(analyzer, 'analyze', side_effect=fake_analyze)):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        for router in (pre.router, choice.router, service.router):
            app.include_router(router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.base = f'/api/video-studio/{self.id}/shots/s1'

    def wait(self):
        for _ in range(600):
            task = self.client.get(self.base + '/vibe-anchored-job/latest').json()
            if task['status'] in ('completed', 'failed', 'stopped'):
                return task
            time.sleep(0.1)
        self.fail('anchored task did not finish')

    def test_full_mode_needs_explicit_cost_confirmation(self):
        r = self.client.post(self.base + '/vibe-anchored-jobs', json={'mode': 'full'})
        self.assertEqual(r.status_code, 409)
        self.assertIn('1 次语言模型', r.json()['detail'])
        self.assertFalse(service._pointer(self.p, 's1').exists())

    def test_camera_only_publishes_adoptable_preview_without_calls(self):
        with patch('backend.app.gemini_client.generate_gemini_text', side_effect=AssertionError('no model call')), \
                patch('backend.app.vibe_materials.generate_asset', side_effect=AssertionError('no image call')):
            r = self.client.post(self.base + '/vibe-anchored-jobs', json={'mode': 'camera'})
            self.assertEqual(r.status_code, 202, r.text)
            task = self.wait()
        self.assertEqual(task['status'], 'completed', task.get('message'))
        self.assertEqual(task['usage'], {'language_calls': 0, 'image_requests': 0, 'image_task_ids': []})
        latest = self.client.get(self.base + '/vibe-preview/latest').json()
        self.assertTrue(latest['available'])
        self.assertEqual((latest['engine'], latest['anchored_mode'], latest['may_charge']), ('anchored', 'camera', False))
        self.assertEqual(latest['metrics']['last_frame_max_diff'], 0)
        self.assertEqual(self.client.get(f'/api/video-studio/{self.id}/vibe-previews/{latest["preview_id"]}/silent').status_code, 200)
        a = self.client.post(self.base + '/vibe-adopt', json={'revision': 1, 'preview_id': latest['preview_id']})
        self.assertEqual(a.status_code, 200, a.text)
        adopted = next(s for s in a.json()['shots'] if s['id'] == 's1')
        self.assertEqual((adopted['kind'], adopted['video_backend']), ('video', 'vibe'))

    def test_refuses_while_cloud_vibe_runs_on_the_same_shot(self):
        key = (str(self.p), 's1')
        with vibe_cloud._lock:
            vibe_cloud._active[key] = ('f' * 32, None)
        try:
            r = self.client.post(self.base + '/vibe-anchored-jobs', json={'mode': 'camera'})
            self.assertEqual(r.status_code, 409)
            self.assertIn('云端动效', r.json()['detail'])
        finally:
            with vibe_cloud._lock:
                vibe_cloud._active.pop(key, None)

    def test_stop_marks_task_stopped_and_publishes_nothing(self):
        gate = __import__('threading').Event()

        def slow(case):
            gate.wait(5)
            return fake_analyze(case)
        with patch.object(analyzer, 'analyze', side_effect=slow):
            task = self.client.post(self.base + '/vibe-anchored-jobs', json={'mode': 'camera'}).json()
            s = self.client.post(self.base + f'/vibe-anchored-jobs/{task["task_id"]}/stop').json()
            self.assertTrue(s['stopped'])
            gate.set()
            final = self.wait()
        self.assertEqual(final['status'], 'stopped')
        self.assertFalse(self.client.get(self.base + '/vibe-preview/latest').json()['available'])


if __name__ == '__main__':
    unittest.main()
