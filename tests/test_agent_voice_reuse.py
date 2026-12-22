"""Voice Design → standalone TTS with the real store, mocked cloud and no GPU."""
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from backend.app import agent_tools as tools, agent_voice_design as design, qwen_tts
import test_agent_tools_tts as fixtures


class VoiceReuseTests(unittest.TestCase):
    post = fixtures.ApiTests.post
    wait = fixtures.ApiTests.wait
    folder = fixtures.ApiTests.folder
    voice_id = 'provider-private-voice'
    sample = '这车才八万多，划算。那辆你别看它要十五万，人家那个底盘调校，那是豪车级别的。'
    script = '哎，傻孩子，这车老贵了。你自己买一辆就行。你开回家的时候，给爸开一下就行。'

    def setUp(self):
        fixtures.ApiTests.setUp(self)
        self.client.app.include_router(design.router)
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, DASHSCOPE_API_KEY='synthetic-private-key',
            DASHSCOPE_TTS_ENDPOINT='https://example.cn-beijing.maas.aliyuncs.com/api/v1'))
        self.fake = fixtures.FakeQwen()
        self.cloud_post = stack.enter_context(patch.object(qwen_tts.requests, 'post', side_effect=self.fake.post))
        self.cloud_get = stack.enter_context(patch.object(qwen_tts.requests, 'get', side_effect=self.fake.get))
        def copy_source(source, destination, *, preserve_onset):
            self.assertTrue(preserve_onset)
            return shutil.copyfile(source, destination)

        stack.enter_context(patch('module1_agent_director._normalize_qwen_audio', copy_source))
        stack.enter_context(patch('module1_agent_director._normalize_qwen_loudness'))
        stack.enter_context(patch('module1_agent_director._apply_audio_controls'))
        stack.enter_context(patch('backend.app.drama3_local.ready', return_value=True))
        stack.enter_context(patch('backend.app.tts_editor._build_regeneration_plan',
            side_effect=lambda reading, engine: (list(reading.values()), {i: [i-1] for i in reading}, {})))
        self.local = stack.enter_context(patch.object(tools, '_run_local', side_effect=lambda cmd, task:
            fixtures.fake_local_synthesis(Path(cmd[cmd.index('--chunks-json') + 1]).parent)))

    def create(self, *, review='OK', duration=4):
        url = '/api/agent/tools/voice-design'
        body = {'name': '爸爸·车展回忆 A', 'voice_prompt': '四十六岁的男性，声音厚实，中低音，语速稍快，带点笑意。',
                'preview_text': self.sample}
        headers = {'x-ocv-plan-id': 'a' * 32,
                   'x-ocv-voice-scope': self.client.post(url + '/preflight', json=body).json()['binding']}
        remote = dict(voice_id=self.voice_id, target_model=qwen_tts.AUDIO_MODEL, request_id='r1',
                      preview_data=base64.b64encode(fixtures.tone(duration)).decode())
        with patch.object(design.provider, 'create', return_value=remote), \
                patch.object(design.provider, 'query', return_value=review):
            created = self.client.post(url, json=body, headers=headers).json()
            view = self.client.get(f"{url}/{created['task_id']}?refresh=true").json()
        self.assertEqual(view['review_status'], review)
        self.ref = view['voice_ref']
        self.qwen = {'engine': 'qwen', 'qwen_voice': self.ref}
        self.drama = {'engine': 'drama3', 'tts_voice_id': self.ref, 'designed_reference_confirmed': True}

    def test_qwen_new_lines_exact_binding_and_private_request(self):
        self.create()
        task_id = self.post(text=self.script, qwen_instructions='带着笑意', **self.qwen).json()['task_id']
        state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertTrue(state['paid'])
        self.assertEqual(self.cloud_post.call_count, 3)
        for call, line in zip(self.cloud_post.call_args_list, tools.split_sentences(self.script)):
            self.assertEqual(call.args[0], 'https://example.cn-beijing.maas.aliyuncs.com' + qwen_tts.AUDIO_PATH)
            self.assertFalse(call.kwargs['allow_redirects'])
            self.assertEqual(call.kwargs['json'], {'model': qwen_tts.AUDIO_MODEL, 'input': {
                'voice': self.voice_id, 'text': line, 'instruction': '带着笑意', 'format': 'wav', 'sample_rate': 24000}})
        request = (self.folder(task_id) / 'request.json').read_text(encoding='utf-8')
        self.assertEqual(json.loads(request)['qwen_voice'], self.ref)
        for private in (self.voice_id, 'synthetic-private-key', self.sample):
            self.assertNotIn(private, request + json.dumps(state, ensure_ascii=False))

    def test_each_paid_chunk_rechecks_key_and_resume_skips_completed(self):
        self.create()
        def rotate_after_first_post(*args, **kwargs):
            os.environ['DASHSCOPE_API_KEY'] = 'rotated'
            return self.fake.post(*args, **kwargs)
        self.cloud_post.side_effect = rotate_after_first_post
        task_id = self.post(text='第一句。第二句。', **self.qwen).json()['task_id']
        state = self.wait(task_id)
        self.assertEqual(state['status'], 'failed', state)
        self.assertEqual(self.cloud_post.call_count, 1)
        self.assertFalse(list(self.folder(task_id).rglob('*.sending')))
        os.environ['DASHSCOPE_API_KEY'] = 'synthetic-private-key'
        self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
        self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual(self.cloud_post.call_count, 2)
        self.assertEqual(self.cloud_post.call_args.kwargs['json']['input']['text'], '第二句。')

    def test_accepted_download_never_needs_current_key_or_new_post(self):
        self.create()
        self.fake.get_script = ['timeout'] * 3
        task_id = self.post(text='再来一句。', **self.qwen).json()['task_id']
        self.assertEqual(self.wait(task_id)['status'], 'failed')
        os.environ['DASHSCOPE_API_KEY'] = ''
        self.client.post(f'/api/agent/tools/tts/{task_id}/resume', json={})
        self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual(self.cloud_post.call_count, 1)
        self.assertEqual(self.cloud_get.call_count, 4)

    def test_uncertain_chunk_keeps_guard_if_account_changes_before_confirmed_retry(self):
        self.create()
        self.fake.post_script = ['read_timeout']
        task_id = self.post(text='再来一句。', **self.qwen).json()['task_id']
        self.assertEqual(self.wait(task_id)['status'], 'unknown')
        resume = f'/api/agent/tools/tts/{task_id}/resume'
        os.environ['DASHSCOPE_API_KEY'] = 'rotated'
        self.client.post(resume, json={'resend_unknown': True})
        self.assertEqual(self.wait(task_id)['status'], 'failed')
        os.environ['DASHSCOPE_API_KEY'] = 'synthetic-private-key'
        self.client.post(resume, json={})
        self.assertEqual(self.wait(task_id)['status'], 'unknown')
        self.assertEqual(self.cloud_post.call_count, 1)
        self.client.post(resume, json={'resend_unknown': True})
        self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual(self.cloud_post.call_count, 2)

    def test_error_does_not_echo_private_data_or_repost(self):
        self.create()
        for status, outcome in [(400, 'failed'), (307, 'unknown'), (409, 'unknown'), (502, 'unknown')]:
            self.cloud_post.side_effect = None
            self.cloud_post.return_value = fixtures.Response(status, {'message': self.voice_id})
            task_id = self.post(text='台词。', **self.qwen).json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], outcome)
            self.assertNotIn(self.voice_id, state['error'])
        self.assertEqual(self.cloud_post.call_count, 4)

    def test_drama_auto_uses_exact_preview_and_transcript_even_on_retake(self):
        self.create()
        path, text = design.resolve_drama(self.user, self.ref)
        self.assertEqual(text, self.sample)
        with patch('backend.app.voice_reference_text.reference_text_for') as transcribe:
            task_id = self.post(text=self.script, **self.drama).json()['task_id']
            state = self.wait(task_id)
            self.assertEqual(state['status'], 'completed', state)
            self.assertFalse(state['paid'])
            new = self.client.post(f'/api/agent/tools/tts/{task_id}/resume',
                json={'retake_sentences': [{'index': 1, 'text': '这车确实老贵了。'}]}).json()
            self.assertEqual(self.wait(new['task_id'])['status'], 'completed')
            self.assertEqual(self.local.call_count, 2)
            for call in self.local.call_args_list:
                cmd = call.args[0]
                self.assertEqual(cmd[cmd.index('--tts-voice-path') + 1], str(path))
                self.assertEqual(cmd[cmd.index('--drama3-reference-text') + 1], text)
            transcribe.assert_not_called()
        self.assertFalse(tools._voice_upload_dir(self.user).exists())
        self.cloud_post.assert_not_called()
        self.cloud_get.assert_not_called()

    def test_wrong_engine_mix_bad_reference_or_no_consent_never_submitted(self):
        self.create()
        cases = [
            {'engine': 'qwen', 'tts_voice_id': self.voice_id},
            {'engine': 'qwen', 'cluster_voice_id': self.voice_id},
            {'engine': 'drama3', 'qwen_voice': self.voice_id},
            {**self.qwen, 'qwen_voice': self.voice_id},
            {**self.qwen, 'qwen_voice': self.ref + '/bad'},
            {**self.qwen, 'tts_voice_id': self.ref}, {**self.qwen, 'cluster_voice_id': 'v1'},
            {**self.qwen, 'designed_reference_confirmed': True},
            {'engine': 'drama3', 'tts_voice_id': self.ref},
            {**self.drama, 'designed_reference_confirmed': 'true'},
            {**self.drama, 'drama3_reference_text': '不是原话。'},
            {**self.drama, 'qwen_voice': 'Elias'}, {**self.drama, 'engine': 'indextts25'},
            {'engine': 'cluster', 'cluster_voice_id': self.ref},
            {'engine': 'indextts25', 'qwen_voice': self.ref},
        ]
        for body in cases:
            with self.subTest(body=body):
                self.assertEqual(self.post(text='台词。', **body).status_code, 422)
        self.assertFalse(self.folder('unused').parent.exists())
        self.local.assert_not_called()
        self.cloud_post.assert_not_called()

    def test_other_user_cannot_use_an_approved_voice(self):
        self.create()
        self.user = 8
        for body in (self.drama, self.qwen):
            self.assertEqual(self.post(text='台词。', **body).status_code, 422)
        self.local.assert_not_called()
        self.cloud_post.assert_not_called()

    def test_rejected_voice_cannot_be_used_by_owner(self):
        self.create(review='UNDEPLOYED')
        for body in (self.drama, self.qwen):
            self.assertEqual(self.post(text='台词。', **body).status_code, 422)
        self.local.assert_not_called()
        self.cloud_post.assert_not_called()

    def test_drama_short_preview_never_uploads_or_synthesizes(self):
        self.create(duration=2)
        self.assertEqual(self.post(text='台词。', **self.drama).status_code, 422)
        self.local.assert_not_called()
        self.cloud_post.assert_not_called()
