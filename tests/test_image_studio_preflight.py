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

from backend.app import agent_budget, image_profiles, image_studio as studio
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
        stack.enter_context(patch.object(agent_budget, 'ROOT', self.root / 'activity'))
        stack.enter_context(patch.object(agent_budget, 'require_user', return_value={'id': 9}))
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

    def options(self, **query):
        response = self.client.get('/api/image-studio/options', params=query)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private-', response.text)
        self.assertNotIn('test@private', response.text)
        return response.json()

    def test_recommendation_looks_beyond_current_page_without_changing_defaults(self):
        page = self.options(limit=1, ratio='9:16', reference_count=4)
        self.assertEqual(page['routes'][0]['provider'], 'custom')
        candidate = page['recommended_route']
        self.assertEqual((candidate['provider'], candidate['method']), ('pool', 'running'))
        self.assertTrue(candidate['requires_authorization'])
        self.assertNotIn('transparent_background', candidate['example'])
        self.assertEqual(candidate['example']['ratio'], '9:16')
        self.assertIn('GPT Image 2.0', page['recommendation_reason'])
        self.assertIn('4 张', page['recommendation_reason'])
        self.assertIn('登录不等于授权', page['note'])
        self.assertEqual(self.preview(candidate['example'])['route_key'], candidate['route_key'])
        self.assertEqual(self.preview(dict(prompt='普通 PNG 原画'))['provider'], 'custom')
        self.assertEqual(self.client.get('/api/image-studio/options?reference_count=5').status_code, 422)
        self.assertFalse(agent_budget.ROOT.exists())

    def test_mcp_discovers_recommendation_queries_without_changing_create_defaults(self):
        from plugins.codex_bridge.ocv_mcp.contracts import bind
        bound, _ = bind(self.client.app.openapi())
        query = bound['ocv_image_studio_options'][1]['properties']['query']['properties']
        self.assertTrue({'ratio', 'provider', 'profile_id', 'method', 'rh_model', 'transparent_background',
                         'reference_count'}.issubset(query))
        self.assertEqual(query['reference_count']['maximum'], 4)
        self.assertFalse(query['transparent_background']['default'])
        create = bound['ocv_image_studio_create'][1]['properties']['body']['properties']
        self.assertEqual(create['provider']['default'], 'custom')
        self.assertNotIn('reference_count', create)

    def test_exhausted_agent_budget_blocks_advice_but_does_not_hide_or_charge_routes(self):
        for period in ('total', 'daily'):
            agent_budget.set_budget(agent_budget.BudgetEdit(**{period: {'image_requests': 0}}), None)
            before = agent_budget.get_budget(None)
            page = self.options()
            self.assertIsNone(page['recommended_route'])
            self.assertIn('预算', page['recommendation_reason'])
            self.assertTrue(any(r['provider'] == 'pool' and r['available'] for r in page['routes']))
            self.assertEqual(agent_budget.get_budget(None), before)
        agent_budget.set_budget(agent_budget.BudgetEdit(daily={'image_requests': 1}), None)
        self.assertEqual(self.options()['recommended_route']['provider'], 'pool')

    def test_transparency_requires_real_alpha_route_and_explicit_flag(self):
        candidate = self.options(transparent_background=True)['recommended_route']
        self.assertTrue(candidate['supports_transparency'])
        self.assertTrue(candidate['example']['transparent_background'])
        self.assertIn('transparent_background', candidate['required_fields'])
        self.assertEqual(candidate['example']['profile_id'], 'rh-test')
        self.assertTrue(self.preview(candidate['example'])['supports_transparency'])
        self.profiles.clear()
        self.assertIsNone(self.options(transparent_background=True)['recommended_route'])

    def test_recommendation_never_substitutes_for_incompatible_or_unavailable_route(self):
        for query in [dict(provider='pool', transparent_background=True), dict(profile_id='gone'),
                      dict(profile_id='other', reference_count=1), dict(profile_id='incomplete'),
                      dict(profile_id='rh-test', transparent_background=True),
                      dict(provider='custom', method='apizn'), dict(method='apizn', ratio='21:9')]:
            with self.subTest(query=query):
                self.assertIsNone(self.options(**query)['recommended_route'])
        self.cloud.session_snapshot.return_value['authenticated'] = False
        blocked = self.options()
        self.assertIsNone(blocked['recommended_route'])
        self.assertIn('未经同意', blocked['recommendation_reason'])
        self.assertTrue(blocked['routes'][0]['available'])
        self.env.write_text('IMAGE_MODEL_ID=no-key\n', encoding='utf-8')
        self.assertIsNone(self.options(provider='custom')['recommended_route'])
        self.assertEqual(self.options(profile_id='rh-test')['recommended_route']['profile_id'], 'rh-test')

    def test_explicit_selection_wins_without_changing_submission(self):
        for query in [dict(profile_id='other'), dict(provider='custom'),
                      dict(method='apizn'), dict(profile_id='rh-test', rh_model='flare_2_6'),
                      dict(profile_id='rh-test', rh_model='sunburst_2_5', transparent_background=True)]:
            with self.subTest(query=query):
                candidate = self.options(**query)['recommended_route']
                example = candidate['example']
                actual = self.preview(example)
                self.assertEqual(actual['route_key'], candidate['route_key'])
                for key, value in query.items():
                    self.assertEqual((example if key == 'transparent_background' else actual)[key], value)

    def test_apizn_selects_exact_1k_canvas_and_rejects_incompatible_requests(self):
        for ratio, size in studio.APIZN_SIZES.items():
            candidate = self.options(method='apizn', ratio=ratio)['recommended_route']
            example = candidate['example']
            self.assertEqual((example['size'], example['resolution']), (size, '1k'))
            self.assertEqual(self.preview(example)['route_key'], candidate['route_key'])
        args = dict(prompt='素材', provider='pool', method='apizn')
        default = self.preview(args)
        self.assertEqual((default['model'], default['size'], default['resolution']), ('gpt-image-2.5', '1280x720', '1k'))
        for mismatch in (dict(resolution='2k'), dict(resolution='4k'), dict(size='2048x1152'),
                         dict(ratio='21:9'), dict(size='1280x720', ratio='1:1')):
            self.assertIn('智纽', self.preview(dict(args, **mismatch), 422)['detail'])
        self.preview(dict(args, method='ican'), 422)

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
                       {'profile_id': 'rh-test', 'resolution': '4k'}, {'method': 'apizn'},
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
        payload = dict(prompt='素材', provider='pool', method='apizn')
        before = self.preview(payload)
        self.cloud.session_snapshot.return_value.update(access_expires_at=123)
        self.assertEqual(self.preview(payload), before)
        self.cloud.session_snapshot.return_value.update(user={'id': 2})
        self.assertNotEqual(self.preview(payload)['route_key'], before['route_key'])
        self.cloud.session_snapshot.return_value.update(authenticated=False)
        self.assertIn('登录', self.preview(payload, 422)['detail'])
