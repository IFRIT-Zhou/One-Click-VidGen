"""AI 自检报告：用临时目录与 FFmpeg 合成的测试片段，不碰真实项目。Run: PYTHONPATH=. runtime/python/python.exe tests/test_agent_review.py"""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend.app import agent_review as r
from backend.app.pipeline import ffmpeg_binary


def make_clip(path: Path, seconds: float, size='1920x1080', black=False):
    source = f'color=c=black:s={size}:d={seconds}' if black else f'testsrc2=s={size}:d={seconds}'
    subprocess.run([ffmpeg_binary(), '-v', 'error', '-y', '-f', 'lavfi', '-i', source, '-r', '30',
                    '-pix_fmt', 'yuv420p', str(path)], check=True)


class PureTests(unittest.TestCase):
    def test_frame_times_cover_start_and_end(self):
        self.assertEqual(r.frame_times(10, 1), [5.0])
        times = r.frame_times(10, 3)
        self.assertEqual(len(times), 3)
        self.assertLess(times[0], 0.1)
        self.assertGreater(times[-1], 9.8)
        self.assertEqual(r.frame_times(0, 3), [0.0])

    def test_subtitle_checks_are_loose(self):
        rows = r.subtitle_issues([
            {'start': 0, 'end': 3, 'text': '这是一句正常速度的字幕'},
            {'start': 3, 'end': 3.4, 'text': '太快'},
            {'start': 4, 'end': 5, 'text': '一秒钟里面塞进了非常非常多的字读不过来'},
            {'start': 5, 'end': 20, 'text': '长' * 45},
        ])
        self.assertEqual([x['index'] for x in rows], [2, 3, 4])


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.project = self.tmp / 'project'
        (self.project / 'assets').mkdir(parents=True)
        make_clip(self.project / 'assets' / 'a.mp4', 4)
        make_clip(self.project / 'assets' / 'b.mp4', 2)          # shot lasts 4 s -> slowed
        make_clip(self.project / 'assets' / 'c.mp4', 4, black=True)
        make_clip(self.project / 'assets' / 'd.mp4', 4, size='1080x1920')
        self.record = {'revision': 3, 'settings': {'ratio': '16:9'}, 'audio': '', 'scenes': [
            {'start': 0, 'end': 4, 'text': '第一句'}, {'start': 4, 'end': 4.3, 'text': '很短的一句'}],
            'shots': [
                {'id': 's1', 'kind': 'video', 'start': 0, 'end': 4, 'video': 'assets/a.mp4', 'video_status': 'completed'},
                {'id': 's2', 'kind': 'video', 'start': 4, 'end': 8, 'video': 'assets/b.mp4', 'video_status': 'completed'},
                {'id': 's3', 'kind': 'video', 'start': 8, 'end': 12, 'video': 'assets/c.mp4', 'video_status': 'completed'},
                {'id': 's4', 'kind': 'video', 'start': 12, 'end': 16, 'video': 'assets/d.mp4', 'video_status': 'completed'},
                {'id': 's5', 'kind': 'video', 'start': 16, 'end': 20, 'video_status': 'failed'},
                {'id': 's6', 'kind': 'static', 'start': 20, 'end': 24},
            ]}

    def run_review(self, **request):
        folder = self.tmp / 'review'
        folder.mkdir(exist_ok=True)
        r._ACTIVE.add('k')
        with patch.object(r.studio, 'read', return_value=self.record), \
                patch.object(r.studio, '_storyboard_image_path', side_effect=FileNotFoundError):
            r._worker(self.project, folder, r.ReviewRequest(**request), 'k')
        state = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['status'], 'completed', state)
        return json.loads((folder / 'report.json').read_text(encoding='utf-8')), folder

    def test_whole_project_measurements(self):
        report, folder = self.run_review(frames=2)
        codes = {row['id']: {i['code'] for i in row['issues']} for row in report['shots']}
        self.assertEqual(codes['s1'], set())
        self.assertIn('slowed', codes['s2'])
        self.assertIn('picture', codes['s3'])
        self.assertIn('ratio', codes['s4'])
        self.assertIn('video_missing', codes['s5'])
        self.assertIn('image_missing', codes['s6'])
        self.assertEqual([x['index'] for x in report['subtitles']], [2])
        self.assertEqual(report['export']['status'], 'not_exported')
        sheet = report['shots'][0]['sheet']
        self.assertTrue((folder / 'sheets' / sheet).is_file())
        self.assertTrue(r._SHEET.fullmatch(sheet))
        self.assertGreater(report['summary']['errors'], 0)

    def test_vibe_still_tail_is_info_not_fault(self):
        make_clip(self.project / 'assets' / 'still.mp4', 4, black=False)
        subprocess.run([ffmpeg_binary(), '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=c=gray:s=1920x1080:d=4',
                        '-r', '30', '-pix_fmt', 'yuv420p', str(self.project / 'assets' / 'still.mp4')], check=True)
        self.record['shots'] = [
            {'id': 'v', 'kind': 'video', 'start': 0, 'end': 4, 'video': 'assets/still.mp4', 'video_status': 'completed',
             'video_request': {'backend': 'vibe'}},
            {'id': 'm', 'kind': 'video', 'start': 4, 'end': 8, 'video': 'assets/still.mp4', 'video_status': 'completed',
             'video_request': {'backend': 'cloud_h3'}}]
        report, _ = self.run_review(frames=1)
        levels = {row['id']: {(i['level'], i['code']) for i in row['issues']} for row in report['shots']}
        self.assertEqual(levels['v'], {('info', 'still_hold')})
        self.assertIn(('error', 'picture'), levels['m'])
        self.assertEqual(report['shots'][0]['source'], 'vibe')

    def test_selected_shots_only(self):
        report, _ = self.run_review(shot_ids=['s2'], frames=5)
        self.assertEqual([row['id'] for row in report['shots']], ['s2'])
        self.assertEqual(report['scope'], 'shots')
        self.assertEqual(report['subtitles'], [])
        self.assertEqual(report['export']['status'], 'skipped')

    def test_unknown_shot_fails_cleanly(self):
        folder = self.tmp / 'review2'
        folder.mkdir()
        r._ACTIVE.add('x')
        with patch.object(r.studio, 'read', return_value=self.record):
            r._worker(self.project, folder, r.ReviewRequest(shot_ids=['nope']), 'x')
        state = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        self.assertEqual(state['status'], 'failed')
        self.assertNotIn('x', r._ACTIVE)


if __name__ == '__main__':
    unittest.main()
