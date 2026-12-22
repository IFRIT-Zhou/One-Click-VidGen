"""Run with python -m unittest discover -s deploy/h3-node -p test_tela42_result.py."""
import hashlib
import importlib.util
import json
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


module = importlib.util.spec_from_file_location('tela42_result', Path(__file__).with_name('tela42_result.py'))
media = importlib.util.module_from_spec(module)
module.loader.exec_module(media)
SPEC = dict(width=160, height=96, fps=24, num_frames=56)


class ResultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'private-name.mp4'

    def reject(self, spec=SPEC):
        with self.assertRaisesRegex(ValueError, '^RESULT_VALIDATION_FAILED$'):
            media.validate_result(self.path, spec)

    def test_invalid_file_types_sizes_and_specs_not_probed(self):
        with patch.object(media, '_run') as run:
            self.reject()
            self.path.touch()
            self.reject()
            with self.path.open('wb') as f:
                f.truncate(media.MAX_BYTES + 1)
            self.reject()
            self.path.write_bytes(b'no media')
            for change in ({'fps': 30}, {'height': -1}, {'num_frames': True},
                           {'width': 2000}, {'num_frames': 346}, {'width': '160'}):
                self.reject({**SPEC, **change})
            self.reject({})
            run.assert_not_called()

    def test_symlink_is_not_probed(self):
        target = self.root / 'other-file'
        target.write_bytes(b'not a job result')
        with patch.object(media, '_run') as run:
            try:
                self.path.symlink_to(target)
            except OSError:
                # Windows without Developer Mode requires a privilege to create real links.
                with patch.object(Path, 'lstat') as lstat:
                    lstat.return_value.st_mode = stat.S_IFLNK
                    self.reject()
            else:
                self.reject()
            run.assert_not_called()

    def test_probe_failures_dont_disclose_paths_or_stderr(self):
        self.path.write_bytes(b'not a video')
        for failure in (subprocess.TimeoutExpired('private-name', 30), FileNotFoundError('private-name')):
            with patch.object(media.subprocess, 'run', side_effect=failure):
                self.reject()
        with patch.object(media.subprocess, 'run', return_value=subprocess.CompletedProcess(
                [], 0, b'{}', b'private-name.mp4: corrupt')):
            self.reject()


@unittest.skipUnless(all(media._binary(t).is_file() for t in ('ffmpeg', 'ffprobe')),
                     'Local FFmpeg and FFprobe required')
class OfflineMovieTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'clip.mp4'

    def ffmpeg(self, *args):
        subprocess.run([str(media._binary('ffmpeg')), '-nostdin', '-v', 'error', '-y',
                        *args, '-movflags', '+faststart', str(self.path)],
                       capture_output=True, check=True, timeout=30)

    def make(self, *, fps=24, frames=56, audio=True, width=160, height=96, audio_seconds=None):
        args = ['-f', 'lavfi', '-i', f'color=c=navy:s={width}x{height}:r={fps}']
        if audio:
            args += ['-f', 'lavfi', '-i', 'anullsrc=r=32000:cl=stereo'
                     + (f':d={audio_seconds}' if audio_seconds else ''), '-c:a', 'aac']
        self.ffmpeg(*args, '-t', f'{frames/fps:.9f}', '-c:v', 'libx264', '-threads', '2',
                    '-preset', 'ultrafast')

    def test_digest_portrait_and_maximum_length(self):
        for spec, sound in ((SPEC, True), (dict(width=96, height=160, fps=24, num_frames=345), False)):
            self.make(width=spec['width'], height=spec['height'], frames=spec['num_frames'], audio=sound)
            result = media.validate_result(self.path, spec)
            self.assertEqual(result, {**spec, 'duration': spec['num_frames'] / 24, 'has_audio': sound,
                                      'sha256': hashlib.sha256(self.path.read_bytes()).hexdigest(),
                                      'bytes': self.path.stat().st_size})

    def test_incorrect_video_specs_and_short_audio(self):
        self.make()
        for change in ({'width': 96}, {'height': 160}, {'num_frames': 55}):
            with self.assertRaises(ValueError):
                media.validate_result(self.path, {**SPEC, **change})
        for options in ({'fps': 25}, {'frames': 55}, {'audio_seconds': 1}):
            self.make(**options)
            with self.assertRaises(ValueError):
                media.validate_result(self.path, SPEC)

    def test_extra_tracks_or_late_start(self):
        self.make()
        source = shutil.copyfile(self.path, self.root / 'source.mp4')
        for extra in (['-output_ts_offset', '0.5'],
                      ['-map', '0:v', '-map', '0:a', '-map', '0:a'],
                      ['-map', '0:v', '-map', '0:v']):
            with self.subTest(extra=extra):
                self.ffmpeg('-i', str(source), '-c', 'copy', *extra)
                with self.assertRaises(ValueError):
                    media.validate_result(self.path, SPEC)

    def test_rotation(self):
        self.make()
        source = shutil.copyfile(self.path, self.root / 'source.mp4')
        help_text = subprocess.check_output([str(media._binary('ffmpeg')), '-hide_banner', '-h', 'full'],
                                            timeout=10)
        if b'-display_rotation' in help_text:
            self.ffmpeg('-display_rotation:v:0', '90', '-i', str(source), '-c', 'copy')
        else:
            self.ffmpeg('-i', str(source), '-c', 'copy', '-metadata:s:v:0', 'rotate=90')
        with self.assertRaises(ValueError):
            media.validate_result(self.path, SPEC)

    def test_truncated_faststart_or_corrupt_file(self):
        self.make()
        data = self.path.read_bytes()
        for bad in (data[:-80], data[:len(data)//2], b'not a video'):
            self.path.write_bytes(bad)
            with self.assertRaises(ValueError):
                media.validate_result(self.path, SPEC)

    def test_correct_headers_alone_never_pass(self):
        self.make()
        metadata = media._run('ffprobe', '-of', 'json', '-show_entries', media._FIELDS,
                              *media._MOV, str(self.path), timeout=30)
        for progress in (b'frame=55\nprogress=end\n', b'frame=56\nprogress=continue\n', b''):
            with patch.object(media, '_run', side_effect=[metadata, progress]):
                with self.assertRaises(ValueError):
                    media.validate_result(self.path, SPEC)

        for key, value in (('duration', 'nan'), ('avg_frame_rate', '0/0'), ('start_time', '0.001')):
            info = json.loads(metadata)
            info['streams'][0][key] = value
            with patch.object(media, '_run', return_value=json.dumps(info)) as run:
                with self.assertRaises(ValueError):
                    media.validate_result(self.path, SPEC)
                self.assertEqual(run.call_count, 1)
