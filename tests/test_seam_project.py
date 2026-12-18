"""Private project body and exact cuts, without starting OCV."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from backend.app import image_layer_packs, seam_project as seams
from backend.app.pipeline import ffmpeg_binary, ffprobe_binary


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.identity = 'a' * 32
        self.project = root / '3' / self.identity
        self.body = self.project / 'export_work' / 'assembled.mp4'
        self.body.parent.mkdir(parents=True)
        self.body.write_bytes(b'fake')
        self.metadata = self.project / 'record.json'
        for p in (patch.object(seams.studio, 'ROOT', root),
                  patch.object(image_layer_packs, 'require_user', return_value={'id': 3}),
                  patch.object(seams.studio, 'read', side_effect=AssertionError('must not recover state'))):
            p.start()
            self.addCleanup(p.stop)
        self.save()

    def save(self, count=3, status='completed'):
        record = dict(id=self.identity, status=status, export={'raw': 'outside.mp4'},
                      shots=[{'start': i * 99} for i in range(count)])
        self.metadata.write_text(json.dumps(record), encoding='utf-8')

    def test_real_cuts_use_encoded_frames_and_container_clock(self):
        def encode(*args):
            subprocess.run([ffmpeg_binary(), '-v', 'error', '-y', *args], check=True, cwd=self.body.parent)

        names = []
        for i, color in enumerate(('red', 'green', 'blue'), 1):
            names.append(f'{i:04d}.mp4')
            encode('-f', 'lavfi', '-i', f'color={color}:s=96x54:r=30',
                   '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo',
                   '-t', str(.31 * i), '-c:v', 'libx264', '-c:a', 'aac', names[-1])
        (self.body.parent / 'concat.txt').write_text(''.join(f'file {n}\n' for n in names), encoding='ascii')
        encode('-f', 'concat', '-i', 'concat.txt', '-c', 'copy', self.body.name)
        self.save()
        before = self.metadata.read_bytes()
        path, points, more = seams.project_source(None, self.identity, True)
        self.assertEqual(path, self.body)
        self.assertFalse(more)
        # Compare against decoded frames, not against clip metadata or manual timing.
        probe = json.loads(subprocess.check_output([
            ffprobe_binary(), '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'frame=pts_time,key_frame:format=start_time', '-of', 'json', str(path)]))
        start = float(probe['format']['start_time'])
        keys = [round(float(f['pts_time']) - start, 6) for f in probe['frames'] if f['key_frame']]
        self.assertEqual(len(points), 2)
        self.assertEqual(points, keys[1:])
        from backend.app.seam_review import _measure
        for point in points:
            report, _ = _measure(path, point, 0, False)
            self.assertAlmostEqual(report['after_s'], point, delta=.000002)
            self.assertGreater(report['delta'], 60)
        self.assertEqual(self.metadata.read_bytes(), before)

    def test_no_fallback_to_shared_export_or_guessing(self):
        with self.assertRaisesRegex(HTTPException, 'cuts_s'):
            seams.project_source(None, self.identity, True)
        self.assertEqual(seams.project_source(None, self.identity, False), (self.body, [], False))
        self.body.unlink()
        with self.assertRaises(HTTPException) as error:
            seams.project_source(None, self.identity, False)
        self.assertEqual(error.exception.status_code, 404)

    def test_stale_exports_and_user_boundaries(self):
        self.save(status='exporting')
        with self.assertRaises(HTTPException) as error:
            seams.project_source(None, self.identity, False)
        self.assertEqual(error.exception.status_code, 409)
        self.save()
        with patch.object(image_layer_packs, 'require_user', return_value={'id': 4}):
            with self.assertRaises(HTTPException) as error:
                seams.project_source(None, self.identity, False)
            self.assertEqual(error.exception.status_code, 404)
        # Windows installations may not grant link creation privileges.
        resolve = Path.resolve
        def redirect(path, *args, **kwargs):
            return self.project / 'outside.mp4' if path == self.body else resolve(path, *args, **kwargs)
        with patch.object(Path, 'resolve', redirect):
            with self.assertRaises(HTTPException):
                seams.project_source(None, self.identity, False)

    def test_eight_cut_cap_and_unverified_packet(self):
        for i in range(1, 9):
            self.body.with_name(f'{i:04d}.mp4').write_bytes(b'fake')
        self.body.touch()
        self.save(count=11)
        info = {'streams': [{'nb_frames': '1'}], 'format': {'start_time': '0.125'},
                'packets': [{'pts_time': str(i + .125), 'flags': 'K__'} for i in range(9)]}
        with patch.object(seams, '_probe', return_value=info):
            _, points, more = seams.project_source(None, self.identity, True)
            self.assertTrue(more)
            self.assertEqual(points, list(range(1, 9)))
            info['packets'][5]['flags'] = '___'
            with self.assertRaisesRegex(HTTPException, 'cuts_s'):
                seams.project_source(None, self.identity, True)
