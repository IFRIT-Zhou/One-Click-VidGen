"""Offline: never invoke CUDA, WSL, Tela or the network."""
import tempfile
import unittest
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import realita_c as c, realita_engine_diagnostics as diag


class EngineDiagnosticsTests(unittest.TestCase):
    def test_build_and_strict_readback_filter(self):
        self.assertEqual(diag.ENGINE_BUILD, 'Tela-C-SM89:' + ':'.join(digest[:12] for _, digest in c.BUILD.values()))
        self.assertEqual(diag.safe_fields({'engine_build': 'not-this-build', 'trial16': 1, 'engine_exit_code': True,
                                           'vram_budget': 'private', 'prompt': 'private', 'engine_error': [],
                                           'duration_ms': 200000, 'frames': '123', 'chunks_total': 10}),
                         {'chunks_total': 10})
        self.assertEqual(diag.error_label('private user data'), '')
        self.assertEqual(diag.stage_label(None), '')
        self.assertEqual(diag.safe_fields('private user data'), {})

    def test_known_errors_and_unknown_exit_do_not_echo_text(self):
        for line, expected in [
            ('no kernel image is available for execution on the device', 'cuda_arch'),
            ('cudaErrorInvalidDeviceFunction', 'cuda_arch'),
            ('the provided PTX was compiled with an unsupported toolchain', 'cuda_driver'),
            ('CUDA driver version is insufficient for CUDA runtime version', 'cuda_driver'),
            ('H3 history: insufficient pinned host memory', 'host_oom'),
            ('stream lab: incompatible execution plan', 'stream_plan'),
            ('FP8 path unavailable', 'stream_attention'),
            ('cudaErrorMemoryAllocation', 'cuda_oom'), ('std::bad_alloc', 'host_oom'),
            ('out of memory', 'oom'), ('an illegal memory access was encountered', 'cuda_access'),
            ('no CUDA-capable device is detected', 'cuda_device'), ('No space left on device', 'disk_full'),
            ('CUBLAS_STATUS_EXECUTION_FAILED', 'cuda_libraries'), ('unclassified failure', 'unknown_exit'),
        ]:
            with self.subTest(expected=expected, line=line):
                facts = diag.summarize('private-prompt\nC:/private-user/' + line, 1)
                self.assertEqual(facts['engine_error'], expected)
                self.assertTrue(diag.error_label(expected))
                self.assertNotIn('private', repr(facts))
        self.assertNotIn('engine_error', diag.summarize('out of memory', 0))
        self.assertNotIn('engine_error', diag.summarize('out of memory', 1, killed=True))
        for code in (0xC0000005, -1073741819):
            facts = diag.summarize('', code)
            self.assertEqual(facts['engine_exit_code'], code)
            self.assertEqual(facts['engine_error'], 'win_access')

    def test_counter_and_oom_snapshots_without_private_processes(self):
        log = ('window_step phase=joint step=4/4 windows=6\nlatent_upscaler src=576x768 dst=1056x1408\n'
               'native_handoff low_windows=6\nnative_chunk 12/29 host=private\n'
               'GPU 0 (private) out of memory: 0.5 / 16.0 GiB free (15.5 GiB used) [cudaMalloc]\n'
               '  1578 2,000 MiB private-process.exe\n')
        self.assertEqual(diag.summarize(log, 1), {
            'engine_stage': 'stream', 'window_step': 4, 'windows': 6, 'chunks': 12, 'chunks_total': 29,
            'engine_exit_code': 1, 'engine_killed': False, 'engine_error': 'cuda_oom',
            'oom_free_mib': 512, 'oom_total_mib': 16384,
        })

    def test_exit_captured_before_private_directory_cleanup(self):
        facts = {}
        proc = Mock(returncode=1)
        proc.poll.return_value = 1
        def launch(*args, stdout, **kwargs):
            stdout.write(b'private prompt\nnative_chunk 1/7\nno kernel image is available\n')
            stdout.flush()
            return proc

        with tempfile.TemporaryDirectory() as temp, patch.object(c, 'ROOT', Path(temp)), \
                patch.object(c.shutil, 'disk_usage', return_value=Namespace(free=5*1024**3)), \
                patch.object(c, '_engine_error', return_value=''), patch.object(c, 'readiness', return_value=''), \
                patch.object(c.media, 'prepare_c', return_value=dict(frame_count=107, target_frames=96, duration=4)), \
                patch.object(c.lab, '_trial_lock', return_value=nullcontext()), patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_preflight', return_value=dict(available=True, trial16=True, free_mib=15000)), \
                patch.object(c.lab, '_check_node'), patch.object(c.subprocess, 'Popen', side_effect=launch):
            args = Namespace(action='run', confirm_rights=True, exclusive_gpu=True, image=None, audio=None,
                             prompt='private prompt')
            with self.assertRaisesRegex(ValueError, '显卡架构') as caught:
                c.run_checked(args, on_diagnostic=facts.update, gpu_lease=nullcontext, node_lease=nullcontext,
                              on_stage=Mock(), check_desktop=Mock())
            self.assertFalse(list((Path(temp) / 'runtime/temp').iterdir()))
            self.assertNotIn('private', str(caught.exception) + repr(facts))
            self.assertEqual(facts['vram_budget'], '12gb')
            self.assertTrue(facts['trial16'] and facts['engine_started'] and facts['engine_verified'])
            self.assertEqual(facts['engine_exit_code'], 1)
            self.assertEqual(facts['engine_error'], 'cuda_arch')
            self.assertEqual(facts['engine_stage'], 'stream')
            self.assertEqual(facts['duration_ms'], 4000)
            self.assertEqual(facts['target_frames'], 96)
            self.assertGreaterEqual(facts['engine_elapsed_ms'], 0)

    def test_launch_refusal_and_lease_recall_distinction(self):
        gate, proc = Mock(), Mock(returncode=1)
        gate.check_live.side_effect = ValueError('recalled')
        proc.poll.return_value = None
        failure = OSError('private path')
        failure.winerror = 126
        with tempfile.TemporaryDirectory() as temp, patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_check', return_value=21000), \
                patch.object(c.subprocess, 'Popen', side_effect=[failure, proc]):
            for i, expected in enumerate((OSError, ValueError)):
                work = Path(temp) / str(i)
                work.mkdir()
                facts = {}
                with self.assertRaises(expected):
                    c._render(*c.components(), work, 107, gate, None, Mock(), Mock(), on_diagnostic=facts.update)
                if i == 0:
                    self.assertFalse(facts['engine_started'])
                    self.assertEqual(facts['winerror'], 126)
                    self.assertEqual(facts['engine_error'], 'launch')
                else:
                    self.assertTrue(facts['engine_killed'])
                    self.assertNotIn('engine_error', facts)
                    self.assertFalse(facts['trial16'])
                    self.assertEqual(facts['vram_budget'], '16gb')
                    proc.kill.assert_called_once()
                    proc.wait.assert_called_once()

    def test_success_and_audit_still_run_even_when_reporting_fails(self):
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        facts = {}
        def callback(**update):
            facts.update(update)
            raise OSError('diagnostics unavailable')
        with tempfile.TemporaryDirectory() as temp, patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_preflight', return_value=dict(available=True, free_mib=21000)), \
                patch.object(c.lab, '_check_node'), patch.object(c.subprocess, 'Popen', return_value=proc), \
                patch.object(c, '_audit', side_effect=[None, ValueError('ledger')]) as audit:
            for i in range(2):
                work = Path(temp) / str(i)
                work.mkdir()
                with self.assertRaisesRegex(ValueError, 'ledger') if i else nullcontext():
                    c._render(*c.components(), work, 107, None, None, Mock(), Mock(), on_diagnostic=callback)
                self.assertIs(facts['ledger_verified'], i == 0)
                self.assertEqual(facts['engine_exit_code'], 0)
            self.assertEqual(facts['engine_error'], 'ledger_mismatch')
            self.assertEqual(audit.call_count, 2)
