"""OCV recommended voices: the new default, listening before choosing, and Drama 3 auto transcript."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import auth
from backend.app import indextts25_local as local
from backend.app import voice_reference_text as vrt


class DefaultVoiceTests(unittest.TestCase):
    def test_new_default_is_the_recommended_voice(self):
        with patch.dict(os.environ, {'INDEXTTS25_DEFAULT_VOICE': ''}):
            self.assertEqual(local.default_voice_id(), 'ocv:male_baritone_narrator')
            self.assertEqual(local.load_indextts25_config().default_voice, 'ocv:male_baritone_narrator')
        with patch.dict(os.environ, {'INDEXTTS25_DEFAULT_VOICE': 'voice_05.wav'}):  # the old factory value
            self.assertEqual(local.default_voice_id(), 'ocv:male_baritone_narrator')
        with patch.dict(os.environ, {'INDEXTTS25_DEFAULT_VOICE': 'voice_03.wav'}):  # a deliberate choice stays
            self.assertEqual(local.default_voice_id(), 'voice_03.wav')
        with patch.object(local, 'voice_presets', return_value={'default': '', 'voices': []}), \
                patch.dict(os.environ, {'INDEXTTS25_DEFAULT_VOICE': ''}):
            self.assertEqual(local.default_voice_id(), 'voice_05.wav')  # presets missing: old behaviour

    def test_old_sample_voices_still_resolve(self):
        config = local.load_indextts25_config()
        if (config.examples_dir / 'voice_05.wav').is_file():
            self.assertTrue(local.resolve_voice_reference(config, 'voice_05.wav').is_file())


class RouteTests(unittest.TestCase):
    def setUp(self):
        p = patch.object(auth, 'require_user', lambda request: {'id': 7})
        p.start()
        self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(vrt.router)
        self.client = TestClient(app)

    def test_preview_audio_of_a_recommended_voice(self):
        r = self.client.get('/api/tts/voice-presets/ocv:female_gentle/audio')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content[:4], b'RIFF')
        for bad in ('voice_05.wav', 'ocv:..%2F..%2Fmanifest', 'ocv:unknown'):
            self.assertEqual(self.client.get(f'/api/tts/voice-presets/{bad}/audio').status_code, 404)

    def test_reference_text_for_the_chosen_voice(self):
        seen = {}

        def transcribe(voice, cache_dir):
            seen.update(voice=voice, cache=cache_dir)
            return '大家好，这是参考音频。'
        with patch.object(vrt, 'reference_text_for', side_effect=transcribe):
            r = self.client.post('/api/tts/reference-text', json={'voice_id': 'ocv:male_baritone_narrator'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()['text'], '大家好，这是参考音频。')
        self.assertEqual(Path(seen['voice']).name, 'male_baritone_narrator.wav')
        self.assertIn(os.path.join('agent_work', '7'), str(seen['cache']))
        with patch.object(vrt, 'reference_text_for', side_effect=RuntimeError('本机语音识别不可用')):
            r = self.client.post('/api/tts/reference-text', json={'voice_id': 'ocv:male_baritone_narrator'})
        self.assertEqual(r.status_code, 422)
        self.assertIn('语音识别', r.json()['detail'])


if __name__ == '__main__':
    unittest.main()
