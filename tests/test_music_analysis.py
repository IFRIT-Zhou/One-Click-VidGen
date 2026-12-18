"""Offline fixtures with known hit times; no user media, models or API."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import wave

import numpy as np

from backend.app import music_analysis as music


class MusicTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "剪辑 片段.wav"

    def track(self, length, hits):
        rate = 16000
        x = np.zeros(round(length * rate))
        t = np.arange(1200) / rate
        for at, hz, amplitude in hits:
            start = round(at * rate)
            note = amplitude * np.sin(2 * np.pi * hz * t) * np.exp(-58 * t)
            x[start:start + len(t)] += note[:len(x) - start]
        with wave.open(str(self.path), "wb") as out:
            out.setparams((1, 2, rate, 0, "NONE", ""))
            out.writeframes(np.int16(x * 31000).tobytes())

    def test_beats_across_chunks_and_trim(self):
        self.track(14.5, [(.75 + .5 * i, 110, .8) for i in range(28)])
        data = music.analyze_music(self.path, start_s=.5, duration_s=12.5, fps=24)
        self.assertEqual(data["frame_count"], 300)
        self.assertEqual(len(data["energy_dbfs"]), 25)
        self.assertAlmostEqual(data["tempo"]["bpm"], 120, delta=1)
        self.assertEqual([e["frame"] for e in data["events"]], list(range(6, 300, 12)))
        self.assertEqual(set(e["band"] for e in data["events"]), {"low"})
        json.dumps(data, allow_nan=False)

    def test_band_strength_and_end(self):
        self.track(2.11, [(.4, 120, .8), (.97, 880, .35), (2.097, 4200, .3)])
        data = music.analyze_music(self.path, fps=30)
        self.assertIsNone(data["tempo"])
        self.assertEqual(data["duration_s"], 2.11)
        self.assertEqual(data["frame_count"], 64)
        events = data["events"]
        self.assertEqual([e["band"] for e in events], ["low", "mid", "high"])
        self.assertEqual(events[0]["strength"], 1.)
        for e, t in zip(events, (.4, .97, 2.097)):
            self.assertAlmostEqual(e["time_s"], t, delta=.016)
            self.assertLess(e["frame"], data["frame_count"])

    def test_silence_and_out_of_range(self):
        self.track(4.2, [])
        data = music.analyze_music(self.path, start_s=1)
        self.assertEqual(data["events"], [])
        self.assertEqual(data["energy_dbfs"], [-100.] * 7)
        self.assertIsNone(data["tempo"])
        with self.assertRaises(ValueError):
            music.analyze_music(self.path, start_s=6)

    def test_a_steady_note_is_not_a_hit_at_the_cut(self):
        for suffix in (".wav", ".mp3"):
            path = self.path.with_suffix(suffix)
            subprocess.run([music.ffmpeg_binary(), "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=800:duration=2", str(path)], check=True)
            data = music.analyze_music(path, start_s=.91, duration_s=1)
            self.assertEqual(data["events"], [])
            self.assertIsNone(data["tempo"])

    def test_strength_merge_and_fractional_fps(self):
        self.track(1.5, [(.12, 200, .18), (.32, 100, .8), (.95, 840, .5)])
        events = music.analyze_music(self.path, fps=1)["events"]
        self.assertEqual([e["frame"] for e in events], [0, 1])
        self.assertAlmostEqual(events[0]["time_s"], .32, delta=.016)
        self.assertEqual(events[0]["strength"], 1.)
        result = music.analyze_music(self.path, fps=24000 / 1001)
        self.assertEqual(result["frame_count"], 36)
        self.assertEqual(len(result["events"]), 3)

    def test_invalid_input(self):
        for opts in (dict(fps=float("nan")), dict(start_s=-1), dict(duration_s=301)):
            with self.assertRaises(ValueError):
                music.analyze_music(self.path, **opts)
        self.path.write_bytes(b"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nother.ts\n")
        with self.assertRaisesRegex(ValueError, "解码"):
            music.analyze_music(self.path)
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ffmpeg", 40)):
            with self.assertRaisesRegex(ValueError, "超时"):
                music.analyze_music(self.path)
