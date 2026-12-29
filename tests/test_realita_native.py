"""Opt-in, CPU-only parity with the isolated LocAvatar reference scripts.

Set OCV_REALITA_LAB to the absolute runtime/dev/realita-20261223 directory.
Normal unit test discovery never imports third-party scripts from the lab.
"""
import importlib
import io
import json
from contextlib import redirect_stdout
import math
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


class NativeRequestTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv('OCV_REALITA_LAB'), 'requires the pinned tokenizer')
    def test_minute_prepare_without_engine(self):
        from backend.app import realita_lab
        lab = Path(os.environ['OCV_REALITA_LAB'])
        with tempfile.TemporaryDirectory() as tmp:
            image, audio = Path(tmp) / '肖像.png', Path(tmp) / '一分钟.wav'
            from PIL import Image
            Image.new('RGB', (540, 960), 'navy').save(image)
            with wave.open(str(audio), 'wb') as f:
                f.setparams((1, 2, 48000, 0, 'NONE', 'NONE'))
                f.writeframes(bytes(48000 * 60 * 2))
            out = io.StringIO()
            with redirect_stdout(out), patch.object(realita_lab, '_gpu_check', side_effect=AssertionError):
                self.assertEqual(0, realita_lab.main(['prepare', '--confirm-rights', '--image', str(image),
                                                    '--audio', str(audio), '--models', str(lab / 'models')]))
            result = json.loads(out.getvalue())
            self.assertEqual((result['generated'], result['target_frames'], result['model_frames']),
                             (False, 1440, 1450))
            self.assertEqual((result['width'], result['height']), (288, 512))

    def test_refa2v_reference_and_driving_pcm(self):
        lab = Path(os.environ.get('OCV_REALITA_LAB', ''))
        expected = Path(__file__).resolve().parents[1] / 'runtime/dev/realita-20261223'
        if not lab.is_absolute() or lab.resolve() != expected.resolve():
            self.skipTest('set OCV_REALITA_LAB to the isolated Realita lab to enable parity testing')
        scripts = lab / 'source/engines/nvidia/h3/scripts'
        modules = ('h3_bundle', 'h3_references', 'h3_tokenizer', 'h3_run')
        tokenizer = lab / 'models/tokenizer/tokenizer.json'
        if not tokenizer.is_file() or not all((scripts / f'{m}.py').is_file() for m in modules):
            self.skipTest('local reference scripts and tokenizer required')
        if not all(shutil.which(tool) for tool in ('ffmpeg', 'ffprobe')):
            self.skipTest('FFmpeg and FFprobe required')
        try:
            import numpy  # noqa: F401 - h3_run and build_request require it
            from PIL import Image
            from tokenizers import Tokenizer
        except ImportError:
            self.skipTest('NumPy, Pillow and tokenizers required')
        from backend.app import realita_lab, realita_media

        # h3_run imports its siblings by unqualified name. Restore the host process afterwards.
        with patch.object(sys, 'path', [str(scripts), *sys.path]), patch.dict(sys.modules), \
                patch.object(sys, 'dont_write_bytecode', True):
            for name in modules:
                sys.modules.pop(name, None)
            native = importlib.import_module('h3_run')
            for name in modules:
                self.assertEqual(Path(sys.modules[name].__file__).resolve(), (scripts / f'{name}.py').resolve())

        ffmpeg, ffprobe = Path(shutil.which('ffmpeg')), Path(shutil.which('ffprobe'))
        tok = native.configure_tokenizer(Tokenizer.from_file(str(tokenizer)))
        period = b''.join(struct.pack('<hh', round(6000 * math.sin(math.pi * i / 24)),
                                     round(3000 * math.sin(math.pi * i / 12))) for i in range(48))
        for size, samples in (((601, 1039), 48001), ((257, 143), 44000)):
            with self.subTest(size=size, samples=samples), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ours, upstream = root / 'ours', root / 'native'
                ours.mkdir()
                upstream.mkdir()
                card = Image.new('RGB', size, 'navy')
                card.paste('orange', (0, 0, size[0] // 3, size[1] // 2))
                card.save(root / 'card.png')
                with wave.open(str(root / 'tone.wav'), 'wb') as f:
                    f.setparams((2, 2, 48000, 0, 'NONE', 'NONE'))
                    f.writeframes((period * (samples // 48 + 1))[:4 * samples])
                info = realita_media.prepare(root / 'card.png', root / 'tone.wav', root / 'input',
                                             ffmpeg=ffmpeg, ffprobe=ffprobe)
                models = {name: root / f'{name}.safetensors'
                          for name in ('dit', 'text_encoder', 'condition_vae', 'video_vae', 'audio_vae')}
                request = realita_lab.build_request(info, ours, dict(models, tokenizer=tokenizer),
                                                    ffmpeg=ffmpeg, seed=73)
                self.assertEqual((request['fps'], request['frames'], request['seed']), (24, info['frame_count'], 73))
                self.assertTrue(request['driving_audio'])
                args = SimpleNamespace(first_frame=None, last_frame=None, reference=[Path(info['image'])],
                                       reference_video=[], reference_audio=[], reference_max_pixels=262144,
                                       reference_video_max_pixels=65536, reference_audio_duration=30.0,
                                       prompt=request['prompt'])
                reference = {}
                native.prepare_refs(args, upstream, tok, reference, {}, native.sha256_file)
                for field in ('effective_prompt', 'tokens', 'qwen_positions', 'text_tags', 'vision_spans'):
                    self.assertEqual(request[field], reference[field], field)
                ours_image, = request['visual_conditions']
                native_image, = reference['visual_conditions']
                self.assertEqual({**ours_image, 'rgb': None}, {**native_image, 'rgb': None})
                native_pcm, _ = native.prepare_driving_audio(Path(info['audio']), upstream, info['frame_count'])
                for actual, wanted in ((Path(ours_image['rgb']), Path(native_image['rgb'])),
                                       (Path(request['source_audio_pcm']), native_pcm)):
                    self.assertEqual(actual.resolve().parent, ours.resolve())
                    self.assertGreater(wanted.stat().st_size, 0)
                    self.assertEqual(native.sha256_file(actual), native.sha256_file(wanted), actual.name)
