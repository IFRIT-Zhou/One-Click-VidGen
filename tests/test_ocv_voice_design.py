"""MCP contracts and recovery for one voice-design confirmation; no live OCV."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import unittest

from test_ocv_mcp import Adapter, FakeBackend, application_schema


BASE = '/api/agent/tools/voice-design'
CREATE = 'ocv_agent_voice_design_create'
ARGS = {'body': {'name': '候选 A', 'voice_prompt': '温暖沉稳的成年男声',
                 'preview_text': '清晨的阳光照进了屋子，桌上摆着一杯刚泡好的茶。'}}


class Backend(FakeBackend):
    binding = 'opaque'
    lost = False
    native_status = 'completed'

    def call(self, method, path, **kwargs):
        if path == BASE + '/preflight':
            assert kwargs['json'] == ARGS['body']
            return {'binding': self.binding}
        if path == BASE:
            self.calls.append((method, path, kwargs))
            if self.lost:
                raise TimeoutError('lost')
            task = 'vd_' + kwargs['headers']['X-OCV-Plan-Id'][:16]
            return {'task_id': task, 'voice_ref': 'designed:' + task, 'status': self.native_status,
                    'review_status': 'DEPLOYING', 'preview_available': True, 'result': {'duration': 5}}
        if path == '/api/agent/tools/video/assets/list':
            task = kwargs['params']['ids']
            return {'items': [{'task_id': task, 'status': 'completed', 'result': {'file': str(self.file)}}]}
        return super().call(method, path, **kwargs)


class VoiceDesignBridge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = application_schema()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.backend = Backend(self.schema)
        self.adapter = self.reopen()

    def reopen(self, **kw):
        adapter = Adapter('http://127.0.0.1:8010', self.folder / 'state', transport_factory=lambda: self.backend,
                          allow_generation=True, **kw)
        adapter.work_root = self.folder / 'agent_work'
        return adapter

    def finish(self, ident):
        limit = time.monotonic() + 5
        while time.monotonic() < limit:
            receipt = self.adapter.receipt(ident)
            if receipt['status'] != 'submitting' and not receipt['adapter_request_running']:
                return receipt
            time.sleep(.01)
        self.fail('submit did not finish')

    def test_discovery_permissions_and_account_guard(self):
        entries = self.adapter.status()['entry_points']['voice_design']
        self.assertEqual(self.adapter.operations('agent_voice_design_')['total'], 6)
        self.assertEqual(entries['check'], 'ocv_agent_voice_design_options')
        self.assertEqual(entries['create'], CREATE)
        self.assertFalse(self.reopen(read_only=True).status()['entry_points']['voice_design']['create_enabled'])
        path = {'task_id': 'vd_' + 'e' * 16}
        self.adapter.validate(entries['status'], {'path': path, 'query': {'refresh': True}})
        self.adapter.validate(entries['list'], {'query': {'limit': 3}})
        self.assertEqual(self.adapter.validate(entries['audio'], {'path': path}).transfer, 'download')
        self.adapter.validate(entries['rename'], {'path': path, 'body': {'name': 'B'}})
        plan = self.adapter.prepare(CREATE, ARGS, 'candidate_01')
        self.assertNotIn('voice_binding', plan['guard'])
        self.assertIn('名额', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        self.assertTrue(plan['requires_confirmation'])
        with self.assertRaises(ValueError):
            self.adapter.commit(plan['plan_id'])
        self.backend.binding = 'changed'
        with self.assertRaisesRegex(ValueError, '配音设置'):
            self.adapter.commit(plan['plan_id'], True)
        self.assertFalse(self.backend.calls)

    def test_concurrent_confirmation_receipt_and_asset(self):
        ident = self.adapter.prepare(CREATE, ARGS, 'candidate_01')['plan_id']
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.adapter.commit(ident, True), range(2)))
        receipt = self.finish(ident)
        self.assertEqual(receipt['status'], 'submitted', receipt)
        task = 'vd_' + ident[:16]
        self.assertEqual(receipt['task_id'], task)
        result = receipt['result']['data']
        self.assertEqual(result['voice_ref'], 'designed:' + task)
        self.assertEqual(result['review_status'], 'DEPLOYING')
        submitted, = self.backend.calls
        self.assertEqual(submitted[2]['headers'], {'X-OCV-Plan-Id': ident, 'X-OCV-Voice-Scope': 'opaque'})
        self.assertTrue(any(entry[1].endswith('/result') and entry[2].get('result_ref') == task
                            for entry in self.backend.bookkeeping))
        self.backend.file = self.adapter.work_root / '1/tools/voice_design' / task / 'preview.wav'
        self.backend.file.parent.mkdir(parents=True)
        self.backend.file.write_bytes(b'wav')
        self.assertEqual(self.adapter.upload_file({'local_path': result['result']['uri']}), self.backend.file.resolve())

    def test_lost_response_restart_retains_lookup_without_retry(self):
        self.backend.lost = True
        ident = self.adapter.prepare(CREATE, ARGS, 'candidate_01')['plan_id']
        self.adapter.commit(ident, True)
        receipt = self.finish(ident)
        self.assertEqual(receipt['status'], 'unknown')
        new = self.reopen()
        self.assertEqual(new.commit(ident, True)['task_id'], 'vd_' + ident[:16])
        self.assertEqual(len(self.backend.calls), 1)

    def test_native_uncertainty_or_refusal_is_not_success(self):
        for status in ('unknown', 'failed'):
            self.backend.native_status = status
            ident = self.adapter.prepare(CREATE, ARGS, 'candidate_' + status)['plan_id']
            self.adapter.commit(ident, True)
            self.assertEqual(self.finish(ident)['status'], status)
            self.assertEqual(self.reopen().commit(ident, True)['status'], status)
        self.assertEqual(len(self.backend.calls), 2)

    def test_new_tts_token_and_local_consent_not_character_pricing(self):
        voice = 'designed:vd_' + '5' * 16
        cloud = {'body': {'text': '新句子', 'engine': 'qwen', 'qwen_voice': voice}}
        local = {'body': {'text': '新句子', 'engine': 'drama3', 'tts_voice_id': voice, 'designed_reference_confirmed': True}}
        plan = self.adapter.prepare('ocv_agent_tts_create', cloud, 'voice_next_1')
        self.assertIn('Token', plan['cost'])
        self.assertEqual(plan['ai_budget']['estimate'], {'paid_tts_requests': 1})
        self.assertIn('授权', self.adapter.prepare('ocv_agent_tts_create', local, 'voice_next_2')['cost'])
        self.assertFalse(self.backend.calls)
