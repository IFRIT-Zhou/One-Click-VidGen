"""Offline API regression tests. Temporary local users only; no media or model calls."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_budget


ROOT = '/api/agent/supervision'
PREFS = '/api/agent/preferences'
SCRIPT = '她的手指停在取消预约键前，最后收回。'


def shot(**updates):
    return dict(dict(id='A', base='gen', start=0, end=48, anchor=SCRIPT,
                     action='手指停在取消预约键前，最后收回', route='实拍或动作底片'), **updates)


class SupervisionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.account = {'id': 1}
        for p in (patch.object(agent_budget, 'ROOT', self.root),
                  patch.object(agent_budget, 'require_user', return_value=self.account)):
            p.start()
            self.addCleanup(p.stop)
        app = FastAPI()
        app.include_router(agent_budget.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def submit(self, previous=None, status=200, **fields):
        body = dict(phase='plan', script=SCRIPT, shots=[shot()], total_frames=48)
        if previous:
            body.update(phase='delivery', id=previous['id'], revision=previous['revision'], script='')
        response = self.client.post(ROOT + '/reviews', json={**body, **fields})
        self.assertEqual(response.status_code, status, response.text[:400])
        return response.json()

    def test_default_independent_of_confirmation_and_old_clients(self):
        self.assertEqual(self.client.get(ROOT).json(), {'enabled': True, 'reports': []})
        self.assertFalse(self.client.get(PREFS).json()['set_by_user'])
        settings = {'confirm_mode': 'autopilot', 'note': '每次先给我看三个镜头'}
        self.assertTrue(self.client.put(PREFS, json=settings).json()['production_supervision'])
        self.assertEqual(self.client.put(ROOT, json={'enabled': False}).status_code, 200)
        self.assertFalse(self.client.put(PREFS, json=settings).json()['production_supervision'])
        self.assertEqual(self.client.put(PREFS, json={'production_supervision': True}).status_code, 422)
        for bad in ['false', 1, None]:
            self.assertEqual(self.client.put(ROOT, json={'enabled': bad}).status_code, 422)
        prefs = self.client.get(PREFS).json()
        self.assertEqual(prefs['confirm_mode'], 'autopilot')
        self.assertEqual(prefs['note'], settings['note'])
        self.assertFalse(prefs['production_supervision'])

    def test_switch_blocks_stale_writes_and_preserves_records(self):
        budget = self.client.get('/api/agent/budget').json()
        plan = self.submit()
        self.client.put(ROOT, json={'enabled': False})
        self.submit(plan, status=409)
        self.submit(status=409)
        self.assertEqual(self.client.get(ROOT).json(), {'enabled': False, 'reports': [plan]})
        self.account['id'] = 2
        self.assertEqual(self.client.get(ROOT).json(), {'enabled': True, 'reports': []})
        self.submit(plan, status=404)
        self.assertEqual(self.client.get(ROOT, params={'id': '../x'}).status_code, 422)
        self.account['id'] = 1
        self.client.put(ROOT, json={'enabled': True})
        delivered = self.submit(plan, shots=[shot(source='clip-1')])
        self.assertEqual(delivered['revision'], 2)
        self.assertEqual(self.client.get('/api/agent/budget').json(), budget)
        self.assertEqual(self.client.get(ROOT, params={'id': plan['id'], 'revision': 1}).json()['reports'], [plan])
        self.submit(plan, status=409)
        self.submit(delivered, script='另一个故事', status=409)

    def test_missing_candidates_and_unrelated_clip(self):
        for shots in ([], [shot(base='code', action='显示报告')]):
            plan = self.submit(shots=shots)
            self.assertIn('取消预约', str(plan['warnings']))
        plan = self.submit()
        self.assertFalse(plan['warnings'])
        wrong = self.submit(plan, shots=[shot(action='街头车流', source='stock')])
        self.assertEqual(wrong['timeline']['generated_ratio'], 1)
        self.assertIn('动作描述', str(wrong['warnings']))
        missing = self.submit(wrong, shots=[])
        self.assertIsNone(missing['timeline']['generated_ratio'])
        self.assertIn('未核验', missing['summary'])

    def test_user_approved_alternative_updates_review_not_original(self):
        plan = self.submit()
        alternative = shot(base='png', source='paper', action='三项打勾并补红字')
        unapproved = self.submit(plan, phase='progress', shots=[alternative])
        self.assertIn('已变', str(unapproved['warnings']))
        approved = self.submit(unapproved, phase='progress', shots=[
            dict(alternative, approved=True, reason='用户同意逐项勾选的原画')])
        final = self.submit(approved, shots=[alternative])
        self.assertFalse(final['warnings'])
        self.assertEqual(final['timeline']['generated_ratio'], 0)
        self.assertTrue(self.submit(final, shots=[shot(source='replacement')])['warnings'])

    def test_formula_and_deliberate_diagram(self):
        formula = '同样的分数落在阈值两侧。'
        self.assertFalse(self.submit(script=formula, shots=[shot(anchor=formula, base='code',
                              action='阈值变化')])['warnings'])
        self.assertFalse(self.submit(preference='zero', shots=[shot(base='code')])['warnings'])
        self.assertTrue(self.submit(preference='zero')['warnings'])

    def test_ordinary_scenes_are_dynamic_first_without_a_quota(self):
        line = '清晨的街道还没有行人。'
        still = shot(base='static', anchor=line, action='空旷街道', route='插图', source='street')
        plan = self.submit(script=line, shots=[still])
        self.assertEqual(plan['preference'], 'more_video')
        self.assertIn('优先 OCV 动态视频', str(plan['warnings']))
        for phase in ('progress', 'delivery'):
            plan = self.submit(plan, phase=phase, shots=[still])
            self.assertIn('优先 OCV 动态视频', str(plan['warnings']))
        for preference in ('diagram', 'zero', 'by_scene'):
            explicit = self.submit(script=line, preference=preference, shots=[still])
            self.assertFalse(explicit['warnings'])
            self.assertFalse(self.submit(explicit, shots=[still])['warnings'])
        intentional = self.submit(script=line, shots=[dict(still, reason='用户指定这张照片')])
        self.assertFalse(intentional['warnings'])
        self.assertFalse(self.submit(intentional, shots=[still])['warnings'])

    def test_precision_evidence_and_mixed_layers_are_not_missing_video(self):
        for line, base in [('检测原理', 'code'), ('病理切片', 'static'), ('检测数据对比', 'code'),
                           ('用流程图解释采血步骤', 'code'), ('展示两组样本量的柱状图', 'code')]:
            entry = shot(anchor=line, action=line, base=base, source='file')
            plan = self.submit(script=line, shots=[entry])
            self.assertFalse(plan['warnings'])
            self.assertFalse(self.submit(plan, shots=[dict(entry, anchor='')])['warnings'])
        shots = [shot(source='clip'), shot(id='B', role='overlay', base='code', action='叠加文字')]
        plan = self.submit(shots=shots)
        self.assertFalse(plan['warnings'])
        self.assertFalse(self.submit(plan, shots=shots)['warnings'])

    def test_late_static_scene_not_hidden_by_early_generated_footage(self):
        line = '黄昏的海岸。'
        first = shot(end=240, source='start')
        last = shot(id='late', start=240, end=264, anchor=line, action='晚霞', base='code')
        plan = self.submit(script=SCRIPT + line, shots=[first, last], total_frames=264)
        self.assertGreater(plan['timeline']['generated_ratio'], .90)
        self.assertIn('late', str(plan['warnings']))
        self.assertFalse(self.submit(plan, total_frames=264, shots=[
            first, dict(last, approved=True, reason='用户要求保留插画')])['warnings'])
