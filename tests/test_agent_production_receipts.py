"""Offline receipt checks using temporary per-user activity logs and synthetic outputs."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_budget as budget, agent_tools as tts, agent_video_tool as video, image_studio


class ProductionReceiptTests(unittest.TestCase):
    url = '/api/agent/production-receipts'
    log = '/api/agent/activity'
    voice, clip, image = 'tts_' + '1' * 16, 'vid_' + '2' * 16, '3' * 32

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = {'id': 5}
        for override in (patch.object(budget, 'ROOT', self.root / 'logs'),
                         patch.object(tts, 'WORK_ROOT', self.root / 'tools'),
                         patch.object(video, 'WORK_ROOT', self.root / 'tools'),
                         patch.object(image_studio, 'ROOT', self.root / 'images'),
                         patch.object(budget, 'require_user', return_value=self.user),
                         patch.object(tts, 'require_user', return_value=self.user)):
            override.start()
            self.addCleanup(override.stop)
        app = FastAPI()
        app.include_router(budget.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def activity(self, operation, ref='', status='submitted'):
        plan = uuid.uuid4().hex
        entry = self.client.post(self.log, json=dict(operation='ocv_' + operation, plan_id=plan,
                                                       label='private', project='private')).json()['entry_id']
        if status:
            response = self.client.post(f'{self.log}/{entry}/result',
                                        json=dict(status=status, result_ref=ref, message='private'))
            self.assertEqual(response.status_code, 200)
        return plan

    def voice_result(self, user=5):
        folder = tts._folder(user, self.voice)
        folder.mkdir(parents=True)
        tts.write_state(folder, task_id=self.voice, status='completed', engine='indextts25',
                        result={'duration': 3.2, 'text': 'private'})
        path = folder / 'audio.wav'
        path.write_bytes(b'fixture')
        return path

    def read(self):
        r = self.client.get(self.url)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('private', r.text)
        self.assertNotIn('audio.wav', r.text)
        return r.json()

    def test_empty_and_preferences_are_not_production(self):
        self.activity('agent_preferences_save')
        self.activity('agent_production_receipt_save')
        with patch.object(video, 'assets', side_effect=AssertionError('must not enumerate manual jobs')):
            self.assertEqual(self.read()['recent']['items'], [])
            self.assertEqual(self.read()['reports'], [])

    def test_retries_are_one_result_rechecked_on_refresh_and_external_is_separate(self):
        path = self.voice_result()
        plans = [self.activity('agent_tts_create', self.voice), self.activity('agent_tts_resume', self.voice)]
        self.activity('agent_video_create', self.clip)
        self.assertEqual(len(self.read()['recent']['items']), 2)
        data = dict(plan_ids=plans + plans, task_ids=[self.voice], external=['editing', 'export', 'editing'])
        r = self.client.post(self.url, json=data)
        self.assertEqual(r.status_code, 200)
        report = r.json()
        self.assertEqual(report['external'], ['剪辑', '成片导出'])
        row, = report['items']
        self.assertEqual((row['stage'], row['status'], row['ref']), ('配音', 'completed', self.voice))
        self.assertIn('IndexTTS', row['channel'])
        self.assertEqual(self.read()['reports'], [report])
        path.write_bytes(b'')
        self.assertEqual(self.read()['reports'][0]['items'][0]['status'], 'unverified')

    def test_reused_task_must_belong_to_this_user_and_receipts_do_not_cross_accounts(self):
        self.voice_result()
        plan = self.activity('agent_tts_create', self.voice)
        self.client.post(self.url, json={'plan_ids': [plan]})
        self.user['id'] = 9
        self.assertFalse(self.read()['reports'])
        r = self.client.post(self.url, json=dict(plan_ids=[plan], task_ids=[self.voice], external=['image']))
        self.assertEqual((r.json()['missing'], r.json()['items']), (2, []))
        self.assertNotIn(self.voice, r.text)
        self.user['id'] = 5
        self.assertEqual(self.read()['reports'][0]['missing'], 0)

    def test_no_evidence_from_tampered_inputs_or_submission_status_alone(self):
        for data in ({}, {'task_ids': ['../user']}, {'external': ['private']}, {'completed': True},
                     {'external': ['image'], 'cost': 0}, {'plan_ids': ['a' * 32] * 51}):
            self.assertEqual(self.client.post(self.url, json=data).status_code, 422)
        self.voice_result()
        self.activity('agent_video_create', self.voice)
        self.activity('agent_tts_resume', self.voice, 'unknown')
        self.activity('image_studio_create', status='failed')
        self.activity('job_create', status=None)
        self.activity('agent_tts_create')  # historical activity without a task reference
        self.assertEqual([i['status'] for i in self.read()['recent']['items']],
                         ['unverified', 'unverified', 'failed', 'unverified', 'unverified'])

    def test_image_and_tela_lipsync_are_verified_but_not_a_whole_export(self):
        picture = image_studio.folder(5, self.image)
        picture.mkdir(parents=True, exist_ok=True)
        (picture / 'record.json').write_text(json.dumps(dict(id=self.image, status='completed',
                provider='pool', method='ican', prompt='private', rh_usage={'private': 1})))
        (picture / 'result.png').write_bytes(b'fixture')
        clip = video._folder(5, self.clip)
        clip.mkdir(parents=True)
        tts.write_state(clip, task_id=self.clip, status='completed', runtime='tela', backend='comfyui',
                        lipsync=True, profile_id='ocv-h3-tela-42', result={'duration': 2})
        self.activity('agent_video_create', self.clip)
        self.activity('image_studio_create', self.image)
        image, video_item = self.read()['recent']['items']
        self.assertEqual(image['status'], 'completed')
        self.assertIn('积分明细', image['cost'])
        self.assertIn('ICAN', image['channel'])
        (picture / 'record.json').write_text(json.dumps(dict(id=self.image, status='completed',
                provider='pool', method='apizn')))
        self.assertIn('智纽', self.read()['recent']['items'][0]['channel'])
        self.assertEqual(video_item['status'], 'unverified')
        (clip / 'clip.mp4').write_bytes(b'fixture')
        item = self.read()['recent']['items'][1]
        self.assertEqual((item['stage'], item['status']), ('人物对口型', 'completed'))
        self.assertIn('Tela', item['channel'])

    def test_recent_limit_and_separate_external_only_delivery(self):
        for _ in range(51):
            self.activity('video_generate', status=None)
        for _ in range(6):
            report = self.client.post(self.url, json={'external': ['voice', 'image', 'export']}).json()
        data = self.read()
        self.assertEqual(len(data['recent']['items']), 50)
        self.assertEqual(len(data['reports']), 5)
        self.assertEqual(data['reports'][0], report)
        self.assertFalse(report['items'])
        self.assertEqual(report['external'], ['配音', '图片', '成片导出'])
