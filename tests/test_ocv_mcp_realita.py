"""OCV-T → local Realita routes, in process. No sockets, credentials, GPU, WSL or model."""
from contextlib import ExitStack
from copy import deepcopy
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PREFIX = 'ocv_realita_'


# The portable MCP interpreter lacks FastAPI and has its own incompatible Starlette.
# Use the app interpreter for this suite, borrowing only missing MCP dependencies.
HAS_FASTAPI = importlib.util.find_spec('fastapi') is not None
if not HAS_FASTAPI:
    def load_tests(loader, tests, pattern):
        def run_in_app():
            app_python = ROOT / 'runtime/python/python.exe'
            if not app_python.is_file() or Path(sys.executable).samefile(app_python):
                raise unittest.SkipTest('Realita integration tests require FastAPI')
            subprocess.run([str(app_python), '-B', '-X', 'utf8',
                            '-m', 'unittest', 'discover', '-s', 'tests', '-p', Path(__file__).name],
                           cwd=ROOT, check=True, timeout=90)
        return unittest.TestSuite([unittest.FunctionTestCase(run_in_app)])
else:
    with patch.object(sys, 'path', [str(ROOT / 'plugins/codex_bridge'), *sys.path,
                                    str(ROOT / 'runtime/ocv_mcp/Lib/site-packages')]):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from ocv_mcp.adapter import Adapter, ApiError, HttpSession
        from ocv_mcp.contracts import bind
        with patch('backend.app.config._parse_env_lines', return_value={}):
            from backend.app import agent_budget, realita_studio as studio


@unittest.skipUnless(HAS_FASTAPI, 'Realita integration tests require FastAPI')
class RealitaBridgeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.root = root = Path(use(tempfile.TemporaryDirectory()))
        self.user = {'id': 7}
        self.access = {'accepted': True}
        use(patch.object(studio, 'require_user', return_value=self.user))
        use(patch.object(agent_budget, 'require_user', return_value=self.user))
        use(patch.object(agent_budget, 'ROOT', root / 'budget'))
        use(patch.object(studio.editor, 'EDITOR_DIR', root / 'editor'))
        use(patch.object(studio.realita_inputs, 'INPUT_DIR', root / 'input'))
        use(patch.object(studio, 'OUTPUT_DIR', root / 'clips'))
        use(patch.object(studio, '_ACTIVE', {}))
        use(patch.object(studio, '_RECENT', {}))
        use(patch.object(studio, '_ready', return_value=''))
        use(patch.object(studio.diagnostics.system, 'snapshot', return_value={}))
        self.terms = use(patch.object(studio.h3_terms, 'require'))
        self.gpu = use(patch.object(studio.realita_node, 'preflight', return_value={
            'available': True, 'exclusive': False, 'free_mib': 19000}))
        self.engine = use(patch.object(studio.realita_c, 'run_checked', side_effect=self.synthetic))
        app = FastAPI()
        app.include_router(studio.router)
        app.include_router(agent_budget.router)
        app.get('/api/session')(lambda: {'user': self.user, 'auth_mode': 'local'})
        app.get('/api/codex-bridge/info')(lambda: {'plugin_version': 'test'})
        app.get('/api/ocv-mcp-endpoint/service-readiness')(lambda: {})
        app.get('/api/agent/tools/video/options')(lambda: {'h3_access': self.access})
        self.http = use(TestClient(app))
        self.adapter = self.connection()
        self.image = root / '人像.png'
        self.audio = root / '口播.wav'
        self.image.write_bytes(b'fixture image')
        self.audio.write_bytes(b'fixture audio')

    def connection(self, **flags):
        def transport():
            session = HttpSession.__new__(HttpSession)
            session.client = self.http
            session.close = lambda: None  # TestClient lifetime belongs to the test.
            return session
        return Adapter('http://127.0.0.1:8010', self.root / 'state', transport_factory=transport,
                       **{'upload_roots': [self.root], 'allow_generation': True, **flags})

    @staticmethod
    def synthetic(args, **kw):
        if args.action == 'prepare':
            size = studio.realita_media.canvas(args.size_id)
            duration = (args.duration_ms or 4000) / 1000
            return dict(width=size.width, height=size.height, duration=duration,
                        target_frames=round(duration * 24), part_count=1)
        args.output.write_bytes(b'fixture clip')
        return dict(generated=True, duration=(args.duration_ms or 4000) / 1000)

    def submit(self, preview):
        plan = preview['plan_id']
        self.adapter.commit(plan, confirmed=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            receipt = self.adapter.receipt(plan)
            if not receipt['adapter_request_running'] and receipt['status'] != 'submitting':
                self.assertEqual(receipt['status'], 'submitted', receipt)
                return receipt
            time.sleep(.01)
        self.fail('MCP worker did not finish')

    def send(self, op, request_id, **args):
        plan = self.adapter.prepare(PREFIX + op, args, request_id)
        return self.submit(plan)['result']['data']

    def inputs(self):
        image = self.send('upload', 'image_001', local_path=str(self.image))['asset']
        audio = self.send('upload', 'audio_001', local_path=str(self.audio))['asset']
        return dict(image_id=image['id'], audio_id=audio['id'], confirm_rights=True)

    def read(self, op, **args):
        return self.adapter.read(PREFIX + op, args)['data']

    def finish_native(self):
        deadline = time.monotonic() + 5
        while studio.busy() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(studio.busy())

    def test_full_flow_long_continuous_take_and_downloads(self):
        entry = self.adapter.status()['entry_points']['realita']
        self.assertTrue(entry['create_enabled'])
        self.assertEqual(entry['check'], PREFIX + 'options')
        self.assertEqual(entry['create'], PREFIX + 'create')
        self.gpu.assert_not_called()
        options = self.read('options')
        self.assertTrue(options['ready'])
        self.assertFalse(options['can_delete'])
        self.assertTrue(options['single_sizes'] and options['sizes'])
        pair = self.inputs()
        self.assertTrue(self.send('upload', 'image_002', local_path=str(self.image))['reused'])
        selected = dict(pair, start_ms=2500, duration_ms=61000, auto_split=False,
                        size_id='vertical_single')
        checked = self.send('preflight', 'preflight_1', body=selected)
        self.assertEqual((checked['part_count'], checked['duration'], checked['auto_split']), (1, 61, False))
        library = self.read('inputs')
        self.assertEqual(len(library['assets']), 2)
        self.assertEqual(library['last'], {k: pair[k] for k in ('image_id', 'audio_id')})
        self.assertEqual(self.engine.call_count, 1)
        self.assertEqual(self.engine.call_args.args[0].action, 'prepare')
        self.adapter = self.connection()  # allowed preflight survives an MCP reconnect
        body = dict(selected, exclusive_gpu=True, seed_locked=True, seed=999,
                    system_prompt=options['prompt_presets']['half'], prompt='private-expression')
        plan = self.adapter.prepare(PREFIX + 'create', {'body': body}, 'create_01')
        self.assertTrue(plan['requires_confirmation'])
        self.assertEqual(plan['ai_budget']['estimate'], {})
        with self.assertRaises(ValueError):
            self.adapter.commit(plan['plan_id'])
        self.terms.assert_not_called()
        receipt = self.submit(plan)
        key = receipt['result']['data']['id']
        self.assertEqual(receipt['task_id'], key)
        self.finish_native()
        self.assertEqual(self.submit(plan)['result']['data']['id'], key)
        self.assertEqual(self.engine.call_count, 2)
        args = self.engine.call_args.args[0]
        for field in ('size_id', 'start_ms', 'duration_ms', 'auto_split', 'seed', 'system_prompt', 'prompt'):
            self.assertEqual(getattr(args, field), body[field])
        self.terms.assert_called_once_with(7)
        path = {'key': key}
        job = self.read('status', path=path)
        self.assertEqual(job['status'], 'completed')
        self.assertTrue(job['output_path'].endswith(key + '.mp4'))
        logs = self.read('logs', path=path)['lines']
        self.assertTrue(logs)
        self.assertNotIn(body['prompt'], str(logs))
        clip = self.adapter.read(PREFIX + 'file', {'path': path})['asset']
        self.assertEqual(clip['mime_type'], 'video/mp4')
        self.assertEqual(Path(clip['path']).read_bytes(), b'fixture clip')
        report = self.adapter.read(PREFIX + 'diagnostics', {'path': path})['asset']
        self.assertEqual(report['mime_type'], 'application/zip')
        with ZipFile(report['path']) as archive:
            self.assertIn('任务日志.txt', archive.namelist())
            for name in archive.namelist():
                self.assertNotIn(b'private-expression', archive.read(name))
        rows = self.http.get('/api/agent/activity').json()['items']
        created = [row for row in rows if row['operation'] == PREFIX + 'create']
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0]['units'], {})
        self.assertEqual(created[0]['result_ref'], key)
        self.user['id'] = 8
        self.assertEqual(self.read('inputs')['assets'], [])
        with self.assertRaises(ApiError):
            self.adapter.read(PREFIX + 'file', {'path': path})

    def test_mismatched_missing_or_disallowed_preflight_cannot_start(self):
        pair = self.inputs()
        create = PREFIX + 'create'
        trial = dict(pair, exclusive_gpu=True)
        with self.assertRaises(ValueError):
            self.adapter.prepare(create, {'body': trial}, 'no_preflight')
        checked = self.send('preflight', 'preflight_2', body=pair)
        self.assertEqual((checked['start_ms'], checked['duration_ms'], checked['part_count']), (0, None, 1))
        self.assertTrue(checked['auto_split'])
        for changes in (dict(start_ms=500), dict(duration_ms=500), dict(size_id='vertical_single'),
                        dict(auto_split=False), dict(exclusive_gpu=False), dict(confirm_rights=False),
                        dict(prompt='', system_prompt='')):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.adapter.prepare(create, {'body': trial | changes}, 'altered_01')
        other = self.connection(allow_generation=False)
        self.assertFalse(other.status()['entry_points']['realita']['create_enabled'])
        with self.assertRaises(ValueError):
            other.prepare(create, {'body': trial}, 'no_generate')
        self.access.update(accepted=False, needs_confirmation=True)
        with self.assertRaisesRegex(ValueError, 'H3'):
            self.adapter.prepare(create, {'body': trial}, 'no_license')
        self.access.update(accepted=True, needs_confirmation=False)
        plan = self.adapter.prepare(create, {'body': trial}, 'busy_at_commit')
        self.gpu.return_value.update(available=False, reason='busy')
        with self.assertRaises(ValueError):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.terms.assert_not_called()
        self.assertEqual(self.engine.call_count, 1)

    def test_upload_permissions_and_replaced_inputs(self):
        op = PREFIX + 'upload'
        src = {'local_path': str(self.image)}
        for flags in ({'read_only': True}, {'upload_roots': []}):
            with self.subTest(flags=flags), self.assertRaises(ValueError):
                self.connection(**flags).prepare(op, src, 'blocked_upload')
        plan = self.adapter.prepare(op, src, 'changed_upload')
        self.image.write_bytes(b'changed fixture image')
        with self.assertRaises(ValueError):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.read('inputs')['assets'], [])
        pair = self.inputs()
        self.send('preflight', 'preflight_4', body=pair)
        body = dict(pair, exclusive_gpu=True)
        create = self.adapter.prepare(PREFIX + 'create', {'body': body}, 'create_04')
        cached = studio.realita_inputs.resolve(self.user['id'], pair['audio_id'], 'audio')
        cached.write_bytes(b'a different clip')
        with self.assertRaises(ValueError):
            self.adapter.commit(create['plan_id'], confirmed=True)
        self.terms.assert_not_called()
        self.assertEqual(self.engine.call_count, 1)

    def test_preflight_is_owner_scoped_and_expires_even_after_prepare(self):
        pair = self.inputs()
        self.send('preflight', 'preflight_4', body=pair)
        create = PREFIX + 'create'
        args = {'body': dict(pair, exclusive_gpu=True, start_ms=0, duration_ms=None, auto_split=True)}
        plan = self.adapter.prepare(create, args, 'pending_04')
        state = self.adapter.state
        with state.connect() as db:
            row = db.execute('SELECT fingerprint FROM plans WHERE operation=?', (PREFIX + 'preflight',)).fetchone()
            db.execute('UPDATE plans SET created=created-86401 WHERE operation=?', (PREFIX + 'preflight',))
        self.assertIsNone(state.recent_submission('other', PREFIX + 'preflight', row['fingerprint'], max_age=172800))
        with self.assertRaisesRegex(ValueError, 'preflight'):
            self.adapter.commit(plan['plan_id'], confirmed=True)
        self.assertEqual(self.engine.call_count, 1)
        self.terms.assert_not_called()

    def test_cancel_does_not_publish_late_result(self):
        pair = self.inputs()
        self.send('preflight', 'preflight_3', body=pair)
        started, release = threading.Event(), threading.Event()

        def blocked(args, **kw):
            started.set()
            release.wait(5)
            return self.synthetic(args)

        self.engine.side_effect = blocked
        try:
            job = self.send('create', 'create_03', body=dict(pair, exclusive_gpu=True))
            self.assertTrue(started.wait(2))
            path = {'key': job['id']}
            self.assertEqual(self.send('cancel', 'cancel_03', path=path)['status'], 'canceling')
        finally:
            release.set()
            self.finish_native()
        self.assertEqual(self.read('status', path=path)['status'], 'canceled')
        with self.assertRaises(ApiError):
            self.adapter.read(PREFIX + 'file', {'path': path})

    def test_missing_or_old_studio_fails_closed(self):
        current = deepcopy(self.http.app.openapi())
        self.assertIn(PREFIX + 'create', bind(current)[0])
        disabled = deepcopy(current)
        disabled['paths'] = {p: spec for p, spec in current['paths'].items() if not p.startswith('/api/realita/')}
        self.assertFalse(any(op.startswith(PREFIX) for op in bind(disabled)[0]))
        old = deepcopy(current)
        del old['components']['schemas']['Trial']['properties']['auto_split']
        self.assertNotIn(PREFIX + 'create', bind(old)[0])
        del current['paths']['/api/realita/preflight']
        self.assertNotIn(PREFIX + 'create', bind(current)[0])
