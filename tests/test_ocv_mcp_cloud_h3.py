"""Offline MCP integration: no model, credentials, OCV startup or external network."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import time
import unittest

from test_ocv_mcp import Adapter, ApiError, FakeBackend, application_schema
from backend.app.agent_h3_examples import examples

BASE = '/api/agent/tools/video'
CREATE = 'ocv_agent_video_create'
CONFIRM = 'ocv_agent_video_cloud_confirm'
RESUME = 'ocv_agent_video_resume'
BATCH = 'ocv_agent_video_batch_'


class OfflineBackend(FakeBackend):
    """Only the local OCV process may receive these placeholders at prepare time."""

    def __init__(self, schema):
        super().__init__(schema)
        self.preflights = []
        self.orders = []
        self.lost = False
        self.refusal = None
        self.drift = {}
        self.summaries = {}
        self.expiry = int(time.time()) + 300
        self.price = '0.48'

    def call(self, method, path, **kwargs):
        if path == BASE + '/batch/preflight':
            self.preflights.append((method, path, kwargs))
            shots = [dict(shot, mode='image', points='0.48') for shot in kwargs['json']['shots']]
            preview = dict(binding='a' * 64, account='账号 …0123', service='https://example.test/api/v1',
                           shots=shots, points='0.96', unit='积分', expires_at=self.expiry)
            return {**preview, **self.drift}
        if path == BASE + '/batch/confirm':
            self.calls.append((method, path, kwargs))
            headers = kwargs['headers']
            assert headers['X-OCV-H3-Binding'] == 'a' * 64
            assert 0 <= time.time() - float(headers['X-OCV-Prepared-At']) <= 600
            ident = 'batch_' + headers['X-OCV-Plan-Id'][:16]
            shots = [s['task_id'] for s in kwargs['json']['shots']]
            self.orders.extend(shots)
            data = self.summaries[ident] = dict(batch_id=ident, task_ids=shots, status='running')
            if self.lost:
                raise TimeoutError('no response')
            return data
        if path.startswith(BASE + '/batch/batch_'):
            self.calls.append((method, path, kwargs))
            return self.summaries[path.split('/')[-1 if method == 'GET' else -2]]
        if path == BASE + '/cloud-preflight' or path.endswith('/cloud-confirmation'):
            self.preflights.append((method, path, kwargs))
            if self.refusal:
                raise self.refusal
            preview = dict(binding='f' * 64, account='账号 …0123', service='https://example.test/api/v1',
                           width=1664, height=936, seed=42, num_frames=141, duration_seconds=5, unit='积分')
            if method == 'POST':
                form = kwargs['data']
                preview.update(mode=form['mode'], max_points=self.price,
                               quote_only=form.get('quote_only') == 'true')
            else:
                preview.update(mode='lip', points='0.48', expires_at=self.expiry)
            return {**preview, **self.drift}

        if path.startswith(BASE + '/vid_') and method == 'GET':
            return self.summaries[path.rsplit('/', 1)[1]]
        if path == BASE or path.endswith('/cloud-confirm') or path.endswith('/resume'):
            self.calls.append((method, path, kwargs))
            if path.endswith('/resume'):
                return self.summaries[path.split('/')[-2]]
            headers = kwargs['headers']
            assert headers['X-OCV-H3-Binding'] == 'f' * 64
            assert 0 <= time.time() - float(headers['X-OCV-Prepared-At']) <= 600
            ident = ('vid_' + headers['X-OCV-Plan-Id'][:16] if path == BASE else path.split('/')[-2])
            quote = kwargs.get('data', {}).get('quote_only') == 'true'
            data = self.summaries[ident] = dict(
                backend='cloud_h3', runtime='tela', task_id=ident,
                status='awaiting_confirmation' if quote else 'running',
                quote={'points': '0.48', 'unit': '积分', 'expires_at': self.expiry},
                billing={'status': 'unknown', 'unit': '积分', 'charged': None, 'refunded': None})
            if not quote:
                self.orders.append(ident)
            if self.lost:
                data.update(status='unknown', resume_kind='cloud_recover')
                raise TimeoutError('no response')
            return dict(data)
        return super().call(method, path, **kwargs)


class CloudBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = application_schema()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.image = self.folder / 'a.png'
        self.audio = self.folder / 'b.wav'
        self.image.write_bytes(b'image-placeholder')
        self.audio.write_bytes(b'voice-placeholder')
        self.local = OfflineBackend(self.schema)
        self.adapter = self.reconnect()

    def reconnect(self, **options):
        return Adapter('http://127.0.0.1:8010', self.folder / 'state',
                       transport_factory=lambda: self.local, allow_generation=True,
                       upload_files=[self.image, self.audio], **options)

    def args(self, mode='image', **extra):
        form = dict(backend='cloud_h3', mode=mode, prompt='fixture', **extra)
        if mode != 'lip':
            form['duration'] = 5
        args = dict(form=form, local_path=str(self.image))
        if mode != 'image':
            args['audio_path'] = str(self.audio)
        return args

    def finish(self, ident):
        limit = time.monotonic() + 6
        while time.monotonic() < limit:
            result = self.adapter.receipt(ident)
            if not result['adapter_request_running'] and result['status'] != 'submitting':
                return result
            time.sleep(.01)
        self.fail('adapter timeout')

    def costs(self):
        return [r[2]['units'] for r in self.local.bookkeeping if r[1] == '/api/agent/activity']

    def test_fresh_agent_detection_and_old_schema(self):
        video = self.adapter.status()['entry_points']['video']
        self.assertIn('cloud_h3', video)
        self.assertEqual(video['cloud_confirm'], CONFIRM)
        self.assertEqual(video['batch_confirm'], BATCH + 'confirm')
        self.assertTrue(video['accepts_audio_path'])
        self.assertEqual(self.local.preflights, [])
        readonly = self.reconnect(read_only=True).status()['entry_points']['video']
        self.assertNotIn('batch_confirm', readonly)
        self.assertNotIn('cloud_confirm', readonly)
        with self.assertRaises(ValueError):
            self.reconnect(read_only=True).prepare(CREATE, self.args(), 'readonly_01')
        old = self.local.schema = deepcopy(self.schema)
        old['paths'].pop(BASE + '/{task_id}/cloud-confirm')
        form = old['paths'][BASE]['post']['requestBody']['content']['multipart/form-data']['schema']
        if '$ref' in form:
            form = old['components']['schemas'][form['$ref'].split('/')[-1]]
        form['properties']['backend']['enum'] = ['api', 'comfyui']
        adapter = self.reconnect()
        self.assertNotIn('cloud_h3', adapter.status()['entry_points']['video'])
        with self.assertRaises(ValueError):
            adapter.prepare(CREATE, self.args(), 'legacy_01')
        self.assertFalse(self.local.preflights)

    def test_options_examples_use_real_schema_without_submitting(self):
        caps = {'resolutions': [{'width': 1664, 'height': 936}], 'duration_seconds': {'min': 1, 'max': 14},
                'modes': ['image', 'rhythm', 'lip'], 'pricing': None}
        self.local.price = None
        for mode, item in examples(caps).items():
            args = item['arguments']
            args['local_path'] = str(self.image)
            if mode != 'image':
                args['audio_path'] = str(self.audio)
            preview = self.adapter.prepare(item['operation'], args, 'example_' + mode)
            self.assertTrue(preview['guard']['cloud_h3']['quote_only'])
            self.assertEqual(preview['guard']['cloud_h3']['mode'], mode)
        self.assertEqual((self.local.calls, self.costs()), ([], []))

    def test_intent_and_upload_ownership_precede_even_local_checks(self):
        image_with_audio = self.args()
        image_with_audio['audio_path'] = str(self.audio)
        unauthorized = self.args('lip')
        voice = self.folder / 'not-granted.wav'
        voice.write_bytes(b'not-granted')
        unauthorized['audio_path'] = str(voice)
        for i, args in enumerate([image_with_audio, self.args(None), self.args('lip', profile_id='ocv-h3-tela-63'),
                                  unauthorized, {k: v for k, v in self.args('rhythm').items() if k != 'audio_path'}]):
            with self.subTest(i=i), self.assertRaises(ValueError):
                self.adapter.prepare(CREATE, args, 'bad_intent_' + str(i))
        self.assertFalse(self.local.preflights)
        self.assertFalse(self.costs())

    def test_three_modes_exact_payload_and_concurrent_submission(self):
        for i, mode in enumerate(('image', 'rhythm', 'lip')):
            args = self.args(mode)
            plan = self.adapter.prepare(CREATE, args, 'candidate_' + mode)
            scope = plan['guard']['cloud_h3']
            self.assertEqual((scope['mode'], scope['max_points']), (mode, '0.48'))
            self.assertNotIn('f' * 64, json.dumps(plan))
            self.assertIn('0.48 积分', plan['cost'])
            self.assertNotIn('本地 Tela', plan['cost'])
            self.assertEqual('音频副本' in plan['cost'], mode != 'image')
            self.assertEqual(plan['ai_budget']['estimate'], {'paid_video_shots': 1})
            self.assertEqual(len(self.local.calls), i)
            self.assertEqual(len(self.costs()), i)
            ident = plan['plan_id']
            with self.assertRaisesRegex(ValueError, '授权'):
                self.adapter.commit(ident)
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(lambda _: self.adapter.commit(ident, True), range(2)))
            receipt = self.finish(ident)
            self.assertEqual(receipt['status'], 'submitted', receipt)
            self.assertEqual(receipt['task_id'], 'vid_' + ident[:16])
            self.assertEqual(receipt['result']['data']['quote']['points'], '0.48')
            self.assertIsNone(receipt['result']['data']['billing']['charged'])
            self.assertEqual(len(self.local.orders), i + 1)
            sent = self.local.calls[-1][2]
            self.assertEqual(sent['headers']['X-OCV-Plan-Id'], ident)
            self.assertEqual(sent['files']['file'][1], b'image-placeholder')
            self.assertEqual('reference_audio' in sent['files'], mode != 'image')
            for k in ('data', 'files'):
                self.assertEqual(sent[k], self.local.preflights[-1][2][k])
        self.assertEqual(self.costs(), [{'paid_video_shots': 1}] * 3)

    def test_quote_only_is_not_authority_to_pay_and_confirm_rechecks_quote(self):
        self.local.price = None
        with self.assertRaisesRegex(ValueError, '上限'):
            self.adapter.prepare(CREATE, self.args('lip'), 'quote_required')
        only = self.adapter.prepare(CREATE, self.args('lip', quote_only=True), 'quote_only')
        self.assertIn('仅授权上传取报价', only['cost'])
        self.assertEqual(only['ai_budget']['estimate'], {})
        self.assertTrue(only['requires_confirmation'])
        self.adapter.commit(only['plan_id'], True)
        receipt = self.finish(only['plan_id'])
        task = receipt['task_id']
        self.assertEqual(receipt['result']['data']['status'], 'awaiting_confirmation')
        confirm = self.adapter.prepare(CONFIRM, {'path': {'task_id': task}}, 'confirm_quote')
        self.assertIn('正式报价 0.48 积分', confirm['cost'])
        self.assertEqual(self.local.orders, [])
        self.assertEqual(self.costs(), [{}])
        with self.assertRaises(ValueError):
            self.adapter.commit(confirm['plan_id'])
        self.local.drift = {'points': '0.50'}
        with self.assertRaisesRegex(ValueError, '变化'):
            self.adapter.commit(confirm['plan_id'], True)
        self.assertEqual(self.local.orders, [])
        self.local.drift = {}
        self.adapter.commit(confirm['plan_id'], True)
        confirmed = self.finish(confirm['plan_id'])
        self.assertEqual(confirmed['task_id'], task)
        self.assertEqual(self.local.orders, [task])
        self.assertEqual(self.costs(), [{}, {'paid_video_shots': 1}])
        self.assertTrue(any(r[1].endswith('/result') and r[2].get('result_ref') == task
                            for r in self.local.bookkeeping))

    def test_drift_refusal_and_file_change_are_all_before_budget(self):
        args = self.args('lip')
        plan = self.adapter.prepare(CREATE, args, 'drift_check')
        for case in (dict(account='账号 …1234'), dict(service='https://other.test'), dict(width=664),
                     dict(mode='image'), dict(binding='x'), dict(binding='0' * 64), dict(max_points='0.51'),
                     dict(max_points='NaN'), dict(max_points='0'), dict(unit='USD'), dict(quote_only=True)):
            self.local.drift = case
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.adapter.commit(plan['plan_id'], True)
        self.local.drift = {}
        self.audio.write_bytes(b'new-voice')
        with self.assertRaisesRegex(ValueError, '已变化'):
            self.adapter.commit(plan['plan_id'], True)
        self.local.refusal = ApiError(428, 'H3_CONFIRMATION_REQUIRED')
        with self.assertRaisesRegex(ApiError, 'H3_CONFIRMATION_REQUIRED'):
            self.adapter.prepare(CREATE, args, 'no_access')
        self.assertFalse(self.local.orders)
        self.assertFalse(self.costs())

    def test_lost_receipt_lookup_after_restart_does_not_generate(self):
        self.local.lost = True
        plan = self.adapter.prepare(CREATE, self.args(), 'lost_receipt')
        ident = plan['plan_id']
        self.adapter.commit(ident, True)
        receipt = self.finish(ident)
        self.assertEqual(receipt['status'], 'unknown')
        self.local.lost = False
        self.adapter = self.reconnect()
        task = self.adapter.commit(ident, True)['task_id']
        args = {'path': {'task_id': task}}
        with self.assertRaisesRegex(ValueError, 'start_generation'):
            self.adapter.prepare(RESUME, dict(args, body={'start_generation': True}), 'no_submit')
        resume = self.adapter.prepare(RESUME, args, 'resume_only')
        self.assertIn('不重新提交', resume['cost'])
        self.assertEqual(resume['ai_budget']['estimate'], {})
        self.adapter.commit(resume['plan_id'], True)
        self.assertEqual(self.finish(resume['plan_id'])['status'], 'submitted')
        self.assertEqual(self.local.orders, [task])
        self.assertEqual(self.costs(), [{'paid_video_shots': 1}, {}])

    def batch_args(self, cap='1.00'):
        first, second = 'vid_' + '1' * 16, 'vid_' + '2' * 16
        return {'body': {'shots': [{'task_id': first}, {'task_id': second, 'after': [first]}], 'max_points': cap}}

    def test_batch_approval_checks_total_dependencies_and_expiry_before_spending(self):
        op = BATCH + 'confirm'
        args = self.batch_args()
        with self.assertRaises(ValueError):
            self.adapter.prepare(op, self.batch_args('0.95'), 'batch_too_much')
        plan = self.adapter.prepare(op, args, 'batch_trial')
        ident = plan['plan_id']
        self.assertEqual(plan['expires_at'], self.local.expiry)
        self.assertTrue(plan['requires_confirmation'])
        self.assertEqual(plan['ai_budget']['estimate'], {'paid_video_shots': 2})
        self.assertIn('0.96 积分', plan['cost'])
        self.assertIn('上限 1.00 积分', plan['cost'])
        self.assertIn('10 分钟取较早者', plan['cost'])
        self.assertIn('未发镜头须重新询价', plan['cost'])
        self.assertNotIn('a' * 64, json.dumps(plan))
        with self.assertRaises(ValueError):
            self.adapter.commit(ident)
        shots = deepcopy(plan['guard']['cloud_h3']['shots'])
        shots[1]['after'] = []
        for drift in (dict(shots=shots), dict(points='0.95'), dict(expires_at=1),
                      dict(binding='1' * 64), dict(unit='USD'), dict(account='其他账号')):
            self.local.drift = drift
            with self.subTest(drift=drift), self.assertRaises(ValueError):
                self.adapter.commit(ident, True)
        self.assertEqual((self.costs(), self.local.orders), ([], []))
        self.local.drift = {}
        self.adapter.commit(ident, True)
        receipt = self.finish(ident)
        self.assertEqual(receipt['status'], 'submitted', receipt)
        self.assertEqual(receipt['batch_id'], 'batch_' + ident[:16])
        self.assertEqual(receipt['task_ids'], self.local.orders)
        self.assertEqual(self.local.calls[0][2]['json'], args['body'])
        self.assertTrue(any(r[1].endswith('/result') and r[2].get('result_ref') == receipt['batch_id']
                            for r in self.local.bookkeeping))
        self.assertEqual(self.costs(), [{'paid_video_shots': 2}])

    def test_batch_receipt_loss_lookup_resume_and_cancel(self):
        self.local.lost = True
        self.local.expiry = int(time.time()) + 3600
        plan = self.adapter.prepare(BATCH + 'confirm', self.batch_args(), 'batch_lost')
        self.assertAlmostEqual(plan['expires_at'], time.time() + 600, delta=2)
        ident = plan['plan_id']
        self.adapter.commit(ident, True)
        self.assertEqual(self.finish(ident)['status'], 'unknown')
        self.adapter = self.reconnect()
        receipt = self.adapter.commit(ident, True)
        args = {'path': {'batch_id': receipt['batch_id']}}
        lookup = self.adapter.read(BATCH + 'status', args)
        self.assertEqual(lookup['data']['task_ids'], receipt['task_ids'])
        resume = self.adapter.prepare(BATCH + 'resume', args, 'batch_resume')
        self.assertTrue(resume['requires_confirmation'])
        self.assertIn('付费镜头', resume['cost'])
        self.assertEqual(resume['ai_budget']['estimate'], {})
        with self.assertRaises(ValueError):
            self.adapter.commit(resume['plan_id'])
        self.adapter.commit(resume['plan_id'], True)
        self.assertEqual(self.finish(resume['plan_id'])['status'], 'submitted')
        cancel = self.adapter.prepare(BATCH + 'cancel', args, 'batch_cancel')
        self.assertIn('在途', cancel['cost'])
        self.adapter.commit(cancel['plan_id'], True)
        self.assertEqual(self.finish(cancel['plan_id'])['status'], 'submitted')
        self.assertEqual(self.costs(), [{'paid_video_shots': 2}, {}, {}])
        self.assertEqual(self.local.orders, receipt['task_ids'])

    def test_long_batch_preserves_navigation_and_asset_query_without_turning_batch_into_asset(self):
        batch = 'batch_' + 'a' * 16
        ids = ['vid_' + f'{i:016x}' for i in range(20)]
        query = {'ids': ','.join(ids)}
        self.local.summaries[batch] = dict(
            batch_id=batch, status='partial', completed=1, total=len(ids),
            shots=[{'task_id': task, 'message': 'medium-status' * 100} for task in ids],
            assets={'operation': 'ocv_agent_assets', 'arguments': {'query': query}})
        reply = self.adapter.read(BATCH + 'status', {'path': {'batch_id': batch}})
        summary = reply['summary']
        self.assertEqual(summary['task_ids'], ids)
        self.assertEqual(summary['shots_pointer'], '/shots')
        self.assertEqual(summary['assets']['arguments']['query'], query)
        self.assertNotIn('uri', summary)
        self.assertEqual(self.costs(), [])
