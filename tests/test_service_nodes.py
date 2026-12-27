"""Isolated workbench/MCP route tests. Never submit requests to providers."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import agent_budget as budget, service_nodes as sn, video_model_config, video_studio


class ServiceNodes(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.enterContext = stack.enter_context
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.user = 1
        self.enterContext(patch.dict(os.environ))
        for key in list(os.environ):
            if key.startswith(('OCV_SERVICE_NODE_', 'VIDEO_', 'CUSTOM_LLM_', 'LANGUAGE_PROVIDER', 'GEMINI_PROVIDER')):
                del os.environ[key]
        for mod in (budget, sn):
            self.enterContext(patch.object(mod, 'require_user', lambda req: {'id': self.user}))
        for mod in (sn.config, video_model_config):
            self.enterContext(patch.object(mod, 'ENV_PATH', root / '.env'))
        self.enterContext(patch.object(sn.config, 'ENV_EXAMPLE_PATH', root / 'missing'))
        self.enterContext(patch.object(budget, 'ROOT', root / 'users'))
        self.enterContext(patch.object(budget, '_setup_signals', return_value=dict(
            cloud_signed_in=False, services={}, has_asset_roots=False)))
        self.local = self.enterContext(patch.object(sn, 'local_auth_enabled', return_value=True))
        self.busy = self.enterContext(patch.object(sn, '_busy', return_value=False))
        self.enterContext(patch.object(video_studio, 'ACTIVE', set()))
        app = FastAPI()
        app.include_router(sn.router)
        app.include_router(budget.router)
        self.client = self.enterContext(TestClient(app))
        self.endpoint = '/api/agent/service-nodes'
        self.fields = dict(kind='language', name='备用', base_url='https://example.invalid/v1', model='model-A')

    def request(self, method, path, expected=200, node=None, **body):
        headers = {'If-Match': node['revision']} if node else {}
        response = self.client.request(method, path, json=body or None, headers=headers)
        self.assertNotIn('private-', response.text)
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    def save(self, node=None, agent=False, **kwargs):
        fields = dict(self.fields, **kwargs)
        if node:
            fields.update(id=node['id'])
        result = self.request('PUT', self.endpoint if agent else '/api/service-nodes', node=node, **fields)
        return next(n for n in result['nodes'] if n['id'] == result['node_id'])

    def activate(self, node, status=200):
        return self.request('POST', f"{self.endpoint}/{node['id']}/activate", status, node)

    def test_setup_skip_and_choices_do_not_authorize_services_or_uploads(self):
        path = '/api/agent/setup'
        initial = self.request('GET', path)
        self.assertTrue(initial['first_run'])
        self.assertTrue(initial['preferences']['production_supervision'])
        skipped = self.request('PUT', path, status='skipped', language='pool')
        self.assertEqual(skipped['user_choices']['language'], 'keep')
        self.assertFalse(self.request('GET', path)['first_run'])
        self.request('PUT', path, status='completed', language='pool', video='personal', assets='configure')
        result = self.request('GET', path)
        self.assertFalse(result['cloud_signed_in'] or result['has_asset_roots'])
        self.assertEqual(result['preferences'], initial['preferences'])
        self.assertEqual(result['user_choices']['video'], 'personal')
        self.user = 2
        self.assertTrue(self.request('GET', path)['first_run'])

    def test_agent_draft_personal_key_old_inactive_custom_preserved(self):
        os.environ.update(LANGUAGE_PROVIDER='gemini', CUSTOM_LLM_API_KEY='private-old',
                          CUSTOM_LLM_API_BASE='https://old.invalid', CUSTOM_LLM_MODEL='old')
        draft = self.save(agent=True)
        self.assertFalse(draft['configured'])
        self.activate(draft, 409)
        ready = self.save(draft, api_keys=['private-new'])
        self.activate(draft, 409)
        result = self.activate(ready)
        self.assertEqual(os.environ['CUSTOM_LLM_API_KEY'], 'private-new')
        self.assertEqual(result['current']['base_url'], self.fields['base_url'])
        self.assertEqual(len(result['nodes']), 2)
        old = next(n for n in result['nodes'] if not n['active'])
        self.activate(old)
        self.assertEqual(os.environ['CUSTOM_LLM_API_KEY'], 'private-old')
        self.assertEqual(os.environ['CUSTOM_LLM_API_BASE'], 'https://old.invalid')
        self.assertEqual(len(self.activate(ready)['nodes']), 2)
        self.request('DELETE', '/api/service-nodes/' + ready['id'], node=ready)
        self.assertEqual(os.environ['CUSTOM_LLM_API_KEY'], 'private-new')

    def test_video_keys_and_ark_explicit_concurrency_round_trip(self):
        a = self.save(kind='video', api_keys=['private-first', 'private-second'])
        b = self.save(kind='video', base_url='https://ark.cn-beijing.volces.com',
                      protocol='ark', per_key_concurrency=1, api_keys=['private-ark'])
        self.activate(a)
        self.assertEqual(video_model_config.load_config()['key_count'], 2)
        self.activate(b)
        actual = video_model_config.load_config()
        self.assertEqual(actual['api_keys'], ['private-ark'])
        self.assertEqual(actual['per_key_concurrency'], 1)
        self.assertEqual(actual['protocol'], 'ark')
        self.activate(a)
        self.assertEqual(video_model_config.load_config()['api_keys'], ['private-first', 'private-second'])

    def test_no_credential_or_key_transfer_for_agent_or_other_account(self):
        self.request('PUT', self.endpoint, 422, api_keys=['private-leak'], **self.fields)
        self.request('PUT', '/api/service-nodes', 422, api_keys=['private-invalid key'], **self.fields)
        ready = self.save(api_keys=['private-only'])
        fields = dict(self.fields, id=ready['id'])
        self.request('PUT', self.endpoint, 409, **fields)
        self.request('PUT', self.endpoint, 409, ready, **dict(fields, base_url='https://example.invalid/v2'))
        self.request('PUT', self.endpoint, 409, ready, **dict(fields, kind='video'))
        self.user = 2
        self.assertEqual(self.request('GET', self.endpoint)['nodes'], [])
        self.activate(ready, 404)
        self.request('PUT', self.endpoint, 404, ready, **fields)

    def test_account_lists_own_nodes_without_comparing_global_settings(self):
        ready = self.save(api_keys=['private-only'])
        self.activate(ready)
        self.local.return_value = False
        with patch.object(sn, '_active', side_effect=AssertionError('server settings read')):
            for url in (self.endpoint, '/api/service-nodes'):
                result = self.request('GET', url + '?kind=language')
                self.assertIsNone(result['current'])
                self.assertEqual([item['id'] for item in result['nodes']], [ready['id']])
                self.assertFalse(result['nodes'][0]['active'])

    def test_busy_or_unrecoverable_settings_do_not_switch(self):
        ready = self.save(api_keys=['private-only'])
        self.busy.return_value = True
        self.activate(ready, 409)
        self.assertNotIn('CUSTOM_LLM_API_KEY', os.environ)
        self.busy.return_value = False
        self.local.return_value = False
        self.activate(ready, 409)
        self.local.return_value = True
        os.environ['CUSTOM_LLM_API_KEY'] = 'private-orphan'
        self.activate(ready, 409)
        self.assertEqual(os.environ['CUSTOM_LLM_API_KEY'], 'private-orphan')
