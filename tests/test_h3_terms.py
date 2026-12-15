import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app import h3_terms as policy, managed_comfyui as managed
from tools.create_portable_archive import h3_notices


class TermsTest(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        for p in [patch.object(policy, 'STORE', self.dir), patch.dict(os.environ, OCV_H3_COUNTRY='CN'),
                  patch.object(managed, 'require_user', return_value={'id': 1})]:
            p.start()
            self.addCleanup(p.stop)
        session = patch('backend.app.cloud_client.cloud_sessions.get', return_value=None)
        self.session = session.start()
        self.addCleanup(session.stop)
        app = FastAPI()
        app.include_router(managed.router)
        self.client = TestClient(app)
        self.base = '/api/comfyui/managed/'
        self.url = self.base + 'h3-terms'
        self.headers = {'Sec-Fetch-Site': 'same-origin', 'X-OCV-Dialog': 'h3'}
        self.body = dict(binding=self.client.get(self.url).json()['binding'], permitted_region=True, accepted=True)

    def test_scope_and_refusal(self):
        self.assertEqual(self.client.post(self.url,json=self.body).status_code, 403)
        for key in ['permitted_region', 'accepted']:
            res = self.client.post(self.url,headers=self.headers,json={**self.body,key:False})
            self.assertEqual(res.status_code,403)
        with patch('backend.app.tela_migration.start') as start:
            self.assertEqual(self.client.post(self.base+'tela-migration',json={'download':0}).status_code,428)
            start.assert_not_called()
        self.assertFalse(list(self.dir.iterdir()))
        self.assertTrue(self.client.post(self.url, headers=self.headers,json=self.body).json()['accepted'])
        policy.require(1)
        self.assertFalse(policy.status(2)['accepted'])
        self.session.return_value = SimpleNamespace(user={'id':'other'})
        self.assertEqual(self.client.post(self.url,headers=self.headers,json=self.body).status_code,409)
        self.assertFalse(policy.status(1)['accepted'])
        self.session.return_value = None
        with patch.object(policy, '_texts', return_value=('changed','terms')):
            self.assertFalse(policy.status(1)['accepted'])
        for country in ('US','GB','KR','FR','DE','EU','UK'):
            with patch.dict(os.environ, OCV_H3_COUNTRY=country):
                with self.assertRaises(HTTPException) as exc:
                    policy.require(1)
                self.assertEqual(exc.exception.status_code,403)

    def test_distribution(self):
        files = list(h3_notices(policy.ROOT))
        self.assertEqual(len(files),5)
        self.assertIn('Exhibit A', policy.status(1)['license'])
        with self.assertRaises(OSError):
            list(h3_notices(self.dir))
