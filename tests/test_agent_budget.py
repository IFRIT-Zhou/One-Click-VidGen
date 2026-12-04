"""全局 AI 预算与操作记录：隔离临时目录，不启动后台、不调用模型。"""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_budget as ab


class AgentBudgetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user = {'id': 1}
        self.day = '2026-12-02'
        for m in (patch.object(ab, 'ROOT', Path(tmp.name)), patch.object(ab, 'require_user', side_effect=lambda r: self.user),
                  patch.object(ab, '_today', side_effect=lambda: self.day)):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(ab.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def reserve(self, project='p1', **units):
        return self.client.post('/api/agent/activity', json={'operation': 'ocv_image_studio_create', 'label': '出图',
                                                              'units': units, 'project': project, 'project_kind': 'video'})

    def limits(self, daily=None, total=None):
        return self.client.put('/api/agent/budget', json={'daily': daily or {}, 'total': total or {}}).json()

    def test_preferences_default_save_and_reject_unknown(self):
        first = self.client.get('/api/agent/preferences').json()
        self.assertEqual(first['confirm_mode'], 'each_step')
        self.assertFalse(first['set_by_user'])
        saved = self.client.put('/api/agent/preferences', json={'confirm_mode': 'autopilot', 'note': '以后直接出片'}).json()
        self.assertEqual(saved['confirm_mode'], 'autopilot')
        self.assertTrue(saved['set_by_user'])
        self.assertIn('预算', saved['meaning'])
        self.assertEqual(self.client.get('/api/agent/preferences').json()['note'], '以后直接出片')
        self.assertEqual(self.client.put('/api/agent/preferences', json={'confirm_mode': 'yolo'}).status_code, 422)

    def test_unlimited_by_default_and_logged_with_project(self):
        self.assertFalse(self.client.get('/api/agent/budget').json()['limited'])
        r = self.reserve(image_requests=3).json()
        self.reserve(project='p2', full_jobs=1)
        self.reserve(project='p2')  # zero-cost edit is still logged
        self.client.post(f'/api/agent/activity/{r["entry_id"]}/result', json={'status': 'submitted'})
        log = self.client.get('/api/agent/activity').json()
        self.assertEqual(log['count'], 3)
        self.assertEqual({p['id'] for p in log['projects']}, {'p1', 'p2'})
        self.assertEqual(log['totals'], {'image_requests': 3, 'full_jobs': 1})
        only = self.client.get('/api/agent/activity', params={'project': 'p1'}).json()
        self.assertEqual([i['status'] for i in only['items']], ['submitted'])
        self.assertEqual(len(self.client.get('/api/agent/activity', params={'include_edits': False}).json()['items']), 2)
        self.assertEqual(self.client.get('/api/agent/budget').json()['used']['total']['image_requests'], 3)

    def test_daily_and_total_limits(self):
        self.limits(daily={'image_requests': 3}, total={'image_requests': 5, 'full_jobs': 0})
        self.assertEqual(self.reserve(image_requests=3).status_code, 200)
        over = self.reserve(image_requests=1)
        self.assertEqual(over.status_code, 409)
        self.assertIn('今天上限 3', over.json()['detail']['message'])
        self.assertEqual(self.reserve(full_jobs=1).status_code, 409)
        self.day = '2026-12-03'  # new day: daily counter restarts, total keeps counting
        b = self.client.get('/api/agent/budget').json()
        self.assertEqual((b['used']['daily']['image_requests'], b['used']['total']['image_requests']), (0, 3))
        self.assertEqual(self.reserve(image_requests=2).status_code, 200)
        over = self.reserve(image_requests=1)
        self.assertIn('累计上限 5', over.json()['detail']['message'])

    def test_rejected_requests_refund_and_reset_rules(self):
        self.limits(total={'image_requests': 4})
        first = self.reserve(image_requests=3).json()['entry_id']
        self.client.post(f'/api/agent/activity/{first}/result', json={'status': 'failed', 'message': '409'})
        b = self.client.get('/api/agent/budget').json()
        self.assertEqual((b['used']['total']['image_requests'], b['used']['daily']['image_requests']), (0, 0))
        old = self.reserve(image_requests=2).json()['entry_id']
        self.client.post('/api/agent/budget/reset-usage', json={'period': 'total'})
        self.reserve(image_requests=2)
        self.client.post(f'/api/agent/activity/{old}/result', json={'status': 'failed'})
        b = self.client.get('/api/agent/budget').json()
        self.assertEqual(b['used']['total']['image_requests'], 2)  # an old refund never reduces the new total
        self.assertEqual(b['used']['daily']['image_requests'], 2)  # same day: daily refund still applies
        self.client.post('/api/agent/budget/reset-usage', json={'period': 'daily'})
        self.assertEqual(self.client.get('/api/agent/budget').json()['used']['total']['image_requests'], 2)
        unknown = self.reserve(image_requests=1).json()['entry_id']
        self.client.post(f'/api/agent/activity/{unknown}/result', json={'status': 'unknown'})
        self.assertEqual(self.client.get('/api/agent/budget').json()['used']['total']['image_requests'], 3)

    def test_vibe_images_are_a_subset_of_all_images(self):
        self.limits(daily={'image_requests': 5, 'vibe_image_requests': 2})
        self.assertEqual(self.reserve(vibe_image_requests=2).status_code, 200)
        b = self.client.get('/api/agent/budget').json()
        self.assertEqual((b['used']['daily']['image_requests'], b['used']['daily']['vibe_image_requests']), (2, 2))
        over = self.reserve(vibe_image_requests=1)
        self.assertEqual(over.status_code, 409)
        self.assertIn('Vibe', over.json()['detail']['message'])
        self.assertEqual(self.reserve(image_requests=3).status_code, 200)  # ordinary images still fit the total
        self.assertEqual(self.reserve(image_requests=1).status_code, 409)

    def test_video_projects_compact_and_paged(self):
        import json as _json
        from backend.app import video_studio as studio
        root = ab.ROOT / 'vs'
        for i in range(3):
            d = root / '1' / f'p{i}'
            d.mkdir(parents=True)
            (d / 'record.json').write_text(_json.dumps({'id': f'p{i}', 'status': 'draft', 'revision': 1, 'updated_at': i,
                'settings': {'name': f'消化系统{i}', 'ratio': '16:9'}, 'shots': [{'kind': 'video', 'end': 5.0, 'image_prompt': 'x' * 5000}]},
                ensure_ascii=False), encoding='utf-8')
        with patch.object(studio, 'ROOT', root):
            page = self.client.get('/api/agent/video-projects', params={'limit': 2}).json()
            self.assertEqual([r['id'] for r in page['items']], ['p2', 'p1'])
            self.assertEqual((page['total'], page['next_offset']), (3, 2))
            self.assertNotIn('shots', page['items'][0])
            self.assertEqual(self.client.get('/api/agent/video-projects', params={'search': '系统0'}).json()['total'], 1)

    def test_users_are_separate(self):
        self.limits(total={'image_requests': 1})
        self.user = {'id': 2}
        self.assertFalse(self.client.get('/api/agent/budget').json()['limited'])
        self.assertEqual(self.reserve(image_requests=5).status_code, 200)
        self.assertEqual(self.client.get('/api/agent/activity').json()['count'], 1)


if __name__ == '__main__':
    unittest.main()
