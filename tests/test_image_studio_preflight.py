"""Studio agent route discovery and preflight never submit an image or refresh cloud tokens."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.app import image_profiles, image_studio as studio
from backend.app.vibe_image_route import fingerprint
import module4_video_render as visual


class ImageStudioPreflightTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.env = self.root / '.env'
        self.env.write_text('RUNNINGHUB_API_KEY=test-not-a-real-key\n'
                            'IMAGE_API_BASE_URL=https://www.runninghub.ai\n'
                            'IMAGE_MODEL_ID=default-test\nIMAGE_RESOLUTION=2k\n', encoding='utf-8')
        stack.enter_context(patch.object(visual, 'PROJECT_ROOT', self.root))
        stack.enter_context(patch.dict(os.environ, {'RUNNINGHUB_API_KEY': 'old-in-memory-secret',
                                                   'USE_CLOUD_IMAGE_POOL': '0', 'OCV_IMAGE_PROFILE_ACTIVE': '0',
                                                   'OCV_IMAGE_PROTOCOL': 'async_task'}))
        stack.enter_context(patch.object(studio, 'ROOT', self.root / 'jobs'))
        stack.enter_context(patch.object(studio, 'require_user', return_value={'id': 9}))
        self.enqueue = stack.enter_context(patch.object(studio, 'enqueue'))
        self.cloud = stack.enter_context(patch('backend.app.cloud_client.cloud_client_for')).return_value
        self.cloud.session_snapshot.return_value = dict(configured=True, authenticated=True,
            base_url='https://cloud.example/api', user={'id': 1, 'email': 'test@private.example'})
        self.api = stack.enter_context(patch('requests.Session.request', side_effect=AssertionError('Network attempted')))
        profile = dict(id='rh-test', name='RH', model_id='my-model', protocol='async_task',
                       base_url='https://www.runninghub.ai', text_endpoint='/{model}/text-to-image',
                       reference_endpoint='/{model}/image-to-image', query_endpoint='/query', configured=True,
                       api_keys=['private-test-key'], key_hints=['private-hint'], resolutions=['1k', '2k'],
                       reference_images=True, request_parameters={'secret': 'private-parameter'})
        self.profiles = [profile, dict(profile, id='other', base_url='https://foreign.example', reference_images=False),
                         dict(profile, id='incomplete', configured=False, api_keys=[])]
        stack.enter_context(patch.object(image_profiles, 'list_profiles', return_value=self.profiles))
        app = FastAPI()
        app.include_router(studio.router)
        self.client = stack.enter_context(TestClient(app))

    def tearDown(self):
        self.enqueue.assert_not_called()
        self.cloud.image_pool_runtime.assert_not_called()
        self.api.assert_not_called()
        self.assertFalse(studio.ROOT.exists())

    def preview(self, payload, code=200):
        response = self.client.post('/api/image-studio/preflight', json=payload)
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def test_examples_use_actual_ids_and_do_not_disclose_configuration(self):
        response = self.client.get('/api/image-studio/options')
        self.assertEqual(response.status_code, 200, response.text)
        routes = response.json()['routes']
        self.assertFalse(next(r for r in routes if r['profile_id'] == 'incomplete')['available'])
        self.assertEqual([r['rh_model'] for r in routes if r['profile_id'] == 'other'], ['profile'])
        flare = next(r for r in routes if r['rh_model'] == 'flare_2_6')
        self.assertEqual(flare['example']['profile_id'], 'rh-test')
        self.assertIn('profile_id', flare['required_fields'])
        self.assertEqual(self.preview(dict(flare['example'], transparent_background=True, ratio='1:1'))['size'],
                         '816x816')
        for route in routes:
            if route['available']:
                result = self.preview(route['example'])
                self.assertEqual(result['route_key'], route['route_key'])
        for secret in ('private-', 'api_key', 'key_hints', 'foreign.example', 'test@private', 'old-in-memory'):
            self.assertNotIn(secret, json.dumps(routes))

    def test_wrong_routes_rejected_with_a_recovery_action(self):
        for fields in ({'rh_model': 'flare_2_6'}, {'profile_id': 'gone'}, {'profile_id': 'incomplete'},
                       {'profile_id': 'other', 'rh_model': 'sunburst_2_5'},
                       {'profile_id': 'other', 'references': ['abc']},
                       {'profile_id': 'rh-test', 'resolution': '4k'}, {'method': 'ican'},
                       {'profile_id': 'rh-test', 'provider': 'pool'}, {'transparent_background': True}):
            with self.subTest(fields=fields):
                self.assertIn('ocv_image_studio_options', self.preview(dict(prompt='素材', **fields), 422)['detail'])

    def test_large_profile_list_can_be_paged_without_missing_or_duplicating_presets(self):
        self.profiles[:] = [dict(self.profiles[0], id=f'rh-{i}') for i in range(12)]
        rows = []
        offset = 0
        while offset is not None:
            page = self.client.get('/api/image-studio/options', params={'offset': offset}).json()
            self.assertEqual(page['total'], 12 * 3 + 3)
            self.assertLessEqual(len(page['routes']), 16)
            rows.extend(page['routes'])
            offset = page['next_offset']
        self.assertEqual(len({json.dumps(r['example']) for r in rows}), len(rows))
        self.assertEqual(len(rows), 12 * 3 + 3)

    def test_references_scoped_and_checked_without_creating_upload_dirs(self):
        payload = dict(prompt='素材', profile_id='rh-test', rh_model='flare_2_6')
        uploads = self.root / 'editor'
        with patch('backend.app.editor.EDITOR_DIR', uploads):
            for source in ['abc.png', '../user_8/test.png', 'history:bad:../ref.png', 'history:abcd']:
                self.assertIn('参考图', self.preview(dict(payload, references=[source]), 422)['detail'])
            self.assertFalse(uploads.exists())
            ref = uploads / 'user_9/uploads/abc.png'
            ref.parent.mkdir(parents=True)
            ref.write_bytes(b'fake-pixels')
            body = dict(payload, references=['abc.png'])
            self.assertEqual(self.preview(body)['reference_count'], 1)
            with ref.open('wb') as file:
                file.truncate(50 * 1024 * 1024)
            self.assertIn('50 MB', self.preview(body, 422)['detail'])

    def test_legacy_default_preview_matches_real_config_without_reloading_global_env(self):
        preview = self.preview({'prompt': '素材'})
        self.assertEqual(preview['model'], 'default-test')
        self.assertEqual(os.environ['RUNNINGHUB_API_KEY'], 'old-in-memory-secret')
        config, _ = studio.config_for(9, studio.ImageRequest(prompt='素材'))
        self.assertEqual(preview['route_key'], fingerprint(config))
        self.env.write_text('IMAGE_MODEL_ID=no-key\n', encoding='utf-8')
        self.assertIn('profile_id', self.preview({'prompt': '素材'}, 422)['detail'])

    def test_pool_account_change_invalidates_preflight_but_not_token_expiration_time(self):
        payload = dict(prompt='素材', provider='pool', method='ican')
        before = self.preview(payload)
        self.cloud.session_snapshot.return_value.update(access_expires_at=123)
        self.assertEqual(self.preview(payload), before)
        self.cloud.session_snapshot.return_value.update(user={'id': 2})
        self.assertNotEqual(self.preview(payload)['route_key'], before['route_key'])
        self.cloud.session_snapshot.return_value.update(authenticated=False)
        self.assertIn('登录', self.preview(payload, 422)['detail'])
