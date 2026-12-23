"""新项目默认出图方式: preference storage, route status, and auto-apply keeping autopilot."""
import copy
from contextlib import ExitStack
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import image_route_default as defaults, video_studio as studio


class DefaultPreferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user = {'id': 7}
        for m in (patch.object(defaults, 'PATH', Path(tmp.name) / 'settings' / 'image_route_default.json'),
                  patch.object(defaults, 'require_user', side_effect=lambda req: self.user)):
            m.start()
            self.addCleanup(m.stop)
        app = FastAPI()
        app.include_router(defaults.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_defaults_to_asking_per_project(self):
        self.assertEqual(self.client.get('/api/image-route-default').json(), {'mode': 'ask', 'selection': None})

    def test_retired_default_requires_new_choice_and_apizn_rejects_hd(self):
        with patch.object(defaults, '_all', return_value={'7': {'mode':'default', 'selection':{'channel':'ican'}}}):
            self.assertEqual(defaults.read(7), {'mode': 'ask', 'selection': None})
        for selection in ({'channel':'ican'}, {'channel':'apizn','image_resolution':'2k'}):
            response = self.client.put('/api/image-route-default', json={'mode':'default','selection':selection})
            self.assertEqual(response.status_code, 422)
        response = self.client.put('/api/image-route-default', json={'mode':'default','selection':{'channel':'apizn'}})
        self.assertEqual(response.json()['selection']['image_resolution'], '1k')

    def test_saved_per_user_and_validated(self):
        r = self.client.put('/api/image-route-default', json={'mode': 'default'})
        self.assertEqual(r.status_code, 400)
        sel = {'channel': 'running', 'image_profile_id': '', 'image_resolution': '4k', 'size': '2560x1440'}
        r = self.client.put('/api/image-route-default', json={'mode': 'default', 'selection': sel})
        self.assertEqual(r.json(), {'mode': 'default', 'selection': sel})
        self.assertEqual(self.client.get('/api/image-route-default').json()['selection']['image_resolution'], '4k')
        self.user = {'id': 8}
        self.assertEqual(self.client.get('/api/image-route-default').json()['mode'], 'ask')

    def test_personal_default_requires_a_usable_profile(self):
        with patch('backend.app.image_profiles.profile_snapshot', side_effect=ValueError('图像配置不存在')):
            r = self.client.put('/api/image-route-default', json={'mode': 'default', 'selection': {
                'channel': 'personal', 'image_profile_id': 'gone', 'image_resolution': '2k', 'size': '2560x1440'}})
        self.assertEqual((r.status_code, r.json()['detail']), (400, '图像配置不存在'))


class RouteStatusAndApplyTests(unittest.TestCase):
    def record(self, **params):
        return dict(id='p', revision=2, status='image_review', logs=[], settings={'ratio': '16:9'}, shots=[],
                    creation_parameters={'dynamic_video': True, 'dynamic_auto_advance': True, **params})

    def status(self, record, provider_error=True):
        with patch.object(studio, 'require_user', return_value={'id': 7}), \
                patch.object(studio, 'directory', return_value=Path('p')), \
                patch.object(studio, 'read', return_value=copy.deepcopy(record)), \
                patch('module4_video_render._provider_configs',
                      side_effect=RuntimeError('none') if provider_error else None, return_value=[{}]):
            return studio.image_route_status('p', None)

    def test_status(self):
        self.assertEqual(self.status(self.record()), {'chosen': False})
        self.assertTrue(self.status(self.record(use_cloud_image_pool=True))['chosen'])
        self.assertTrue(self.status(self.record(image_profile_snapshot={'id': 'x'}))['chosen'])
        self.assertTrue(self.status(self.record(), provider_error=False)['chosen'])
        retired = self.status(self.record(use_cloud_image_pool=True, method='ican'))
        self.assertTrue(retired['chosen'] and retired['retired'])

    def apply(self, from_default):
        with ExitStack() as stack:
            stack.enter_context(patch.object(studio, 'require_user', return_value={'id': 7}))
            stack.enter_context(patch.object(studio, 'directory', return_value=Path('p')))
            stack.enter_context(patch.object(studio, 'read', return_value=self.record()))
            saved = stack.enter_context(patch.object(studio, 'save'))
            stack.enter_context(patch.object(studio, 'ACTIVE', set()))
            client = Mock()
            client.image_pool_runtime.return_value = {'base_url': 'https://pool.invalid', 'access_token': 'T'}
            stack.enter_context(patch('backend.app.cloud_client.cloud_client_for', return_value=client))
            result = studio.set_image_route('p', studio.ImageRouteEdit(revision=2, channel='running',
                                                                      image_resolution='2k', from_default=from_default), None)
            self.assertEqual(saved.call_count, 1)
            return result

    def test_default_keeps_autopilot_manual_switch_pauses_it(self):
        auto = self.apply(True)
        self.assertTrue(auto['creation_parameters']['dynamic_auto_advance'])
        self.assertIn('已按默认出图方式', auto['logs'][-1])
        manual = self.apply(False)
        self.assertFalse(manual['creation_parameters']['dynamic_auto_advance'])


if __name__ == '__main__':
    unittest.main()
