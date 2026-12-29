"""Offline boundary tests for the private Realita adapter. No model or GPU required."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from backend.app import realita_lab as lab


class LabTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tela, self.models = self.root / 'shared', self.root / 'models'

    def test_inventory(self):
        manifest = json.loads(Path(lab.__file__).with_name('realita_weights.json').read_text())
        for key, spec in manifest['components'].items():
            data = key.encode()
            spec.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
            owner = self.tela if key in ('condition_vae', 'audio_vae') else self.models
            path = owner / spec['path']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        with patch.object(Path, 'read_text', return_value=json.dumps(manifest)):
            report, paths = lab.inventory(self.models, self.tela, verify=True)
            self.assertTrue(report['weights_verified'])
            self.assertFalse(lab.inventory(self.models, self.tela, verify=False)[0]['weights_verified'])
            self.assertEqual(report['components']['audio_vae']['source'], 'tela')
            paths['dit'].write_bytes(b'bad')
            paths['text_encoder'].unlink()
            paths['video_vae'].write_bytes(b'')
            report, _ = lab.inventory(self.models, self.tela, verify=True)
            self.assertFalse(report['weights_verified'])
            self.assertEqual(report['components']['dit']['status'], 'invalid_hash')
            self.assertEqual(report['components']['text_encoder']['status'], 'missing')
            self.assertEqual(report['components']['video_vae']['status'], 'invalid_size')
            self.assertEqual(report['missing_bytes'], len('dittext_encodervideo_vae'))

    def test_concurrent_cli_rejected_and_released(self):
        code = ('import sys; from pathlib import Path; from backend.app.realita_lab import _trial_lock\n'
                'try:\n with _trial_lock(Path(sys.argv[1])): pass\n'
                'except ValueError: sys.exit(7)')
        cmd = [sys.executable, '-B', '-c', code, str(self.root)]
        with lab._trial_lock(self.root):
            self.assertEqual(7, subprocess.run(cmd, cwd=lab.ROOT, timeout=20).returncode)
        self.assertEqual(0, subprocess.run(cmd, cwd=lab.ROOT, timeout=20).returncode)

    def test_no_inherited_api_keys_or_proxy(self):
        with patch.dict(os.environ, SystemRoot=str(self.root), TEST_API_KEY='placeholder',
                        HTTPS_PROXY='placeholder', H3_DIT_PINNED_CACHE_MIB='9999999'):
            env = lab._engine_env(self.root)
            self.assertFalse({'TEST_API_KEY', 'HTTPS_PROXY', 'H3_DIT_PINNED_CACHE_MIB'} & env.keys())
            self.assertEqual(env['TMP'], str(self.root))
            self.assertEqual(env['H3_INT8_WEIGHT_CACHE'], '0')

    def test_4090_request(self):
        models = dict.fromkeys((*lab.NATIVE_MODELS, 'tokenizer'), self.root)
        with patch.object(lab, '_portrait', return_value={}), patch.object(lab, '_driving_pcm'):
            request = lab.build_request(dict(width=288, height=512, frame_count=39), self.root,
                                        models, ffmpeg=self.root)
        self.assertEqual(request['dit_weight_cache_mib'], 10240)
        self.assertEqual(request['dit_weight_cache_reserve_mib'], 6144)
        self.assertFalse(request['async_vae'])
        self.assertTrue(request['force_vae'] and request['driving_audio'])

    def test_metrics_are_optional_and_filtered(self):
        metrics = dict(wall_s=8.125, text_encode_s=None, condition_encode_s=-1, ttff_s=True,
                       vram_mib={'peak': 14500, 'path': 'private'}, chunk_reports=['private'],
                       nvfp4_backend='sm89_nvfp4_int8_tc', e2e_stream_fps=float('nan'))
        self.assertEqual(lab._native_metrics(metrics), dict(wall_s=8.125, vram_peak_mib=14500,
                                                          nvfp4_backend='sm89_nvfp4_int8_tc'))
        self.assertEqual(lab._native_metrics(dict(nvfp4_backend='private', wall_s='private')), {})

    def _args(self):
        exe = self.root / 'h3_stream_daemon.exe'
        exe.touch()
        return SimpleNamespace(action='run', models=self.models, tela=self.tela, engine=exe,
                               bin=self.root, output=self.root / 'result.mp4', confirm_rights=True,
                               exclusive_gpu=True, image=self.root / 'photo.png', audio=self.root / 'speech.wav')

    def test_shared_guards(self):
        args = self._args()
        used = self.root / 'used.mp4'
        used.write_bytes(b'original')
        with patch.object(lab, '_gpu_check') as check, patch.object(lab, 'inventory') as scan:
            for invalid in (dict(confirm_rights=False), dict(confirm_rights='false'), dict(exclusive_gpu=False),
                            dict(output=used), dict(output=self.root / 'x.avi'), dict(engine=None),
                            dict(action='prepare', confirm_rights=False), dict(action='other')):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    lab.run_checked(SimpleNamespace(**{**vars(args), **invalid}))
            with self.assertRaises(InterruptedError):
                lab.run_checked(args, cancelled=lambda: True)
            check.assert_not_called()
            scan.assert_not_called()
        self.assertEqual(used.read_bytes(), b'original')

    def test_prepare_never_acquires_gpu(self):
        args = self._args()
        args.action, args.engine, args.output, args.exclusive_gpu = 'prepare', None, None, False
        report = dict(components={'tokenizer': {'status': 'verified'}}, weights_verified=False)
        info = dict(duration=1.625, target_frames=39, frame_count=39)
        stages = []
        with patch.object(lab, 'ROOT', self.root), patch.object(lab, '_gpu_check') as check, \
                patch.object(lab, 'inventory', return_value=(report, {})) as scan, \
                patch.object(lab.media, 'prepare', return_value=info), \
                patch.object(lab, 'build_request', return_value=dict(width=288, height=512)), \
                patch.object(lab, '_run_engine') as run:
            result = lab.run_checked(args, on_stage=stages.append, gpu_lease=lambda: self.fail('leased'))
            self.assertFalse(result['generated'])
            self.assertFalse(scan.call_args.kwargs['verify'])
            self.assertIn('准备数字人驱动数据', stages)
            check.assert_not_called()
            run.assert_not_called()

    def test_reap_before_unlock_and_release_on_all_exits(self):
        args = self._args()
        report = dict(components={'tokenizer': {'status': 'verified'}}, weights_verified=True)

        @contextmanager
        def hold(name):
            events.append(name)
            try:
                yield
            finally:
                events.append('release ' + name)

        def launch(*args, **kwargs):
            events.append('start')
            if case == 'oom':
                kwargs['stderr'].write(b'CUDA out of memory: private location')
            return child

        def wait(timeout=None):
            if timeout is None:
                events.append('reap')
                return
            if case in ('cancel', 'timeout', 'wsl', 'wsl_failure', 'lease_lost'):
                events.append('poll')
                raise subprocess.TimeoutExpired('mock', timeout)
            return 1 if case == 'oom' else 0

        for case in ('cancel', 'timeout', 'wsl', 'wsl_failure', 'lease_lost', 'oom', 'ok'):
            events = []
            child = Mock()
            busy = case not in ('oom', 'ok')
            child.poll.return_value = None if busy else 0
            child.wait.side_effect = wait
            child.kill.side_effect = lambda: events.append('kill')
            with self.subTest(case=case), patch.object(lab, 'ROOT', self.root), \
                    patch.object(lab, '_gpu_check', return_value=21000) as check, \
                    patch.object(lab, 'inventory', return_value=(report, {})) as scan, \
                    patch.object(lab.media, 'prepare', return_value={}), \
                    patch.object(lab, 'build_request', return_value={}), \
                    patch.object(lab, '_trial_lock', side_effect=lambda _: hold('lock')), \
                    patch.object(lab, '_engine_env', return_value={}), \
                    patch.object(lab, '_wsl_running', return_value=case == 'wsl') as wsl, \
                    patch.object(lab, 'time') as clock, \
                    patch.object(lab.subprocess, 'Popen', side_effect=launch), \
                    patch.object(lab, '_deliver', return_value={'native': {'wall_s': 2}}) as deliver:
                clock.monotonic.side_effect = [0, 0, 901 if case == 'timeout' else 3]
                if case == 'wsl_failure':
                    wsl.side_effect = OSError('private location')
                options = dict(cancelled=lambda: case == 'cancel' and 'poll' in events,
                               gpu_lease=lambda: hold('lease'), on_stage=events.append)
                if case == 'lease_lost':
                    guard = Mock()
                    guard.check.side_effect = ValueError('private location')
                    options['node_lease'] = guard
                if case == 'ok':
                    result = lab.run_checked(args, **options)
                    self.assertTrue(result['generated'])
                    self.assertEqual(result['native']['wall_s'], 2)
                    deliver.assert_called_once()
                else:
                    exc = InterruptedError if case == 'cancel' else ValueError
                    message = {'cancel': '取消', 'timeout': '超时', 'oom': '显存'}.get(case, 'WSL')
                    with self.assertRaisesRegex(exc, message) as raised:
                        lab.run_checked(args, **options)
                    self.assertNotIn('private', str(raised.exception))
                    deliver.assert_not_called()
                self.assertTrue(scan.call_args.kwargs['verify'])
                self.assertEqual(check.call_count, 2)
                if case == 'lease_lost':
                    guard.check.assert_called_once()
                    check.assert_called_with(guard)
                self.assertEqual(wsl.called, case in ('wsl', 'wsl_failure'))
                self.assertEqual(events[events.index('lease'):events.index('release lease') + 1],
                                 ['lease', 'lock', '正在生成数字人画面', 'start']
                                 + (['poll', 'kill'] if busy else [])
                                 + ['reap', 'release lock', 'release lease'])

    def test_wsl_blocks_native_gpu(self):
        with patch.object(lab.sys, 'platform', 'win32'), patch.dict(os.environ, SystemRoot=str(self.root)), \
                patch.object(Path, 'exists', return_value=True), \
                patch.object(lab.subprocess, 'check_output', return_value='RayWorker'.encode('utf-16-le')) as cmd:
            with self.assertRaisesRegex(ValueError, 'WSL'):
                lab._gpu_check()
            cmd.assert_called_once()

    def test_preflight_is_advisory_and_never_claims_a_lease(self):
        with patch.object(lab, '_gpu_check', return_value=21000):
            self.assertEqual(lab._gpu_preflight(), dict(available=True, free_mib=21000, exclusive=False))
        for error in (ValueError('WSL 正在运行'), OSError('private path'), subprocess.TimeoutExpired('cmd', 10)):
            with patch.object(lab, '_gpu_check', side_effect=error):
                info = lab._gpu_preflight()
                self.assertFalse(info['available'])
                self.assertNotIn('private path', info['reason'])

    def test_busy_gpu_stops_before_reading_inputs(self):
        exe = self.root / 'h3_stream_daemon.exe'
        exe.touch()
        with patch.object(lab, '_gpu_check', side_effect=ValueError('WSL 正在运行')), \
                patch.object(lab, 'inventory') as scan, patch.object(lab, '_trial') as trial:
            code = lab.main(['run', '--engine', str(exe), '--image', 'p.png', '--audio', 'a.wav',
                             '--confirm-rights', '--exclusive-gpu', '--output', str(self.root / 'clip.mp4')])
            self.assertEqual(code, 1)
            scan.assert_not_called()
            trial.assert_not_called()

    @patch.object(lab, '_gpu_check', return_value=21000)
    def test_generation_does_not_run_from_incomplete_model_set(self, _check):
        exe = self.root / 'h3_stream_daemon.exe'
        exe.touch()
        with patch.object(lab, '_trial') as trial:
            code = lab.main(['run', '--engine', str(exe), '--models', str(self.models), '--tela', str(self.tela),
                             '--image', 'p.png', '--audio', 'a.wav', '--confirm-rights', '--exclusive-gpu',
                             '--output', str(self.root / 'clip.mp4')])
            self.assertEqual(code, 1)
            trial.assert_not_called()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'requires FFmpeg and FFprobe')
    def test_raw_delivery(self):
        tools = {name: Path(shutil.which(name)) for name in ('ffmpeg', 'ffprobe')}
        image, audio = self.root / 'face.png', self.root / 'audio.wav'
        Image.new('RGB', (160, 320)).save(image)
        with wave.open(str(audio), 'wb') as f:
            f.setparams((2, 2, 48000, 0, 'NONE', 'NONE'))
            f.writeframes(b'\x00\x01\x00\x02' * 48001)
        folder = self.root / 'job'
        info = lab.media.prepare(image, audio, folder, **tools)
        target = self.root / 'result.mp4'
        req = dict(width=160, height=320, frames=info['frame_count'])
        metrics = dict(**req, status='streaming_complete', driving_audio=True, streaming_vae=True)
        report = folder / 'streaming_metrics.json'
        raw = folder / 'video.rgb'
        def deliver():
            return lab._deliver(folder, req, info, target, **tools)

        data = b'\x1a\x10\x06' * (160 * 320 * metrics['frames'])
        raw.write_bytes(data)
        for bad in ({}, {'driving_audio': False}, {'streaming_vae': False}, {'frames': 38}, {'status': 'error'}):
            if bad:
                report.write_text(json.dumps({**metrics, **bad}))
            with self.assertRaisesRegex(ValueError, '原声驱动'):
                deliver()
        report.write_text(json.dumps(metrics))
        raw.write_bytes(data[:-1])
        with self.assertRaisesRegex(ValueError, '不完整'):
            deliver()
        self.assertFalse(target.exists())
        raw.write_bytes(data)
        result = deliver()
        self.assertEqual((result['source_frames'], result['frame_count'], result['audio_source']),
                         (39, 25, 'original'))
        self.assertTrue(target.is_file())
