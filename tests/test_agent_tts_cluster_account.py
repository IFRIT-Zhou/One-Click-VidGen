"""Standalone cluster dubbing stays on the account it was bound to.

Uses the real CloudClient and session store; only the HTTP layer (requests.request) is faked and
the cluster account is switched from A to B at awkward moments. B must receive no request of the task."""
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_tools as tools
from backend.app import cloud_client as cc
from backend.app import cloud_tts


def tone() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(b'\x10\x00' * 12000)
    return buffer.getvalue()


def response(status=200, payload=None, content=None):
    r = requests.Response()
    r.status_code = status
    r._content = content if content is not None else json.dumps(payload or {}).encode()
    r._content_consumed = True
    r.headers['Content-Type'] = 'application/json'
    return r


def session(account, token):
    return cc.CloudAuthSession(access_token=f'tok{token}', refresh_token=f'ref{token}', expires_at=time.time() + 3600,
                               user={'id': account, 'email': f'{account}@example.com'})


class FakeCluster:
    """HTTP double for the cluster; records which token every request carried."""
    def __init__(self, store, user):
        self.store, self.user, self.calls = store, user, []
        self.jobs, self.unauthorized_once = {}, False
        self.on_create = None

    def request(self, method, url, headers=None, **kwargs):
        token = (headers or {}).get('Authorization', '')
        path = url.split('/api/v1', 1)[-1] if '/api/v1' in url else url
        self.calls.append((method, path, token))
        if path == '/auth/refresh':
            body = kwargs.get('json') or {}
            assert body['refresh_token'] == 'refA', body
            return response(200, {'access_token': 'tokA2', 'refresh_token': 'refA2', 'expires_in': 3600,
                                  'user': {'id': 'A', 'email': 'A@example.com'}})
        if self.unauthorized_once and method == 'GET':
            self.unauthorized_once = False
            return response(401, {'detail': 'expired'})
        if method == 'POST' and path == '/cloud/jobs':
            key = kwargs['json']['client_job_id']
            self.jobs.setdefault(key, {'job_id': 'J1', 'chunks': len(kwargs['json']['chunks'])})
            return response(201, {'job_id': 'J1', 'status': 'queued', 'reserved_credits': 0.2})
        if method == 'GET' and path.startswith('/cloud/jobs/J1/chunks/'):
            return response(200, content=tone())
        if method == 'GET' and path == '/cloud/jobs/J1':
            total = next(iter(self.jobs.values()))['chunks']
            return response(200, {'job_id': 'J1', 'status': 'completed', 'progress': 100,
                                  'result': {'chunks': [{'index': i, 'audio_url': f'/cloud/jobs/J1/chunks/{i}/audio'}
                                                        for i in range(total)]}})
        return response(404, {'detail': 'not found'})


class ClusterAccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {'CLOUD_SESSION_STORE_PATH': str(self.root / 'sessions.json'),
                                      'CLOUD_API_BASE_URL': 'https://cluster.invalid/api/v1'})
        env.start()
        self.addCleanup(env.stop)
        self.store = cc.CloudSessionStore()
        self.store.set(7, session('A', 'A'))
        self.fake = FakeCluster(self.store, 7)
        config = cc.CloudConfig(base_url='https://cluster.invalid/api/v1', poll_interval=0.01, max_wait_seconds=30,
                                retry_count=0)
        for target, attr, value in (
                (tools, 'WORK_ROOT', self.root / 'agent_work'),
                (tools, 'require_user', lambda request: {'id': 7}),
                (cc, 'cloud_client_for', lambda user: cc.CloudClient(user, config=config, session_store=self.store)),
                (cc.requests, 'request', self.fake.request)):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        tools._ACTIVE.clear()
        app = FastAPI()
        app.include_router(tools.router)
        self.client = TestClient(app)

    def wait(self, task_id):
        for _ in range(400):
            state = self.client.get(f'/api/agent/tools/tts/{task_id}').json()
            if state['status'] not in {'queued', 'running'}:
                return state
            time.sleep(0.05)
        self.fail('task did not finish')

    def switch_to_b(self):
        self.store.set(7, session('B', 'B'))

    def tokens(self):
        return [token for _, path, token in self.fake.calls if path != '/auth/refresh']

    def test_switch_between_precheck_and_queue_never_charges_b(self):
        original = tools.plan_chunks

        def switching(*args, **kwargs):
            self.switch_to_b()
            return original(*args, **kwargs)

        with patch.object(tools, 'plan_chunks', side_effect=switching):
            task_id = self.client.post('/api/agent/tools/tts', json={'text': '一句话。', 'engine': 'cluster',
                                                                     'cluster_voice_id': 'v1'}).json()['task_id']
        state = self.wait(task_id)
        self.assertEqual(state['cluster_account']['account_id'], 'A')
        self.assertEqual(state['status'], 'stopped')
        self.assertIn('切回原账号', state['error'])
        self.assertIn('尚未提交', state['error'])
        self.assertEqual(state['resume_kind'], 'first_submit')
        resume = f'/api/agent/tools/tts/{task_id}/resume'
        self.assertEqual(self.client.post(resume, json={'start_generation': True}).status_code, 409)
        self.store.set(7, session('A', 'A'))
        self.assertEqual(self.client.post(resume, json={}).status_code, 409)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.client.post(resume, json={'start_generation': True}).status_code, 200)
        self.assertEqual(self.wait(task_id)['status'], 'completed')
        self.assertEqual(set(self.tokens()), {'Bearer tokA'})
        self.assertEqual(self.fake.calls.count(('POST', '/cloud/jobs', 'Bearer tokA')), 1)

    def test_refresh_of_running_task_does_not_sign_user_back_in(self):
        shared = cc.cloud_client_for(7)
        pinned = tools.pinned_cluster_client(shared, 7, tools.cluster_identity(shared, 7))
        self.store.clear(7)
        pinned._refresh_access_token(force=True)
        self.assertEqual(pinned.sessions.get(7).access_token, 'tokA2')
        self.assertIsNone(self.store.get(7))

    def test_changed_service_before_launch_does_not_receive_the_task(self):
        original = tools._launch
        other = cc.CloudConfig(base_url='https://other.invalid/api/v1', retry_count=0)

        def launch(folder, user, task_id):
            self.assertEqual(tools.read_state(folder)['cluster_account']['base_url'],
                             'https://cluster.invalid/api/v1')
            with patch.object(cc, 'cloud_client_for', return_value=cc.CloudClient(7, config=other,
                                                                                 session_store=self.store)):
                original(folder, user, task_id)
                state = self.wait(task_id)
                self.assertEqual(state['status'], 'stopped')
                self.assertIn('服务地址', state['error'])
                self.assertEqual(self.client.post(f'/api/agent/tools/tts/{task_id}/resume',
                                                  json={'start_generation': True}).status_code, 409)

        with patch.object(tools, '_launch', side_effect=launch):
            answer = self.client.post('/api/agent/tools/tts', json={'text': '一句话。', 'engine': 'cluster',
                                                                    'cluster_voice_id': 'v1'})
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(self.fake.calls, [])

    def test_lookup_paging_and_cancel_keep_a_after_switch(self):
        shared = cc.cloud_client_for(7)
        pinned = tools.pinned_cluster_client(shared, 7, tools.cluster_identity(shared, 7))
        seen = []

        def request(method, url, headers, **kwargs):
            seen.append((method, headers['Authorization']))
            if method == 'GET':
                page = kwargs['params']['page']
                self.assertTrue(url.endswith('/cloud/jobs'))
                return response(payload={'items': [{'client_job_id': 'original' if page == 2 else 'other',
                                                    'job_id': f'J{page}'}], 'total': 2})
            self.assertTrue(url.endswith('/cloud/jobs/J2/cancel'))
            return response(payload={'status': 'cancelled'})

        self.switch_to_b()
        with patch.object(cc.requests, 'request', side_effect=request):
            job, verdict = tools.find_cluster_job(pinned, 'original', page_size=1)
            self.assertEqual((job, verdict), ('J2', ''))
            self.assertEqual(pinned.cancel_job(job)['status'], 'cancelled')
        self.assertEqual(seen, [('GET', 'Bearer tokA'), ('GET', 'Bearer tokA'), ('POST', 'Bearer tokA')])
        self.assertEqual(self.store.get(7).user['id'], 'B')

    def test_switch_while_the_request_is_prepared_still_sends_as_a(self):
        original = cloud_tts.build_job_payload

        def switching(*args, **kwargs):
            self.switch_to_b()  # B signs in after the task bound A, before the create request leaves
            return original(*args, **kwargs)
        with patch.object(cloud_tts, 'build_job_payload', side_effect=switching):
            task_id = self.client.post('/api/agent/tools/tts', json={'text': '一句话。', 'engine': 'cluster',
                                                                     'cluster_voice_id': 'v1'}).json()['task_id']
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(state['cluster_account']['account_id'], 'A')
        self.assertTrue(self.tokens())
        self.assertEqual(set(self.tokens()), {'Bearer tokA'})  # create, polling and downloads: all A
        self.assertEqual(self.store.get(7).user['id'], 'B')    # the user's own sign-in is left alone

    def test_switch_at_a_token_refresh_keeps_a(self):
        original = cloud_tts.build_job_payload

        def switching(*args, **kwargs):
            self.switch_to_b()
            self.fake.unauthorized_once = True  # the next poll gets 401 and triggers a refresh
            return original(*args, **kwargs)
        with patch.object(cloud_tts, 'build_job_payload', side_effect=switching):
            task_id = self.client.post('/api/agent/tools/tts', json={'text': '一句话。', 'engine': 'cluster',
                                                                     'cluster_voice_id': 'v1'}).json()['task_id']
            state = self.wait(task_id)
        self.assertEqual(state['status'], 'completed', state)
        self.assertNotIn('Bearer tokB', self.tokens())
        self.assertIn('Bearer tokA2', self.tokens())          # refreshed with A's own refresh token
        self.assertEqual(self.store.get(7).user['id'], 'B')    # A's new tokens never overwrite B's sign-in

    def test_new_task_without_a_known_account_is_not_sent(self):
        self.store.set(7, cc.CloudAuthSession(access_token='tokX', refresh_token='refX', expires_at=time.time() + 3600,
                                              user={}))
        answer = self.client.post('/api/agent/tools/tts', json={'text': '一句话。', 'engine': 'cluster',
                                                                'cluster_voice_id': 'v1'})
        self.assertEqual(answer.status_code, 422)
        self.assertIn('无法确认当前登录的集群账号', answer.json()['detail'])
        self.assertEqual(self.fake.calls, [])


if __name__ == '__main__':
    unittest.main()
