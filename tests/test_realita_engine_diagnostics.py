"""Offline: never invoke CUDA, WSL, Tela or the network."""
import tempfile
import unittest
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import realita_c as c, realita_diagnostics as journal, realita_engine_diagnostics as diag


class EngineDiagnosticsTests(unittest.TestCase):
    def test_build_and_strict_readback_filter(self):
        self.assertEqual(diag.ENGINE_BUILD, 'Tela-C-SM89:' + ':'.join(digest[:12] for _, digest in c.BUILD.values()))
        self.assertEqual(diag.DUAL_ENGINE_BUILD,
                         'Tela-C-SM89+SM120:' + ':'.join(digest[:12] for _, digest in c.DUAL_BUILD.values()))
        self.assertEqual(diag.LONG_ENGINE_BUILD,
                         'Tela-C-Long-SM89+SM120:' + ':'.join(digest[:12] for _, digest in c.LONG_BUILD.values()))
        for label in c.ENGINE_PAIRS:
            self.assertEqual(diag.safe_fields({'engine_build': label}), {'engine_build': label})
        self.assertEqual(diag.safe_fields({'engine_build': 'not-this-build', 'trial16': 1, 'engine_exit_code': True,
                                           'vram_budget': 'private', 'prompt': 'private', 'engine_error': [],
                                           'duration_ms': 1800001, 'frames': '123', 'chunks_total': 10}),
                         {'chunks_total': 10})
        self.assertEqual(diag.error_label('private user data'), '')
        self.assertEqual(diag.stage_label(None), '')
        self.assertEqual(diag.safe_fields('private user data'), {})

    def test_selection_and_render_counters_have_separate_bounds(self):
        maximum = dict(start_ms=86399999, duration_ms=1800000, target_frames=43200,
                       part_index=30, part_count=30, frames=7213, chunks=425, chunks_total=425)
        self.assertEqual(diag.safe_fields(maximum), maximum)
        self.assertEqual(diag.safe_fields({k: v + 1 for k, v in maximum.items()}), {})
        self.assertEqual(diag.safe_fields(dict(start_ms=True, part_index=0, part_count=0,
                                               duration_ms='private', target_frames=1.5)), {})
        self.assertEqual(diag.safe_fields(dict(part_index=2, part_count=1)), {'part_count': 1})
        facts = diag.summarize('context_window mode=auto windows=100\n'
                               'window_step phase=joint step=4/4 windows=100\n'
                               'native_chunk 218/219 path=private', 1)
        self.assertEqual((facts['planned_windows'], facts['windows']), (100, 100))
        self.assertEqual((facts['chunks'], facts['chunks_total']), (218, 219))
        self.assertNotIn('private', repr(facts))
        self.assertEqual(diag.summarize('native_chunk 293/293', 1)['chunks_total'], 293)
        self.assertEqual(diag.summarize('native_chunk 425/425', 1)['chunks_total'], 425)
        self.assertNotIn('chunks', diag.summarize('native_chunk 425/426', 1))

    def test_segment_journal_reports_selection_and_current_render_only(self):
        with tempfile.TemporaryDirectory() as temp:
            key = 'a' * 32
            log = journal.Journal(Path(temp), key, 'portrait_hd', seed=123, seed_locked=True)
            log.update(metrics=dict(start_ms=150125, duration_ms=300000, target_frames=7200,
                                    part_count=5, part_index=1, engine_exit_code=0, ledger_verified=True,
                                    chunks=86, chunks_total=86, components_verified=True))
            log.update(event=('第 1/5 段 · 高清细化 · 第 86/86 块', 20))
            log.update(metrics=dict(part_index=2, engine_started=False, engine_error='launch',
                                    prompt='private', audio='private.wav'))
            stage = '第 2/5 段 · 正在加载数字人模型与原声'
            log.update(event=(stage, 21))
            for invalid in ('第 6/5 段 · 正在生成', '第 2/31 段 · 正在生成', '第 1/5 段 · private'):
                log.update(event=(invalid, 22))
            log.update(result=('failed', 'engine'))
            self.assertTrue(log.persisted)
            report = journal.restore(Path(temp), key)
            summary = journal.summary(report)
            self.assertEqual((summary['start_ms'], summary['part_index'], summary['part_count']), (150125, 2, 5))
            self.assertEqual(summary['last_stage'], stage)
            self.assertTrue(summary['seed_locked'])
            self.assertEqual(report['engine']['target_frames'], 7200)
            self.assertTrue(report['engine']['components_verified'])
            self.assertFalse({'engine_exit_code', 'ledger_verified', 'chunks', 'chunks_total'} & report['engine'].keys())
            text = '\n'.join(journal.lines(report))
            self.assertIn('从 150.125 秒开始，时长 300.000 秒', text)
            self.assertIn('第 2/5 段', text)
            self.assertIn('第 1/5 段 · 高清细化', text)
            self.assertNotIn('private', repr(report))

    def test_known_errors_and_unknown_exit_do_not_echo_text(self):
        for line, expected in [
            ('no kernel image is available for execution on the device', 'cuda_arch'),
            ('cudaErrorInvalidDeviceFunction', 'cuda_arch'),
            ('the provided PTX was compiled with an unsupported toolchain', 'cuda_driver'),
            ('CUDA driver version is insufficient for CUDA runtime version', 'cuda_driver'),
            ('H3 history: insufficient pinned host memory', 'host_oom'),
            ('stream lab: incompatible execution plan', 'stream_plan'),
            ('invalid H3 latent grid or prompt boundaries', 'stream_plan'),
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

    def test_tokenizer_failures_identify_shared_resource_without_leaking_paths(self):
        prefix = 'schedule source=explicit --knots steps=4 shift=5/3\ntela: '
        for message in ('tokenizer not found: pass --tokenizer <dir> pointing to qwen2-tokenizer',
                        'tokenizer not found (missing vocab.json): D:/private-user/数字人',
                        'tokenizer: cannot open D:/private-user/merges.txt',
                        'tokenizer: malformed vocab.json in D:/private-user/'):
            with self.subTest(message=message):
                facts = diag.summarize(prefix + message, 1)
                self.assertEqual(facts['engine_stage'], 'schedule')
                self.assertEqual(facts['engine_error'], 'tokenizer')
                self.assertIn('分词器', diag.error_label(facts['engine_error']))
                self.assertNotIn('private-user', repr(facts))
        self.assertEqual(diag.summarize(prefix + 'unrelated error', 1)['engine_error'], 'unknown_exit')

    def test_single_pass_reports_decode_without_a_stream_handoff(self):
        trace = 'window_step phase=joint step=4/4 windows=2\ndecode video_vae: private.safetensors'
        facts = diag.summarize(trace, 1)
        self.assertEqual(facts['engine_stage'], 'decode')
        self.assertNotIn('private', repr(facts))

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

    def test_first_window_is_not_assumed_complete_and_vram_warning_is_not_oom(self):
        trace = ''
        for line, stage in (
            ('model checkpoint=D:/private/weights', 'model'),
            ('dit_load budget_mib=11326 refiner=pinned resident=27/50 heap_used_mib=18504.0', 'dit_load'),
            ('schedule source=explicit --knots steps=6 shift=12/3', 'schedule'),
            ('text_encoder prefix=miss', 'text_encode'),
            ('text_weights host=mmap gb=25.59 slot_mb=465.3 pieces=53', 'text_encode'),
            ('cache prompt=miss sheet=miss guide=miss sound=miss', 'encode'),
            ('audio_refs count=1 mode=forced ref_t=235', 'audio'),
            ('context_window mode=explicit total_t=42 (141f) W=32 (107f) S=25 O=7 windows=2', 'window_plan'),
            ('dit_stream warning: tight VRAM even at resident=0 (peak_mib=12500.0 usable_mib=11326.0)', 'dit_plan'),
            ('dit_stream resident=0/50 streamed=50 ring=block', 'dit_ready'),
        ):
            trace += line + '\r\n'
            facts = diag.summarize(trace, 1)
            self.assertEqual(facts['engine_stage'], stage)
            self.assertTrue(diag.stage_label(stage))
            self.assertEqual(facts['engine_error'], 'unknown_exit')
            self.assertNotIn('windows', facts)
            self.assertNotIn('window_step', facts)
            self.assertNotIn('private', repr(facts))
        self.assertEqual(facts['planned_windows'], 2)
        self.assertEqual(facts['dit_budget_mib'], 11326)
        self.assertTrue(facts['dit_tight_vram'])
        self.assertEqual((facts['dit_resident'], facts['dit_blocks']), (0, 50))
        for step in range(1, 5):
            trace += f'window_step phase=joint step={step}/4 windows=2 ms=100.2\n'
            facts = diag.summarize(trace, 1)
            self.assertEqual((facts['engine_stage'], facts['window_step'], facts['windows']), ('sampling', step, 2))
        trace += 'native_handoff low_windows=2 high_t=42\ndit_stream resident=4/50 streamed=46\n'
        facts = diag.summarize(trace, 0)
        self.assertEqual(facts['engine_stage'], 'handoff')
        self.assertEqual(facts['dit_resident'], 0)
        self.assertNotIn('engine_error', facts)

    def test_numeric_library_failure_and_virtual_alloc(self):
        for operation in ('cublasLtMatmul', 'cublasLtCreate', 'cublasLtMatmulDescCreate', 'BIAS_POINTER'):
            facts = diag.summarize('warning: out of memory\ntela: ' + operation + ' failed with status 15', 1)
            self.assertEqual(facts['engine_error'], 'cuda_libraries')
            self.assertEqual(facts['cublas_status'], 15)
            self.assertEqual(facts['last_error_source'], 'blas')
        facts = diag.summarize('tela: dense_gemm: cuBLASLt has no algorithm for 32 x 64 x 512 (private)', 1)
        self.assertEqual(facts['engine_error'], 'cublas_no_algorithm')
        self.assertNotIn('private', repr(facts))
        alloc = 'tela: alloc_host: VirtualAlloc of 1048577 bytes failed (win32 error 1455, avail_commit=1048575)'
        facts = diag.summarize(alloc, 1)
        self.assertEqual(facts['engine_error'], 'win_virtual_alloc')
        self.assertEqual(facts['last_error_source'], 'host')
        self.assertEqual(facts['alloc_winerror'], 1455)
        self.assertEqual(facts['alloc_request_mib'], 2)
        self.assertEqual(facts['avail_commit_mib'], 0)
        for ignored in (diag.summarize(alloc, 0), diag.summarize(alloc, 1, killed=True)):
            self.assertNotIn('alloc_winerror', ignored)
            self.assertNotIn('engine_error', ignored)

    def test_only_known_native_source_location_survives(self):
        tail = r':1209: cudaGetLastError(): unknown error'
        facts = diag.summarize('tela: ' + r'C:\private\out of memory\dit_sampler.cpp' + tail, 1)
        self.assertEqual((facts['native_unit'], facts['native_line']), ('dit_sampler.cpp', 1209))
        self.assertEqual(facts['last_error_source'], 'cuda')
        self.assertNotEqual(facts['engine_error'], 'oom')
        self.assertNotIn('private', repr(facts))
        for source in ('private.cpp', 'secret_dit_sampler.cpp', '/private/abc.cu', '/private/secret.wav'):
            facts = diag.summarize('tela: ' + source + tail, 1)
            self.assertNotIn('native_unit', facts)
            self.assertNotIn('native_line', facts)
        self.assertEqual(diag.safe_fields(dict(native_unit='private.cu', native_line=100000)), {})

    def test_unclassified_terminal_error_and_no_log_stay_distinct(self):
        log = ('model checkpoint=C:/private/out of memory.safetensors\n'
               'prompt: cublasLtMatmul failed with status 13\n'
               'warning: cudaErrorInvalidDeviceFunction\n')
        self.assertEqual(diag.summarize(log, 1)['engine_error'], 'unknown_exit')
        log += 'tela: out of memory\ntela: sampler: unknown issue C:/private/person.wav\n'
        facts = diag.summarize(log, 1)
        self.assertEqual(facts['engine_error'], 'unknown_exit')
        self.assertEqual(facts['last_error_source'], 'sampler')
        self.assertTrue(diag.source_label('sampler'))
        self.assertTrue(facts['has_tela_error'])
        self.assertFalse(facts['log_empty'])
        self.assertNotIn('private', repr(facts))
        self.assertNotIn('cublas_status', facts)
        for trace in ('', '\r\n', None):
            empty = diag.summarize(trace, 1)
            self.assertEqual(empty['engine_error'], 'unknown_exit')
            self.assertTrue(empty['log_empty'])
            self.assertFalse(empty['has_tela_error'])
            self.assertNotIn('last_error_source', empty)
        for non_blas in ('my_script failed with status 8', 'cublasLtMatmul failed with status 12345678'):
            facts = diag.summarize('tela: ' + non_blas, 1)
            self.assertEqual(facts['engine_error'], 'unknown_exit')
            self.assertNotIn('cublas_status', facts)

    def test_cuda_failure_classes_and_resource_whitelist(self):
        for message, expected in (
            ('cudaErrorLaunchTimeout', 'cuda_timeout'),
            ('too many resources requested for launch', 'cuda_launch'),
            ('CUDA_ERROR_NVLINK_UNCORRECTABLE', 'cuda_hardware'),
            ('Heap: driver failed: CUDA_ERROR_UNSUPPORTED_PTX_VERSION', 'cuda_driver'),
            ('mma_fp4 requires a build with Blackwell sm_120/sm_121 support', 'cuda_arch'),
            ('CUDA_ERROR_INVALID_PTX', 'cuda_runtime'),
        ):
            facts = diag.summarize('tela: ' + message, 1)
            self.assertEqual(facts['engine_error'], expected)
            self.assertTrue(diag.error_label(expected))
        for budget in ('8gb', '10gb', '12gb', '16gb'):
            metrics = dict(gpu_min_free_mib=0, ram_min_available_mib=2356, commit_min_available_mib=23145,
                           resource_samples=86400, vram_budget=budget)
            self.assertEqual(diag.safe_fields(metrics), metrics)
        self.assertEqual(diag.safe_fields(dict(gpu_min_free_mib=2**21+1, ram_min_available_mib=2**26+1,
                                              commit_min_available_mib=2**26+1, resource_samples=86401,
                                              has_tela_error=1, alloc_winerror=-1, avail_commit_mib='private',
                                              cublas_status=1000, last_error_source='private', vram_budget='11gb',
                                              dit_tight_vram='False', dit_blocks=10000)), {})
        self.assertEqual(diag.source_label('private'), '')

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
                patch.object(c, '_engine_build', return_value=diag.ENGINE_BUILD), patch.object(c, 'readiness', return_value=''), \
                patch.object(c.media, 'prepare_c', return_value=dict(frame_count=107, target_frames=96, duration=4)), \
                patch.object(c.lab, '_trial_lock', return_value=nullcontext()), patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_preflight', return_value=dict(available=True, trial16=True, free_mib=15000)), \
                patch.object(c.lab, '_check_node'), patch.object(c.subprocess, 'Popen', side_effect=launch):
            args = Namespace(action='run', confirm_rights=True, exclusive_gpu=True, image=None, audio=None,
                             prompt='private prompt')
            with self.assertRaisesRegex(ValueError, '显卡架构') as caught:
                c.run_checked(args, on_diagnostic=facts.update, gpu_lease=nullcontext, node_lease=lambda **kw: nullcontext(),
                              on_stage=Mock(), check_desktop=Mock())
            self.assertFalse(list((Path(temp) / 'runtime/temp').iterdir()))
            self.assertNotIn('private', str(caught.exception) + repr(facts))
            self.assertEqual(facts['vram_budget'], '12gb')
            self.assertEqual(facts['engine_build'], diag.ENGINE_BUILD)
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
