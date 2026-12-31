"""Synthetic, CPU-only checks; no OCV services, user files or weights required."""
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image, PngImagePlugin

from backend.app import realita_media as media


class FrameTests(unittest.TestCase):
    def test_sample_boundaries(self):
        for samples, expected in ((1, (1, 22)), (44000, (22, 22)), (44001, (23, 39)),
                                  (48000, (24, 39)), (78000, (39, 39)), (78001, (40, 56)),
                                  (60 * 48000, (1440, 1450))):
            self.assertEqual(media._plan(samples), expected)

    def test_c_window_floor_and_long_samples(self):
        for samples, expected in ((1, (1, 107)), (48001, (25, 107)), (214000, (107, 107)),
                                  (214001, (108, 124)), (960000, (480, 481)), (2880000, (1440, 1450)),
                                  (2880001, (1441, 1450)), (300 * 48000, (7200, 7213)),
                                  (media.C_MAX_SECONDS * 48000, (media.C_MAX_SECONDS * 24, media.C_MAX_FRAMES))):
            self.assertEqual(media._plan_c(samples), expected)
        for samples in (0, -1, True, media.C_MAX_SECONDS * 48000 + 1):
            with self.assertRaises(ValueError):
                media._plan_c(samples)

    def test_c_rejects_invalid_selection_before_decoding(self):
        for key, bad in (('start_ms', (-1, 1.5, False, media.C_MAX_SOURCE_SECONDS * 1000)),
                         ('duration_ms', (-1, 0, 1.5, True, media.C_MAX_SECONDS * 1000 + 1))):
            for value in bad:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, '^原声'):
                    media.prepare_c(None, None, None, ffmpeg=None, ffprobe=None, **{key: value})


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
class OriginalAudioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tools = {name: Path(shutil.which(name)) for name in ('ffmpeg', 'ffprobe')}
        self.png, self.wav = self.root / '角色.png', self.root / '原声.wav'
        self.folder = self.root / 'job'
        self.raw, self.target = self.root / 'raw.mp4', self.root / 'out.mp4'
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text('comment', 'do not keep')
        Image.new('RGB', (80, 160), 'navy').save(self.png, pnginfo=metadata)

    def write_audio(self, samples, rate=48000):
        period = b''.join(struct.pack('<hh', round(6000 * math.sin(math.pi * i / 24)),
                                     round(6000 * math.sin(math.pi * i / 12))) for i in range(48))
        with wave.open(str(self.wav), 'wb') as f:
            f.setparams((2, 2, rate, 0, 'NONE', 'NONE'))
            f.writeframes((period * (samples // 48 + 1))[:4 * samples])

    def prepare(self, samples=48001, rate=48000, limit=60):
        self.write_audio(samples, rate)
        return media.prepare(self.png, self.wav, self.folder, **self.tools, max_seconds=limit)

    def prepare_c(self, samples, rate=48000):
        self.write_audio(samples, rate)
        return media.prepare_c(self.png, self.wav, self.folder, **self.tools)

    def movie(self, count=39, fps=24):
        subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                        f'testsrc2=size=160x320:rate={fps}', '-f', 'lavfi', '-i', 'sine=frequency=500',
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', '-c:a', 'aac',
                        '-t', f'{count / fps:.8f}', self.raw], check=True, timeout=30)

    def finish(self, info, width=160):
        return media.finish(self.raw, info, self.target, width=width, height=320, **self.tools)

    def test_clean_picture_and_resample(self):
        info = self.prepare(44100, 44100, 1)
        self.assertEqual((info['samples'], info['duration'], info['target_frames']), (48000, 1, 24))
        with Image.open(info['image']) as picture:
            self.assertEqual(picture.size, (80, 160))
            self.assertNotIn('comment', picture.info)
        with wave.open(info['audio']) as f:
            self.assertEqual(f.getparams()[:4], (2, 2, 48000, 48000))

    def test_trim_real_frames_keep_original_stereo_and_no_overwrite(self):
        info = self.prepare()
        self.movie()
        result = self.finish(info)
        self.assertEqual((result['source_frames'], result['frame_count']), (39, 25))
        decoded = subprocess.check_output([self.tools['ffmpeg'], '-v', 'error', '-i', self.target,
                                           '-map', '0:a', '-f', 's16le', '-'], timeout=30)
        signal = list(struct.iter_unpack('<hh', decoded[19200:38400]))
        for channel, frequency in enumerate((1000, 2000)):
            for hz in (500, 1000, 2000):
                level = abs(sum(x[channel] * math.sin(2 * math.pi * hz * i / 48000)
                                for i, x in enumerate(signal))) / len(signal)
                if hz == frequency:
                    self.assertGreater(level, 1500)
                else:
                    self.assertLess(level, 300)
        before = self.target.read_bytes()
        with self.assertRaisesRegex(ValueError, '已存在'):
            self.finish(info)
        self.assertEqual(self.target.read_bytes(), before)

    def test_over_limit_and_invalid_input_leave_no_partial_files(self):
        with self.assertRaisesRegex(ValueError, '超过 1 秒'):
            self.prepare(48001, limit=1)
        self.wav.write_bytes(b'#EXTM3U\n#EXTINF:3,\nfile:///not-allowed.wav')
        with self.assertRaises(ValueError):
            media.prepare(self.png, self.wav, self.folder, **self.tools)
        self.png.write_bytes(b'<!DOCTYPE html>')
        with self.assertRaises(ValueError):
            self.prepare()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_reject_short_or_wrong_video_without_silently_filling(self):
        info = self.prepare(48001)
        for count, fps, width in ((24, 24, 160), (40, 24, 160), (39, 25, 160), (39, 24, 320)):
            with self.subTest(count=count, fps=fps, width=width):
                self.movie(count=count, fps=fps)
                with self.assertRaises(ValueError):
                    self.finish(info, width)
                self.assertFalse(self.target.exists())
        self.raw.write_bytes(self.raw.read_bytes()[:500])
        with self.assertRaises(ValueError):
            self.finish(info)
        self.assertFalse(self.target.exists())

    def test_refuse_changed_audio_or_plan(self):
        info = self.prepare(48000)
        self.movie()
        with self.assertRaises(ValueError):
            self.finish({**info, 'target_frames': 22})
        with self.assertRaisesRegex(ValueError, '同名'):
            self.prepare(48000)
        original = Path(info['audio'])
        original.write_bytes(original.read_bytes()[:-2] + b'xy')
        with self.assertRaisesRegex(ValueError, '母带'):
            self.finish(info)
        self.assertFalse(self.target.exists())

    def test_c_preserves_stereo_and_pads_only_the_driver(self):
        for seconds, frames in ((20, 481), (60, 1450)):
            with self.subTest(seconds=seconds):
                self.folder = self.root / str(seconds)
                n = seconds * 48000
                info = self.prepare_c(n)
                self.assertEqual((info['width'], info['height']), (1056, 1408))
                self.assertEqual((info['duration'], info['samples'], info['target_frames'], info['frame_count']),
                                 (seconds, n, seconds * 24, frames))
                self.assertEqual({p.name for p in self.folder.iterdir()}, {'master.wav', 'voice.wav', 'ref.png'})
                for key in ('audio', 'voice', 'image'):
                    self.assertEqual(media._digest(Path(info[key])), info[key + '_sha256'])
                with wave.open(str(self.wav)) as src, wave.open(info['audio']) as master, wave.open(info['voice']) as voice:
                    pcm = src.readframes(n)
                    self.assertEqual(master.getparams()[:4], (2, 2, 48000, n))
                    self.assertEqual(voice.getparams()[:4], (2, 2, 48000, frames * 2000))
                    self.assertEqual(master.readframes(n), pcm)
                    self.assertEqual(voice.readframes(n), pcm)
                    tail = frames * 2000 - n
                    self.assertEqual(voice.readframes(tail), bytes(4 * tail))

    def test_207_seconds_to_eof_can_be_planned_as_one_render_or_four(self):
        from backend.app import realita_c as runner
        info = self.prepare_c(207 * 48000)
        with wave.open(info['audio']) as original, wave.open(info['voice']) as padded:
            self.assertEqual(original.getnframes(), 207 * 48000)
            self.assertEqual(padded.getnframes(), 4969 * 2000)
        self.assertEqual((info['duration'], info['target_frames']), (207, 4968))
        parts = runner._part_ranges(info)
        self.assertEqual(len(parts), 4)
        self.assertEqual(sum(p['samples'] for _, p in parts), info['samples'])
        single = runner._part_ranges(info, auto_split=False, continuous_ms=runner.LONG_MAX_MS)
        self.assertEqual(single, [(0, info)])

    def test_c_five_minutes_and_exact_selected_stereo_content(self):
        # Each stereo pair identifies its second in the original file.
        with wave.open(str(self.wav), 'wb') as f:
            f.setparams((2, 2, 48000, 0, 'NONE', 'NONE'))
            for i in range(300):
                f.writeframesraw(struct.pack('<hh', i, -i) * 48000)
        before = media._digest(self.wav)
        with self.assertRaisesRegex(ValueError, '超过 60 秒'):
            media.prepare(self.png, self.wav, self.folder, **self.tools)
        full = media.prepare_c(self.png, self.wav, self.folder, **self.tools)
        self.assertEqual((full['duration'], full['target_frames'], full['frame_count']), (300, 7200, 7213))
        selected = media.prepare_c(self.png, self.wav, self.root / 'middle', **self.tools,
                                   start_ms=150000, duration_ms=30000)
        self.assertEqual((selected['duration'], selected['samples'], selected['target_frames']), (30, 1440000, 720))
        for key in ('audio', 'voice'):
            with wave.open(selected[key]) as f:
                for i in range(150, 180):
                    self.assertEqual(f.readframes(48000), struct.pack('<hh', i, -i) * 48000)
                pad = 0 if key == 'audio' else selected['frame_count'] * 2000 - selected['samples']
                self.assertEqual(f.readframes(pad + 1), bytes(4 * pad))
        tail = media.prepare_c(self.png, self.wav, self.root / 'tail', **self.tools, start_ms=299999)
        self.assertEqual(tail['samples'], 48)
        with wave.open(tail['audio']) as f:
            self.assertEqual(f.readframes(49), struct.pack('<hh', 299, -299) * 48)
        driver = self.root / 'segment.wav'
        media._condition(Path(full['audio']), driver, 48000, 107, start_sample=153 * 48000)
        with wave.open(str(driver)) as f:
            self.assertEqual(f.readframes(48000), struct.pack('<hh', 153, -153) * 48000)
            self.assertEqual(f.readframes(200000), bytes((107 * 2000 - 48000) * 4))
        self.assertEqual(media._digest(self.wav), before)

    def test_c_trim_after_resample_and_exact_end(self):
        full = self.prepare_c(44100, 44100)
        part = media.prepare_c(self.png, self.wav, self.root / 'part', **self.tools,
                               start_ms=321, duration_ms=679)
        self.assertEqual(part['samples'], 679 * 48)
        with wave.open(full['audio']) as ref, wave.open(part['audio']) as cut:
            ref.setpos(321 * 48)
            self.assertEqual(cut.readframes(48000), ref.readframes(48000))

    def test_c_rejects_past_eof_or_short_selection_without_publishing(self):
        self.write_audio(48000)
        for start, duration in ((999, 2), (1000, None), (1001, 1)):
            with self.subTest(start=start), self.assertRaisesRegex(ValueError, '^原声.*结尾'):
                media.prepare_c(self.png, self.wav, self.folder, **self.tools, start_ms=start, duration_ms=duration)
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_c_delivers_long_selection_without_driver_padding(self):
        self.write_audio(62 * 48000)
        size = media.canvas('custom_512x512')
        info = media.prepare_c(self.png, self.wav, self.folder, **self.tools, size=size, start_ms=1000)
        subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        'color=c=navy:s=512x512:r=24', '-frames:v', str(info['frame_count']), '-c:v', 'libx264',
                        '-preset', 'ultrafast', '-threads', '2', self.raw], check=True, timeout=45)
        result = media.finish(self.raw, info, self.target, width=512, height=512, **self.tools)
        self.assertGreater(result['source_frames'], result['frame_count'])
        self.assertEqual((result['frame_count'], result['audio_duration']), (61 * 24, 61))

    def test_c_join_checks_each_source_and_drops_each_padded_tail(self):
        self.write_audio(96001)
        size = media.canvas('custom_256x256')
        info = media.prepare_c(self.png, self.wav, self.folder, **self.tools, size=size)
        first, last = self.root / 'first.mp4', self.root / '第二 片.mp4'
        p = dict(samples=48000, target_frames=24, frame_count=107)
        q = dict(samples=48001, target_frames=25, frame_count=107)

        def deliver(parts):
            return media.finish_parts(parts, info, self.target, width=256, height=256, **self.tools)

        def encode(path, color, frames):
            subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            f'color=c={color}:s=512x512:r=24', '-frames:v', str(frames), '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-threads', '2', path], check=True, timeout=45)

        with self.assertRaisesRegex(ValueError, '分段计划'):
            deliver([(first, p), (last, p)])
        with self.assertRaisesRegex(ValueError, '分段帧数'):
            deliver([(first, q), (last, p)])  # a partial frame is only legal at the end
        parts = [(first, p), (last, q)]
        encode(first, 'red', 107)
        encode(last, 'blue', 106)
        with self.assertRaisesRegex(ValueError, '视频损坏'):
            deliver(parts)
        self.assertFalse(self.target.exists())
        encode(last, 'blue', 107)
        result = deliver(parts)
        self.assertEqual((result['frame_count'], result['source_frames']), (49, 214))
        self.assertEqual(result['audio_duration'], 96001 / 48000)
        rgb = subprocess.check_output([self.tools['ffmpeg'], '-v', 'error', '-i', self.target, '-map', '0:v:0',
                                       '-vf', 'scale=2:2', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-'], timeout=30)
        self.assertEqual([rgb[i] > rgb[i+2] for i in range(0, len(rgb), 12)], [True] * 24 + [False] * 25)
        with self.assertRaisesRegex(ValueError, '已存在'):
            deliver(parts)

    def test_c_center_crop_after_orientation_and_flatten_transparency(self):
        # 2:1 source tagged to rotate clockwise becomes 1:2. Outer red strips
        # are then cropped, the transparent side should turn white, not black.
        src = Image.new('RGBA', (240, 120), 'red')
        src.paste((0, 0, 0, 0), (40, 0, 200, 60))
        src.paste((0, 0, 255, 255), (40, 60, 200, 120))
        orientation = Image.Exif()
        orientation[274] = 6
        src.save(self.png, exif=orientation)
        info = self.prepare_c(44100, 44100)
        self.assertEqual((info['samples'], info['target_frames'], info['frame_count']), (48000, 24, 107))
        with Image.open(info['image']) as pic:
            self.assertEqual((pic.mode, pic.size), ('RGB', (1056, 1408)))
            self.assertFalse(pic.getexif())
            for y in (30, 700, 1378):
                self.assertEqual(pic.getpixel((200, y)), (0, 0, 255))
                self.assertEqual(pic.getpixel((800, y)), (255, 255, 255))

    def test_c_center_crop_mux_and_size_mismatch_for_all_canvases(self):
        self.write_audio(48001)
        src = Image.new('RGB', (320, 320), 'blue')
        src.paste('red', (0, 0, 320, 30))
        src.paste('green', (0, 0, 30, 320))
        src.save(self.png)
        for size in media.CANVASES.values():
            with self.subTest(size=size.id):
                w, h = size.width, size.height
                info = media.prepare_c(self.png, self.wav, self.root / size.id, size=size, **self.tools)
                self.assertEqual(info['size_id'], size.id)
                with Image.open(info['image']) as pic:
                    self.assertEqual(pic.size, (w, h))
                    self.assertEqual(pic.getpixel((w//2, 4)), (0, 0, 255) if w > h else (255, 0, 0))
                    self.assertEqual(pic.getpixel((4, h//2)), (0, 128, 0) if w > h else (0, 0, 255))
                with self.assertRaisesRegex(ValueError, '所选'):
                    media.finish(self.raw, info, self.target, width=h, height=w, **self.tools)
                subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi',
                                '-i', f'color=c=navy:s={w}x{h}:r=24', '-frames:v', '107', '-c:v', 'libx264',
                                '-preset', 'ultrafast', '-threads', '2', self.raw], check=True, timeout=45)
                output = self.root / (size.id + '.mp4')
                result = media.finish(self.raw, info, output, width=w, height=h, **self.tools)
                self.assertEqual((result['width'], result['height'], result['frame_count']), (w, h, 25))
                self.assertEqual(result['audio_duration'], 48001 / 48000)

    def test_c_refuses_overrun_and_animated_sources(self):
        # Exercise the real safety bound without generating half an hour of PCM.
        with patch.object(media, 'C_MAX_SECONDS', 2):
            for samples, rate in ((2 * 48000 + 1, 48000), (3 * 8000, 8000)):
                with self.subTest(samples=samples), self.assertRaisesRegex(ValueError, '超过 2 秒'):
                    self.prepare_c(samples, rate)
        src = Image.new('RGB', (80, 120), 'green')
        src.save(self.png, save_all=True, append_images=[Image.new('RGB', src.size, 'red')])
        with self.assertRaisesRegex(ValueError, '单张静态图片'):
            self.prepare_c(48000)
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_c_no_overwrite_or_partial_bundle(self):
        self.folder.mkdir()
        existing = self.folder / 'voice.wav'
        existing.write_bytes(b'original')
        with self.assertRaisesRegex(ValueError, '同名'):
            self.prepare_c(48000)
        self.assertEqual(existing.read_bytes(), b'original')
        existing.unlink()
        publish = media._publish

        def conflict(stage, target):
            if target == existing:
                target.write_bytes(b'another job')
            publish(stage, target)

        with patch.object(media, '_publish', side_effect=conflict), self.assertRaises(ValueError):
            self.prepare_c(48000)
        self.assertEqual(list(self.folder.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b'another job')

    def test_c_mux_uses_exact_samples_and_checks_the_padded_video(self):
        info = self.prepare_c(48001)
        def encode(n):
            subprocess.run([self.tools['ffmpeg'], '-nostdin', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                            'color=c=navy:s=1056x1408:r=24', '-frames:v', str(n), '-c:v', 'libx264',
                            '-preset', 'ultrafast', '-threads', '2', self.raw], check=True, timeout=45)

        def deliver(spec):
            return media.finish(self.raw, spec, self.target, width=1056, height=1408, **self.tools)

        encode(106)
        with self.assertRaisesRegex(ValueError, '视频损坏'):
            deliver(info)
        self.assertFalse(self.target.exists())
        encode(107)
        with self.assertRaisesRegex(ValueError, '帧数计划'):
            deliver(info | {'frame_count': 39})
        with self.assertRaisesRegex(ValueError, '母带'):
            deliver(info | {'audio': info['voice']})
        result = deliver(info)
        self.assertEqual((result['source_frames'], result['frame_count']), (107, 25))
        self.assertEqual(result['audio_duration'], 48001 / 48000)
        samples = subprocess.check_output([self.tools['ffprobe'], '-v', 'error', '-select_streams', 'a:0',
                                           '-show_entries', 'stream=duration_ts', '-of', 'csv=p=0', self.target],
                                          timeout=30)
        self.assertEqual(samples.strip(), b'48001')
