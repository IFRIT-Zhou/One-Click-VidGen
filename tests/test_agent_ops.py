"""等待变化（AI 预算与操作记录见 test_agent_budget.py）：隔离临时项目，不启动后台、不调用模型。"""
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_ops, image_layer_packs as packs, video_studio as studio


class AgentOpsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.id = 'a' * 32
        self.project = root / '1' / self.id
        self.project.mkdir(parents=True)
        shots = [dict(id='s1', kind='static', start=0, end=3, duration=3, image_status='completed'),
                 dict(id='s2', kind='static', start=3, end=6, duration=3, image_status='pending')]
        self.record = dict(id=self.id, revision=1, status='image_review', shots=shots, scenes=[], logs=['开始'],
                           creation_parameters={})
        self.save()
        for m in (patch.object(studio, 'ROOT', root), patch.object(studio, 'require_user', return_value={'id': 1}),
                  patch.object(packs, 'require_user', return_value={'id': 1})):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(agent_ops.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.base = f'/api/video-studio/{self.id}'

    def save(self):
        (self.project / 'record.json').write_text(json.dumps(self.record, ensure_ascii=False), encoding='utf-8')

    def test_wait_returns_only_changes(self):
        first = self.client.get(self.base + '/wait').json()
        self.assertEqual({r['id'] for r in first['changed']}, {'s1', 's2'})
        token = first['cursor']
        quiet = self.client.get(self.base + '/wait', params={'since': token, 'timeout': 1}).json()
        self.assertEqual(quiet['cursor'], token)  # a timed-out wait hands the same cursor back
        self.assertNotIn('token', quiet)
        self.assertTrue(quiet['timed_out'])

        def finish():
            time.sleep(0.8)
            self.record['shots'][1]['image_status'] = 'completed'
            self.record['logs'].append('第 2 镜出图完成')
            self.save()
        threading.Thread(target=finish).start()
        started = time.monotonic()
        changed = self.client.get(self.base + '/wait', params={'since': token, 'timeout': 20}).json()
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse(changed['timed_out'])
        self.assertEqual([r['id'] for r in changed['changed']], ['s2'])
        self.assertEqual(changed['new_logs'], ['第 2 镜出图完成'])
        self.assertTrue(self.client.get(self.base + '/wait', params={'since': changed['cursor'], 'timeout': 1}).json()['timed_out'])
        self.assertEqual(self.client.get(self.base + '/wait', params={'since': 'bad'}).status_code, 422)

    def test_invalid_cursor_is_rejected(self):
        token = agent_ops._encode({'h':{}, 'l':'bad'})
        self.assertEqual(self.client.get(self.base + '/wait', params={'since':token}).status_code,422)


if __name__ == '__main__':
    unittest.main()
