"""Offline MCP → FastAPI → synthetic cloud → real CPU mux → receipt tests."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_video_tool as video, agent_tools as tools, agent_budget as budget
from backend.app import agent_cloud_h3 as cloud
from backend.app.cloud_client import CloudApiError
from agent_h3_fixtures import IMAGE, AUDIO, PROMPT, mock_caps, mock_job, mock_quote
from test_agent_h3_media import card, movie, voice

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
# The portable distribution ships jsonschema with its MCP client, not the backend.
sys.path.append(str(Path(sys.executable).resolve().parent.parent / 'ocv_mcp/Lib/site-packages'))
from ocv_mcp.adapter import Adapter, ApiError

VIDEO = '/api/agent/tools/video'
CREATE = 'ocv_agent_video_create'


class Synthetic:
    def __init__(self, mp4):
        self.mp4 = mp4
        self.owner = 'example-one'
        self.config = SimpleNamespace(base_url='https://mock.invalid/api/v1', poll_interval=.01, max_wait_seconds=3)
        self.sessions = SimpleNamespace(get=lambda _: SimpleNamespace(user={'id': self.owner}))
        self.caps = mock_caps()
        self.calls, self.quotes, self.jobs = [], {}, {}
        self.lost, self.corrupt, self.busy, self.missing = False, False, False, False
        self.adjust_quote = lambda q: None
        self.block, self.entered, self.release = None, threading.Event(), threading.Event()

    def log(self, action):
        self.calls.append(action)
        if self.block == action:
            self.entered.set()
            if not self.release.wait(10):
                raise AssertionError('timed out in test fixture')

    def video_capabilities(self):
        self.log('caps')
        return self.caps

    def video_asset(self, path, kind):
        self.log(kind)
        assert path.name == {'image': 'image.png', 'audio': 'audio.wav'}[kind]
        return {'asset_id': IMAGE if kind == 'image' else AUDIO, 'kind': kind}

    def video_quote(self, spec):
        self.log('quote')
        quote = mock_quote(spec)
        quote['quote_id'] = 'h3quote_' + f'{len(self.quotes):032x}'
        self.adjust_quote(quote)
        self.quotes[quote['quote_id']] = quote
        return quote

    def account_summary(self):
        self.log('balance')
        return {'credits': {'available': '100'}}

    def create_video_job(self, qid, client_job_id):
        self.log('create')
        self.jobs[client_job_id] = self.quotes[qid], 'h3job_' + f'{len(self.jobs):032x}'
        if self.lost:
            raise CloudApiError('secret-response')
        return self.reply(client_job_id, 'queued')

    def reply(self, cid, status):
        quote, job = self.jobs[cid]
        return mock_job(quote, cid, status=status, job_id=job, sha256=hashlib.sha256(self.mp4).hexdigest())

    def video_job(self, identity, *, by_client=False):
        self.log('lookup' if by_client else 'poll')
        if self.missing:
            raise CloudApiError('missing', status_code=404)
        cid = identity if by_client else next(k for k, v in self.jobs.items() if v[1] == identity)
        return self.reply(cid, 'running' if self.busy else 'succeeded')

    def cancel_video_job(self, identity):
        self.log('cancel')
        return self.reply(next(k for k, v in self.jobs.items() if v[1] == identity), 'cancelled')

    def download_to(self, url, path, **kw):
        self.log('download')
        assert url == '/cloud/video/jobs/' + list(self.jobs.values())[-1][1] + '/result'
        assert kw['max_bytes'] == cloud.media.MAX_RAW_BYTES
        path.write_bytes(b'broken' if self.corrupt else self.mp4)


class CloudFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as root:
            movie(Path(root), size=(640, 384), seconds=4)
            cls.mp4 = (Path(root) / 'raw.mp4').read_bytes()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cloud = Synthetic(self.mp4)
        self.img = self.root / 'card.png'
        self.img.write_bytes(card())
        self.sound = self.root / 'tone.wav'
        self.sound.write_bytes(voice(4 * 48000))
        self.user = {'id': 9}
        for mock in (
                patch.dict(os.environ, OCV_T_CLOUD_H3_ENABLED='1'),
                patch.object(video, 'WORK_ROOT', self.root), patch.object(tools, 'WORK_ROOT', self.root),
                patch.object(budget, 'ROOT', self.root / 'log'),
                patch.object(tools, 'require_user', return_value=self.user),
                patch.object(budget, 'require_user', return_value=self.user),
                patch.object(video, '_api_config', side_effect=ValueError('no personal key')),
                patch.object(cloud, 'cloud_client_for', return_value=self.cloud),
                patch.object(video, '_tela_access', return_value={'accepted': True}),
                patch.object(cloud.h3_terms, 'require', return_value=None),
                patch('backend.app.local_tela.inventory', return_value=(['no GPU'], [])),
                patch('backend.app.comfyui_bridge._profiles', return_value=[]),
                patch('requests.sessions.Session.request', side_effect=AssertionError('offline only'))):
            mock.start()
            self.addCleanup(mock.stop)
        app = FastAPI()
        app.include_router(video.router)
        app.include_router(budget.router)
        self.http = TestClient(app)
        self.addCleanup(self.http.close)
        self.addCleanup(self.cloud.release.set)
        self.reopen()

    def close(self):
        pass

    def call(self, method, path, **kwargs):
        if path == '/api/session':
            return {'user': self.user, 'auth_mode': 'local'}
        if path == '/api/codex-bridge/info':
            return {'plugin_version': '1.6.0'}
        if path == '/api/ocv-mcp-endpoint/service-readiness':
            return {'cloud_authenticated': True, 'configured': {'video': False}}
        kwargs.pop('timeout', None)
        response = self.http.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise ApiError(response.status_code, response.json()['detail'])
        return response.json()

    def reopen(self):
        self.agent = Adapter('http://127.0.0.1:8010', self.root / 'mcp', allow_generation=True,
                             upload_roots=[self.root], transport_factory=lambda: self)
        self.agent.work_root = self.root

    def args(self, mode='image', **changes):
        form = dict(backend='cloud_h3', mode=mode, prompt=PROMPT, resolution='640x384', seed=42)
        args = dict(local_path=str(self.img), form=form)
        if mode != 'image':
            args['audio_path'] = str(self.sound)
        if mode != 'lip':
            form.update(duration=4)
        form.update(changes)
        return args

    def order(self, args=None, key='newshot_01'):
        plan = self.agent.prepare(CREATE, args or self.args(), key)
        self.assertEqual(plan['ai_budget']['estimate'], {} if (args or {}).get('form', {}).get('quote_only') else {'paid_video_shots': 1})
        return plan['plan_id']

    def send(self, plan, field='task_id'):
        self.agent.commit(plan, confirmed=True)
        for _ in range(500):
            receipt = self.agent.receipt(plan)
            if not receipt['adapter_request_running'] and receipt['status'] != 'submitting':
                self.assertEqual(receipt['status'], 'submitted', receipt)
                return receipt['result']['data'][field]
            time.sleep(.02)
        self.fail('MCP timed out')

    def wait(self, ident, statuses=('completed', 'failed', 'cancelled', 'unknown', 'interrupted', 'awaiting_confirmation')):
        for _ in range(700):
            state = video._live_state(9, ident)[1]
            if state['status'] in statuses:
                lease = cloud._lease(video._folder(9, ident), '.worker')
                if lease:
                    lease.close()
                    return state
            time.sleep(.02)
        self.fail(state)

    def shots(self):
        return self.call('GET', '/api/agent/budget')['used']['total']['paid_video_shots']

    def test_mcp_normal_delivery_and_duplicate(self):
        opts = self.agent.read('ocv_agent_video_options', {})['data']
        self.assertTrue(opts['cloud_h3']['available'])
        self.assertFalse(opts['comfyui']['available'] or opts['api']['available'])
        plan = self.order()
        self.assertEqual(set(self.cloud.calls), {'caps'})
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(self.send, (plan, plan))
        self.assertEqual(first, second)
        state = self.wait(first)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (1, 1))
        self.assertEqual(state['billing']['charged'], '0.28')
        self.assertNotIn('audio', self.cloud.calls)
        assets = self.agent.read('ocv_agent_assets', {'query': {'ids': first}})['data']['items']
        result = assets[0]['result']
        self.assertEqual(self.agent.upload_file({'local_path': result['uri']}).read_bytes(), self.mp4)
        self.assertEqual(self.http.get(VIDEO + '/' + first + '/file').content, self.mp4)
        recent = self.call('GET', '/api/agent/production-receipts')['recent']['items'][0]
        self.assertIn('集群', recent['channel'])
        self.assertIn('0.28', recent['cost'])


    def follow(self, task, action='resume'):
        plan = self.agent.prepare('ocv_agent_video_' + action, {'path': {'task_id': task}},
                                  action + '_' + str(time.time_ns()))
        self.assertEqual(plan['ai_budget'].get('estimate', {}), {})
        return self.send(plan['plan_id'])

    def test_lip_and_rhythm_distinct_specs_and_audio(self):
        for i, mode in enumerate(('lip', 'rhythm'), 1):
            plan = self.order(self.args(mode), key='motion_' + mode)
            task = self.send(plan)
            state = self.wait(task)
            self.assertEqual(state['status'], 'completed', state)
            self.assertEqual(self.shots(), i)
            self.assertEqual(self.cloud.calls.count('create'), i)
            self.assertEqual(self.cloud.calls.count('audio'), i)
            quote = list(self.cloud.quotes.values())[-1]
            self.assertIs(quote['spec']['reference_audio_lipsync'], mode == 'lip')
            self.assertEqual(quote['spec']['prompt'].count('caption-free'), int(mode == 'rhythm'))
            self.assertEqual('mouth movement of the visible speaker' in quote['spec']['prompt'], mode == 'lip')
            self.assertEqual(state['result']['audio_source'], 'original' if mode == 'lip' else 'generated')
            self.assertEqual(state['result']['frame_count'], 96 if mode == 'lip' else 107)
            item = self.agent.read('ocv_agent_video_status', {'path': {'task_id': task}})['data']
            self.assertEqual(item['mode'], mode)
            self.assertTrue(item['result']['uri'].startswith('ocv://assets/'))

    def test_default_gate_and_advertised_sizes_only_before_confirmation(self):
        os.environ.pop('OCV_T_CLOUD_H3_ENABLED', None)  # setUp restores the environment
        self.cloud.caps['resolutions'] = [dict(width=720, height=1280), dict(width=1280, height=720)]
        self.assertTrue(self.call('GET', VIDEO + '/options')['cloud_h3']['available'])
        args = self.args()
        del args['form']['resolution']
        for size, expected in (((320, 180), (1280, 720)), ((180, 320), (720, 1280))):
            self.img.write_bytes(card(size))
            preview = self.agent.prepare(CREATE, args, f'default_{size[0]}')['guard']['cloud_h3']
            self.assertEqual((preview['width'], preview['height']), expected)
        with self.assertRaisesRegex(ApiError, '未声明该分辨率'):
            self.order(self.args(resolution='936x1664'))
        self.cloud.caps['resolutions'] = [dict(width=1280, height=720)]
        with self.assertRaisesRegex(ApiError, '方向匹配'):
            self.order(args)
        self.assertEqual(set(self.cloud.calls), {'caps'})
        self.assertEqual(self.shots(), 0)

    def test_closed_or_old_server_missing_license_or_unusable_inputs_no_budget(self):
        with patch.dict(os.environ, OCV_T_CLOUD_H3_ENABLED='0'):
            self.assertFalse(self.call('GET', VIDEO + '/options')['cloud_h3']['available'])
            with self.assertRaises(ApiError):
                self.order()
            self.assertEqual(self.cloud.calls, [])
        with patch.object(self.cloud, 'owner', ''):
            self.assertFalse(self.call('GET', VIDEO + '/options')['cloud_h3']['available'])
        with patch.object(video, '_tela_access', return_value={'accepted': False, 'code': 'H3_CONFIRMATION_REQUIRED'}):
            self.assertEqual(self.call('GET', VIDEO + '/options')['cloud_h3']['code'], 'H3_CONFIRMATION_REQUIRED')
        with patch.object(self.cloud, 'caps', {'reference_audio_v1': True}):
            with self.assertRaises(ApiError):
                self.order()
        for args in (self.args(mode='image', duration=15), self.args(prompt='普通一句话'),
                     self.args(mode='rhythm', duration=2), self.args(mode=''), self.args(seed=-1)):
            with self.assertRaises((ApiError, ValueError)):
                self.order(args)
        self.assertFalse(set(self.cloud.calls) - {'caps'})
        self.assertEqual(self.shots(), 0)

    def test_account_or_file_changed_at_commit(self):
        plan = self.order()
        with patch.object(self.cloud, 'owner', 'other'):
            with self.assertRaises(ValueError):
                self.agent.commit(plan, True)
        self.img.write_bytes(card((100, 100)))
        with self.assertRaises(ValueError):
            self.agent.commit(plan, True)
        self.assertFalse(set(self.cloud.calls) - {'caps'})
        self.assertEqual(self.shots(), 0)

    def test_quote_drift_cannot_dispatch(self):
        for i, tweak in enumerate((lambda q: q.update(unit='CNY'), lambda q: q.update(credits='100'),
                                   lambda q: q['spec'].update(reference_audio_lipsync=True),
                                   lambda q: q.update(available_credits='0'),
                                   lambda q: q.update(expires_at=1))):
            self.cloud.adjust_quote = tweak
            task = self.send(self.order(key=f'bad_price_{i}'))
            self.assertEqual(self.wait(task)['status'], 'failed')
        self.assertNotIn('create', self.cloud.calls)
        self.assertEqual(self.shots(), 5)  # approved attempts, not remote charges

    def test_upload_only_then_separate_paid_approval(self):
        self.cloud.caps = mock_caps(priced=False)
        with self.assertRaises(ApiError):
            self.order()
        task = self.send(self.order(self.args(quote_only=True), 'quote_only_1'))
        quote = self.wait(task)
        self.assertEqual(quote['status'], 'awaiting_confirmation', quote)
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (0, 0))
        self.assertEqual(self.http.post(VIDEO + '/' + task + '/resume').status_code, 422)
        self.reopen()
        plan = self.agent.prepare('ocv_agent_video_cloud_confirm', {'path': {'task_id': task}}, 'quote_confirm')
        self.assertEqual(plan['ai_budget']['estimate'], {'paid_video_shots': 1})
        self.assertEqual(task, self.send(plan['plan_id']))
        self.assertEqual(self.wait(task)['status'], 'completed')
        self.assertEqual((self.shots(), self.cloud.calls.count('create'), self.cloud.calls.count('image')), (1, 1, 1))

    def test_lost_job_and_account_change_recovery(self):
        self.cloud.lost = True
        task = self.send(self.order())
        state = self.wait(task)
        self.assertEqual(state['status'], 'unknown')
        self.assertNotIn('secret-response', json.dumps(state))
        info = self.call('GET', '/api/agent/production-receipts')['recent']['cloud_h3_summary']
        self.assertEqual(info['pending'], 1)
        self.assertIsNone(info['confirmed_charged'])
        self.reopen()
        with patch.object(self.cloud, 'owner', 'other'):
            for suffix in ('resume', 'cancel'):
                self.assertEqual(self.http.post(f'{VIDEO}/{task}/{suffix}').status_code, 422)
            self.assertNotIn('lookup', self.cloud.calls)
        self.cloud.missing = True
        self.follow(task)
        self.assertEqual(self.wait(task)['status'], 'unknown')
        self.cloud.missing = False
        self.follow(task)
        self.assertEqual(self.wait(task)['status'], 'completed')
        self.assertEqual((self.cloud.calls.count('lookup'), self.cloud.calls.count('create'), self.shots()), (2, 1, 1))

    def test_lost_response_cancel_after_restart(self):
        self.cloud.lost = True
        self.cloud.busy = True
        task = self.send(self.order())
        self.assertEqual(self.wait(task)['status'], 'unknown')
        self.reopen()
        self.follow(task, 'cancel')
        state = self.wait(task)
        self.assertEqual(state['status'], 'cancelled', state)
        self.assertEqual(state['billing']['status'], 'released')
        self.assertEqual((self.cloud.calls.count('lookup'), self.cloud.calls.count('cancel'), self.shots()), (1, 1, 1))

    def test_cancel_in_upload_and_dispatch(self):
        for key, count in [('quote', 0), ('create', 1)]:
            self.cloud.block = key
            self.cloud.entered.clear()
            self.cloud.release.clear()
            task = self.send(self.order(key='cancel_' + key))
            self.assertTrue(self.cloud.entered.wait(4))
            try:
                result = self.http.post(f'{VIDEO}/{task}/cancel').json()
                self.assertEqual(result['status'], 'cancelling' if count else 'cancelled')
            finally:
                self.cloud.release.set()
            self.assertEqual(self.wait(task)['status'], 'cancelled')
            self.assertEqual((self.cloud.calls.count('create'), self.cloud.calls.count('cancel')), (count, count))
        self.assertEqual(self.shots(), 2)

    def test_corrupt_download_and_mux_recover_without_regeneration(self):
        self.cloud.corrupt = True
        task = self.send(self.order(self.args('lip')))
        self.assertEqual(self.wait(task)['status'], 'interrupted')
        self.cloud.corrupt = False
        self.cloud.block = 'download'
        with patch.object(cloud.media, 'finish', side_effect=ValueError('模拟封装中断')):
            self.follow(task)
            self.assertTrue(self.cloud.entered.wait(3))
            self.assertEqual(self.http.post(f'{VIDEO}/{task}/resume').status_code, 409)
            self.cloud.release.set()
            state = self.wait(task)
            self.assertEqual(state['status'], 'interrupted', state)
        self.reopen()
        self.follow(task)
        self.assertEqual(self.wait(task)['status'], 'completed')
        self.assertEqual((self.cloud.calls.count('download'), self.cloud.calls.count('create'), self.shots()), (2, 1, 1))

    def quoted_pair(self):
        a, b = [self.send(self.order(self.args(quote_only=True, seed=i), 'quote_batch_' + str(i)))
                for i in (42, 43)]
        for task in (a, b):
            self.assertEqual(self.wait(task)['status'], 'awaiting_confirmation')
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (0, 0))
        return dict(shots=[dict(task_id=a), dict(task_id=b, after=[a])], max_points='0.56')

    def batch_start(self, body):
        plan = self.agent.prepare('ocv_agent_video_batch_confirm', {'body': body}, 'batch_approval')
        self.batch_plan = plan['plan_id']
        self.assertEqual(plan['ai_budget']['estimate'], {'paid_video_shots': 2})
        return self.send(plan['plan_id'], 'batch_id')

    def batch_wait(self, bid):
        for _ in range(300):
            reply = self.agent.read('ocv_agent_video_batch_status', {'path': {'batch_id': bid}})['data']
            if reply['status'] != 'running':
                return reply
            time.sleep(.04)
        self.fail(reply)

    def test_batch_cost_dependency_and_reconnect(self):
        body = self.quoted_pair()
        for invalid in [dict(body, max_points='0.55'), dict(body, shots=body['shots'][::-1])]:
            with self.assertRaises((ApiError, ValueError)):
                self.batch_start(invalid)
        self.assertEqual((self.shots(), len(self.cloud.jobs)), (0, 0))

        bid = self.batch_start(body)
        self.reopen()
        out = self.batch_wait(bid)
        self.assertEqual((out['status'], out['completed']), ('completed', 2), out)
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (2, 2))
        self.assertEqual(len(self.agent.read('ocv_agent_assets', out['assets']['arguments'])['data']['items']), 2)
        url = '/api/agent/production-receipts'
        recent = self.call('GET', url)['recent']
        approved = self.call('POST', url, json={'plan_ids': [self.batch_plan]})
        for report in (recent, approved):
            self.assertEqual(len(report['items']), 2)
            self.assertEqual(report['cloud_h3_summary']['confirmed_charged'], '0.56')
            self.assertEqual(report['cloud_h3_summary']['pending'], 0)
        old = self.call('POST', url, json={'task_ids': [s['task_id'] for s in body['shots']]})
        self.assertTrue(all(item['reused'] for item in old['items']))
        self.assertNotIn('cloud_h3_summary', old)
        self.assertEqual(self.http.post(VIDEO + '/batch/' + bid + '/resume').json()['status'], 'completed')
        self.assertEqual(self.cloud.calls.count('create'), 2)

    def test_batch_cancel_no_new_submission_or_single_bypass(self):
        body = self.quoted_pair()
        self.cloud.block = 'create'
        bid = self.batch_start(body)
        self.assertTrue(self.cloud.entered.wait(4))
        a, b = [row['task_id'] for row in body['shots']]
        try:
            self.assertEqual(self.http.get(VIDEO + '/' + b + '/cloud-confirmation').status_code, 422)
            out = self.http.post(VIDEO + '/batch/' + bid + '/cancel').json()
            self.assertEqual(out['status'], 'cancelled')
            self.assertEqual(out['shots'][1]['status'], 'not_sent')
        finally:
            self.cloud.release.set()
        self.assertEqual(self.wait(a)['status'], 'completed')
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (2, 1))

    def test_batch_original_lookup_after_interruption(self):
        body = self.quoted_pair()
        self.cloud.lost = True
        bid = self.batch_start(body)
        self.assertEqual(self.batch_wait(bid)['status'], 'interrupted')
        self.assertEqual(self.cloud.calls.count('create'), 1)
        self.reopen()
        self.cloud.lost = False
        plan = self.agent.prepare('ocv_agent_video_batch_resume', {'path': {'batch_id': bid}}, 'batch_restart')
        self.assertFalse(plan['ai_budget'].get('estimate'))
        self.send(plan['plan_id'], 'batch_id')
        self.assertEqual(self.batch_wait(bid)['status'], 'completed')
        self.assertEqual((self.shots(), self.cloud.calls.count('lookup'), self.cloud.calls.count('create')), (2, 1, 2))

    def test_real_client_wire_lost_response_and_explicit_refusal(self):
        """Exercise the real pinned HTTP client, not just the logical fake."""
        from backend.app.cloud_client import CloudClient, CloudConfig, CloudAuthSession
        import requests

        session = CloudAuthSession('fake', '', time.time() + 3600, {'id': self.cloud.owner})
        store = SimpleNamespace(get=lambda _: session, lock_for=lambda _: threading.RLock())
        shared = CloudClient(9, config=CloudConfig(self.cloud.config.base_url, retry_count=3,
                                                  poll_interval=.01), session_store=store)
        requests_seen, orders = [], []

        def reply(body, code=200):
            response = requests.Response()
            response.status_code = code
            response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
            response._content_consumed = True
            return response

        def wire(method, url, **kw):
            self.assertIs(kw['allow_redirects'], False)
            self.assertEqual(kw['headers']['Authorization'], 'Bearer fake')
            self.assertTrue(url.startswith(self.cloud.config.base_url + '/'))
            path = url[len(self.cloud.config.base_url):]
            requests_seen.append((method, path))
            if path == '/account/summary':
                return reply(self.cloud.account_summary())
            path = path.removeprefix('/cloud/video/')
            if method == 'GET':
                if path == 'capabilities':
                    return reply(self.cloud.caps)
                if path.startswith('jobs/by-client-id/'):
                    return reply(self.cloud.video_job(path.split('/')[-1], by_client=True))
                self.assertEqual(path, 'jobs/' + self.cloud.jobs[orders[0]][1] + '/result')
                return reply(self.mp4)
            if path == 'assets':
                name, file, mime = kw['files']['file']
                self.assertEqual(mime, 'image/png')
                self.assertEqual(kw['data']['kind'], 'image')
                self.assertGreater(len(file.read()), 10)
                return reply(dict(asset_id=IMAGE, kind='image'))
            if path == 'quotes':
                return reply(self.cloud.video_quote(kw['json']['spec']))
            self.assertEqual(path, 'jobs')
            cid = kw['json']['client_job_id']
            self.assertEqual(cid, kw['headers']['Idempotency-Key'])
            orders.append(cid)
            if len(orders) == 1:
                self.cloud.create_video_job(kw['json']['quote_id'], cid)
                return reply({'message': 'body must remain private'}, 502)
            return reply(dict(code='QUEUE_FULL', details=dict(job_created=False, charged=False)), 429)

        with patch.object(cloud, 'cloud_client_for', return_value=shared), patch('requests.request', side_effect=wire):
            task = self.send(self.order(self.args(prompt='  ' + PROMPT + '  ')))
            state = self.wait(task)
            self.assertEqual(state['status'], 'unknown', state)
            self.assertEqual(len(orders), 1)
            self.assertNotIn('private', json.dumps(state))
            self.follow(task)
            self.assertEqual(self.wait(task)['status'], 'completed')
            bad = self.send(self.order(key='wire_reject'))
            state = self.wait(bad)
            self.assertEqual(state['billing']['status'], 'rejected', state)
            self.assertEqual(self.http.post(f'{VIDEO}/{bad}/resume').json()['status'], 'failed')
            self.assertEqual((len(orders), len(set(orders)), len(self.cloud.jobs), self.shots()), (2, 2, 1, 2))

    def test_batch_failed_prerequisite_does_not_spend_dependent(self):
        body = self.quoted_pair()
        with patch.object(self.cloud, 'create_video_job', side_effect=CloudApiError(
                'queue', status_code=429, code='QUEUE_FULL', details={'job_created': False, 'charged': False})) as post:
            bid = self.batch_start(body)
            result = self.batch_wait(bid)
            self.assertEqual(result['status'], 'partial', result)
            self.assertEqual([s['status'] for s in result['shots']], ['failed', 'not_sent'])
            self.assertEqual((post.call_count, self.shots(), len(self.cloud.jobs)), (1, 2, 0))

    def test_quote_swapped_between_shots_cannot_be_authorized(self):
        a, b = [video._folder(9, s['task_id']) for s in self.quoted_pair()['shots']]
        (a / 'request.json').write_bytes((b / 'request.json').read_bytes())
        self.assertEqual(self.http.get(f'{VIDEO}/{a.name}/cloud-confirmation').status_code, 422)
        self.assertEqual((self.shots(), len(self.cloud.jobs)), (0, 0))

    def test_backend_process_loses_lease_after_dispatch_only_original_can_return(self):
        import subprocess
        self.cloud.lost = True
        task = self.send(self.order())
        self.assertEqual(self.wait(task)['status'], 'unknown')
        path = video._folder(9, task)
        # Reproduce the last durable point before a reply. A disposable process
        # owns the real OS lock and exits without running its cleanup handlers.
        script = """
from backend.app import agent_cloud_h3 as h
from pathlib import Path
import os, sys
path = Path(sys.argv[1])
lease = h._lease(path, '.worker')
assert lease and h._state(path)['dispatched']
h._write(path, status='running', phase='submitting', error='', resume_available=False)
os._exit(0)
"""
        subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script, str(path)],
                       check=True, cwd=ROOT, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.reopen()
        snapshot = self.agent.read('ocv_agent_video_status', {'path': {'task_id': task}})['data']
        self.assertEqual(snapshot['status'], 'unknown')
        self.assertTrue(snapshot['resume_available'])
        with patch.dict(os.environ, OCV_T_CLOUD_H3_ENABLED='0'):
            self.follow(task)
            self.assertEqual(self.wait(task)['status'], 'completed')
        self.assertEqual((self.cloud.calls.count('lookup'), self.cloud.calls.count('create'), self.shots()), (1, 1, 1))

    def test_second_shot_authorization_expires_while_first_is_busy(self):
        body = self.quoted_pair()
        self.cloud.block = 'create'
        bid = self.batch_start(body)
        self.assertTrue(self.cloud.entered.wait(4))
        with patch.object(video.batch, 'time', SimpleNamespace(time=lambda: time.time() + 601, sleep=time.sleep)):
            self.cloud.release.set()
            reply = self.batch_wait(bid)
        self.assertEqual(reply['status'], 'expired', reply)
        self.assertEqual([s['status'] for s in reply['shots']], ['completed', 'not_sent'])
        self.assertEqual(self.http.post(VIDEO + '/batch/' + bid + '/resume').json()['status'], 'expired')
        self.assertEqual((self.shots(), self.cloud.calls.count('create')), (2, 1))
