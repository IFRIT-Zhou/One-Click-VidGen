"""Offline inventory and receipt checks. Never ask the voice provider for a status."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app import agent_budget as budget, agent_tools as tools, agent_video_tool as video
from backend.app import agent_voice_design as design, image_studio


class VoiceDesignAssetTests(unittest.TestCase):
    task = 'vd_' + 'a' * 16
    plan = '3' * 32
    assets = '/api/agent/tools/video/assets/list'
    activity = '/api/agent/activity'
    receipts = '/api/agent/production-receipts'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.user = {'id': 7}
        self.folder = root / 'work' / '7' / 'tools' / 'voice_design' / self.task
        self.folder.mkdir(parents=True)
        (self.folder / 'state.json').write_text('{}')
        (self.folder / 'preview.wav').write_bytes(b'fixture')
        self.state = dict(task_id=self.task, created_at=2, status='completed', review_status='OK',
                          voice_ref='designed:' + self.task, name='爸爸', preview_text='试听' * 60,
                          qwen_available=True, drama3_reference_available=True,
                          preview_available=True, result=dict(duration=4, sample_rate=24000, data='private'),
                          voice_id='private', voice_prompt='private', request_id='private')
        for override in (patch.object(budget, 'ROOT', root / 'logs'),
                         patch.object(tools, 'WORK_ROOT', root / 'work'),
                         patch.object(video, 'WORK_ROOT', root / 'work'),
                         patch.object(image_studio, 'ROOT', root / 'images'),
                         patch.object(budget, 'require_user', return_value=self.user),
                         patch.object(tools, 'require_user', return_value=self.user)):
            override.start()
            self.addCleanup(override.stop)
        snapshot = patch.object(design, 'asset_state', return_value=(self.folder, self.state))
        self.snapshot = snapshot.start()
        self.addCleanup(snapshot.stop)
        app = FastAPI()
        app.include_router(video.router)
        app.include_router(budget.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_preview_is_its_own_asset_and_download(self):
        response = self.client.get(self.assets, params={'kind': 'voice_design'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private', response.text)
        item, = response.json()['items']
        self.snapshot.assert_called_once_with(7, self.task)
        self.assertEqual((item['kind'], item['name'], item['voice_ref'], item['review_status']),
                         ('voice_design', '爸爸', 'designed:' + self.task, 'OK'))
        self.assertEqual(item['input'], {'characters': 120})
        self.assertTrue(item['preview_available'])
        self.assertTrue(item['qwen_available'])
        self.assertTrue(item['drama3_reference_available'])
        audio = item['result']
        self.assertEqual(audio['file'], str(self.folder / 'preview.wav'))
        self.assertEqual((audio['duration'], audio['sample_rate']), (4, 24000))
        self.assertEqual(audio['download'], {'operation': 'ocv_agent_voice_design_audio',
                                           'arguments': {'path': {'task_id': self.task}}})
        result = self.client.get(self.assets, params={'ids': self.task, 'include_text': True}).json()
        self.assertEqual(result['items'][0]['input']['preview'], '试听' * 48)
        self.assertEqual(self.client.get(self.assets, params={'kind': 'tts'}).json()['total'], 0)

    def test_cannot_read_unowned_design_or_mistake_cloud_id_for_local_ref(self):
        self.snapshot.side_effect = HTTPException(404, 'private')
        response = self.client.get(self.assets, params={'ids': self.task}).json()
        self.assertEqual((response['items'], response['missing_ids']), ([], [self.task]))
        self.user['id'] = 8
        report = self.client.post(self.receipts, json={'task_ids': [self.task]}).json()
        self.assertEqual((report['items'], report['missing']), ([], 1))
        self.snapshot.assert_called_once()
        for invalid in ('../7/' + self.task, 'qwen-private', 'designed:' + self.task):
            self.assertEqual(self.client.get(self.assets, params={'ids': invalid}).status_code, 422)
            self.assertEqual(self.client.post(self.receipts, json={'task_ids': [invalid]}).status_code, 422)

    def test_free_creation_is_logged_once_without_spending_paid_tts_budget(self):
        self.client.put('/api/agent/budget', json={'daily': {'paid_tts_requests': 0}})
        reservation = dict(operation='ocv_agent_voice_design_create', plan_id=self.plan, units={})
        entry = self.client.post(self.activity, json=reservation).json()
        self.assertEqual(entry['units'], {})
        url = f"{self.activity}/{entry['entry_id']}/result"
        self.assertEqual(self.client.post(url, json=dict(status='submitted', result_ref='private')).status_code, 422)
        self.assertEqual(self.client.post(url, json=dict(status='submitted', result_ref=self.task)).status_code, 200)
        report = self.client.post(self.receipts, json={'plan_ids': [self.plan], 'task_ids': [self.task]})
        self.assertNotIn('private', report.text)
        row, = report.json()['items']
        self.assertEqual((row['stage'], row['ref'], row['status']), ('音色设计', self.task, 'completed'))
        self.assertIn('Qwen', row['channel'])
        self.assertIn('名额', row['cost'])
        self.assertIn('另计费', row['cost'])
        self.assertEqual(self.client.get(self.receipts).json()['recent']['items'], [row])
        activity = self.client.get(self.activity, params={'include_edits': False}).json()
        self.assertEqual(activity['totals'], {})
        self.assertEqual(activity['items'][0]['result_ref'], self.task)
        tts = dict(operation='ocv_agent_tts_create', units={'paid_tts_requests': 1})
        self.assertEqual(self.client.post(self.activity, json=tts).status_code, 409)

    def test_review_and_preview_are_rechecked_independently(self):
        self.client.post(self.receipts, json={'task_ids': [self.task]})
        for review, status in (('DEPLOYING', 'pending'), ('UNDEPLOYED', 'failed'), ('UNKNOWN', 'unverified'),
                               ('OK', 'completed')):
            self.state['review_status'] = review
            row, = self.client.get(self.receipts).json()['reports'][0]['items']
            self.assertEqual(row['status'], status)
        self.state['preview_available'] = False  # A nonempty but corrupt file is not evidence of success.
        item, = self.client.get(self.assets).json()['items']
        self.assertFalse(item['preview_available'])
        self.assertFalse(item['drama3_reference_available'])
        self.assertTrue(item['qwen_available'])
        self.assertIsNone(item['result'])
        self.assertEqual(item['voice_ref'], 'designed:' + self.task)
        row, = self.client.get(self.receipts).json()['reports'][0]['items']
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('试听', row['detail'])
        self.state['preview_available'] = True
        (self.folder / 'preview.wav').unlink()
        self.assertIsNone(self.client.get(self.assets).json()['items'][0]['result'])

    def test_approval_does_not_imply_availability_after_account_change(self):
        self.state.update(qwen_available=False, drama3_reference_available=False)
        item, = self.client.get(self.assets).json()['items']
        self.assertFalse(item['qwen_available'])
        self.assertFalse(item['drama3_reference_available'])
        row, = self.client.post(self.receipts, json={'task_ids': [self.task]}).json()['items']
        self.assertEqual(row['status'], 'unverified')
        self.assertIn('不可复用', row['detail'])


if __name__ == '__main__':
    unittest.main()
