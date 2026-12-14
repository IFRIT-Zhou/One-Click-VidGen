"""Native H3 presets, no GPU, external services or model calls."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import wave
from unittest.mock import patch

from backend.app import local_tela as tela, comfyui_bridge as bridge, managed_comfyui_worker as worker
from backend.app.presenter_mode import audio_policy
from backend.app.video_duration_limits import max_video_duration, validate_video_duration


class LocalTelaTests(unittest.TestCase):
    def test_only_lipsync_requests_pad_the_temporary_reference(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'require_ready'), \
                patch('backend.app.managed_comfyui.standalone_gpu_lease'):
            root = Path(tmp)
            voice = root / 'source.wav'
            voice.write_bytes(b'original')
            def fake_run(argv, env, work, stop, timeout):
                if argv[-1] == 'voice.wav':
                    (work / 'voice.wav').write_bytes(b'padded')
                if argv[-1] == 'raw.mp4':
                    self.assertEqual((work / 'voice.wav').read_bytes(), expected)
                if argv[-1] == 'result.mp4':
                    (work / 'result.mp4').write_bytes(b'video')
            for lipsync, expected in [(True, b'padded'), (False, b'original')]:
                with patch.object(worker, '_run', side_effect=fake_run):
                    bridge.run_video_profile(1, tela.DEFAULT, prompt='test', image_path=voice,
                                             duration=10, ratio='16:9', output_path=root/'clip.mp4',
                                             audio_path=voice, reference_audio_lipsync=lipsync)
                self.assertEqual(voice.read_bytes(), b'original')

    def test_voice_reference_pads_only_the_tail_to_actual_frame_count(self):
        binary = tela.ROOT / 'tools/ffmpeg/bin/ffmpeg.exe'
        if not binary.is_file():
            self.skipTest('requires bundled FFmpeg')
        _, _, frames = tela.layout(1664, 936, 10)
        for samples in (435840, 486000, 490000):  # 9.08s, exact 243 frames, longer
            with self.subTest(samples=samples), tempfile.TemporaryDirectory() as tmp:
                src = Path(tmp) / 'original.wav'
                pcm = b'\x10\x01' * (samples - 1) + b'\x13\x02'
                with wave.open(str(src), 'wb') as wav:
                    wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                    wav.writeframes(pcm)
                original = src.read_bytes()
                cmd = worker._reference_audio_command([str(binary), '-v', 'error', '-n'], src, frames)
                subprocess.run(cmd, cwd=tmp, check=True, timeout=10)
                self.assertEqual(src.read_bytes(), original)
                with wave.open(str(Path(tmp) / 'voice.wav'), 'rb') as wav:
                    self.assertEqual(wav.getframerate(), 48000)
                    self.assertEqual(wav.getnframes(), max(samples, 486000))
                    self.assertEqual(wav.readframes(samples), pcm)
                    self.assertEqual(wav.readframes(486000), bytes(2 * max(0, 486000 - samples)))

    def test_recipes(self):
        for key, steps, count in [(tela.DEFAULT, '4+2', 7), (tela.QUALITY, '6+3', 10)]:
            cmd = tela.command(key, 1664, 936, 14, 2**32+7, True)
            self.assertIn('672x384', cmd)
            self.assertIn('ref.png:1664x960', cmd)
            self.assertIn('voice.wav', cmd)
            self.assertIn('345', cmd)
            self.assertEqual(cmd[cmd.index('--seed') + 1], '7')
            self.assertEqual(cmd[cmd.index('--spark-topk') + 1], '0.2')
            self.assertEqual(cmd[cmd.index('--spark-warmup') + 1], '0.12')
            self.assertTrue(cmd[cmd.index('--lora') + 1].endswith(':0.65:fold'))
            self.assertTrue(cmd[cmd.index('--latent-upscaler') + 1].endswith(f':{steps}:size=1664x960'))
            levels = list(map(float, cmd[cmd.index('--knots') + 1].split(',')))
            self.assertEqual(len(levels), count)
            self.assertEqual(levels, sorted(levels, reverse=True))
        self.assertNotIn('voice.wav', tela.command(tela.DEFAULT, 936, 1664, 10, 0, False))
        self.assertEqual(tela.layout(936, 1664, 10), ((960, 1664), (384, 672), 243))

    def test_limits_and_audio_do_not_change_external(self):
        params = dict(comfyui_reference_audio=True, video_generation_backend='comfyui',
                      comfyui_profile_id=tela.DEFAULT, dynamic_max_shot_duration=24)
        self.assertEqual(max_video_duration(params), 14)
        with self.assertRaisesRegex(ValueError, 'Tela'):
            validate_video_duration(14.01, params)
        self.assertEqual(audio_policy(params, {}, True, tela=True), (True, True))
        self.assertEqual(audio_policy(params, {'reference_audio_enabled': False}, True, tela=True), (False, False))
        self.assertEqual(audio_policy(params, {}, True), (False, False))
        params['comfyui_profile_id'] = 'external'
        self.assertEqual(max_video_duration(params), 24)
        self.assertEqual(validate_video_duration(15, params), 15)

    def test_missing_runtime_cannot_fall_through(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(tela, 'ROOT', Path(tmp)), \
                patch.object(bridge, 'ROOT', Path(tmp)), patch.object(bridge.requests, 'post') as post:
            with self.assertRaisesRegex(ValueError, 'tela.exe'):
                bridge.run_video_profile(1, tela.QUALITY, prompt='text', image_path=Path('missing.png'),
                                         duration=5, ratio='16:9', output_path=Path('unused.mp4'))
            post.assert_not_called()

    def test_cancel_does_not_publish_a_partial_clip(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bridge, 'ROOT', Path(tmp)), \
                patch.object(worker, 'require_ready'), patch.object(worker, '_run') as run:
            dest = Path(tmp) / 'clip.mp4'
            dest.write_bytes(b'original')
            with self.assertRaises(bridge.ComfyUIStopped):
                bridge.run_video_profile(1, tela.DEFAULT, prompt='test', image_path=dest, duration=4,
                                         ratio='16:9', output_path=dest, should_stop=lambda: True)
            run.assert_not_called()
            self.assertEqual(dest.read_bytes(), b'original')
