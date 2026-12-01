"""AI 制作包、工具清单与 AI 成片验收：隔离临时项目，用 FFmpeg 生成测试片段，不调用任何模型。"""
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import agent_shot_kit as kit, image_layer_packs as packs, video_studio as studio
from backend.app.pipeline import ffmpeg_binary


def clip(path: Path, size='320x180', seconds=3.0, color=None, still=False):
    src = f'color=c={color}:s={size}:r=30:d={seconds}' if color else f'testsrc=s={size}:r=30:d={seconds}'
    args = [ffmpeg_binary(), '-v', 'error', '-y', '-f', 'lavfi', '-i', src]
    if still:
        args = [ffmpeg_binary(), '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc=s={size}:r=1:d=1', '-vf', f'loop=-1:1,trim=duration={seconds},fps=30']
    subprocess.run(args + ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(path)], check=True)
    return path


class AgentKitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = root = Path(tmp.name)
        self.id = 'c' * 32
        self.p = root / 'vs' / '1' / self.id
        self.p.mkdir(parents=True)
        Image.new('RGB', (320, 180), '#335577').save(self.p / 'a.png')
        Image.new('RGB', (320, 180), '#775533').save(self.p / 'b.png')
        with wave.open(str(self.p / 'voice.wav'), 'wb') as f:
            f.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            f.writeframes(struct.pack('<40h', *[round(8000 * math.sin(2 * math.pi * i / 40)) for i in range(40)]) * 2400)
        cues = [dict(slide_id='A', text='甲', start=0, end=1.5), dict(slide_id='B', text='乙', start=1.5, end=3),
                dict(slide_id='C', text='丙', start=3, end=6)]
        shots = [dict(id='s1', kind='static', image='a.png', image_status='completed', start=0, end=3, duration=3,
                      slide_ids=['A', 'B'], source_subtitles=cues[:2], intent='开场'),
                 dict(id='s2', kind='video', image='b.png', image_status='completed', start=3, end=6, duration=3,
                      slide_ids=['C'], source_subtitles=cues[2:])]
        self.rec = dict(id=self.id, revision=4, status='video_review', shots=shots, scenes=cues, audio='voice.wav',
                        settings={'ratio': '16:9', 'name': '测试'}, creation_parameters={}, logs=[])
        (self.p / 'record.json').write_text(json.dumps(self.rec, ensure_ascii=False), encoding='utf-8')
        for m in (patch.object(studio, 'ROOT', root / 'vs'), patch.object(studio, 'require_user', return_value={'id': 1}),
                  patch.object(packs, 'require_user', return_value={'id': 1}), patch.object(kit, 'WORK_ROOT', root / 'work')):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(kit.router)
        app.include_router(kit.toolbox_router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.base = f'/api/video-studio/{self.id}/shots'

    def upload(self, shot, path, revision=4):
        with path.open('rb') as f:
            return self.client.post(f'{self.base}/{shot}/agent-clip', data={'revision': str(revision), 'agent': 'Claude', 'method': '代码动画'},
                                    files={'file': ('clip.mp4', f, 'video/mp4')})

    def record(self):
        return json.loads((self.p / 'record.json').read_text(encoding='utf-8'))

    def test_kit_collects_inputs_without_touching_project(self):
        r = self.client.post(f'{self.base}/s1/agent-kit')
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        folder = Path(data['files']['folder'])
        self.assertTrue((folder / 'kit.json').is_file() and (folder / 'README.txt').is_file())
        self.assertTrue(Path(data['files']['core_image']).is_file())
        with wave.open(data['files']['narration']) as w:
            self.assertAlmostEqual(w.getnframes() / w.getframerate(), 3.0, places=2)
        self.assertEqual([c['id'] for c in data['subtitles']], ['A', 'B'])
        self.assertEqual(data['subtitles'][1], {'id': 'B', 'text': '乙', 'start': 1.5, 'end': 3.0})
        self.assertEqual((data['target']['width'], data['target']['height'], data['target']['duration']), (1920, 1080, 3.0))
        self.assertIsNone(data['files']['previous_shot_last_frame'])
        self.assertTrue(Path(data['files']['next_shot_first_frame']).is_file())
        self.assertEqual(data['upload']['form']['revision'], 4)
        self.assertEqual(self.record()['revision'], 4)

    def test_good_clip_accepted_static_becomes_video(self):
        good = clip(self.tmp / 'good.mp4', '640x360', 3.0)
        r = self.upload('s1', good)
        self.assertEqual(r.status_code, 200, r.text)
        shot = self.record()['shots'][0]
        self.assertEqual((shot['kind'], shot['video_backend'], shot['video_request']['agent']), ('video', 'agent', 'Claude'))
        self.assertEqual(shot['video_request']['previous_kind'], 'static')
        self.assertTrue((self.p / shot['video']).is_file())
        self.assertEqual(self.record()['revision'], 5)

    def test_existing_clip_goes_to_history(self):
        old = clip(self.tmp / 'old.mp4', '640x360', 3.0)
        self.assertEqual(self.upload('s2', old).status_code, 200)
        self.assertEqual(self.upload('s2', clip(self.tmp / 'new.mp4', '640x360', 3.0), revision=5).status_code, 200)
        shot = self.record()['shots'][1]
        self.assertEqual(len(shot['video_history']), 1)
        self.assertNotEqual(shot['video_history'][0]['video'], shot['video'])

    def test_rejections_leave_project_unchanged(self):
        cases = {
            'ratio': clip(self.tmp / 'square.mp4', '320x320', 3.0),
            'short': clip(self.tmp / 'short.mp4', '640x360', 1.5),
            'black': clip(self.tmp / 'black.mp4', '640x360', 3.0, color='black'),
            'still': clip(self.tmp / 'still.mp4', '640x360', 3.0, still=True),
        }
        for name, path in cases.items():
            r = self.upload('s1', path)
            self.assertEqual(r.status_code, 422, (name, r.text))
            self.assertEqual(r.json()['detail']['code'], 'AGENT_CLIP_REJECTED', name)
        self.assertEqual(self.record()['revision'], 4)
        self.assertEqual(self.record()['shots'][0]['kind'], 'static')
        self.assertFalse(list((self.p / 'assets' / 'videos').rglob('*.mp4')) if (self.p / 'assets' / 'videos').exists() else [])

    def test_clean_background_needs_kit_and_consent_then_runs(self):
        body = {'remove': [{'description': '关注按钮', 'box': [0.6, 0.6, 0.9, 0.8], 'text': '+关注'}],
                'keep': [{'description': '人物', 'box': [0.0, 0.0, 0.5, 1.0]}]}
        url = f'{self.base}/s1/agent-kit/clean-background'
        self.assertEqual(self.client.post(url, json={**body, 'confirm_cost': True}).status_code, 409)  # no kit yet
        self.client.post(f'{self.base}/s1/agent-kit')
        self.assertIn('confirm_cost', self.client.post(url, json=body).json()['detail'])
        bad = self.client.post(url, json={**body, 'confirm_cost': True, 'remove': [{'description': 'x', 'box': [0.5, 0.5, 0.2, 0.9]}]})
        self.assertEqual(bad.status_code, 422)
        seen = {}

        def fake_generate(user, prompt, refs, out, name, cancel, **kw):
            seen.update(prompt=prompt, refs=refs, route=kw['image_route'], out=out)
            Path(out).mkdir(exist_ok=True)
            Image.new('RGB', (320, 180), 'white').save(Path(out) / (name + '.png'))
            kw['on_submitted']('task123')
            return {'path': Path(out) / (name + '.png'), 'studio_task_id': 'task123'}
        from backend.app import image_studio
        with patch.object(image_studio, 'ROOT', self.tmp / 'img'), patch('backend.app.vibe_image_route.resolve', return_value=({'k': 1}, {'key': 'r1', 'label': '个人 API'})), \
                patch('backend.app.vibe_materials.generate_asset', side_effect=fake_generate):
            r = self.client.post(url, json={**body, 'confirm_cost': True})
            self.assertEqual(r.status_code, 202, r.text)
            import time as _t
            for _ in range(50):
                state = self.client.get(url).json()
                if state['status'] in ('completed', 'failed'):
                    break
                _t.sleep(0.1)
        self.assertEqual(state['status'], 'completed', state)
        self.assertTrue(Path(state['file']).is_file())
        self.assertIn('+关注', seen['prompt'])
        self.assertIn('人物', seen['prompt'])
        self.assertTrue(Path(seen['out']).resolve().is_relative_to((self.tmp / 'img').resolve()))  # inside OCV media roots
        self.assertTrue(Path(seen['refs'][0]).resolve().is_relative_to((self.tmp / 'img').resolve()))
        self.assertEqual(self.record()['revision'], 4)

    def test_toolbox(self):
        data = self.client.get('/api/agent/toolbox').json()
        self.assertTrue(data['ffmpeg'] and data['ffprobe'])
        self.assertIn('numpy', data['python']['libraries'])
        self.assertIn('cli render', ' '.join(data['anchored_renderer']['usage']))


if __name__ == '__main__':
    unittest.main()
