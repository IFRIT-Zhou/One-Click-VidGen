"""Cut diagnostics on tiny encoded fixtures. No connection, media library or model."""
from pathlib import Path
import io
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import editor, seam_review as seams


class SeamTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.user = {'id': 3}
        for p in (patch.object(editor, 'EDITOR_DIR', self.root / 'editor'),
                  patch.object(seams, '_ROOT', self.root / 'agent'),
                  patch.object(seams, 'require_user', return_value=self.user)):
            p.start()
            self.addCleanup(p.stop)
        self.path = editor.user_upload_dir(3) / 'test.mp4'
        app = FastAPI()
        app.include_router(seams.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def check(self, **kwargs):
        return self.client.post('/api/agent/tools/seams/check', json={'video_id': self.path.name, **kwargs})

    def encode(self, vfr=False):
        colors = [(130, 170, 210)]*15 + [(70, 255, 130)]*15 + [(0, 0, 0)] + [(50, 60, 230)]*29
        content = b''.join(bytes(frame)*(96*54) for frame in colors)
        cmd = [seams.ffmpeg_binary(), '-v', 'error', '-f', 'rawvideo', '-s', '96x54',
               '-pix_fmt', 'rgb24', '-r', '30', '-i', 'pipe:0']
        if vfr:
            cmd += ['-vf', 'setpts=PTS+gte(N\\,15)*6', '-fps_mode', 'vfr']
        subprocess.run([*cmd, '-c:v', 'libx264', '-bf', '3', '-pix_fmt', 'yuv420p', str(self.path)],
                       input=content, check=True)

    def test_find_single_black_frame_and_hold_without_creating_sheet(self):
        self.encode()
        response = self.check(cuts_s=[.5, .8, 1, 1.9, 2.9])
        self.assertEqual(response.status_code, 200, response.text)
        a, b, c, d, e = response.json()['seams']
        self.assertEqual(a['after_s'], .5)
        self.assertAlmostEqual(a['before_s'], 14/30, places=5)
        self.assertGreater(a['delta'], 30)
        self.assertIn('近似相同', b['note'])
        self.assertIn('1.0000s 疑似单帧闪黑', c['note'])
        self.assertIn('error', e)
        self.assertNotIn('sheet', response.json())
        self.assertFalse(seams._ROOT.exists())

    def test_transition_and_sheet_ownership(self):
        self.encode()
        data = self.check(cuts_s=[.8], transition_s=.4, sheet=True).json()
        row = data['seams'][0]
        self.assertEqual(row['end_s'], 1.2)
        self.assertEqual(row['frames'], 12)
        self.assertIn('闪黑', row['note'])
        self.assertEqual(row['sheet_row'], 1)
        url = '/api/agent/tools/seams/sheets/' + data['sheet']
        with Image.open(io.BytesIO(self.client.get(url).content)) as sheet:
            self.assertEqual(sheet.size, (264*4, 284))
        self.user['id'] = 4
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.check(cuts_s=[.5]).status_code, 404)

    def test_incoming_top_band_on_encoded_video_scan_only(self):
        subprocess.run([seams.ffmpeg_binary(), '-v', 'error', '-nostdin', '-f', 'lavfi',
                        '-i', 'color=yellow:size=160x96:rate=24:duration=1.1',
                        '-vf', r'drawbox=x=0:y=0:w=iw:h=10:c=black:t=fill:enable=gte(n\,12)',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(self.path)], check=True)
        before = self.path.read_bytes()
        response = self.check(cuts_s=[.5])
        self.assertEqual(response.status_code, 200, response.text)
        cut = response.json()['seams'][0]
        self.assertIn('上沿连续黑边', cut['note'])
        band, = cut['edge_bands']
        self.assertEqual((band['edge'], band['phase'], band['first_s']), ('top', 'in', .5))
        self.assertAlmostEqual(band['depth_pct'], 10.4, delta=1.1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(seams._ROOT.exists())

    def test_stable_letterbox_is_only_measured_not_flagged(self):
        import numpy as np
        times = [i * 40000 for i in range(20)]
        frames = np.full((20, 100, 160, 3), 120, dtype=np.uint8)
        frames[10:] = 200
        frames[:, :10] = frames[:, -10:] = 0
        with patch.object(seams, '_decode', return_value=(times, frames)):
            report, _ = seams._measure(self.path, .4, 0, False)
        self.assertEqual(report['warnings'], [])
        self.assertEqual([(b['edge'], b['phase'], b['depth_pct']) for b in report['edge_bands']],
                         [('top', 'steady', 10), ('bottom', 'steady', 10)])

    def test_dark_fields_black_fade_and_isolated_edges_are_not_continuous_bands(self):
        import numpy as np
        times = [i * 40000 for i in range(20)]
        frames = np.zeros((20, 160, 100, 3), dtype=np.uint8)
        frames[:10, :, 10:] = 32  # dark low-contrast shot before cut
        frames[10:12] = 120
        frames[10:12, :, -8:] = 0  # too brief, followed by black field
        self.assertEqual(seams._edge_bands(times, frames, 10, 10), [])
        frames[:] = 180
        frames[:10, :, :8] = 0
        frames[10:, :, -10:] = 0
        bands = seams._edge_bands(times, frames, 10, 10)
        self.assertEqual([(b['edge'], b['phase']) for b in bands], [('left', 'out'), ('right', 'in')])

    def test_all_suspect_frames_remain_available_beyond_the_short_note(self):
        import numpy as np
        times = [i * 100000 for i in range(10)]
        images = np.zeros((10, 4, 4, 3), dtype=np.uint8)
        images[0] = images[-1] = 128
        with patch.object(seams, '_decode', return_value=(times, images)):
            report, _ = seams._measure(self.path, .2, .6, False)
        black = [w['time_s'] for w in report['warnings'] if w['message'] == '近黑帧']
        self.assertEqual(black, [i / 10 for i in range(1, 9)])
        self.assertIn('切点两帧近似相同', report['warnings'][-1]['message'])

    def test_variable_frame_rate_and_hard_cut_blend(self):
        self.encode(vfr=True)
        data = self.check(cuts_s=[.6], sheet=True).json()
        self.assertEqual(data['seams'][0]['after_s'], .7)
        self.assertAlmostEqual(data['seams'][0]['before_s'], 14/30, places=5)
        url = '/api/agent/tools/seams/sheets/' + data['sheet']
        with Image.open(io.BytesIO(self.client.get(url).content)) as sheet:
            self.assertEqual(sheet.size, (264*3, 284))
            a, mix, b = [sheet.getpixel((132+i*264, 128)) for i in range(3)]
            for x, y, z in zip(a, mix, b):
                self.assertAlmostEqual((x + z)/2, y, delta=5)

    def test_reject_paths_invalid_cuts_and_non_video(self):
        for options in ({}, {'cuts_s': [3, 2]}, {'cuts_s': [1, 1]}, {'cuts_s': [True]},
                        {'cuts_s': [0]}, {'cuts_s': list(range(1, 11))},
                        {'cuts_s': [1], 'transition_s': 6}, {'cuts_s': [1], 'project_id': '0'*32},
                        {'cuts_s': [1], 'video_id': 'x.jpg'}, {'cuts_s': [1], 'video_id': '../clip.mp4'},
                        {'cuts_s': [1], 'video_id': 'https://example.test/v.mp4'}):
            with self.subTest(options=options):
                self.assertEqual(self.check(**options).status_code, 422)

    def test_invalid_video_and_busy(self):
        self.path.write_bytes(b'#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nother.ts\n')
        with seams._SLOT:
            self.assertEqual(self.check(cuts_s=[.5]).status_code, 429)
        result = self.check(cuts_s=[.5])
        self.assertEqual(result.status_code, 422)
        self.assertNotIn(str(self.root), result.text)
