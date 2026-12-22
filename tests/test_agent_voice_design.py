"""Exercise the real design, storage, review and reuse routes with a simulated DashScope."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_tools as tts, agent_video_tool, agent_voice_design as vd
from backend.app import qwen_voice_design as provider, qwen_tts

BASE = '/api/agent/tools/voice-design'
CASE = dict(name='爸爸·车展回忆 A',
            voice_prompt='四十六岁左右的中国男性，中低音，声音厚实，略有颗粒感，气息足。普通话带一点西南口音。'
                         '和儿子逛车展，提到自己懂的车就来劲，语速稍快，带点笑意。像身边的中年父亲，不是青年偶像、沧桑老人或汽车广告播音员。',
            preview_text='这车才八万多，划算。那辆你别看它要十五万，人家那个底盘调校，那是豪车级别的。')
NEXT = '哎，傻孩子，这车老贵了。你自己买一辆就行。你开回家的时候，给爸开一下就行。'


def sample(seconds=4):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as f:
        f.setnchannels(1)
        f.setframerate(24000)
        f.setsampwidth(2)
        f.writeframes(b'AB' * (seconds * 24000))
    return buf.getvalue()


class DesignTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root, self.user = Path(tmp.name), {'id': 7}
        self.wav, self.voice = sample(), 'qwen-voice-private-1'
        self.model, self.review = provider.TARGET_MODEL, 'OK'
        for override in (
                patch.dict(os.environ, DASHSCOPE_API_KEY='not-real-api-secret', DASHSCOPE_TTS_ENDPOINT=''),
                patch.object(tts, 'WORK_ROOT', self.root),
                patch.object(tts, 'require_user', return_value=self.user)):
            override.start()
            self.addCleanup(override.stop)
        transport = patch.object(provider.requests, 'post', side_effect=self.fake)
        self.api = transport.start()
        self.addCleanup(transport.stop)
        self.client = self.connect()

    def connect(self):
        app = FastAPI()
        app.include_router(vd.router)
        app.include_router(agent_video_tool.router)
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def fake(self, url, *, json, **kw):
        inp = json['input']
        self.assertNotIn('name', inp)
        out = dict(voice_id=self.voice, target_model=self.model)
        if inp['action'] == 'query_voice':
            self.assertEqual(inp['voice_id'], self.voice)
            out['status'] = self.review
        else:
            self.assertEqual(inp['action'], 'create_voice')
            out['preview_audio'] = dict(data=base64.b64encode(self.wav).decode())
        return Mock(status_code=200, json=lambda: dict(output=out, request_id='provider-request'))

    def headers(self, plan='a', body=CASE):
        check = self.client.post(BASE + '/preflight', json=body)
        self.assertEqual(check.status_code, 200, check.text)
        return {'X-OCV-Plan-Id': plan * 32, 'X-OCV-Voice-Scope': check.json()['binding']}

    def design(self, plan='a'):
        response = self.client.post(BASE, headers=self.headers(plan), json=CASE)
        self.assertEqual(response.status_code, 200, response.text)
        for secret in (self.voice, 'not-real-api-secret', 'provider-request', 'UklGR', 'signature'):
            self.assertNotIn(secret, response.text)
        return response.json()

    def test_single_create_then_reopen_and_use_both_engines(self):
        status = self.design()
        self.assertEqual(self.api.call_count, 1)
        ref = status['voice_ref']
        url = BASE + '/' + status['task_id']
        self.assertEqual(status['result']['duration'], 4)
        self.assertEqual(self.client.get(url + '/audio').content, self.wav)
        with self.assertRaises(ValueError):
            vd.resolve_qwen(7, ref)
        self.assertFalse(self.client.get(url).json()['qwen_available'])
        self.assertEqual(self.api.call_count, 1)
        self.client = self.connect()
        ready = self.client.get(url + '?refresh=true').json()
        self.assertTrue(ready['qwen_available'])
        self.assertTrue(ready['drama3_reference_available'])
        self.assertEqual(self.client.get(BASE + '/list').json()['items'][0]['voice_ref'], ref)
        inventory = self.client.get('/api/agent/tools/video/assets/list?kind=voice_design').json()
        self.assertEqual(inventory['items'][0]['voice_ref'], ref)
        q = tts.TtsRequest(text=NEXT, **ready['reuse']['qwen'])
        binding = tts._qwen_binding(q, 7)
        self.assertEqual(binding[1:], (self.voice, provider.TARGET_MODEL))
        d = tts.TtsRequest(text=NEXT, designed_reference_confirmed=True, **ready['reuse']['drama3'])
        path, text = tts._drama_preview(d, 7)
        self.assertEqual((path.read_bytes(), text), (self.wav, CASE['preview_text']))
        self.assertEqual(self.api.call_count, 2)
        saved = (path.parent / 'state.json').read_text(encoding='utf-8')
        self.assertNotIn('not-real-api-secret', saved)
        self.assertNotIn('UklGR', saved)
        self.assertIn('provider-request', saved)
        self.api.return_value = Mock(status_code=200, json=lambda: {'output': {'audio': {'url': 'https://example.test/a.wav'}}})
        self.api.side_effect = None
        qwen_tts._submit_designed_synthesis(binding, text=q.text, instructions='')
        payload = self.api.call_args.kwargs['json']
        self.assertEqual((payload['model'], payload['input']['voice'], payload['input']['text']),
                         (provider.TARGET_MODEL, self.voice, NEXT))


    def test_bad_input_and_preparation_no_outbound(self):
        for bad in (dict(voice_prompt='长' * 501), dict(voice_prompt=' '), dict(preview_text='短' * 14),
                    dict(preview_text='长' * 201), dict(voice_id='raw'), dict(voice_prompt='テスト')):
            resp = self.client.post(BASE + '/preflight', json={**CASE, **bad})
            self.assertEqual(resp.status_code, 422)
        self.headers(body=dict(CASE, preview_text='台' * 15, voice_prompt='声' * 500))
        self.headers(body=dict(CASE, preview_text='A' * 200, language='en'))
        self.assertEqual(self.client.post(BASE, json=CASE).status_code, 400)
        headers = self.headers()
        os.environ['DASHSCOPE_API_KEY'] = 'changed'
        self.assertEqual(self.client.post(BASE, json=CASE, headers=headers).status_code, 409)
        os.environ['DASHSCOPE_API_KEY'] = ''
        config = self.client.get(BASE + '/options').json()
        self.assertFalse(config['configured'])
        self.assertIn('Key', config['reason'])
        self.api.assert_not_called()

    def test_owner_scope_and_model_binding(self):
        first = self.design()
        url = BASE + '/' + first['task_id']
        self.user['id'] = 8
        for suffix in ('?refresh=true', '/audio'):
            self.assertEqual(self.client.get(url + suffix).status_code, 404)
        self.assertEqual(self.client.get(BASE + '/list').json()['total'], 0)
        self.assertEqual(self.client.post(url + '/rename', json={'name': 'X'}).status_code, 404)
        self.user['id'] = 7
        with patch.dict(os.environ, DASHSCOPE_API_KEY='another'):
            response = self.client.get(url + '?refresh=true').json()
            self.assertFalse(response['qwen_available'])
            self.assertIn('账号', response['error'])
        self.api.assert_called_once()
        self.model = 'unexpected'
        second = self.design('b')
        self.assertFalse(self.client.get(BASE + '/' + second['task_id'] + '?refresh=true').json()['reuse'])
        self.assertEqual(self.api.call_count, 2)

    def test_same_name_rename_and_lookup(self):
        first = self.design()
        url = BASE + '/' + first['task_id']
        self.client.get(url + '?refresh=true')
        original = self.voice
        self.voice = 'qwen-voice-private-2'
        second = self.design('b')
        self.client.get(BASE + '/' + second['task_id'] + '?refresh=true')
        self.assertNotEqual(first['voice_ref'], second['voice_ref'])
        renamed = self.client.post(url + '/rename', json={'name': '另一个名字'}).json()
        self.assertEqual(renamed['voice_ref'], first['voice_ref'])
        self.assertEqual(vd.resolve_qwen(7, renamed['voice_ref'])[1], original)
        self.assertEqual(vd.resolve_qwen(7, second['voice_ref'])[1], self.voice)
        self.assertEqual(self.client.get(BASE + '/list?offset=1&limit=1').json()['items'][0]['name'], '另一个名字')
        for ref in ('designed:../state', 'designed:' + self.voice, self.voice):
            with self.assertRaises(ValueError):
                vd.resolve_qwen(7, ref)

    def test_rejected_review_and_same_request_conflict(self):
        item = self.design()
        self.review = 'UNDEPLOYED'
        url = BASE + '/' + item['task_id']
        self.assertFalse(self.client.get(url + '?refresh=true').json()['reuse'])
        for resolve in (vd.resolve_qwen, vd.resolve_drama):
            with self.assertRaises(ValueError):
                resolve(7, item['voice_ref'])
        self.assertEqual(self.client.post(BASE, headers=self.headers(), json=dict(CASE, name='B')).status_code, 409)
        self.assertEqual(self.api.call_count, 2)

    def test_corrupt_preview_does_not_destroy_cloud_handle(self):
        self.wav = self.wav[:-4]
        item = self.design()
        self.assertFalse(item['preview_available'])
        url = BASE + '/' + item['task_id']
        self.assertEqual(self.client.get(url + '/audio').status_code, 404)
        status = self.client.get(url + '?refresh=true').json()
        self.assertIn('preview_warning', status)
        self.assertEqual(vd.resolve_qwen(7, item['voice_ref'])[1], self.voice)
        with self.assertRaises(ValueError):
            vd.resolve_drama(7, item['voice_ref'])
        self.assertEqual(self.api.call_count, 2)

    def test_short_or_modified_preview_never_becomes_a_reference(self):
        for key, seconds in (('a', 1), ('b', 4)):
            self.wav = sample(seconds)
            item = self.design(key)
            if seconds == 4:
                folder, _ = vd.asset_state(7, item['task_id'])
                (folder / 'preview.wav').write_bytes(b'X' * len(self.wav))
            status = self.client.get(BASE + '/' + item['task_id'] + '?refresh=true').json()
            self.assertTrue(status['qwen_available'])
            self.assertEqual(status['preview_available'], seconds == 1)
            self.assertFalse(status['drama3_reference_available'])
            with self.assertRaises(ValueError):
                vd.resolve_drama(7, item['voice_ref'])

    def test_concurrent_same_candidate_and_restart(self):
        entered, proceed = threading.Event(), threading.Event()

        def slow(*a, **kw):
            entered.set()
            proceed.wait(5)
            return self.fake(*a, **kw)

        self.api.side_effect = slow
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.design)
            try:
                self.assertTrue(entered.wait(4))
                self.assertEqual(self.design()['status'], 'running')
            finally:
                proceed.set()
            task = first.result()
        self.client = self.connect()
        self.assertEqual(self.design(), task)
        self.api.assert_called_once()

    def test_timeout_or_interrupted_process_only_returns_unknown(self):
        self.api.side_effect = provider.requests.Timeout('secret')
        item = self.design()
        self.assertEqual(item['status'], 'unknown')
        self.assertNotIn('secret', item['error'])
        self.client = self.connect()
        folder, _ = vd.asset_state(7, item['task_id'])
        record = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        record.update(status='running', error='')
        vd._save(folder, record)
        for _ in range(2):
            self.assertEqual(self.design()['status'], 'unknown')
            self.assertEqual(self.client.get(BASE + '/' + item['task_id'] + '?refresh=true').json()['status'], 'unknown')
        self.api.assert_called_once()
