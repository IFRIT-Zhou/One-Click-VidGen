"""Offline CPU-only acceptance: generated color cards, tones, real AAC/MP4 and FFmpeg."""
from __future__ import annotations

import hashlib
import io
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

from backend.app import agent_h3_media as media


def card(size=(320, 180)):
    output = io.BytesIO()
    tags = PngImagePlugin.PngInfo()
    tags.add_text('comment', 'private source name')
    Image.new('RGB', size, 'navy').save(output, 'PNG', pnginfo=tags)
    return output.getvalue()


def voice(count, rate=48000):
    """Two distinguishable channels; the reference copy must not replace the stereo source."""
    pattern = b''.join(struct.pack('<hh', round(6000 * math.sin(math.pi * i / 24)),
                                   round(6000 * math.sin(math.pi * i / 12))) for i in range(48))
    data = io.BytesIO()
    with wave.open(data, 'wb') as f:
        f.setnchannels(2)
        f.setframerate(rate)
        f.setsampwidth(2)
        f.writeframes((pattern * ((count + 47) // 48))[:count * 4])
    return data.getvalue()


def movie(folder, *, size=(320, 180), seconds=10, sound=True, fps=24):
    n = math.ceil(seconds * 24)
    count = 5 + 17 * math.ceil((n - 5) / 17)
    width, height = size
    command = [media.ffmpeg_binary(), '-v', 'error', '-nostdin', '-y',
               '-f', 'lavfi', '-i', f'color=c=orange:s={width}x{height}:r={fps}']
    if sound:
        command.extend(['-f', 'lavfi', '-i', 'sine=frequency=500:sample_rate=48000', '-c:a', 'aac'])
    subprocess.run([*command, '-c:v', 'libx264', '-threads', '3', '-preset', 'ultrafast',
                    '-t', f'{count / fps:.8f}', '-movflags', '+faststart', str(folder / 'raw.mp4')],
                   check=True, capture_output=True, timeout=90)
    return dict(width=width, height=height, fps=24, duration_seconds=seconds, num_frames=count)


@unittest.skipUnless(shutil.which(media.ffmpeg_binary()) and shutil.which(media.ffprobe_binary()),
                     'FFmpeg and FFprobe required')
class H3DeliveryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.clip = self.root / 'clip.mp4'

    def test_clean_picture_and_unpadded_48k_upload(self):
        original = voice(400428, 44100)  # 9.08 seconds
        result = media.prepare(self.root, card((180, 320)), original, 'lip')
        self.assertEqual((result['width'], result['height'], result['audio_samples']), (180, 320, 435840))
        self.assertEqual((self.root / 'source.bin').read_bytes(), original)
        self.assertNotIn(b'private source', (self.root / 'image.png').read_bytes())
        for name, channels in (('audio', 1), ('original', 2)):
            path = self.root / (name + '.wav')
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), result[name + '_sha256'])
            with wave.open(str(path), 'rb') as f:
                self.assertEqual((f.getnframes(), f.getframerate(), f.getsampwidth(), f.getnchannels()),
                                 (435840, 48000, 2, channels))

    def test_rejects_mode_mismatches_private_or_invalid_input(self):
        for picture, audio, mode in ((card(), voice(2000), 'image'), (card(), None, 'rhythm'),
                                     (card(), None, 'lip'), (card(), None, 'guess'),
                                     (b'not a picture', None, 'image'), (card(), b'not sound', 'lip'),
                                     (card(), voice(14 * 48000 + 1), 'lip')):
            with self.assertRaises(ValueError) as error:
                media.prepare(self.root, picture, audio, mode)
            self.assertNotIn(str(self.root), str(error.exception))
            self.assertEqual(list(self.root.iterdir()), [])

    def test_raw_limit_inclusive_and_separate_from_local_lip_output(self):
        self.assertEqual(media.MAX_RAW_BYTES, 250 * 1024 * 1024)
        self.assertEqual(media._MAX_MUXED_BYTES, 300 * 1024 * 1024)
        spec = movie(self.root, seconds=2, sound=False)
        raw = self.root / 'raw.mp4'
        size = raw.stat().st_size
        with patch.object(media, 'MAX_RAW_BYTES', size - 1), patch.object(media, '_run') as run:
            with self.assertRaises(ValueError):
                media.validate_raw(raw, spec)
            run.assert_not_called()
        media.prepare(self.root, card(), voice(96000), 'lip')
        with patch.object(media, 'MAX_RAW_BYTES', size):
            self.assertEqual(media.validate_raw(raw, spec)['bytes'], size)
            result = media.finish(self.root, spec, 'lip', 96000)
            self.assertGreater(result['bytes'], size)

    def test_image_and_rhythm_keep_cloud_tracks_and_frames(self):
        spec = movie(self.root, size=(1664, 936))
        raw = (self.root / 'raw.mp4').read_bytes()
        for mode, data in (('image', None), ('rhythm', voice(435840))):
            prepared = media.prepare(self.root, card(), data, mode)
            result = media.finish(self.root, spec, mode, prepared['audio_samples'])
            self.assertEqual(self.clip.read_bytes(), raw)
            self.assertEqual((result['frame_count'], result['audio_source']), (243, 'generated'))
            self.assertEqual(result['recommended_trim'], {'start': 0, 'end': 10})
            self.assertFalse(result['lipsync'])

    def test_portrait_original_only_and_single_audio_track(self):
        spec = movie(self.root, size=(936, 1664))
        source = voice(435840)
        media.prepare(self.root, card((180, 320)), source, 'lip')
        result = media.finish(self.root, spec, 'lip', 435840)
        self.assertEqual((result['frame_count'], result['audio_source']), (218, 'original'))
        self.assertEqual(result['recommended_trim'], {'start': 0, 'end': 9.08})
        self.assertEqual((self.root / 'source.bin').read_bytes(), source)
        self.assertAlmostEqual(result['duration'], 9.08, delta=1/24 + .001)
        decoded = subprocess.check_output([media.ffmpeg_binary(), '-nostdin', '-v', 'error',
                                           '-i', str(self.clip), '-map', '0:a', '-f', 's16le', '-'])
        self.assertAlmostEqual(len(decoded) / (48000 * 2 * 2), 9.08, delta=.025)
        # Original stereo: 1 kHz left, 2 kHz right. No generated 500 Hz sound, no mono downmix.
        signal = list(struct.iter_unpack('<hh', decoded[19200:38400]))
        for channel, target in ((0, 1000), (1, 2000)):
            for hz in (500, 1000, 2000):
                level = abs(sum(s[channel] * math.sin(2 * math.pi * hz * i / 48000)
                                for i, s in enumerate(signal))) / len(signal)
                if hz == target:
                    self.assertGreater(level, 1500)
                else:
                    self.assertLess(level, 300)

    def test_short_fractional_and_14s_without_generated_sound(self):
        for seconds, samples, frames in ((2, 67200, 34), (9.08, 435840, 218), (14, 672000, 336)):
            spec = movie(self.root, size=(640, 384), seconds=seconds, sound=False)
            media.prepare(self.root, card(), voice(samples), 'lip')
            result = media.finish(self.root, spec, 'lip', samples)
            self.assertEqual((result['frames'], result['has_audio']), (frames, True))
            self.assertEqual(result['sha256'], hashlib.sha256(self.clip.read_bytes()).hexdigest())


    def test_corruption_dimensions_cadence_and_unchanged_previous_clip(self):
        spec = movie(self.root, seconds=2)
        original = (self.root / 'raw.mp4').read_bytes()
        self.clip.write_bytes(b'previous selection')
        for change in (dict(width=180), dict(height=320), dict(fps=25), dict(num_frames=57)):
            with self.assertRaises(ValueError):
                media.finish(self.root, {**spec, **change}, 'image', 0)
        for data in (card(), original[:len(original)//2], b'<!DOCTYPE html>'):
            (self.root / 'raw.mp4').write_bytes(data)
            with self.assertRaises(ValueError):
                media.finish(self.root, spec, 'image', 0)
        spec = movie(self.root, seconds=2, fps=25)
        with self.assertRaises(ValueError):
            media.finish(self.root, spec, 'image', 0)
        self.assertEqual(self.clip.read_bytes(), b'previous selection')

    def test_failed_remux_can_resume_from_local_raw_and_original(self):
        spec = movie(self.root, seconds=2)
        n = 72000
        media.prepare(self.root, card(), voice(n), 'lip')
        raw = (self.root / 'raw.mp4').read_bytes()
        master = (self.root / 'original.wav').read_bytes()
        run = media._run

        def fail_remux(cmd, *args):
            if '-map_chapters' in cmd:
                raise ValueError('simulated mux failure')
            return run(cmd, *args)

        with patch.object(media, '_run', side_effect=fail_remux):
            with self.assertRaisesRegex(ValueError, 'simulated'):
                media.finish(self.root, spec, 'lip', n)
        self.assertFalse(self.clip.exists())
        self.assertEqual((self.root / 'raw.mp4').read_bytes(), raw)
        self.assertEqual((self.root / 'original.wav').read_bytes(), master)
        self.assertEqual(media.finish(self.root, spec, 'lip', n)['frame_count'], 36)

    def test_never_shortens_original_or_substitutes_a_missing_master(self):
        spec = movie(self.root, seconds=2)
        media.prepare(self.root, card(), voice(96001), 'lip')
        with self.assertRaisesRegex(ValueError, '裁声'):
            media.finish(self.root, spec, 'lip', 96001)
        with self.assertRaises(ValueError):
            media.finish(self.root, spec, 'lip', 96000)
        (self.root / 'original.wav').unlink()
        with self.assertRaises(ValueError):
            media.finish(self.root, spec, 'lip', 96000)
        self.assertFalse(self.clip.exists())

    def test_image_may_have_no_audio(self):
        spec = movie(self.root, seconds=2, sound=False)
        info = media.finish(self.root, spec, 'image', 0)
        self.assertEqual((info['has_audio'], info['audio_source']), (False, 'none'))
        self.assertEqual((self.root / 'raw.mp4').read_bytes(), self.clip.read_bytes())
