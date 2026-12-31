"""No production project changes or paid calls. Run with runtime/ocv_mcp Python."""
import asyncio
import base64
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugins/codex_bridge'))
from ocv_mcp.adapter import Adapter, HttpSession, ApiError, clean
from ocv_mcp.catalog import OPERATIONS
from ocv_mcp.contracts import bind, MCP_TOOL_NAMES, OperationError
from ocv_mcp.guidance import TOPICS, read_guide


def application_schema():
    # Import routes only; do not run lifespan/startup, read a live project, or
    # create jobs. Use the existing OCV interpreter for its application deps.
    result = subprocess.run([str(ROOT / 'runtime/python/python.exe'), '-c',
        'import json; from backend.app.main import app; print(json.dumps(app.openapi()))'],
        cwd=ROOT, env={**os.environ, 'PYTHONUTF8': '1'}, capture_output=True, text=True,
        encoding='utf-8', check=True, timeout=60)
    return json.loads(result.stdout)


class FakeBackend:
    def __init__(self, schema):
        self.schema, self.user, self.revision = schema, 1, 3
        self.calls, self.error = [], None
        self.bookkeeping = []
        self.h3_access = {'accepted': True, 'needs_confirmation': False}
        self.tela_queue = {}
        self.readiness = {'cloud_authenticated': False, 'configured': {'images': True}}
        self.image_route = {'route_key': 'first'}
        self.production_supervision = True
        self.wait = None
        self.enabled = True

    def close(self):
        pass

    def call(self, method, path, **kwargs):
        if path == '/api/session':
            return {'user': {'id': self.user} if self.user else None, 'auth_mode': 'local'}
        if path == '/api/agent/tools/seams/check':
            assert method == 'POST' and kwargs['json']['cuts_s'] == [2.5]
            report = {'seams': [{'cut_s': 2.5, 'note': '疑似单帧闪黑'}]}
            if kwargs['json'].get('sheet'):
                report['sheet'] = 'f' * 32 + '.jpg'
            return report
        if path == '/api/codex-bridge/info':
            if not self.enabled:
                raise ApiError(404, 'disabled')
            return {'plugin_version': '1.6.0'}
        if path == '/openapi.json':
            return self.schema
        if path == '/api/ocv-mcp-endpoint/service-readiness':
            assert method == 'GET'
            return self.readiness
        if path == '/api/agent/tools/video/options':
            assert method == 'GET'
            return {'h3_access': self.h3_access, 'tela_queue': self.tela_queue, 'comfyui': {'presets': [
                {'profile_id': 'ocv-h3-tela-' + recipe, 'available': True, 'runtime': 'tela'}
                for recipe in ('42', '63')]}}
        if path == '/api/image-studio/preflight':
            assert method == 'POST'
            return dict(self.image_route)
        if path.endswith('/pack'):
            return {'id': 'a'*32, 'revision': self.revision, 'status': 'video_review', 'timeline_token': 't'*64}
        if method == 'GET' and path == '/api/jobs/job1':
            return {'id': 'job1', 'status': 'completed', 'updated_at': self.revision, 'step': 'render'}
        # Adapter bookkeeping (cost wording, AI budget and activity log), not native submissions.
        if method == 'GET' and path == '/api/agent/preferences':
            self.bookkeeping.append((method, path))
            return {'production_supervision': self.production_supervision}
        if path.endswith('/shot-status'):
            self.bookkeeping.append((method, path))
            return {'revision': self.revision, 'shots': [], 'routes': {}}
        if path == '/api/agent/budget':
            self.bookkeeping.append((method, path))
            return {'limits': {}, 'used': {}, 'remaining': {'daily': {}, 'total': {}}, 'limited': False}
        if path.startswith('/api/agent/activity'):
            self.bookkeeping.append((method, path, kwargs.get('json')))
            return {'entry_id': 'e' * 32} if path == '/api/agent/activity' else {'ok': True}
        self.calls.append((method, path, kwargs))
        if self.wait:
            self.wait.wait(4)
        if self.error:
            raise self.error
        return {'ok': True, 'job_id': 'job1', 'status': 'running', 'api_key': 'do-not-return'}


class McpAdapterTests(unittest.TestCase):
    def test_cancel_survives_progress_but_not_new_generation(self):
        original = self.backend.call
        state = {'run_id': 'run-1', 'request': {'tts_speed': 1}}
        def call(method, path, **kwargs):
            result = original(method, path, **kwargs)
            if method == 'GET' and path == '/api/jobs/job1':
                result.update(state)
            return result
        self.backend.call = call
        plan = self.prep('ocv_job_cancel', {'path': {'job_id': 'job1'}})
        self.backend.revision += 1
        self.adapter.commit(plan['plan_id'])
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        self.assertEqual(self.backend.calls[-1][2]['params']['expected_run_id'], 'run-1')
        plan = self.prep('ocv_job_cancel', {'path': {'job_id': 'job1'}}, 'new_cancel_123')
        state['run_id'] = 'run-2'
        with self.assertRaisesRegex(ValueError, '变化'):
            self.adapter.commit(plan['plan_id'])

    def test_cancel_keeps_configuration_conflict_guard(self):
        original = self.backend.call
        state = {'tts_speed': 1}
        def call(method, path, **kwargs):
            result = original(method, path, **kwargs)
            if method == 'GET' and path == '/api/jobs/job1':
                result['request'] = dict(state)
            return result
        self.backend.call = call
        plan = self.prep('ocv_job_cancel', {'path': {'job_id': 'job1'}})
        state['tts_speed'] = .8
        with self.assertRaisesRegex(ValueError, '变化'):
            self.adapter.commit(plan['plan_id'])

    def test_upload_preflight_has_no_submission(self):
        file = self.folder/'photo.png'; file.write_bytes(b'photo')
        adapter = self.new_adapter(upload_files=[file])
        self.assertTrue(adapter.upload_preflight(str(file))['allowed'])
        other = self.folder/'other.png'; other.write_bytes(b'other')
        self.assertFalse(adapter.upload_preflight(str(other))['allowed'])
        self.assertFalse(self.backend.calls)
        self.assertIn('upload_policy_loaded_at', adapter.status())

    @classmethod
    def setUpClass(cls):
        cls.schema = application_schema()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.backend = FakeBackend(self.schema)
        self.adapter = self.new_adapter()

    def tearDown(self):
        if self.backend.wait:
            self.backend.wait.set()
        deadline = time.time() + 5
        while self.adapter.active and time.time() < deadline:
            time.sleep(.01)
        self.temp.cleanup()

    def new_adapter(self, **kwargs):
        return Adapter('http://127.0.0.1:8010', self.folder / 'state',
                       transport_factory=lambda: self.backend, allow_generation=True, **kwargs)

    def prep(self, operation='ocv_video_export', arguments=None, request_id='request_123'):
        args = arguments or {'path': {'identity': 'a'*32}, 'body': {'revision': 3}}
        return self.adapter.prepare(operation, args, request_id)

    def completed(self, plan, adapter=None):
        adapter = adapter or self.adapter
        deadline = time.time() + 5
        while time.time() < deadline:
            receipt = adapter.receipt(plan)
            if receipt['status'] != 'submitting':
                return receipt
            time.sleep(.01)
        self.fail('adapter did not finish')

    def test_every_allowlisted_operation_exists_in_current_application(self):
        bound, unavailable = bind(self.schema)
        self.assertEqual(unavailable, [])
        self.assertEqual(len(bound), len(OPERATIONS))
        self.assertGreaterEqual(len(bound), 150)

    def test_entry_points_use_live_contracts_without_probing_or_generating(self):
        entries = self.adapter.status()['entry_points']
        self.assertEqual(entries['video']['check'], 'ocv_agent_video_options')
        self.assertEqual(entries['music'], {'check': 'ocv_uploads', 'analyze': 'ocv_agent_music_analyze'})
        self.assertEqual(entries['seams'], {'check': 'ocv_uploads', 'analyze': 'ocv_agent_seam_check'})
        self.assertTrue(entries['video']['accepts_audio_path'])
        self.assertEqual(entries['voice']['audition'], 'ocv_agent_tts_audition')
        op = self.adapter.validate(entries['voice']['audition'], {'body': {
            'task_id': 'tts_' + '1' * 16, 'index': 1, 'candidates': ['tts_' + '2' * 16]}})
        self.assertEqual((op.access, op.transfer), ('read', 'download'))
        self.assertEqual(entries['reuse']['check'], 'ocv_agent_assets')
        for item in entries.values():
            self.assertEqual(self.adapter.describe(item['check'])['access'], 'read')
            self.adapter.validate(item['check'], {})
            if 'create' in item:
                self.assertTrue(item['create_enabled'])
                self.assertEqual(self.adapter.describe(item['create'])['access'], 'generate')
        readonly = self.new_adapter(read_only=True).status()['entry_points']
        for key in ('voice', 'image', 'video', 'project'):
            self.assertFalse(readonly[key]['create_enabled'])
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.backend.bookkeeping)

    def test_entry_points_do_not_invent_missing_operations_on_old_backends(self):
        self.backend.schema = copy.deepcopy(self.schema)
        paths = self.backend.schema['paths']
        del paths['/api/image-studio/options']
        del paths['/api/agent/tools/video']['post']
        del paths['/api/agent/tools/music/analyze']
        entries = self.adapter.status()['entry_points']
        self.assertNotIn('image', entries)
        self.assertNotIn('music', entries)
        self.assertEqual(entries['video'], {'check': 'ocv_agent_video_options', 'create_enabled': False})
        self.assertTrue(entries['voice']['create_enabled'])

    def test_unique_names_and_no_unsafe_global_routes(self):
        self.assertEqual(len({o.name for o in OPERATIONS}), len(OPERATIONS))
        for op in OPERATIONS:
            self.assertNotIn('/auth/', op.path)
            self.assertNotIn('install', op.path)
            self.assertNotIn('open-folder', op.path)
            if op.path == '/api/settings':
                self.assertEqual((op.name, op.method, op.access), ('ocv_creation_options', 'GET', 'read'))

    def test_older_server_omits_missing_route(self):
        bound, missing = bind({'paths': {}})
        self.assertEqual(bound, {})
        self.assertEqual(len(missing), len(OPERATIONS))

    def test_node_prepare_rejects_credentials_without_echo_or_write(self):
        body = dict(name='示例', kind='language', base_url='https://example.invalid/v1', model='demo')
        secret = 'private-test-value'
        for index, bad in enumerate((
            {'api_key': secret}, {'api_keys': [secret]}, {'name': 'Bearer ' + secret},
            {'base_url': f'https://user:{secret}@example.invalid'},
            {'base_url': f'https://example.invalid/v1?sig={secret}'},
            {'base_url': f'https://example.invalid/v1#{secret}'},
        )):
            with self.subTest(index=index):
                with self.assertRaises(ValueError) as error:
                    self.prep('ocv_agent_service_node_save', {'body': body | bad}, f'bad_node_{index}')
                self.assertNotIn(secret, str(error.exception))
        self.assertFalse(self.backend.calls)

    def test_node_draft_requires_confirmation_without_activating(self):
        body = dict(name='示例', kind='language', base_url='https://example.invalid/v1', model='demo')
        plan = self.prep('ocv_agent_service_node_save', {'body': body})
        self.assertTrue(plan['requires_confirmation'])
        self.assertIn('不切换', plan['guard']['service_node_action'])
        with self.assertRaisesRegex(ValueError, '明确授权'):
            self.adapter.commit(plan['plan_id'])
        self.assertFalse(self.backend.calls)
        self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        (method, path, kwargs), = self.backend.calls
        self.assertEqual((method, path, kwargs['json']), ('PUT', '/api/agent/service-nodes', body))
        self.assertNotIn('If-Match', kwargs.get('headers', {}))

    def _mock_service_node(self):
        original = self.backend.call
        node = dict(kind='video', name='视频节点', base_url='https://example.invalid/v1', model='demo',
                    id='a' * 16, revision='b' * 16, protocol='async_task', configured=True)

        def call(method, path, **kwargs):
            if method == 'GET' and path == '/api/agent/service-nodes':
                return {'nodes': [dict(node)]}
            return original(method, path, **kwargs)

        self.backend.call = call
        return node

    def test_node_edit_and_activation_submit_confirmed_revision(self):
        node = self._mock_service_node()
        edit = {k: v for k, v in node.items() if k not in ('revision', 'configured')}
        edit['name'] = '视频节点新版'
        route = '/api/agent/service-nodes'
        for action, args, method, path in (
            ('save', {'body': edit}, 'PUT', route),
            ('activate', {'path': {'identity': node['id']}}, 'POST', route + '/' + node['id'] + '/activate'),
        ):
            with self.subTest(action=action):
                plan = self.prep('ocv_agent_service_node_' + action, args, 'node_edit_' + action)
                self.assertTrue(plan['requires_confirmation'])
                self.assertEqual(plan['guard']['service_node']['revision'], node['revision'])
                with self.assertRaisesRegex(ValueError, '明确授权'):
                    self.adapter.commit(plan['plan_id'])
                self.assertFalse(self.backend.calls)
                self.adapter.commit(plan['plan_id'], confirmed=True)
                self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
                (verb, target, kwargs), = self.backend.calls
                self.assertEqual((verb, target), (method, path))
                self.assertEqual(kwargs['headers']['If-Match'], node['revision'])
                self.backend.calls.clear()
                node.update(name=edit['name'], revision='c' * 16)

    def test_node_activation_rejects_missing_key_and_changed_revision(self):
        node = self._mock_service_node()
        op, args = 'ocv_agent_service_node_activate', {'path': {'identity': node['id']}}
        node['configured'] = False
        with self.assertRaisesRegex(ValueError, '填写 Key'):
            self.prep(op, args, 'missing_node_key')
        node['configured'] = True
        plan = self.prep(op, args)
        node['revision'] = 'd' * 16  # Same public fields; even a key-only change invalidates the plan.
        with self.assertRaisesRegex(ValueError, '节点已变化'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)

    def test_describe_removes_credentials(self):
        schema = self.adapter.describe('ocv_job_create')['input_schema']
        self.assertNotIn('api_key', schema['properties']['body']['properties'])
        for key in ('image_api_key', 'image_api_keys', 'qwen_tts_api_key'):
            self.assertNotIn(key, schema['properties']['body']['properties'])

    def test_tools_are_not_operations_and_errors_work_offline(self):
        from ocv_mcp.server import TOOLS
        self.assertEqual(MCP_TOOL_NAMES, {tool.name for tool in TOOLS})
        with patch.object(self.backend, 'call', side_effect=AssertionError('lookup must be offline')):
            for name in MCP_TOOL_NAMES:
                for invoke in (lambda: self.adapter.describe(name),
                               lambda: self.adapter.read(name, {}),
                               lambda: self.adapter.prepare(name, {}, 'lookup_error_1')):
                    with self.subTest(name=name), self.assertRaises(OperationError) as caught:
                        invoke()
                    self.assertEqual(caught.exception.detail['code'], 'STANDALONE_MCP_TOOL')
                    self.assertEqual(caught.exception.detail['tool'], name)
                    self.assertIn('直接调用', caught.exception.detail['next_action'])
            with self.assertRaises(OperationError) as caught:
                self.adapter.describe('ocv_no_such_operation')
            self.assertEqual(caught.exception.detail['code'], 'UNKNOWN_OPERATION')
            self.assertIn('ocv_operations', caught.exception.detail['next_action'])

    def test_unavailable_operation_has_actionable_error(self):
        self.backend.schema = {'paths': {}}
        with self.assertRaises(OperationError) as caught:
            self.adapter.describe('ocv_bridge_draft_save')
        self.assertEqual(caught.exception.detail['code'], 'OPERATION_UNAVAILABLE')
        self.assertIn('契约', caught.exception.detail['message'])
        self.assertIn('重新连接', caught.exception.detail['next_action'])

    def test_draft_contract_and_prepare_reject_readback_fields_before_plan(self):
        described = self.adapter.describe('ocv_bridge_draft_save')
        schema = described['input_schema']['properties']['body']['properties']['parameters']
        self.assertFalse(schema['additionalProperties'])
        self.assertIn('project_name', schema['properties'])
        self.assertIn('tts_speed', schema['properties'])
        managed = {'dynamic_video': True, 'step_mode': True,
                   'dynamic_auto_advance': False, 'skip_tts': False}
        self.assertEqual(set(schema['x-server-managed-fields']), set(managed))
        base = {'project_name': '草稿测试', 'script': '完整文案'}
        for key, value in managed.items():
            self.assertNotIn(key, schema['properties'])
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, '服务端自动设置.*' + key):
                self.prep('ocv_bridge_draft_save', {'body': {'id': 'b'*32, 'parameters': {**base, key: value}}})
        for parameters in ({**base, **managed}, {**base, 'typo_field': True},
                           {**base, 'tts_speed': 9}, {**base, 'image_resolution': '8k'},
                           {**base, 'script': 'x'*12001}, {**base, 'script': '  '},
                           {'project_name': '没有文案'}):
            with self.subTest(parameters=str(parameters)[:100]), self.assertRaisesRegex(ValueError, '契约'):
                self.prep('ocv_bridge_draft_save', {'body': {'id': 'b'*32, 'parameters': parameters}})
        with self.adapter.state.connect() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM plans').fetchone()[0], 0)
        self.assertFalse(self.backend.calls)

        valid = {**base, 'reference_image_notes': {'ref1': '本次参考'}, 'tts_speed': .9,
                 'image_resolution': '2k', 'visual_style_prompt': None}
        plan = self.prep('ocv_bridge_draft_save', {'body': {'id': 'b'*32, 'parameters': valid}})
        self.assertEqual(plan['status'], 'prepared')
        self.assertFalse(self.backend.calls)
        self.adapter.commit(plan['plan_id'])
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        self.assertEqual(self.backend.calls[0][2]['json']['parameters'], valid)

    def test_open_settings_only_for_the_required_missing_api_rechecks_and_deduplicates(self):
        with patch('ocv_mcp.adapter._settings_frontend_ready', return_value=True), \
                patch('ocv_mcp.adapter.webbrowser.open', return_value=True) as browser:
            for service in ('language', 'images', 'video', 'tts'):
                self.backend.readiness = {'configured': {service: False}, 'cloud_authenticated': False}
                status = self.adapter.status()
                self.assertIs(status['service_readiness']['configured'][service], False)
                self.assertNotIn('setup_hint', status)
                browser.assert_not_called()
                # The user may finish setting up between the connection check and the tool call.
                self.backend.readiness['configured'][service] = True
                self.assertEqual(self.adapter.open_settings(service)['reason'], 'configured')
                self.backend.readiness = {'configured': {service: False}, 'cloud_authenticated': True}
                self.assertEqual(self.adapter.open_settings(service)['reason'], 'cloud_signed_in')
                self.backend.readiness['cloud_authenticated'] = False
                self.assertTrue(self.adapter.open_settings(service)['opened'])
                self.assertEqual(self.adapter.open_settings(service)['reason'], 'already_opened')
                browser.assert_called_once_with('http://127.0.0.1:5173/#ocv-settings=' + service, new=2)
                browser.reset_mock()
        self.assertFalse(self.backend.calls)
        self.assertFalse(self.backend.bookkeeping)

    def test_settings_requires_a_matching_local_ui_and_an_up_to_date_backend(self):
        from ocv_mcp.adapter import _settings_frontend_ready
        import httpx
        markup = (ROOT / 'frontend/index.html').read_bytes()
        with patch('ocv_mcp.adapter.httpx.stream') as get:
            for code, body, expected in ((302, markup, False), (200, b'<html></html>', False), (200, markup, True)):
                get.return_value.__enter__.return_value = httpx.Response(
                    code, headers={'content-type': 'text/html; charset=utf-8'}, content=body)
                self.assertEqual(_settings_frontend_ready(), expected)
                get.assert_called_with('GET', 'http://127.0.0.1:5173/', follow_redirects=False, trust_env=False, timeout=2)
        original = self.backend.call
        def old_backend(method, path, **kwargs):
            if path.endswith('/service-readiness'):
                raise ApiError(404, 'not found')
            return original(method, path, **kwargs)
        with patch.object(self.backend, 'call', side_effect=old_backend), patch('ocv_mcp.adapter.webbrowser.open') as browser:
            status = self.adapter.status()
            self.assertTrue(status['connected'])
            self.assertIsNone(status['service_readiness']['cloud_authenticated'])
            self.assertEqual(self.adapter.open_settings('images')['reason'], 'unknown')
            browser.assert_not_called()

    def test_open_settings_unknown_read_only_and_malformed_fail_closed(self):
        with patch('ocv_mcp.adapter._settings_frontend_ready') as front, \
                patch('ocv_mcp.adapter.webbrowser.open') as browser:
            for payload in (None, {}, {'configured': {'images': False}},
                            {'configured': {'images': 'false', 'api_key': 'secret'}, 'cloud_authenticated': False},
                            {'configured': {'images': False}, 'cloud_authenticated': 0}):
                self.backend.readiness = payload
                self.assertNotIn('secret', str(self.adapter.status()['service_readiness']))
                self.assertEqual(self.adapter.open_settings('images')['reason'], 'unknown')
            self.backend.readiness = {'cloud_authenticated': False, 'configured': {'images': False}}
            self.assertEqual(self.new_adapter(read_only=True).open_settings('images')['reason'], 'read_only')
            for value in ('images#', 'https://example.invalid/', 'images?api_key=anything', '../video'):
                with self.assertRaises(ValueError):
                    self.adapter.open_settings(value)
            front.assert_not_called()
            front.return_value = False
            self.assertEqual(self.adapter.open_settings('images')['reason'], 'ui_unavailable')
            browser.assert_not_called()
            front.return_value = True
            browser.return_value = False
            self.assertEqual(self.adapter.open_settings('images')['reason'], 'browser_unavailable')
            browser.return_value = True
            self.assertTrue(self.adapter.open_settings('images')['opened'])

    def test_old_server_opaque_draft_contract_is_not_approved(self):
        document = copy.deepcopy(self.schema)
        for model in document['components']['schemas'].values():
            if model.get('title') == 'Draft':
                model['properties']['parameters'] = {'type': 'object', 'additionalProperties': True}
        self.backend.schema = document
        with self.assertRaises(OperationError) as caught:
            self.prep('ocv_bridge_draft_save', {'body': {'id': 'b'*32,
                'parameters': {'project_name': '测试', 'script': '文案'}}})
        self.assertEqual(caught.exception.detail['code'], 'OPERATION_UNAVAILABLE')
        self.assertIn('ocv_bridge_draft_save', self.adapter.unavailable)
        self.assertIn('ocv_video_get', self.adapter.bound)
        self.assertFalse(self.backend.calls)

    def test_only_local_origins(self):
        for address in ('http://example.com', 'http://localhost@evil.com', 'http://127.0.0.1/path',
                        'http://localhost?key=x', 'file:///foo', 'http://127.0.0.1#x'):
            with self.subTest(address=address), self.assertRaises(ValueError):
                HttpSession(address)

    def test_prepare_does_not_submit(self):
        plan = self.prep()
        self.assertEqual(plan['status'], 'prepared')
        self.assertFalse(self.backend.calls)

    def test_film_delivery_hint_tracks_opt_out_without_changing_plan_or_sending(self):
        op = 'ocv_agent_production_receipt_save'
        args = {'body': {'external': ['editing', 'export']}}
        first = self.prep(op, args, 'supervise_delivery')
        self.assertIn('delivery', first['supervision_note'])
        self.backend.production_supervision = False
        again = self.prep(op, args, 'supervise_delivery')
        self.assertNotIn('supervision_note', again)
        self.assertEqual(again['plan_id'], first['plan_id'])
        self.assertFalse(again['state_changed_since_prepare'])
        self.assertEqual(self.backend.bookkeeping.count(('GET', '/api/agent/preferences')), 2)
        self.assertFalse(self.backend.calls)

    def test_production_receipt_only_accepts_refs_and_external_stages(self):
        entry = self.adapter.status()['entry_points']['production_receipt']
        self.assertEqual(entry['check'], 'ocv_agent_production_receipts')
        readonly = self.new_adapter(read_only=True)
        self.assertNotIn('save', readonly.status()['entry_points']['production_receipt'])
        args = {'body': {'plan_ids': ['f' * 32], 'external': ['editing', 'export']}}
        plan = self.prep(entry['save'], args)
        self.assertFalse(plan['requires_confirmation'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        with self.assertRaises(ValueError):
            readonly.validate(entry['save'], args)
        for body in ({'completed': True}, {'external': ['not-real']}, {'task_ids': ['../path']}):
            with self.assertRaises(ValueError):
                self.adapter.validate(entry['save'], {'body': body})
        self.adapter.commit(plan['plan_id'])
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        self.assertEqual(self.backend.calls[-1][:2], ('POST', '/api/agent/production-receipts'))

    def test_production_reference_uses_native_reply_even_when_paged(self):
        original = self.backend.call
        def call(method, path, **kwargs):
            if path == '/api/image-studio':
                return {'id': 'b' * 32, 'prompt': 'private' * 3000}
            return original(method, path, **kwargs)
        self.backend.call = call
        plan = self.prep('ocv_image_studio_create', {'body': {'prompt': 'test', 'provider': 'custom',
                                                                'profile_id': 'saved'}})
        self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        until = time.time() + 3
        while self.adapter.active and time.time() < until:
            time.sleep(.01)
        result, = [b[2] for b in self.backend.bookkeeping if b[1].endswith('/result')]
        self.assertEqual(result, dict(status='submitted', message='', result_ref='b' * 32))
        op = self.adapter.bound['ocv_agent_tts_resume'][0]
        self.adapter.outcome(self.backend, op, {'path': {'task_id': 'tts_' + '1' * 16}}, 'entry',
                             'submitted', result={'data': {'task_id': 'tts_' + '2' * 16}})
        self.assertEqual(self.backend.bookkeeping[-1][2]['result_ref'], 'tts_' + '2' * 16)
        self.adapter.bound.pop('ocv_agent_production_receipts')
        self.adapter.outcome(self.backend, op, {}, 'entry', 'submitted', result={'data': {'task_id': 'tts_' + '3' * 16}})
        self.assertNotIn('result_ref', self.backend.bookkeeping[-1][2])

    def test_ai_budget_rejection_blocks_dispatch_and_logs_outcome(self):
        original = self.backend.call
        def call(method, path, **kwargs):
            if method == 'POST' and path == '/api/agent/activity':
                self.backend.bookkeeping.append((method, path, kwargs.get('json')))
                raise ApiError(409, {'code': 'AGENT_BUDGET_EXCEEDED', 'message': '超出用户为本项目设定的 AI 预算'})
            return original(method, path, **kwargs)
        self.backend.call = call
        plan = self.prep('ocv_video_redraw', {'path': {'identity': 'a'*32, 'shot_id': 's1'},
                                              'body': {'revision': 3, 'prompt': 'x'}})
        self.assertEqual(plan['ai_budget']['estimate'], {'image_requests': 1})
        receipt = self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(receipt['status'], 'failed')
        self.assertEqual(receipt['result']['error']['code'], 'AGENT_BUDGET_EXCEEDED')
        self.assertFalse(self.backend.calls)
        self.backend.call = original
        ok = self.prep(request_id='request_999')
        self.adapter.commit(ok['plan_id'], confirmed=True)
        self.completed(ok['plan_id'])
        posts = [b for b in self.backend.bookkeeping if b[0] == 'POST']
        self.assertTrue(any(b[1] == '/api/agent/activity' and b[2]['operation'] == 'ocv_video_export'
                            and b[2]['project'] == 'a'*32 and b[2]['project_kind'] == 'video' for b in posts))
        self.assertTrue(any(b[1].endswith('/result') for b in posts))

    def test_confirmation_required(self):
        plan = self.prep()
        with self.assertRaisesRegex(ValueError, '明确授权'):
            self.adapter.commit(plan['plan_id'])
        self.assertFalse(self.backend.calls)

    def test_generation_permission_disabled(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder/'denied', transport_factory=lambda:self.backend)
        with self.assertRaisesRegex(ValueError, '未获'):
            adapter.prepare('ocv_job_create', {'body': {'script': '测试'}}, 'request_1')

    def test_readonly_permission(self):
        adapter = self.new_adapter(read_only=True)
        with self.assertRaisesRegex(ValueError, '未获'):
            adapter.prepare('ocv_video_images_confirm', {'path': {'identity':'a'*32},'body':{'revision':3}}, 'request_1')

    def test_delete_disabled(self):
        with self.assertRaisesRegex(ValueError, '未获'):
            self.prep('ocv_job_delete', {'path': {'job_id': 'job1'}})

    def test_repeat_prepare_and_commit_are_idempotent(self):
        first = self.prep()
        self.assertEqual(self.prep()['plan_id'], first['plan_id'])
        self.backend.wait = threading.Event()
        self.adapter.commit(first['plan_id'], True)
        self.adapter.commit(first['plan_id'], True)
        self.backend.wait.set()
        result = self.completed(first['plan_id'])
        self.adapter.commit(first['plan_id'], True)
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(result['status'], 'submitted')
        self.assertEqual(result['result']['data']['api_key'], '[REDACTED]')

    def test_parallel_commits_single_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor
        plan = self.prep()
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(self.adapter.commit, plan['plan_id'], True) for _ in range(8)]
            for future in futures:
                future.result()
        self.completed(plan['plan_id'])
        self.assertEqual(len(self.backend.calls), 1)

    def test_changed_request_id_payload_conflicts(self):
        self.prep()
        with self.assertRaisesRegex(ValueError, '另一组参数'):
            self.prep(arguments={'path': {'identity': 'a'*32}, 'body': {'revision': 4}})

    def test_stale_project_rejected_before_dispatch(self):
        plan = self.prep()
        self.backend.revision += 1
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'], True)
        self.assertFalse(self.backend.calls)

    def test_repeated_prepare_preserves_original_guard(self):
        original = self.prep()
        self.backend.revision += 1
        repeated = self.prep()
        self.assertEqual(repeated['plan_id'], original['plan_id'])
        self.assertEqual(repeated['guard'], original['guard'])
        self.assertTrue(repeated['state_changed_since_prepare'])

    def test_authentication_and_plugin_gate(self):
        self.backend.user = None
        with self.assertRaisesRegex(ValueError, '登录'):
            self.adapter.status()
        self.backend.user, self.backend.enabled = 1, False
        with self.assertRaises(ApiError):
            self.adapter.status()

    def test_other_user_cannot_commit_or_read_receipt(self):
        plan = self.prep()
        self.backend.user = 2
        with self.assertRaisesRegex(ValueError, '当前用户'):
            self.adapter.commit(plan['plan_id'], True)
        with self.assertRaises(ValueError):
            self.adapter.receipt(plan['plan_id'])

    def test_restart_recovers_completed_receipt(self):
        plan = self.prep()
        self.adapter.commit(plan['plan_id'], True)
        self.completed(plan['plan_id'])
        other = self.new_adapter()
        self.assertEqual(other.commit(plan['plan_id'], True)['status'], 'submitted')
        self.assertEqual(len(self.backend.calls), 1)

    def test_unknown_never_resubmits(self):
        self.backend.error = TimeoutError('connection interrupted')
        plan = self.prep()
        self.adapter.commit(plan['plan_id'], True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'unknown')
        self.new_adapter().commit(plan['plan_id'], True)
        self.assertEqual(len(self.backend.calls), 1)

    def test_server_5xx_is_ambiguous_not_safe_retry(self):
        self.backend.error = ApiError(500, 'failed after save')
        plan = self.prep()
        self.adapter.commit(plan['plan_id'], True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'unknown')

    def test_native_validation_preserved(self):
        self.backend.error = ApiError(409, '第 05 镜需拆分')
        plan = self.prep()
        self.adapter.commit(plan['plan_id'], True)
        result = self.completed(plan['plan_id'])
        self.assertEqual(result['status'], 'failed')
        self.assertIn('第 05 镜', result['result']['error'])

    def test_unconfirmed_submission_survives_restart(self):
        plan = self.prep()
        owner = self.adapter.authenticate(self.backend)
        self.adapter.state.claim(owner, plan['plan_id'])
        result = self.new_adapter().commit(plan['plan_id'], True)
        self.assertEqual(result['status'], 'submitting')
        self.assertIn('不会自动重发', result['warning'])
        self.assertFalse(self.backend.calls)

    def test_expired_preview(self):
        plan = self.prep()
        with patch('ocv_mcp.adapter.time.time', return_value=time.time()+601), self.assertRaisesRegex(ValueError, '过期'):
            self.adapter.commit(plan['plan_id'], True)

    def test_discard_only_prepared(self):
        plan = self.prep()
        self.assertTrue(self.adapter.discard(plan['plan_id'])['discarded'])
        self.assertEqual(self.adapter.commit(plan['plan_id'], True)['status'], 'discarded')
        self.assertFalse(self.backend.calls)

    def test_write_cannot_use_read(self):
        with self.assertRaisesRegex(ValueError, '写操作'):
            self.adapter.read('ocv_video_export', {'path': {'identity': 'a'*32}, 'body': {'revision': 3}})

    def test_extra_fields_and_path_traversal_rejected(self):
        for args in ({'path': {'job_id': '../other'}}, {'path': {'job_id': '%2fother'}},
                     {'path': {'job_id': 'job1'}, 'unexpected': True}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.adapter.read('ocv_job_get', args)

    def test_required_native_revision_preserved(self):
        with self.assertRaisesRegex(ValueError, 'revision'):
            self.prep(arguments={'path': {'identity': 'a'*32}, 'body': {}})

    def test_subtitle_only_requires_expected_revision(self):
        with self.assertRaisesRegex(ValueError, 'expected_revision'):
            self.prep('ocv_tts_subtitle_only', {'path': {'job_id':'job1'}, 'body':{'updates':{'1':'注释'}}})

    def test_resegment_forces_copy_sync(self):
        with self.assertRaises(ValueError):
            self.prep('ocv_tts_resegment', {'path':{'job_id':'job1'},
                'body':{'start_index':1,'replace_count':1,'parts':[{'text':'新文字'}], 'sync_text':False}})

    def test_upload_requires_explicit_root(self):
        image = self.folder/'test.png'
        image.write_bytes(b'fake')
        with self.assertRaisesRegex(ValueError, '授权'):
            self.prep('ocv_upload', {'local_path':str(image)})

    def test_tela_without_voice_uses_resolved_runtime_and_checks_it_again(self):
        image = self.folder/'frame.png'
        image.write_bytes(b'image')
        self.adapter = self.new_adapter(upload_files=[image])
        args = {'local_path': str(image), 'form': {'backend': 'comfyui', 'profile_id': 'ocv-h3-managed-v1',
                                                   'duration': 5, 'prompt': 'h3'}}
        plan = self.prep('ocv_agent_video_create', args)
        for note in (plan['cost'], plan['ai_budget']['note']):
            self.assertIn('本地 Tela', note)
            self.assertNotIn('ComfyUI', note)
        self.assertIn('不外发', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        original = self.backend.call
        def changed_runtime(method, path, **kwargs):
            response = original(method, path, **kwargs)
            if path == '/api/agent/tools/video/options':
                response['comfyui']['presets'][0]['runtime'] = 'external'
            return response
        self.backend.call = changed_runtime
        with self.assertRaisesRegex(OperationError, 'TELA_UNAVAILABLE'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)
        self.assertFalse(any(row[1] == '/api/agent/activity' for row in self.backend.bookkeeping))

    def test_tela_full_at_prepare_or_commit_does_not_reserve_budget_or_send(self):
        image = self.folder/'frame.png'
        image.write_bytes(b'image')
        self.adapter = self.new_adapter(upload_files=[image])
        args = {'local_path': str(image), 'form': {'backend': 'comfyui', 'profile_id': 'ocv-h3-tela-42',
                                                   'duration': 5, 'prompt': 'h3'}}
        self.backend.tela_queue = {'available_slots': 0}
        with self.assertRaisesRegex(OperationError, 'TELA_QUEUE_FULL.*未提交.*查询已有任务.*付费渠道'):
            self.prep('ocv_agent_video_create', args)
        with self.adapter.state.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM plans').fetchone()[0], 0)
        self.backend.tela_queue = {'available_slots': 2}
        plan = self.prep('ocv_agent_video_create', args)
        self.backend.tela_queue = {'available_slots': 0}
        with self.assertRaisesRegex(OperationError, 'TELA_QUEUE_FULL'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)
        self.assertFalse(any(row[1] == '/api/agent/activity' for row in self.backend.bookkeeping))
        self.backend.tela_queue = {'available_slots': 1}  # changed snapshot, same approved inputs
        self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        self.assertEqual(len(self.backend.calls), 1)

    def test_local_queue_does_not_affect_personal_api_or_external_comfyui_permissions(self):
        image = self.folder/'frame.png'
        image.write_bytes(b'image')
        self.adapter = self.new_adapter(upload_files=[image])
        self.backend.tela_queue = {'available_slots': 0}
        self.backend.h3_access = {'accepted': False, 'needs_confirmation': True}
        for backend, profile, wording, budget in [('api', '', '付费请求', {'paid_video_shots': 1}),
                                                  ('comfyui', 'external', '外部 ComfyUI', {})]:
            form = {'backend': backend, 'profile_id': profile, 'duration': 5, 'prompt': 'wave'}
            plan = self.prep('ocv_agent_video_create', {'local_path': str(image), 'form': form}, 'request_' + backend)
            self.assertIn(wording, plan['cost'])
            self.assertEqual(plan['ai_budget']['estimate'], budget)
            with self.assertRaisesRegex(ValueError, '明确授权'):
                self.adapter.commit(plan['plan_id'])
            self.adapter.commit(plan['plan_id'], confirmed=True)
            self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
            self.assertEqual(self.backend.calls[-1][2]['data']['backend'], backend)
        self.assertEqual(len(self.backend.calls), 2)

    def test_tela_lipsync_guards_both_files_and_only_sends_to_local(self):
        image, voice = self.folder/'face.png', self.folder/'voice.wav'
        image.write_bytes(b'image')
        voice.write_bytes(b'voice')
        op = 'ocv_agent_video_create'
        args = {'local_path': str(image), 'audio_path': str(voice),
                'form': {'backend': 'comfyui', 'profile_id': 'ocv-h3-tela-42', 'prompt': 'h3'}}
        self.adapter = self.new_adapter(upload_files=[image])
        with self.assertRaisesRegex(ValueError, '授权'):
            self.prep(op, args)
        self.adapter = self.new_adapter(upload_files=[image, voice])
        for backend, profile in [('api', 'ocv-h3-tela-42'), ('comfyui', 'external')]:
            with self.assertRaisesRegex(ValueError, '本地 Tela'):
                self.prep(op, {**args, 'form': dict(args['form'], backend=backend, profile_id=profile)})
        plan = self.prep(op, args)
        self.assertIn('原配音', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        voice.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)
        plan = self.prep(op, args, 'request_new')
        self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.completed(plan['plan_id'])['status'], 'submitted')
        method, path, kwargs = self.backend.calls[0]
        self.assertEqual((method, path), ('POST', '/api/agent/tools/video'))
        self.assertEqual(kwargs['files']['reference_audio'][1], b'changed')
        self.assertEqual(kwargs['files']['file'][1], b'image')
        self.assertEqual(kwargs['data'], args['form'])

    def test_tela_requires_human_before_plan_and_again_at_commit(self):
        op = 'ocv_agent_video_create'
        args = {'local_path': str(self.folder / 'image.png'), 'audio_path': str(self.folder / 'audio.wav'),
                'form': {'backend': 'comfyui', 'profile_id': 'ocv-h3-tela-63', 'prompt': 'h3'}}
        self.backend.h3_access = {'accepted': False, 'needs_confirmation': True}
        with self.assertRaises(OperationError) as error:
            self.prep(op, args)
        self.assertEqual(error.exception.detail['code'], 'H3_CONFIRMATION_REQUIRED')
        self.assertIn('AI 助手 → MiniMax H3 使用条件', str(error.exception))
        with self.adapter.state.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM plans').fetchone()[0], 0)
        self.backend.h3_access = {'accepted': True}
        for file in ('image.png', 'audio.wav'):
            (self.folder / file).write_bytes(b'data')
        self.adapter = self.new_adapter(upload_roots=[self.folder])
        plan = self.prep(op, args)
        self.backend.h3_access = {'accepted': False, 'code': 'H3_REGION_BLOCKED', 'message': '当前地区不可用'}
        with self.assertRaisesRegex(OperationError, 'H3_REGION_BLOCKED'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)
        self.assertFalse(any(row[1] == '/api/agent/activity' for row in self.backend.bookkeeping))

    def test_image_route_changes_do_not_reach_billing(self):
        args = {'body': {'prompt': 'test', 'provider': 'custom', 'profile_id': 'saved'}}
        plan = self.prep('ocv_image_studio_create', args)
        self.assertEqual(plan['guard']['image_route']['route_key'], 'first')
        self.assertIn('自己的图像 API', plan['cost'])
        self.assertIn('不知道单价', plan['cost'])
        self.backend.image_route = {'route_key': 'second'}
        with self.assertRaisesRegex(ValueError, '出图渠道'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertFalse(self.backend.calls)

    def test_upload_changed_after_preview(self):
        self.adapter = self.new_adapter(upload_roots=[self.folder])
        image = self.folder/'test.png'
        image.write_bytes(b'old')
        plan = self.prep('ocv_upload', {'local_path':str(image)})
        image.write_bytes(b'new')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'])
        self.assertFalse(self.backend.calls)

    def test_single_attachment_does_not_authorize_its_directory(self):
        image = self.folder/'selected.png'
        other = self.folder/'other.png'
        image.write_bytes(b'selected')
        other.write_bytes(b'other')
        self.adapter = self.new_adapter(upload_files=[image])
        self.assertEqual(self.adapter.upload_file({'local_path':str(image)}), image.resolve())
        with self.assertRaisesRegex(ValueError, '授权'):
            self.adapter.upload_file({'local_path':str(other)})
        plan = self.prep('ocv_upload', {'local_path':str(image)})
        image.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'])

    def test_single_attachment_rejects_directories_and_scripts(self):
        script = self.folder/'secret.py'
        script.write_text('')
        for path in (self.folder, script):
            with self.assertRaises(ValueError):
                self.new_adapter(upload_files=[path])

    def test_single_attachment_does_not_authorize_its_directory(self):
        image = self.folder/'selected.png'
        other = self.folder/'other.png'
        image.write_bytes(b'selected')
        other.write_bytes(b'other')
        self.adapter = self.new_adapter(upload_files=[image])
        self.assertEqual(self.adapter.upload_file({'local_path':str(image)}), image.resolve())
        with self.assertRaisesRegex(ValueError, '授权'):
            self.adapter.upload_file({'local_path':str(other)})
        plan = self.prep('ocv_upload', {'local_path':str(image)})
        image.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'])

    def test_single_attachment_rejects_directories_and_scripts(self):
        script = self.folder/'secret.py'
        script.write_text('')
        for path in (self.folder, script):
            with self.assertRaises(ValueError):
                self.new_adapter(upload_files=[path])

    def test_upload_no_scripts_or_credentials(self):
        self.adapter = self.new_adapter(upload_roots=[self.folder])
        script = self.folder/'test.py'
        script.write_text('')
        with self.assertRaises(ValueError):
            self.prep('ocv_upload', {'local_path':str(script)})
        with self.assertRaisesRegex(ValueError, '凭据'):
            self.prep('ocv_job_create', {'body':{'script':'text','api_key':'secret'}})

    def test_upload_sends_frozen_bytes_and_native_form_revision(self):
        self.adapter = self.new_adapter(upload_roots=[self.folder])
        file = self.folder/'image.png'
        file.write_bytes(b'picture')
        plan = self.prep('ocv_video_image_replace', {'path':{'identity':'a'*32,'shot_id':'s1'},
                            'form':{'revision':3,'prompt':'新版'},'local_path':str(file)})
        self.adapter.commit(plan['plan_id'])
        self.completed(plan['plan_id'])
        _, route, data = self.backend.calls[-1]
        self.assertEqual(route, '/api/video-studio/'+'a'*32+'/images/s1/upload')
        self.assertEqual(data['files']['file'][1], b'picture')
        self.assertEqual(data['data']['revision'], '3')

    def test_narration_edit_semantics_are_preserved(self):
        cases = [
            ('ocv_tts_regenerate', {'indices':[1], 'tts_text_overrides':{'1':'读音修正'}}),
            ('ocv_tts_subtitle_only', {'updates':{'1':'仅显示（注释）'},'expected_revision':3}),
            ('ocv_tts_rebuild', {'pauses':{'1':.6}, 'expected_revision':3}),
            ('ocv_tts_resegment', {'start_index':1,'replace_count':1,'parts':[{'text':'新文案'}],'sync_text':True}),
        ]
        for i, (op, body) in enumerate(cases):
            plan = self.prep(op, {'path':{'job_id':'job1'},'body':body}, 'narration_'+str(i))
            self.adapter.commit(plan['plan_id'], True)
            self.completed(plan['plan_id'])
            self.assertEqual(self.backend.calls[-1][2]['json'], body)
        self.assertNotIn('subtitle_text_overrides', self.backend.calls[0][2]['json'])
        self.assertTrue(self.backend.calls[2][1].endswith('/rebuild-audio'))

    def test_dynamic_split_and_illustrated_render_passthrough(self):
        for op, args in [
            ('ocv_video_auto_split', {'path':{'identity':'a'*32,'shot_id':'s1'},
                                     'body':{'revision':3,'include_neighbors':True}}),
            ('ocv_visual_render', {'path':{'job_id':'job1'},'body':{'mode':'both','bgm_enabled':False}}),
        ]:
            plan=self.prep(op,args,op+'_request')
            self.adapter.commit(plan['plan_id'],True)
            self.assertEqual(self.completed(plan['plan_id'])['status'],'submitted')
            self.assertEqual(self.backend.calls[-1][2]['json'],args['body'])

    def test_extract_layers_prepare_no_cloud_or_generation_grant(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder / 'cutouts',
                          transport_factory=lambda: self.backend, allow_generation=False)
        op = 'ocv_video_layer_pack_create'
        args = {'path': {'identity': 'a'*32, 'shot_id': 'shot_19'}, 'body': {
            'source_sha256': 'd'*64, 'canvas': [960, 540],
            'elements': [{'name': '标本', 'shape': 'ellipse', 'box': [30, 40, 200, 210]}],
            'cleanup': [{'shape': 'rect', 'box': [5, 100, 22, 107]}]}}
        self.assertTrue(adapter.describe(op)['enabled'])
        plan = adapter.prepare(op, args, 'cutout_only_19')
        self.assertFalse(plan['requires_confirmation'])
        self.assertIn('不上传', plan['cost'])
        self.assertFalse(self.backend.calls)
        adapter.commit(plan['plan_id'])
        self.assertEqual(self.completed(plan['plan_id'], adapter)['status'], 'submitted')
        self.assertEqual(self.backend.calls, [('POST', '/api/video-studio/'+'a'*32+'/shots/shot_19/layer-packs',
                                              {'params': {}, 'json': args['body']})])
        media = adapter.operations('video_layer_pack_')['items']
        self.assertTrue(any(i['name'] == 'ocv_video_layer_pack_file' and i['transfer'] == 'download'
                            and i['access'] == 'read' for i in media))
        def serve_layer(method, path, folder, **kwargs):
            asset_id = path.rsplit('/', 1)[1]
            self.assertEqual((method, path), ('GET', '/api/video-studio/'+'a'*32+'/layer-packs/'+'c'*32+'/'+asset_id))
            file = folder / (asset_id + '.png')
            file.write_bytes(b'test PNG payload')
            return file, 'image/png'
        with patch.object(self.backend, 'download', serve_layer, create=True):
            for asset_id in ('plate', 'layer_01'):
                result = adapter.read('ocv_video_layer_pack_file', {'path': {
                    'identity':'a'*32, 'pack_id':'c'*32, 'asset_id':asset_id}})['asset']
                self.assertNotEqual(result['asset_id'], asset_id)
                self.assertEqual(adapter.asset(result['asset_id'])[0].name, asset_id + '.png')

    def test_vibe_preview_requires_render_grant_and_stays_on_local_shot(self):
        op = 'ocv_video_vibe_preview_create'
        path = {'identity': 'a'*32, 'shot_id': 's1'}
        body = {'source_sha256': 'd'*64, 'pack_id': 'c'*32,
                'plan': {'sequence': [{'asset_id': 'layer_01', 'cue': 'scene_001'}]}}
        args = {'path': path, 'body': body}
        adapter = Adapter('http://127.0.0.1:8010', self.folder/'vibe', allow_generation=False,
                          transport_factory=lambda: self.backend)
        with self.assertRaisesRegex(ValueError, '授权'):
            adapter.prepare(op, args, 'no_render_grant')
        with self.assertRaisesRegex(ValueError, '契约'):
            self.prep(op, {'path': path, 'body': {**body, 'shell': 'arbitrary'}}, 'no_shell_allowed')
        prep = self.prep(op, args, 'single_shot_vibe')
        self.assertTrue(prep['requires_confirmation'])
        self.assertIn('不调用计费模型', prep['cost'])
        with self.assertRaisesRegex(ValueError, '明确授权'):
            self.adapter.commit(prep['plan_id'])
        self.assertFalse(self.backend.calls)
        self.adapter.commit(prep['plan_id'], confirmed=True)
        self.assertEqual(self.completed(prep['plan_id'])['status'], 'submitted')
        self.assertEqual(self.backend.calls, [('POST', '/api/video-studio/'+'a'*32+'/shots/s1/vibe-previews',
                                               {'params': {}, 'json': body})])

    def test_vibe_design_modes_have_distinct_cost_and_explicit_formal_consent(self):
        path = {'identity':'a'*32,'shot_id':'s1'}
        def design(body, key):
            return self.prep('ocv_video_vibe_design',{'path':path,'body':body}, key)
        self.assertIn('不外发', design({},'local_budget')['cost'])
        with self.assertRaisesRegex(ValueError, '同意'):
            design({'engine':'model'}, 'vision_without_consent')
        for mode, phrase in [('layout','不发送图片'),('vision','缩略图')]:
            preview = design({'engine':'model','confirm_model':True,'model_input':mode}, 'vibe_'+mode)
            self.assertIn(phrase,preview['cost'])
        for action in ['adopt','undo']:
            pending=self.prep('ocv_video_vibe_'+action,{'path':path,'body':{'revision':3,'preview_id':'a'*32}},'vibe_'+action)
            self.assertTrue(pending['requires_confirmation'])
            self.assertIn('不调用计费模型',pending['cost'])
            with self.assertRaisesRegex(ValueError,'明确授权'):
                self.adapter.commit(pending['plan_id'])
        self.assertFalse(self.backend.calls)

    def test_vibe_reservation_is_confirmed_nonbilled_formal_edit(self):
        op='ocv_video_vibe_intent'
        path={'identity':'a'*32,'shot_id':'some-shot'}
        # An edit grant is enough; this must not require a generation grant nor
        # accidentally turn setting the intent into a render/adoption/paid call.
        adapter=Adapter('http://127.0.0.1:8010', self.folder/'vibe-intent-no-generation',
                        transport_factory=lambda:self.backend, allow_generation=False)
        for index,enabled in enumerate((True,False)):
            args={'path':path,'body':{'revision':3,'enabled':enabled}}
            plan=adapter.prepare(op,args,'vibe_intent_'+str(index))
            self.assertTrue(plan['requires_confirmation'])
            self.assertIn('不调用计费模型',plan['cost'])
            with self.assertRaisesRegex(ValueError,'明确授权'):adapter.commit(plan['plan_id'])
            self.assertEqual(len(self.backend.calls),index)
            adapter.commit(plan['plan_id'],confirmed=True)
            self.assertEqual(self.completed(plan['plan_id'],adapter)['status'],'submitted')
            self.assertEqual(self.backend.calls[-1],('POST','/api/video-studio/'+'a'*32+'/shots/some-shot/vibe-intent',{'params':{},'json':args['body']}))
        readonly=self.new_adapter(read_only=True)
        with self.assertRaisesRegex(ValueError,'授权'):readonly.prepare(op,args,'vibe_intent_readonly')
        self.assertEqual(len(self.backend.calls),2)

    def test_vibe_preview_latest_and_all_review_assets_are_read_only(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder/'read-vibe', read_only=True,
                          transport_factory=lambda: self.backend)
        project_path = '/api/video-studio/'+'a'*32
        items = {i['name']:i for i in adapter.operations('video_vibe_preview_')['items']}
        self.assertFalse(items['ocv_video_vibe_preview_create']['enabled'])
        self.assertEqual(items['ocv_video_vibe_preview_file']['transfer'], 'download')
        adapter.read('ocv_video_vibe_preview_latest', {'path': {'identity': 'a'*32, 'shot_id': 's1'}})
        self.assertEqual(self.backend.calls[-1][:2], ('GET', project_path+'/shots/s1/vibe-preview/latest'))
        seen = []
        def serve_clip(method, url, folder, **kwargs):
            seen.append((method, url))
            proof = url.endswith('/proof')
            file = folder/(url.rsplit('/',1)[1]+('.jpg' if proof else '.mp4'))
            file.write_bytes(b'fake media')
            return file,'image/jpeg' if proof else 'video/mp4'
        with patch.object(self.backend, 'download', serve_clip, create=True):
            for kind in ('preview','silent','proof'):
                receipt = adapter.read('ocv_video_vibe_preview_file', {'path': {
                    'identity':'a'*32, 'preview_id':'e'*32, 'asset_id':kind}})
                self.assertEqual(adapter.asset(receipt['asset']['asset_id'])[0].name, kind+('.jpg' if kind=='proof' else '.mp4'))
        self.assertEqual(seen,[('GET',project_path+'/vibe-previews/'+'e'*32+'/'+kind) for kind in ('preview','silent','proof')])

    def test_vibe_cloud_start_requires_explicit_upload_budget_and_generation_consent(self):
        op = 'ocv_video_vibe_cloud_create'
        path = {'identity': 'a'*32, 'shot_id': 's1'}
        body = {'confirm_cloud': True, 'instruction': '按最终字幕逐项呈现',
                'pace': 'normal', 'max_image_requests': 0}
        for bad in ({}, {'confirm_cloud': True}, {**body, 'confirm_cloud': False},
                    {**body, 'confirm_cloud': 1}, {**body, 'max_image_requests': None},
                    {**body, 'max_image_requests': 13}, {**body, 'max_image_requests': 4},
                    {**body, 'max_image_requests': True}, {**body, 'pace': 'instant'},
                    {**body, 'api_key': 'forbidden'}, {**body, 'auto_adopt': True}):
            with self.subTest(body=bad), self.assertRaises(ValueError):
                self.prep(op, {'path': path, 'body': bad}, 'invalid_cloud_request')
        args = {'path': path, 'body': body}
        no_generation = Adapter('http://127.0.0.1:8010', self.folder/'cloud-no-gen',
                                transport_factory=lambda: self.backend, allow_generation=False)
        with self.assertRaisesRegex(ValueError, '授权'):
            no_generation.prepare(op, args, 'cloud_without_generation')
        pending = self.prep(op, args, 'cloud_single_shot')
        self.assertTrue(pending['requires_confirmation'])
        for phrase in ('独立 Vibe API', '最终字幕时间戳', '图像请求上限为 0', '不自动抠图', '最多两轮修正', '不自动采用'):
            self.assertIn(phrase, pending['cost'])
        with self.assertRaisesRegex(ValueError, '明确授权'):
            self.adapter.commit(pending['plan_id'])
        self.assertFalse(self.backend.calls)
        self.adapter.commit(pending['plan_id'], confirmed=True)
        self.assertEqual(self.completed(pending['plan_id'])['status'], 'submitted')
        # Re-reading or repeating this receipt is not authorization for another
        # paid job, nor for automatic adoption of the resulting preview.
        self.adapter.commit(pending['plan_id'], confirmed=True)
        self.assertEqual(self.backend.calls, [('POST', '/api/video-studio/'+'a'*32+'/shots/s1/vibe-cloud-jobs',
                                               {'params': {}, 'json': {**body, 'template_mode': 'shotcraft'}})])

    def test_vibe_cloud_new_adapter_does_not_offer_zero_budget_to_old_server(self):
        schema=copy.deepcopy(self.schema)
        budget=schema['components']['schemas']['CloudRequest']['properties']['max_image_requests']
        for variant in budget.get('anyOf',[budget]):
            if variant.get('type')=='integer':variant['minimum']=1
        bound,unavailable=bind(schema)
        self.assertIn('ocv_video_vibe_cloud_create',unavailable)
        self.assertNotIn('ocv_video_vibe_cloud_create',bound)

    def test_vibe_cloud_readiness_and_job_polling_are_read_only_and_secret_free(self):
        adapter = self.new_adapter(read_only=True)
        original = self.backend.call
        def call(method, path, **kwargs):
            result = original(method, path, **kwargs)
            if path == '/api/vibe-model':
                result = {'base_url': 'https://example.invalid', 'model': 'multimodal-test',
                          'configured': True, 'max_image_requests': 4, 'source': 'vibe_dedicated',
                          'generation_policy':'source_style_code_only','image_generation_enabled':False,'effective_max_image_requests':0,
                          'api_key': 'must-not-return', 'private_configuration': 'not-public'}
            return result
        self.backend.call = call
        config = adapter.read('ocv_vibe_model', {})['data']
        self.assertTrue(config['configured'])
        self.assertEqual(config['max_image_requests'], 4)
        self.assertEqual(config['effective_max_image_requests'], 0)
        self.assertFalse(config['image_generation_enabled'])
        self.assertNotIn('api_key', config)
        self.assertNotIn('private_configuration', config)
        adapter.read('ocv_video_vibe_cloud_latest', {'path': {'identity': 'a'*32, 'shot_id': 's1'}})
        self.assertEqual(self.backend.calls[-1][:2], ('GET', '/api/video-studio/'+'a'*32+'/shots/s1/vibe-cloud-job/latest'))
        entries = {entry['name']: entry for entry in adapter.operations('video_vibe_cloud_')['items']}
        self.assertTrue(entries['ocv_video_vibe_cloud_latest']['enabled'])
        self.assertFalse(entries['ocv_video_vibe_cloud_create']['enabled'])
        self.assertFalse(entries['ocv_video_vibe_cloud_stop']['enabled'])
        self.assertEqual([op.method for op in OPERATIONS if op.path.startswith('/api/vibe-model')], ['GET'])

    def test_vibe_cloud_stop_targets_exact_task_despite_project_progress(self):
        adapter = Adapter('http://127.0.0.1:8010', self.folder/'cloud-stop-no-gen',
                          transport_factory=lambda: self.backend, allow_generation=False)
        op = 'ocv_video_vibe_cloud_stop'
        args = {'path': {'identity': 'a'*32, 'shot_id': 's1', 'task_id': 'b'*32}}
        pending = adapter.prepare(op, args, 'stop_exact_cloud_job')
        self.assertFalse(pending['requires_confirmation'])
        self.assertIn('可能仍运行或计费', pending['cost'])
        self.backend.revision += 1
        adapter.commit(pending['plan_id'])
        self.assertEqual(self.completed(pending['plan_id'], adapter)['status'], 'submitted')
        self.assertEqual(self.backend.calls, [('POST', '/api/video-studio/'+'a'*32+'/shots/s1/vibe-cloud-jobs/'+'b'*32+'/stop',
                                               {'params': {}})])
        with self.assertRaisesRegex(ValueError, '授权'):
            self.new_adapter(read_only=True).prepare(op, args, 'readonly_cannot_stop')

    def test_layer_cloud_operations_require_separate_upload_and_generation_consent(self):
        common = {'project_id': 'a'*32, 'pack_id': 'c'*32, 'method': 'apizn'}
        no_gen = Adapter('http://127.0.0.1:8010', self.folder / 'nogeneration',
                         transport_factory=lambda: self.backend, allow_generation=False)
        for op, body, flag in [
            ('ocv_image_studio_layer_matte', dict(common, asset_id='layer_01', subject='保留主体'), 'confirm_reference_upload'),
            ('ocv_image_studio_layer_plate_refine', dict(common), 'confirm_plate_upload'),
        ]:
            with self.subTest(op=op):
                legacy = {k: v for k, v in body.items() if k != 'method'}
                for invalid in (body, {**body, flag: False}, {**legacy, flag: True}):
                    with self.assertRaisesRegex(ValueError, '契约'):
                        self.prep(op, {'body': invalid}, op + '_no_consent')
                args = {'body': {**body, flag: True}}
                with self.assertRaisesRegex(ValueError, '授权'):
                    no_gen.prepare(op, args, op + '_blocked')
                plan = self.prep(op, args, op + '_ok')
                self.assertTrue(plan['requires_confirmation'])
                with self.assertRaisesRegex(ValueError, '明确授权'):
                    self.adapter.commit(plan['plan_id'])
        self.assertFalse(self.backend.calls)

    def test_asset_scope_and_path_guard(self):
        owner=self.adapter.authenticate(self.backend)
        folder=self.adapter.state.folder/'assets'/owner
        folder.mkdir(parents=True)
        path=folder/'image.png'
        path.write_bytes(b'image')
        receipt=self.adapter.state.add_asset(owner,path,'image/png')
        self.assertEqual(self.adapter.asset(receipt['asset_id'])[0],path)
        self.backend.user=2
        with self.assertRaises(ValueError):
            self.adapter.asset(receipt['asset_id'])
        self.backend.user=1
        outside=self.folder/'other.png'
        outside.write_bytes(b'private')
        corrupt=self.adapter.state.add_asset(owner,outside,'image/png')
        with self.assertRaises(ValueError):
            self.adapter.asset(corrupt['asset_id'])

    def test_oversized_item_can_be_read_by_field(self):
        owner=self.adapter.authenticate(self.backend)
        packed=self.adapter.compact(owner, {'shots':[{'id':'s1','prompt':'x'*20000}]})
        page=self.adapter.result(packed['result_id'],'/shots')
        self.assertEqual(page['oversized_item_pointer'],'/shots/0')
        part=self.adapter.result(packed['result_id'],'/shots/0/prompt')
        self.assertEqual(len(part['text']),18000)

    def test_music_paging_preserves_quiet_beats_and_the_entire_energy_curve(self):
        self.adapter.status()
        raw = {'events': [{'time_s': i / 5, 'strength': (i % 11) / 10} for i in range(800)],
               'energy_dbfs': [-i / 10 for i in range(320)], 'energy_step_s': .5}
        packed = self.adapter.compact(self.adapter.authenticate(self.backend), raw)
        for field in ('events', 'energy_dbfs'):
            rows, offset = [], 0
            while offset is not None:
                page = self.adapter.result(packed['result_id'], '/' + field, offset, 50)
                rows.extend(page['items'])
                offset = page['next_offset']
            self.assertEqual(rows, raw[field])

    def test_realita_large_history_keeps_setup_and_last_selection(self):
        self.adapter.status()
        owner = self.adapter.authenticate(self.backend)
        rows = [{'id': str(i), 'name': 'x' * 1000} for i in range(40)]
        for field, settings in (
            ('jobs', dict(max_continuous_ms=154625, ready=True, prompt_presets={'wide': '全身'},
                          sizes=[{'id': 'portrait_hd'}], gpu={'available': True})),
            ('assets', dict(last={'image_id': '1', 'audio_id': '2'}, directory='workspace/input/realita/1')),
        ):
            result = self.adapter.compact(owner, {field: rows, **settings})
            summary = result['summary']
            self.assertNotIn(field, summary)
            self.assertEqual({k: summary[k] for k in settings}, settings)
            page = self.adapter.result(result['result_id'], summary[field + '_pointer'], 10, 1)
            self.assertEqual(page['items'][0]['id'], '10')

    def test_large_results_paged_and_user_scoped(self):
        self.adapter.status()
        owner = self.adapter.authenticate(self.backend)
        result = self.adapter.compact(owner, {'shots':[{'id':str(i),'text':'x'*1000} for i in range(40)]})
        page = self.adapter.result(result['result_id'], '/shots', 10, 3)
        self.assertEqual(len(page['items']), 3)
        self.assertEqual(page['items'][0]['id'], '10')
        self.backend.user=2
        with self.assertRaises(ValueError):
            self.adapter.result(result['result_id'])

    def test_secret_redaction_keeps_concurrency_tokens(self):
        result = clean({'api_key':'secret', 'timeline_token':'revision-hash',
                        'confirmation_token':'confirm-hash', 'nested':{'password':'secret'},
                        'logs':['Authorization=Bearer abc.def', 'sk-abcdefghijklmnop']})
        self.assertEqual(result['timeline_token'], 'revision-hash')
        self.assertEqual(result['confirmation_token'], 'confirm-hash')
        self.assertNotIn('abc.def', json.dumps(result))
        self.assertNotIn('secret', json.dumps(result))

    def test_prefixed_provider_credentials_are_blocked_and_redacted(self):
        for key in ('image_api_key', 'image_api_keys', 'qwen_tts_api_key', 'provider_access_token'):
            with self.subTest(key=key):
                self.assertEqual(clean({key: 'private-value'})[key], '[REDACTED]')
                with self.assertRaisesRegex(ValueError, '凭据'):
                    self.prep('ocv_job_create', {'body': {'script': '文本', key: 'private-value'}})

    def test_illustrated_and_dynamic_operations_share_native_routes(self):
        self.adapter.read('ocv_tts_get', {'path':{'job_id':'job1'}})
        self.adapter.read('ocv_visual_get', {'path':{'job_id':'job1'}})
        self.adapter.read('ocv_video_get', {'path':{'identity':'a'*32}})
        self.assertEqual([c[1] for c in self.backend.calls],
                         ['/api/jobs/job1/tts-editor','/api/jobs/job1/visual-editor','/api/video-studio/'+'a'*32])


class StdioProtocolTests(unittest.TestCase):
    def test_official_sdk_roundtrip_with_fake_ocv(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        schema = application_schema()
        backend = FakeBackend(schema)
        sheet_bytes = subprocess.check_output([str(ROOT / 'runtime/python/python.exe'), '-c',
            "import sys; from PIL import Image; Image.new('RGB', (32, 18)).save(sys.stdout.buffer, 'JPEG')"])

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_GET(self):
                if self.path != '/api/agent/tools/seams/sheets/' + 'f' * 32 + '.jpg':
                    return self.respond('GET')
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(sheet_bytes)))
                self.end_headers()
                self.wfile.write(sheet_bytes)
            def do_POST(self): self.respond('POST')
            def respond(self, method):
                size = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(size)) if size else None
                data = json.dumps(backend.call(method, self.path, json=payload)).encode()
                self.send_response(200)
                self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        http = ThreadingHTTPServer(('127.0.0.1',0), Handler)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                async def run():
                    params = StdioServerParameters(command=sys.executable, args=[
                        str(ROOT/'plugins/codex_bridge/mcp_server.py'), '--base-url',
                        f'http://127.0.0.1:{http.server_port}', '--state-dir', temp, '--allow-generation'])
                    async with stdio_client(params) as (reader, writer):
                        async with ClientSession(reader,writer) as session:
                            initialized = await session.initialize()
                            self.assertIn('ocv_guide', initialized.instructions)
                            self.assertIn('对口型', initialized.instructions)
                            self.assertIn('连通不等于制作', initialized.instructions)
                            self.assertRegex(initialized.instructions, r'(?:无需|不必|不用|不需要|不建).{0,8}项目')
                            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                            self.assertEqual(set(tools), MCP_TOOL_NAMES)
                            self.assertFalse(tools['ocv_open_settings'].annotations.readOnlyHint)
                            # Some clients surface only tools/list before the first call.
                            entry = ' '.join(tools[name].description for name in ('ocv_guide', 'ocv_operations'))
                            for capability in ('配音', '出图', '图生视频', '对口型'):
                                self.assertIn(capability, entry)
                            self.assertIn('creation', tools['ocv_guide'].inputSchema['properties']['topic']['enum'])
                            with patch.object(backend, 'call', side_effect=AssertionError('guide must be offline')):
                                doc = await session.call_tool('ocv_guide', {})
                                self.assertFalse(doc.isError)
                                self.assertEqual(doc.structuredContent['topic'], 'start')
                                self.assertEqual(doc.content[0].text, read_guide('start')['content'])
                                self.assertIn('creation', doc.content[0].text)
                                resources = {str(r.uri) for r in (await session.list_resources()).resources}
                                for topic in (*TOPICS, 'all'):
                                    result = await session.call_tool('ocv_guide', {'topic': topic})
                                    self.assertFalse(result.isError)
                                    self.assertEqual(len(result.content), 1)
                                    self.assertEqual(result.content[0].type, 'text')
                                    self.assertEqual(result.content[0].text, read_guide(topic)['content'])
                                    if topic in ('start', 'creation'):
                                        uri = f'ocv://guide/{topic}'
                                        self.assertIn(uri, resources)
                                        resource = await session.read_resource(uri)
                                        self.assertEqual(resource.contents[0].text, result.content[0].text)
                                    self.assertEqual(result.structuredContent['topic'], topic)
                                    self.assertEqual(result.structuredContent['content_location'], 'content[0].text')
                                    self.assertEqual([row['topic'] for row in result.structuredContent['topics']], list(TOPICS))
                                    self.assertNotIn('content', result.structuredContent)
                                    self.assertNotIn(result.content[0].text, json.dumps(result.structuredContent, ensure_ascii=False))
                                    self.assertLess(len(json.dumps(result.structuredContent, ensure_ascii=False)), 1800)
                                legacy = await session.read_resource('ocv://guide/workflow')
                                self.assertEqual(legacy.contents[0].text, read_guide('all')['content'])
                                invalid = await session.call_tool('ocv_guide', {'topic': '../cookies.txt'})
                                self.assertTrue(invalid.isError)
                            self.assertIn('ocv_upload_preflight', tools)
                            for name, code in [('ocv_upload_preflight', 'STANDALONE_MCP_TOOL'),
                                               ('ocv_no_such_operation', 'UNKNOWN_OPERATION')]:
                                error = await session.call_tool('ocv_describe', {'operation': name})
                                self.assertTrue(error.isError)
                                self.assertEqual(error.structuredContent['error']['code'], code)
                                self.assertIn(name, error.content[0].text)
                                self.assertIn('请', error.structuredContent['error']['next_action'])
                            denied = await session.call_tool('ocv_upload_preflight',
                                {'local_path': str(Path(temp) / 'missing.wav')})
                            self.assertFalse(denied.isError)
                            self.assertFalse(denied.structuredContent['allowed'])
                            self.assertFalse(denied.structuredContent['upload_started'])
                            draft = await session.call_tool('ocv_describe', {'operation': 'ocv_bridge_draft_save'})
                            params_schema = draft.structuredContent['input_schema']['properties']['body']['properties']['parameters']
                            self.assertFalse(params_schema['additionalProperties'])
                            rejected = await session.call_tool('ocv_prepare', {'operation': 'ocv_bridge_draft_save',
                                'arguments': {'body': {'id': 'b'*32, 'parameters': {'project_name': '测试',
                                    'script': '文案', 'dynamic_video': True}}}, 'request_id': 'stdio_bad_draft'})
                            self.assertTrue(rejected.isError)
                            self.assertIn('服务端自动设置', rejected.content[0].text)
                            self.assertFalse(backend.calls)
                            connection = await session.call_tool('ocv_connection',{})
                            self.assertFalse(connection.isError)
                            self.assertTrue(connection.structuredContent['connected'])
                            self.assertIn('仅验证本次连接', connection.structuredContent['entry_note'])
                            for key, check in (('voice', 'ocv_agent_tts_voices'), ('video', 'ocv_agent_video_options')):
                                self.assertEqual(connection.structuredContent['entry_points'][key]['check'], check)
                            self.assertEqual(connection.structuredContent['ai_guide']['tool'], 'ocv_guide')
                            self.assertTrue(connection.structuredContent['service_readiness']['configured']['images'])
                            seam = await session.call_tool('ocv_read', {'operation': 'ocv_agent_seam_check',
                                'arguments': {'body': {'video_id': 'clip.mp4', 'cuts_s': [2.5]}}})
                            self.assertFalse(seam.isError, seam.content)
                            self.assertEqual(len(seam.content), 1)
                            self.assertEqual(json.loads(seam.content[0].text), seam.structuredContent)
                            self.assertIn('疑似单帧闪黑', seam.content[0].text)
                            visual = await session.call_tool('ocv_read', {'operation': 'ocv_agent_seam_check',
                                'arguments': {'body': {'video_id': 'clip.mp4', 'cuts_s': [2.5], 'sheet': True}}})
                            sheet = visual.structuredContent['data']['sheet']
                            fetched = await session.call_tool('ocv_read', {'operation': 'ocv_agent_seam_sheet',
                                'arguments': {'path': {'name': sheet}}})
                            preview = await session.call_tool('ocv_preview_asset',
                                {'asset_id': fetched.structuredContent['asset']['asset_id']})
                            self.assertEqual(preview.content[0].mimeType, 'image/jpeg')
                            self.assertEqual(base64.b64decode(preview.content[0].data), sheet_bytes)
                            skipped = await session.call_tool('ocv_open_settings', {'service': 'images'})
                            self.assertEqual(skipped.structuredContent['reason'], 'configured')
                            invalid = await session.call_tool('ocv_open_settings', {'service': 'images', 'url': 'https://example.invalid'})
                            self.assertTrue(invalid.isError)
                            self.assertFalse((await session.read_resource('ocv://guide/workflow')).contents == [])
                            described=await session.call_tool('ocv_describe',{'operation':'ocv_video_export'})
                            self.assertIn('input_schema',described.structuredContent)
                            plan = await session.call_tool('ocv_prepare',{'operation':'ocv_video_export',
                                'arguments':{'path':{'identity':'a'*32},'body':{'revision':3}},'request_id':'stdio_test_1'})
                            ident = plan.structuredContent['plan_id']
                            await session.call_tool('ocv_commit',{'plan_id':ident,'confirmed':True})
                            for _ in range(100):
                                r=await session.call_tool('ocv_receipt',{'plan_id':ident})
                                if r.structuredContent['status'] != 'submitting': break
                                await asyncio.sleep(.02)
                            self.assertEqual(r.structuredContent['status'],'submitted')
                            await session.call_tool('ocv_commit',{'plan_id':ident,'confirmed':True})
                            self.assertEqual(len(backend.calls),1)
                asyncio.run(run())
        finally:
            http.shutdown()
            http.server_close()


class HttpBoundaryTests(unittest.TestCase):
    def client(self, response):
        import httpx
        client=HttpSession('http://127.0.0.1:8010')
        client.client.close()
        client.client=httpx.Client(base_url=client.base_url, follow_redirects=False,
                                  transport=httpx.MockTransport(lambda request: response))
        self.addCleanup(client.close)
        return client

    def test_redirect_not_followed(self):
        import httpx
        client=self.client(httpx.Response(302,headers={'Location':'https://attacker.invalid'},json={'detail':'redirect'}))
        with self.assertRaises(ApiError) as caught:
            client.call('GET','/api/jobs')
        self.assertEqual(caught.exception.status,302)

    def test_media_download_and_json_preview(self):
        import httpx
        with tempfile.TemporaryDirectory() as temp:
            client=self.client(httpx.Response(200,headers={'content-type':'image/png'},content=b'image'))
            file,mime=client.download('GET','/api/media',Path(temp))
            self.assertEqual(file.read_bytes(),b'image')
            self.assertEqual(mime,'image/png')
            client=self.client(httpx.Response(200,json={'preview':'base64-data'}))
            file,payload=client.download('POST','/api/preview',Path(temp),json={})
            self.assertIsNone(file)
            self.assertEqual(payload['preview'],'base64-data')

    def test_download_limit_removes_incomplete_file(self):
        import httpx
        client=self.client(httpx.Response(200,headers={'content-type':'video/mp4'},content=b'123456'))
        with tempfile.TemporaryDirectory() as temp, patch('ocv_mcp.adapter.MAX_BYTES',3):
            with self.assertRaises(ValueError):
                client.download('GET','/api/video',Path(temp))
            self.assertEqual(list(Path(temp).iterdir()),[])


if __name__ == '__main__':
    unittest.main()
