"""In-process Realita API tests, with no accounts, native engine, WSL or GPU."""
import io
import json
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

with patch('backend.app.config._parse_env_lines', return_value={}):
    from backend.app import realita_studio as studio


class RealitaStudioTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        root = Path(use(tempfile.TemporaryDirectory()))
        use(patch.object(studio.editor, 'EDITOR_DIR', root / 'editor'))
        use(patch.object(studio.realita_inputs, 'INPUT_DIR', root / 'input'))
        use(patch.object(studio, 'OUTPUT_DIR', root / 'clips'))
        use(patch.object(studio.realita_c, 'ROOT', root))
        use(patch.object(studio, '_ACTIVE', {}))
        use(patch.object(studio, '_RECENT', {}))
        self.snapshot = use(patch.object(studio.diagnostics.system, 'snapshot', return_value={
            'gpu_name': 'NVIDIA GeForce RTX 5060 Ti', 'gpu_total_mib': 16303,
            'release_id': '2026.12.29.2', 'trial16_code': 'builtin', 'raw': 'private-system'}))
        self.user = use(patch.object(studio, 'require_user', return_value={'id': 7}))
        self.ready = use(patch.object(studio, '_ready', return_value=''))
        self.terms = use(patch.object(studio.h3_terms, 'require'))
        self.gpu = use(patch.object(studio.realita_node, 'preflight', return_value={
            'available': True, 'exclusive': False, 'free_mib': 21000}))
        self.run_lab = use(patch.object(studio.realita_c, 'run_checked', autospec=True))
        self.inputs = dict(image_id='0123456789_test.png', audio_id='0123456789_test.wav',
                           confirm_rights=True)
        self.trial = dict(self.inputs, exclusive_gpu=True)
        uploads = studio.editor.user_upload_dir(7)
        for key in ('image_id', 'audio_id'):
            (uploads / self.inputs[key]).touch()
        app = FastAPI()
        app.include_router(studio.router)
        self.api = use(TestClient(app, base_url='http://testserver/api/realita/'))

    def start_job(self):
        response = self.api.post('jobs', json=self.trial)
        self.assertEqual(response.status_code, 200, response.text)
        return 'jobs/' + response.json()['id']

    def wait_idle(self):
        deadline = time.monotonic() + 4
        while studio.busy() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(studio.busy())

    def test_preflight_exposes_only_media_summary_and_c_limit(self):
        for seconds, allowed in ((5, True), (5.1, True), (60, True), (60.1, True),
                                 (300, True), (studio.realita_media.C_MAX_SECONDS + .01, False)):
            summary = dict(duration=seconds, width=1056, height=1408, target_frames=round(seconds * 24))
            self.run_lab.return_value = dict(summary, private_path='private')
            self.assertEqual(self.api.post('preflight', json=self.inputs).json(),
                             dict(summary, can_generate=allowed, size_id='portrait_hd'))
            self.assertEqual(self.run_lab.call_args.args[0].size_id, 'portrait_hd')
            self.assertIsNone(self.run_lab.call_args.args[0].output)
        self.gpu.assert_not_called()

    def test_selection_in_preflight_and_render_uses_identical_milliseconds(self):
        status = self.api.get('status').json()
        self.assertEqual(status['max_duration_ms'], 1800000)
        self.assertGreaterEqual(status['max_audio_mib'], 100)
        for start, length, seconds, parts in ((150000, 30000, 30, 1), (0, None, 300, 5)):
            selection = dict(start_ms=start, duration_ms=length)
            self.run_lab.side_effect = None
            self.run_lab.return_value = dict(width=1056, height=1408, duration=seconds,
                                             target_frames=seconds * 24, part_count=parts)
            check = self.api.post('preflight', json=self.inputs | selection).json()
            self.assertEqual((check['start_ms'], check['duration_ms'], check['part_count']), (start, length, parts))
            self.assertTrue(check['can_generate'])
            args = self.run_lab.call_args.args[0]
            self.assertEqual((args.start_ms, args.duration_ms), (start, length))
            self.trial.update(selection)
            self.run_lab.side_effect = self.success
            self.start_job()
            self.wait_idle()
            job = self.run_lab.call_args.args[0]
            self.assertEqual((job.start_ms, job.duration_ms), (start, length))

    def test_long_selection_follows_mode_and_installed_component(self):
        status = self.api.get('status').json()
        self.assertEqual((status['max_single_continuous_ms'], status['experimental_after_ms']), (300000, 154625))
        self.run_lab.return_value = dict(width=576, height=1024, duration=207,
                                         target_frames=4968, part_count=1)
        request = self.inputs | dict(auto_split=False, duration_ms=207000)
        self.assertEqual(self.api.post('preflight', json=request).status_code, 422)
        request['size_id'] = 'vertical_single'
        self.assertEqual(self.api.post('preflight', json=request).json()['part_count'], 1)
        with patch.object(studio.realita_c, 'continuous_limit_ms', return_value=300000):
            self.assertEqual(self.api.get('status').json()['max_continuous_ms'], 300000)
            for mode in ('vertical_single', 'custom_720x1280'):
                request['size_id'] = mode
                self.assertIs(self.api.post('preflight', json=request).json()['auto_split'], False)
                for path, body in [('preflight', request), ('jobs', self.trial | request)]:
                    response = self.api.post(path, json=body | {'duration_ms': 300001})
                    self.assertEqual(response.status_code, 422)
                    self.assertIn('300 秒', response.json()['detail'])

    def test_continuous_render_is_opt_in_bounded_and_matches_check(self):
        status = self.api.get('status').json()
        self.assertEqual(status['max_continuous_ms'], 154625)
        for fields in ({'auto_split': 0}, {'auto_split': 'false'},
                       {'auto_split': False, 'duration_ms': 154626}):
            for path, body in (('preflight', self.inputs), ('jobs', self.trial)):
                self.assertEqual(self.api.post(path, json=body | fields).status_code, 422)
        self.run_lab.assert_not_called()
        request = dict(auto_split=False, duration_ms=61000)
        self.run_lab.return_value = dict(width=1056, height=1408, duration=61,
                                         target_frames=1464, part_count=1)
        check = self.api.post('preflight', json=self.inputs | request).json()
        self.assertIs(check['auto_split'], False)
        self.assertEqual(check['part_count'], 1)
        self.assertIs(self.run_lab.call_args.args[0].auto_split, False)
        self.trial.update(request)
        self.run_lab.side_effect = self.success
        self.start_job()
        self.wait_idle()
        self.assertIs(self.run_lab.call_args.args[0].auto_split, False)

    def test_library_pair_only_remembered_after_successful_preflight(self):
        self.assertTrue(self.api.get('status').json()['input_library'])
        pair = {}
        for kind, name in [('image', '角色.png'), ('audio', '原声.wav')]:
            asset = self.api.post('inputs', files={'file': (name, b'fixture')}).json()['asset']
            pair[kind + '_id'] = asset['id']
        self.run_lab.side_effect = ValueError('bad input')
        self.assertEqual(self.api.post('preflight', json=self.inputs | pair).status_code, 422)
        self.assertIsNone(self.api.get('inputs').json()['last'])
        self.run_lab.side_effect = None
        self.run_lab.return_value = dict(width=1056, height=1408, duration=4, target_frames=96)
        self.assertEqual(self.api.post('preflight', json=self.inputs | pair).status_code, 200)
        self.assertEqual(self.api.get('inputs').json()['last'], pair)
        self.trial.update(pair)
        self.run_lab.side_effect = self.success
        self.start_job()
        self.wait_idle()
        args = self.run_lab.call_args.args[0]
        self.assertEqual((args.image.name, args.audio.name), ('角色.png', '原声.wav'))
        self.assertIs(args.auto_split, True)

    def test_invalid_audio_ranges_rejected_before_gpu(self):
        for key, values in (('start_ms', [-1, None, False, '0', 1.5, 86400000]),
                            ('duration_ms', [0, -1, True, '30000', 1.5, 1800001])):
            for value in values:
                for path, body in (('preflight', self.inputs), ('jobs', self.trial)):
                    self.assertEqual(self.api.post(path, json=body | {key: value}).status_code, 422)
        self.run_lab.assert_not_called()
        self.gpu.assert_not_called()

    def test_prompt_controls_and_seed_replay_survive_restart_without_storing_prompts(self):
        status = self.api.get('status').json()
        self.assertEqual(set(status['prompt_presets']), {'follow', 'wide', 'half', 'close'})
        self.assertEqual((status['default_seed'], status['max_seed']), (42, 4294967295))
        self.run_lab.side_effect = self.success
        self.trial.update(system_prompt='private framing', prompt='private motion', seed_locked=False)
        with patch.object(studio.secrets, 'randbelow', side_effect=[0, 4294967294]) as draw:
            for expected in (1, 4294967295):
                url = self.start_job()
                self.wait_idle()
                args = self.run_lab.call_args.args[0]
                self.assertEqual((args.seed, args.system_prompt, args.prompt),
                                 (expected, 'private framing', 'private motion'))
                current = self.api.get(url).json()
                studio._RECENT.clear()
                for item in (current, self.api.get(url).json(), self.api.get('status').json()['jobs'][0]):
                    self.assertEqual(item['seed'], expected)
                    self.assertIs(item['seed_locked'], False)
                    self.assertNotIn('private', str(item))
                with zipfile.ZipFile(io.BytesIO(self.api.get(url + '/diagnostics').content)) as bundle:
                    self.assertIn(f'Seed：{expected}（随机）', bundle.read('任务日志.txt').decode())
                    for name in bundle.namelist():
                        self.assertNotIn(b'private', bundle.read(name))
            self.trial.update(system_prompt='', seed_locked=True, seed=expected)
            replay = self.start_job()
            self.wait_idle()
            self.assertEqual(draw.call_count, 2)
            self.assertEqual(self.run_lab.call_args.args[0].system_prompt, '')
            self.assertEqual(self.run_lab.call_args.args[0].seed, expected)
            self.assertTrue(self.api.get(replay).json()['seed_locked'])

    def test_legacy_requests_follow_input_without_fabricating_history(self):
        self.run_lab.side_effect = self.success
        url = self.start_job()
        self.wait_idle()
        args = self.run_lab.call_args.args[0]
        self.assertEqual(args.seed, 42)
        self.assertEqual(args.system_prompt, studio.realita_c.PROMPT_PRESETS['follow'])
        self.assertTrue(self.api.get(url).json()['seed_locked'])
        path = studio.OUTPUT_DIR / '7/diagnostics' / (url.split('/')[-1] + '.json')
        data = json.loads(path.read_bytes())
        del data['seed'], data['seed_locked']
        studio._RECENT.clear()
        for extra in ({}, {'seed': 0, 'seed_locked': True}, {'seed': 42, 'seed_locked': 'private'},
                      {'seed': True, 'seed_locked': True}, {'seed': 4294967296, 'seed_locked': False}):
            path.write_text(json.dumps(data | extra), encoding='utf8')
            item = self.api.get(url).json()
            self.assertEqual(item['status'], 'completed')
            self.assertNotIn('seed', item)
            self.assertNotIn('seed_locked', item)
            self.assertNotIn('Seed', self.api.get(url + '/logs').text)

    def test_invalid_controls_are_rejected_before_reserving_gpu(self):
        for change in [*({'seed': n} for n in (0, -1, True, '42', 2.5, 4294967296, None)),
                       {'seed_locked': 1}, {'system_prompt': 'x' * 1201}, {'system_prompt': 'a\x00b'},
                       {'system_prompt': '  '}, {'system_prompt': '<Picture 1>', 'prompt': '  '}]:
            self.assertEqual(self.api.post('jobs', json=self.trial | change).status_code, 422)
        self.gpu.assert_not_called()
        self.run_lab.assert_not_called()

    def test_advertised_sizes_reach_preflight_and_new_jobs(self):
        status = self.api.get('status').json()
        self.assertEqual(status['default_size_id'], 'portrait_hd')
        self.assertEqual(len(status['sizes']), 6)
        for row in status['sizes']:
            with self.subTest(size=row['id']):
                summary = dict(width=row['width'], height=row['height'], duration=4, target_frames=96)
                self.run_lab.side_effect = None
                self.run_lab.return_value = summary
                preflight = self.api.post('preflight', json=self.inputs | dict(size_id=row['id']))
                self.assertEqual(preflight.json(), summary | dict(can_generate=True, size_id=row['id']))
                self.assertEqual(self.run_lab.call_args.args[0].size_id, row['id'])
                self.run_lab.side_effect = self.success
                self.trial['size_id'] = row['id']
                url = self.start_job()
                self.wait_idle()
                self.assertEqual(self.run_lab.call_args.args[0].size_id, row['id'])
                job = self.api.get(url).json()
                self.assertEqual(job['status'], 'completed')
                self.assertEqual((job['size_id'], job['width'], job['height']),
                                 (row['id'], row['width'], row['height']))

    def test_custom_target_survives_preflight_restart_and_export(self):
        self.assertTrue(self.api.get('status').json()['custom_output'])
        key = 'custom_1920x1080'
        dimensions = dict(width=1920, height=1080, native_width=1536, native_height=864)
        self.run_lab.return_value = dict(dimensions, duration=4, target_frames=96)
        pre = self.api.post('preflight', json=self.inputs | dict(size_id=key)).json()
        self.assertEqual(pre, dict(self.run_lab.return_value, size_id=key, can_generate=True))
        self.trial['size_id'] = key
        self.run_lab.side_effect = self.success
        url = self.start_job()
        self.wait_idle()
        self.assertEqual(self.run_lab.call_args.args[0].size_id, key)
        studio._RECENT.clear()
        item = self.api.get(url).json()
        with zipfile.ZipFile(io.BytesIO(self.api.get(url + '/diagnostics').content)) as bundle:
            report = json.loads(bundle.read('任务诊断.json'))
        for record in (item, report):
            self.assertEqual(record['size_id'], key)
            self.assertEqual({k: record[k] for k in dimensions}, dimensions)
        size = studio.realita_media.canvas(key)
        cmd = studio.realita_c.command(*studio.realita_c.components(), 107, size=size)
        self.assertEqual(cmd[cmd.index('--ref') + 1], 'ref.png:1536x864')
        self.assertTrue(cmd[cmd.index('--latent-upscaler') + 1].endswith(':4+2:size=1536x864'))

    def test_single_pass_history_retains_bounded_error_and_resource_details_only(self):
        status = self.api.get('status').json()
        singles = {item['id']: item for item in status['single_sizes']}
        self.assertTrue(set(singles).isdisjoint(item['id'] for item in status['sizes']))
        for kind in ('portrait', 'landscape', 'vertical', 'square'):
            rejected = self.api.post('preflight', json=self.inputs | {'size_id': kind + '_fast'})
            self.assertEqual(rejected.status_code, 422)
        size = singles['vertical_single']
        self.assertEqual((size['width'], size['height'], size['ratio']), (576, 1024, '9:16'))
        self.run_lab.return_value = dict(width=576, height=1024, duration=4, target_frames=96)
        self.trial.update(size_id=size['id'], prompt='private-prompt')
        preflight = self.api.post('preflight', json=self.inputs | {'size_id': size['id']})
        self.assertEqual(preflight.json(), dict(self.run_lab.return_value, size_id=size['id'], can_generate=True))
        minima = dict(resource_samples=3, gpu_min_free_mib=234, ram_min_available_mib=5689,
                      commit_min_available_mib=4567)
        self.snapshot.return_value.update(commit_available_mib=13042)

        def fail(args, on_diagnostic, **kwargs):
            trace = 'model checkpoint=C:/private/weights\ndit_stream resident=12/50\ntela: ' + failure
            on_diagnostic(engine_started=True, trial16=True, low_vram=True, vram_budget='10gb',
                          **minima, **studio.diagnostics.engine.summarize(trace, 1), raw=trace)
            raise ValueError('private-exception')

        self.run_lab.side_effect = fail
        for failure, field, value, text in (
            ('cublasLtMatmul failed with status 15', 'cublas_status', 15, 'cuBLAS 状态码：15'),
            ('alloc_host: VirtualAlloc of 4194304 bytes failed (win32 error 1455, avail_commit=2097152)',
             'alloc_winerror', 1455, 'Windows 分配错误码：1455'),
        ):
            with self.subTest(field=field):
                url = self.start_job()
                self.wait_idle()
                self.assertEqual(self.run_lab.call_args.args[0].size_id, size['id'])
                studio._RECENT.clear()
                restored = self.api.get(url).json()
                self.assertEqual((restored['status'], restored['size_id']), ('failed', 'vertical_single'))
                self.assertNotIn('private', repr(restored))
                log = '\n'.join(self.api.get(url + '/logs').json()['lines'])
                for expected in ('四步单采', '10gb', '空闲显存 234 MiB', '可用内存 5689 MiB',
                                 '可用提交额度 4567 MiB', text):
                    self.assertIn(expected, log)
                self.assertNotIn('private', log)
                with zipfile.ZipFile(io.BytesIO(self.api.get(url + '/diagnostics').content)) as bundle:
                    report = json.loads(bundle.read('任务诊断.json'))
                    self.assertEqual(report['system']['commit_available_mib'], 13042)
                    self.assertEqual(report['engine'][field], value)
                    self.assertEqual({k: report['engine'][k] for k in minima}, minima)
                    self.assertIn(text, bundle.read('任务日志.txt').decode('utf8'))
                    for name in bundle.namelist():
                        self.assertNotIn(b'private', bundle.read(name))
                        self.assertNotIn(b'0123456789_test', bundle.read(name))

    def test_unlisted_dimensions_rejected_before_gpu_or_disk(self):
        for change in ({'width': 1536}, {'height': 864}, {'size_id': '4096x4096'},
                       {'size_id': 'custom_719x1280'}, {'size_id': 'custom_1920x1082'},
                       {'size_id': ''}, {'size_id': None}, {'size_id': ['portrait_hd']},
                       {'trial16': True}, {'vram_budget': '12gb'}):
            for path, payload in (('preflight', self.inputs), ('jobs', self.trial)):
                self.assertEqual(self.api.post(path, json=payload | change).status_code, 422)
        self.run_lab.assert_not_called()
        self.gpu.assert_not_called()

    def test_invalid_inputs_and_missing_consent_never_reach_lab(self):
        for change in (dict(image_id='../0123456789_test.png'), dict(audio_id=self.inputs['image_id']),
                       dict(engine='custom.exe'), dict(confirm_rights=False), dict(confirm_rights='yes')):
            self.assertEqual(self.api.post('preflight', json=self.inputs | change).status_code, 422)
        for body in (self.inputs, dict(self.trial, exclusive_gpu=False), dict(self.trial, confirm_rights=False)):
            self.assertEqual(self.api.post('jobs', json=body).status_code, 422)
        self.user.return_value = {'id': 8}
        self.assertEqual(self.api.post('jobs', json=self.trial).status_code, 422)
        self.run_lab.assert_not_called()

    def test_blocked_gpu_or_engine_rejected_before_material_access(self):
        self.gpu.return_value = dict(available=False, exclusive=False, reason='WSL')
        with patch.object(studio.editor, 'user_upload_dir') as uploads:
            for reason in ('', '引擎未核准'):
                self.ready.return_value = reason
                self.assertEqual(self.api.post('jobs', json=self.trial).status_code, 409)
            uploads.assert_not_called()
        self.run_lab.assert_not_called()

    def test_terms_and_prompt_rejected_before_gpu_reservation(self):
        for prompt in ('a' * 501, 'hello\x00again'):
            self.assertEqual(self.api.post('jobs', json=self.trial | {'prompt': prompt}).status_code, 422)
        self.terms.side_effect = studio.HTTPException(428, '请确认使用许可')
        self.assertEqual(self.api.post('jobs', json=self.trial).status_code, 428)
        self.gpu.assert_not_called()
        self.run_lab.assert_not_called()
        self.assertFalse(studio.busy())

    def test_yield_does_not_steal_or_block_local_voice_queue(self):
        from backend.app import agent_tools
        queue = [(7, 'local-voice')]
        with patch.object(agent_tools, '_GPU_QUEUE', queue), \
                patch.object(studio.managed_comfyui, 'standalone_gpu_lease'):
            with self.assertRaisesRegex(ValueError, '配音'):
                with studio._reserve(lambda: False):
                    self.fail('voice was already running')
            self.assertEqual(queue, [(7, 'local-voice')])
            queue.clear()
            with self.assertRaises(studio.realita_node.NodeError):
                with studio._reserve(lambda: False):
                    self.assertEqual(len(queue), 1)
                    queue.append((7, 'queued-voice'))
                    raise studio.realita_node.NodeError('集群请求显卡')
            self.assertEqual(queue, [(7, 'queued-voice')])

    def test_cancel_holds_slot_and_discards_late_output(self):
        started, release, observed = threading.Event(), threading.Event(), threading.Event()

        def blocked(args, *, cancelled, on_stage, gpu_lease, **kwargs):
            on_stage('正在生成')
            started.set()
            release.wait(5)
            if cancelled():
                observed.set()
            return self.success(args)

        self.run_lab.side_effect = blocked
        try:
            url = self.start_job()
            self.assertTrue(started.wait(2))
            self.assertIn('正在生成', self.api.get(url + '/logs').text)
            self.assertEqual(self.api.get(url + '/diagnostics').status_code, 409)
            self.assertTrue(self.api.get('status').json()['busy'])
            self.user.return_value = {'id': 8}
            self.assertEqual(self.api.post(url + '/cancel').status_code, 404)
            self.user.return_value = {'id': 7}
            self.assertEqual(self.api.post(url + '/cancel').json()['status'], 'canceling')
            self.assertEqual(self.api.post('jobs', json=self.trial).status_code, 409)
        finally:
            release.set()
            self.wait_idle()
        self.assertTrue(observed.is_set())
        self.assertEqual(self.api.get(url).json()['status'], 'canceled')
        self.assertEqual(self.api.get(url + '/diagnostics').status_code, 200)
        self.assertFalse(self.run_lab.call_args.args[0].output.exists())
        self.assertEqual(self.api.get(url + '/clip').status_code, 404)
        self.run_lab.assert_called_once()

    @staticmethod
    def success(args, **kwargs):
        args.output.write_bytes(b'mock clip')
        return dict(generated=True, duration=4.2)

    def test_history_and_download_are_scoped_after_restart(self):
        self.run_lab.side_effect = self.success
        url = self.start_job()
        self.wait_idle()
        self.assertEqual(self.api.get(url).json()['duration'], 4.2)
        studio._RECENT.clear()
        self.assertEqual(self.api.get('status').json()['jobs'][0]['status'], 'completed')
        clip = self.api.get(url + '/clip')
        self.assertEqual(clip.content, b'mock clip')
        self.assertEqual(clip.headers['content-type'], 'video/mp4')
        self.assertIn('no-store', clip.headers['cache-control'])
        self.user.return_value = {'id': 8}
        self.assertEqual(self.api.get('status').json()['jobs'], [])
        for path in (url, url + '/clip'):
            self.assertEqual(self.api.get(path).status_code, 404)

    def test_interrupted_publish_cannot_resurface_as_finished(self):
        key = 'a' * 32
        folder = studio.OUTPUT_DIR / '7'
        folder.mkdir(parents=True)
        (folder / (key + '.pending.mp4')).write_bytes(b'partial')
        self.assertEqual(self.api.get('status').json()['jobs'], [])
        self.assertEqual(self.api.get('jobs/' + key + '/clip').status_code, 404)
        self.assertEqual(self.api.post('jobs', json=self.trial | {'node_lease': True}).status_code, 422)
        self.run_lab.assert_not_called()

    def test_failures_do_not_expose_native_errors(self):
        self.run_lab.side_effect = RuntimeError('private-engine-diagnostics')
        check = self.api.post('preflight', json=self.inputs)
        self.assertEqual(check.status_code, 422)
        url = self.start_job()
        self.wait_idle()
        job = self.api.get(url)
        self.assertEqual(job.json()['status'], 'failed')
        for response in (check, job, self.api.get('status')):
            self.assertNotIn('private-engine-diagnostics', response.text)

    def test_render_watchdog_reasons_survive_restart_and_are_not_reported_as_oom(self):
        for reason, text in [('render_stalled', '未报告新进度'), ('render_limit', '最长运行时限')]:
            self.run_lab.side_effect = studio.realita_c.RenderTimeout(reason)
            url = self.start_job()
            self.wait_idle()
            self.assertIn(text, self.api.get(url).json()['error'])
            studio._RECENT.clear()
            self.assertIn(text, self.api.get(url).json()['error'])
            with zipfile.ZipFile(io.BytesIO(self.api.get(url + '/diagnostics').content)) as z:
                self.assertEqual(json.loads(z.read('任务诊断.json'))['reason'], reason)
                self.assertIn(text, z.read('任务日志.txt').decode())

    def test_failed_report_is_private_after_restart_and_captures_original_version(self):
        def failure(args, on_stage, on_diagnostic, **kw):
            on_stage('正在加载数字人模型与原声', 7)
            on_diagnostic(engine_started=True, trial16=True, vram_budget='12gb',
                          duration_ms=4000, engine_elapsed_ms=1411, engine_exit_code=-1073741819,
                          engine_error='win_access', private='private-argument', engine_stage='sampling')
            raise RuntimeError('private-process-message')

        self.run_lab.side_effect = failure
        self.trial.update(prompt='private-prompt', size_id='vertical_lite')
        url = self.start_job()
        self.wait_idle()
        self.snapshot.assert_called_once()
        job = self.api.get(url).json()
        self.assertTrue(job['diagnostics_available'] and job['diagnostics_persisted'])
        self.assertEqual(job['last_stage'], '正在加载数字人模型与原声')
        self.assertNotIn('engine_exit_code', job)
        self.assertNotIn('private', str(job))
        self.snapshot.return_value = {'release_id': '2026.12.30.1', 'gpu_name': 'private-gpu'}
        studio._RECENT.clear()
        item = self.api.get('status').json()['jobs'][0]
        self.assertEqual(item['status'], 'failed')
        self.assertEqual(item['size_id'], 'vertical_lite')
        self.assertIn('内存访问冲突', item['error'])
        log = self.api.get(url + '/logs')
        self.assertIn('0xC0000005', log.text)
        self.assertIn('12gb', log.text)
        self.assertEqual(log.headers['cache-control'], 'no-store')
        self.snapshot.assert_called_once()
        response = self.api.get(url + '/diagnostics')
        self.assertEqual(response.headers['content-type'], 'application/zip')
        self.assertIn(job['id'], response.headers['content-disposition'])
        self.assertEqual(response.headers['cache-control'], 'no-store')
        with zipfile.ZipFile(io.BytesIO(response.content)) as z:
            self.assertEqual(set(z.namelist()), {'任务日志.txt', '任务诊断.json', '导出时环境.json', '说明.txt'})
            report = json.loads(z.read('任务诊断.json'))
            self.assertEqual(report['engine']['engine_error'], 'win_access')
            self.assertEqual(report['system']['release_id'], '2026.12.29.2')
            self.assertEqual(report['system']['gpu_name'], 'NVIDIA GeForce RTX 5060 Ti')
            self.assertEqual(json.loads(z.read('导出时环境.json'))['release_id'], '2026.12.30.1')
            for file in z.namelist():
                self.assertNotIn(b'private', z.read(file))
                self.assertNotIn(b'0123456789_test', z.read(file))
        self.user.return_value = {'id': 8}
        for endpoint in (url, url + '/logs', url + '/diagnostics', url + '/clip'):
            self.assertEqual(self.api.get(endpoint).status_code, 404)
        self.assertEqual(self.api.get('status').json()['jobs'], [])
        self.assertEqual(self.snapshot.call_count, 2)
        self.run_lab.assert_called_once()

    def test_report_redacts_modified_disk_data_and_detects_interruption(self):
        self.run_lab.side_effect = RuntimeError('private')
        url = self.start_job()
        self.wait_idle()
        path = studio.OUTPUT_DIR / '7/diagnostics' / (url.split('/')[-1] + '.json')
        data = json.loads(path.read_bytes())
        data.update(status='running', events=[[123, 1, 'private-stage']], secret='private-secret',
                    engine={'engine_error': 'private-user', 'path': 'private-file'},
                    system={'release_id': 'private-version'})
        path.write_text(json.dumps(data), encoding='utf8')
        studio._RECENT.clear()
        record = self.api.get(url).json()
        self.assertEqual(record['status'], 'failed')
        self.assertIn('中断', record['error'])
        self.assertNotIn('private', self.api.get(url + '/logs').text)
        with zipfile.ZipFile(io.BytesIO(self.api.get(url + '/diagnostics').content)) as z:
            self.assertNotIn(b'private', z.read('任务诊断.json'))
        for invalid in (b'{}', b'[]', b'?' * 50000, b'{'):
            path.write_bytes(invalid)
            self.assertEqual(self.api.get(url + '/logs').status_code, 404)
            self.assertEqual(self.api.get('status').json()['jobs'], [])

    def test_legacy_clips_and_optional_diagnostic_io_failures(self):
        folder = studio.OUTPUT_DIR / '7'
        folder.mkdir(parents=True)
        key = 'b' * 32
        (folder / (key + '.mp4')).write_bytes(b'old')
        self.assertEqual(self.api.get('jobs/' + key + '/diagnostics').status_code, 404)
        self.assertEqual(self.api.get('jobs/' + key + '/clip').content, b'old')
        (folder / 'diagnostics').touch()
        self.snapshot.side_effect = OSError('private-environment')
        self.run_lab.side_effect = self.success
        url = self.start_job()
        self.wait_idle()
        record = self.api.get(url).json()
        self.assertEqual(record['status'], 'completed')
        self.assertFalse(record['diagnostics_persisted'])
        self.assertEqual(self.api.get(url + '/diagnostics').status_code, 200)
        self.assertEqual(self.api.get(url + '/clip').content, b'mock clip')

    def test_diagnostic_history_limit_never_removes_clips(self):
        self.run_lab.side_effect = self.success
        with patch.object(studio.diagnostics, 'LIMIT', 2):
            urls = []
            for i in range(3):
                urls.append(self.start_job())
                self.wait_idle()
            studio._RECENT.clear()
            self.assertEqual(len(self.api.get('status').json()['jobs']), 2)
            folder = studio.OUTPUT_DIR / '7'
            self.assertEqual(len(list((folder / 'diagnostics').glob('*.json'))), 2)
            for url in urls:
                self.assertEqual(self.api.get(url + '/clip').content, b'mock clip')

    def test_later_diagnostic_recovers_after_transient_write_failure(self):
        folder = studio.OUTPUT_DIR / '7'
        folder.mkdir(parents=True)
        key = 'c' * 32
        journal = studio.diagnostics.Journal(folder, key, 'portrait_hd')
        journal.update(event=('检查素材与原声', 1))
        with patch.object(studio.diagnostics.os, 'replace', side_effect=PermissionError):
            journal.update(event=('校验本机数字人组件与权重', 3))
        self.assertFalse(journal.persisted)
        self.assertEqual(studio.diagnostics.restore(folder, key)['events'][-1][1], 1)
        self.assertFalse(list((folder / 'diagnostics').glob('*.tmp')))
        journal.update(result=('failed', 'invalid'))
        self.assertTrue(journal.persisted)
        self.assertEqual(studio.diagnostics.restore(folder, key)['events'][-1][1], 3)
