import copy
import json
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from backend.app import video_generation as vg, h3_prompt_agent as agent
from backend.app.video_audio_sync import shot_audio_digest
from test_h3_prompt_authority import INLINE


class H3ShotCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        Image.new('RGB',(32,32),'blue').save(self.root/'image.jpg')
        self.record = {'audio':'voice.wav', 'creation_parameters':{'language_route':'personal'}}
        self.shot = dict(image='image.jpg', video_prompt='A man watches the clouds.',
                         source_subtitles=[{'text':'云来了。'}], start=0, duration=10, generation_duration=10)
        self.voice(1, 2)
        with patch.object(agent,'generate_gemini_text',return_value=json.dumps({'h3_prompt':INLINE})):
            prompt, source, reused = self.prepare(self.shot)
        self.assertFalse(reused)
        self.shot.update(h3_prompt=prompt, h3_prompt_source=source, h3_cache_version=2)

    def voice(self, *seconds):
        with wave.open(str(self.root/'voice.wav'),'wb') as w:
            w.setparams((1,2,8000,0,'NONE','not compressed'))
            w.writeframes(b''.join(bytes([v,0])*80000 for v in seconds))

    def prepare(self, shot, sync=True):
        return vg._prepare_h3(self.root,self.record,copy.deepcopy(shot),shot['video_prompt'],True,sync)

    def test_shift_and_unrelated_audio_edit_reuse_before_login(self):
        self.voice(7,1,3)
        self.record['creation_parameters']['language_route']='cloud'
        with patch.object(vg.studio,'project_language_scope',side_effect=AssertionError('no login')):
            for profile in ('ocv-h3-tela-42','ocv-h3-tela-63','h3-fast'):
                shot = dict(self.shot, start=10, video_generation_options={'profile_id':profile})
                self.assertTrue(self.prepare(shot)[2])

    def test_old_rhythm_prompt_drops_only_injected_speaker_without_reconversion(self):
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})) as llm:
            current, source, reused = self.prepare(self.shot, sync=False)
        self.assertFalse(reused)
        payload = json.loads(llm.call_args.kwargs['user_prompt'])
        self.assertEqual(payload['spoken_text'], '')
        self.assertIn('off-screen timing', payload['reference_assets'][1]['role'])
        self.assertNotIn('云来了。', current)
        self.assertNotIn(agent._SPEAKER_DEFINITION, current)
        self.assertIn(agent._AUDIO_TIMING_DIRECTION, current)
        old = current.replace('<Audio 1> is an off-screen timing guide.', agent._SPEAKER_DEFINITION).replace(
            agent._AUDIO_TIMING_DIRECTION, agent._LEGACY_TIMING_DIRECTION)
        self.assertIn(agent._SPEAKER_DEFINITION, old)
        shot = dict(self.shot, h3_prompt=old, h3_prompt_source=source)
        with patch.object(vg.studio, 'project_language_scope', side_effect=AssertionError('no login')):
            self.assertEqual(self.prepare(shot, sync=False), (current, source, True))
        self.assertEqual(shot['h3_prompt'], old)
        self.assertIn(agent._SPEAKER_DEFINITION, self.shot['h3_prompt'])
        self.assertIn('云来了。', self.shot['h3_prompt'])

    def test_old_whole_audio_fingerprint_upgrades_offline(self):
        old = dict(self.shot, reference_audio_digest=shot_audio_digest(self.root/'voice.wav',{}))
        old.pop('h3_cache_version')
        old['h3_prompt_source'] = agent.source_fingerprint(old,10,reference_audio=True,lipsync=True,
            image_digest=agent._image_data(self.root/'image.jpg')[1])
        with patch.object(vg.studio,'project_language_scope',side_effect=AssertionError('no login')):
            self.assertTrue(self.prepare(old)[2])

    def test_edits_or_invalid_data_require_conversion_no_generic_fallback(self):
        with patch.object(agent,'generate_gemini_text',side_effect=RuntimeError('blocked')):
            for changes in (dict(video_prompt='different'),dict(source_subtitles=[dict(text='新台词')]),
                            dict(h3_prompt='detailed_description: only'),dict(generation_duration=11)):
                with self.assertRaisesRegex(RuntimeError, 'blocked'):
                    self.prepare(dict(self.shot,**changes))
            with self.assertRaisesRegex(RuntimeError, 'blocked'):
                self.prepare(self.shot,False)
            self.voice(9,2)
            with self.assertRaisesRegex(RuntimeError, 'blocked'):
                self.prepare(self.shot)
            self.voice(1,2)
            Image.new('RGB',(32,32),'red').save(self.root/'image.jpg')
            with self.assertRaisesRegex(RuntimeError, 'blocked'):
                self.prepare(self.shot)

    def test_legacy_missing_source_needs_verified_receipt(self):
        shot = dict(self.shot)
        shot.pop('h3_cache_version')
        shot.pop('h3_prompt_source')
        prior = dict(duration=10,use_duration=10,source_prompt=shot['video_prompt'],prompt_format='h3_ref2va',
                     prompt=vg.enforce_no_auto_subtitles(shot['h3_prompt']),h3_skill_source=agent.H3_SKILL_SOURCE,
                     reference_files=['image.jpg'], reference_audio_file='voice.wav',reference_audio_lipsync=True)
        def freeze(path, shot, destination, **kwargs):
            destination.write_bytes((path/'voice.wav').read_bytes())
        with patch.object(vg,'_freeze_shot_audio',side_effect=freeze), patch.object(
                agent,'generate_gemini_text',side_effect=RuntimeError('blocked')):
            with self.assertRaisesRegex(RuntimeError,'blocked'):
                self.prepare(shot)
            shot['video_history']=[{'video_request':prior}]
            self.assertTrue(self.prepare(shot)[2])
            prior['reference_audio_file']='wrong.wav'
            with self.assertRaisesRegex(RuntimeError,'blocked'):
                self.prepare(shot)
