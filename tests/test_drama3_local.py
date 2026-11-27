import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from backend.app import drama3_local as d


class DramaTests(unittest.TestCase):
    def test_reference_duration_reports_selected_file_and_actual_duration(self):
        with tempfile.TemporaryDirectory() as directory:
            voice = Path(directory) / 'selected-old.wav'
            for seconds in (2, 3, 12, 30, 76):
                with wave.open(str(voice), 'wb') as f:
                    f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                    f.writeframes(b'\0\0' * (8000 * seconds))
                if 3 <= seconds <= 30:
                    self.assertEqual(d.validate_reference_audio(voice), seconds)
                else:
                    with self.assertRaisesRegex(ValueError, f'selected-old.wav.*{seconds}\\.000 秒'):
                        d.validate_reference_audio(voice)

    def test_mp3_duration_and_unreadable_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            voice = Path(directory) / 'short.mp3'
            voice.touch()
            result = SimpleNamespace(returncode=0, stdout='{"format":{"duration":"12.384"}}')
            with patch.object(d.subprocess, 'run', return_value=result):
                self.assertEqual(d.validate_reference_audio(voice), 12.384)
                result.stdout = '{}'
                with self.assertRaisesRegex(ValueError, '无法读取.*short.mp3'):
                    d.validate_reference_audio(voice)

    def test_incomplete_install_fails_closed(self):
        with patch.object(d, 'ready', return_value=False):
            with self.assertRaises(RuntimeError):
                d.synthesize('test', Path('unused.wav'), Path('unused-reference.wav'), 'reference')

    def test_success_and_truncation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            voice = root / 'reference.wav'
            with wave.open(str(voice), 'wb') as f:
                f.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                f.writeframes(b'\0\0' * 64000)
            out = root / 'result.wav'
            def run(command, **kwargs):
                with wave.open(str(out), 'wb') as f:
                    f.setparams((1, 2, 44100, 0, 'NONE', 'not compressed'))
                    f.writeframes(b'\0\0' * 441)
                return SimpleNamespace(returncode=0, stderr='', stdout='custom_schema_output=' + json.dumps({'data': {'reached_limit': limit}}))
            with patch.object(d, 'ROOT', root), patch.object(d, 'ready', return_value=True), patch.object(d.subprocess, 'run', side_effect=run):
                limit = False
                d.synthesize('test', out, voice, 'reference')
                self.assertTrue(out.exists())
                limit = True
                with self.assertRaises(RuntimeError):
                    d.synthesize('test', out, voice, 'reference')
                self.assertFalse(out.exists())
