"""CPU-only tests: user delivery dimensions are not raw Tela sampling dimensions."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from PIL import Image

from backend.app import realita_media as media

if __package__:
    from . import test_realita_media as fixtures
else:
    import test_realita_media as fixtures


class CustomCanvasTests(unittest.TestCase):
    def test_fixed_presets_are_unchanged_and_custom_sizes_do_not_register(self):
        presets = {
            'portrait_hd': (1056, 1408), 'portrait_lite': (768, 1024),
            'landscape_hd': (1536, 864), 'landscape_lite': (1024, 576),
            'vertical_hd': (864, 1536), 'vertical_lite': (576, 1024),
        }
        for name, expected in presets.items():
            size = media.canvas(name)
            self.assertEqual((size.width, size.height), expected)
            self.assertEqual((size.native_width, size.native_height), expected)
        for w, h in ((256, 256), (256, 512), (512, 256), (1280, 720), (720, 1280),
                     (1080, 1080), (1920, 1080), (1080, 1920), (1440, 1440), (318, 278)):
            with self.subTest(w=w, h=h):
                key = f'custom_{w}x{h}'
                size = media.canvas(key)
                self.assertEqual((size.id, size.width, size.height), (key, w, h))
                self.assertEqual(size.base_width * size.native_height, size.base_height * size.native_width)
                self.assertLessEqual(size.native_width * size.native_height, 1056 * 1408)
                for n in (size.base_width, size.base_height, size.native_width, size.native_height):
                    self.assertGreater(n, 0)
                    self.assertEqual(n % 32, 0)
        self.assertEqual(set(media.CANVASES), set(presets))

    def test_only_canonical_bounded_even_dimensions_are_accepted(self):
        for key in (None, 1, True, {'width': 720, 'height': 1280}, ['custom_320x320'],
                    'custom_254x320', 'custom_320x254', 'custom_1922x960', 'custom_960x1922',
                    'custom_1920x1082', 'custom_1440x1442', 'custom_514x256', 'custom_256x514',
                    'custom_719x1280', 'custom_1280x719', 'custom_0320x320', 'custom_320x0320',
                    'custom_320x320.0', 'custom_320X320', 'custom_３２０x320', 'custom_320x320\n',
                    'custom_320x320x320', 'custom_320x320 --seed 0', 'custom_320x320/../other',
                    'custom_320x320_native_4096x4096'):
            with self.subTest(key=key), self.assertRaises(ValueError):
                media.canvas(key)


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
class CustomMediaTests(unittest.TestCase):
    # Reuse the synthetic files and stereo generator without inheriting the entire suite.
    setUp = fixtures.OriginalAudioTests.setUp
    write_audio = fixtures.OriginalAudioTests.write_audio

    def test_reference_uses_center_crop_and_native_size_independent_of_source(self):
        self.write_audio(16001)
        # Red and green margins are outside the wanted view. A stretch, or
        # aligning to either edge rather than the center, will leave them visible.
        cases = [
            ((160, 160), (1280, 720), 24, 'y'),
            ((160, 160), (720, 1280), 24, 'x'),
            ((2048, 1536), (512, 512), 160, 'x'),
            ((32, 12), (318, 278), 6, 'x'),  # smaller than the reduced target ratio 159:139
            ((1, 1), (512, 512), 0, 'x'),
        ]
        for i, ((sw, sh), (w, h), margin, axis) in enumerate(cases):
            with self.subTest(source=(sw, sh), output=(w, h)):
                picture = Image.new('RGB', (sw, sh), 'blue')
                if margin:
                    picture.paste('red', (0, 0, margin, sh) if axis == 'x' else (0, 0, sw, margin))
                    picture.paste('green', (sw - margin, 0, sw, sh) if axis == 'x' else (0, sh - margin, sw, sh))
                picture.save(self.png)
                size = media.canvas(f'custom_{w}x{h}')
                info = media.prepare_c(self.png, self.wav, self.root / str(i), size=size, **self.tools)
                self.assertEqual((info['size_id'], info['width'], info['height']), (size.id, w, h))
                native = (size.native_width, size.native_height)
                self.assertEqual((info['native_width'], info['native_height']), native)
                self.assertEqual(Path(info['image']).name, 'ref.png')
                with Image.open(info['image']) as ref:
                    self.assertEqual(ref.size, native)
                    for fraction in (.04, .5, .96):
                        r, g, b = ref.getpixel((int(ref.width * fraction), int(ref.height * fraction)))
                        self.assertLess(max(r, g), 16)
                        self.assertGreater(b, 239)

    def test_single_pass_trims_window_padding_but_keeps_full_audio(self):
        for key, samples, padded, frames in [('portrait_single', 192000, 107, 96),
                                             ('vertical_single', 279600, 141, 140)]:
            with self.subTest(size=key):
                size = media.canvas(key)
                self.write_audio(samples)
                info = media.prepare_c(self.png, self.wav, self.root / key, size=size, **self.tools)
                self.assertEqual((info['frame_count'], info['target_frames']), (padded, frames))
                with Image.open(info['image']) as image:
                    self.assertEqual(image.size, (size.width, size.height))
                subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi',
                                '-i', f'color=c=navy:s={size.width}x{size.height}:r=24', '-frames:v', str(padded),
                                '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', self.raw],
                               check=True, timeout=45)
                out = self.root / (key + '.mp4')
                result = media.finish(self.raw, info, out, width=size.width, height=size.height, **self.tools)
                self.assertEqual((result['source_frames'], result['frame_count']), (padded, frames))
                stream = json.loads(subprocess.check_output([
                    self.tools['ffprobe'], '-v', 'error', '-select_streams', 'a:0', '-show_entries',
                    'stream=sample_rate,channels,duration_ts', '-of', 'json', out], timeout=30))['streams'][0]
                self.assertEqual((int(stream['sample_rate']), stream['channels'], stream['duration_ts']),
                                 (48000, 2, samples))

    def test_only_native_input_is_accepted_then_exact_size_and_original_audio_are_delivered(self):
        size = media.canvas('custom_318x278')
        self.write_audio(16001)
        info = media.prepare_c(self.png, self.wav, self.folder, size=size, **self.tools)
        native = (size.native_width, size.native_height)
        self.assertNotEqual(native, (318, 278))

        def encode(w, h):
            subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi',
                            '-i', f'color=c=navy:s={w}x{h}:r=24', '-frames:v', str(info['frame_count']),
                            '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', self.raw],
                           check=True, timeout=45)

        def deliver(plan):
            return media.finish(self.raw, plan, self.target, width=318, height=278, **self.tools)

        encode(318, 278)
        with self.assertRaises(ValueError):
            deliver(info)
        with self.assertRaises(ValueError):
            deliver(info | {'native_width': 318, 'native_height': 278})
        self.assertFalse(self.target.exists())
        encode(*native)
        result = deliver(info)
        self.assertEqual((result['source_frames'], result['frame_count']), (107, 9))
        probe = json.loads(subprocess.check_output(
            [self.tools['ffprobe'], '-v', 'error', '-show_entries',
             'stream=codec_type,width,height,nb_frames,avg_frame_rate,duration_ts,sample_rate,channels',
             '-of', 'json', self.target], timeout=30))
        tracks = {s['codec_type']: s for s in probe['streams']}
        v, a = tracks['video'], tracks['audio']
        self.assertEqual((v['width'], v['height'], int(v['nb_frames']), v['avg_frame_rate']), (318, 278, 9, '24/1'))
        self.assertEqual((int(a['sample_rate']), a['channels'], a['duration_ts']), (48000, 2, 16001))
