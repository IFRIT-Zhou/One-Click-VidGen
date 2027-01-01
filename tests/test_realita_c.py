"""Offline contract tests. Never launch a GPU, WSL or a cloud request."""
import hashlib
import os
import tempfile
import unittest
import wave
from argparse import Namespace
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import realita_c as c


def trace(frames):
    chunks = (frames - 5) // 17 + 1
    t = (chunks - 1) * 5 + 2
    windows = {107: 1, 124: 2, 481: 6, 1229: 15, 1450: 17, 3711: 44, 4969: 59, 7213: 85}[frames]
    ticks = round(frames * 40 / 24)
    return '\n'.join([
        'schedule source=explicit --knots steps=6 shift=12/3 s0=first',
        'audio_refs count=1 mode=forced ref_t=1',
        *([] if windows == 1 else [f'window_step phase=joint step={i}/4 windows={windows}' for i in range(1,5)]),
        f'latent_upscaler src=576x768 dst=1056x1408 t={t} ms=100',
        f'native_handoff low_windows={windows} high_t={t} audio_t={ticks} history=continuous',
        'audio_refs count=1 mode=forced ref_t=1',
        f'stream_source locked_ticks={ticks} omit_extra_reference_rows=2',
        'stream_buffers pinned=1024 device=4096 prefetch=100',
        *(f'native_chunk {i}/{chunks}' for i in range(1, chunks + 1)),
        f'native_stream mode=fp8 chunks={chunks} denoise={chunks*2} commits={chunks-1} ms=1',
        'clip i=1/1 guide=none out=raw.mp4 hit=0'
    ])


class DesktopTrialTests(unittest.TestCase):
    def setUp(self):
        def mock(obj, name, **kwargs):
            ctx = patch.object(obj, name, **kwargs)
            self.addCleanup(ctx.stop)
            return ctx.start()
        ctx = patch.dict(os.environ, SystemRoot='system')
        self.addCleanup(ctx.stop)
        ctx.start()
        mock(c.lab.sys, 'platform', new='win32')
        self.wsl = mock(c.lab, '_wsl_running', return_value=False)
        self.probe = mock(c.subprocess, 'check_output')

    def probe_trial(self, row):
        self.probe.side_effect = [b'15000', row]
        return c.lab._gpu_preflight(c_trial=True)

    def test_detect_single_fp8_card_by_total_not_free(self):
        for total, low_vram, trial16 in (
                (8192, True, False), (12288, True, False), (15359, True, False),
                (15360, True, True), (16384, True, True), (16385, True, False),
                (19999, True, False), (20000, False, False), (24564, False, False)):
            with self.subTest(total=total):
                result = self.probe_trial(f'{total}, 7400, 12, 8.9'.encode())
                self.assertTrue(result['available'])
                self.assertIs(result['low_vram'], low_vram)
                self.assertIs(result['trial16'], trial16)
                self.assertFalse(result['exclusive'])
                self.assertIn('建议', result['warning'])
                self.assertNotIn('reason', result)

    def test_free_memory_is_advisory_at_14_gib_even_on_larger_cards(self):
        for total in (16384, 24564):
            for free in (0, 13999, 14000, 14335, 14336, 15000):
                with self.subTest(total=total, free=free):
                    result = self.probe_trial(f'{total}, {free}, 0, 12.0'.encode())
                    self.assertTrue(result['available'])
                    self.assertEqual(result['free_mib'], free)
                    self.assertEqual('warning' in result, free < 14336)
                    if free < 14336:
                        self.assertIn('14 GiB', result['warning'])
        self.probe.side_effect = [b'20000']
        result = c.lab._gpu_preflight(c_trial=True)
        self.assertTrue(result['available'])
        self.assertFalse(result['low_vram'] or result['trial16'])
        self.assertNotIn('warning', result)

    def test_utilization_is_optional_telemetry_never_admission(self):
        for usage in ('0', '12', '13', '97', '100', '101', 'N/A'):
            with self.subTest(usage=usage):
                result = self.probe_trial(f'16311, 13970, {usage}, 12.0'.encode())
                self.assertTrue(result['available'] and result['trial16'])
                self.assertIn('warning', result)
                self.assertNotIn('reason', result)
                self.assertEqual(result.get('gpu_utilization_pct'), None if usage in ('101', 'N/A') else int(usage))

    def test_unsupported_or_unknown_device_is_not_a_trial(self):
        for row in (b'0, 0, 1, 8.9', b'24564, 15000, 0, 8.6', b'16384, 15000, 0, 8.6', b'16384, 16400, 0, 8.9',
                    b'16384, 15000, 0, N/A', b'16384, 15000, 0, 8.9\n16384, 15000, 0, 8.9',
                    b'16384, N/A, 0, 12.0', OSError('private')):
            with self.subTest(row=row):
                result = self.probe_trial(row)
                self.assertFalse(result['available'] or result.get('trial16'))
                self.assertNotIn('private', result['reason'])

    def test_no_trial_for_cli_or_wsl(self):
        self.probe.return_value = b'15000'
        self.assertFalse(c.lab._gpu_preflight()['available'])
        self.assertEqual(self.probe.call_count, 1)
        self.wsl.return_value = True
        self.assertIn('WSL', c.lab._gpu_preflight(c_trial=True)['reason'])
        self.assertEqual(self.probe.call_count, 1)

    def test_coordinated_gpu_retains_dedicated_reserve(self):
        gate = Mock()
        self.probe.return_value = b'19999'
        with self.assertRaisesRegex(ValueError, '20000'):
            c.lab._gpu_check(gate)
        gate.check.assert_called_once()
        self.assertEqual(self.probe.call_count, 1)
        self.probe.return_value = b'20000'
        self.assertEqual(c.lab._gpu_check(gate), 20000)

    def test_desktop_never_guesses_which_card_or_platform(self):
        self.probe.return_value = b'24576\n16384'
        self.assertFalse(c.lab._gpu_preflight(c_trial=True)['available'])
        with patch.object(c.lab.sys, 'platform', 'linux'):
            self.assertFalse(c.lab._gpu_preflight(c_trial=True)['available'])
        self.assertEqual(self.probe.call_count, 1)

    def test_render_checks_again_and_only_changes_budget(self):
        for size in c.media.CANVASES.values():
            for total, free, budget in ((24564, 20000, '16gb'), (16384, 15000, '12gb'),
                                        (12288, 11000, '12gb'), (24564, 11000, '16gb')):
                self.probe.side_effect = [str(free).encode(), f'{total}, {free}, 2, 8.9'.encode()]
                with self.subTest(size=size.id, total=total, free=free), tempfile.TemporaryDirectory() as temp, \
                        patch.object(c, '_env', return_value={}), \
                        patch.object(c.subprocess, 'Popen', side_effect=InterruptedError) as launch:
                    reported = {}
                    with self.assertRaises(InterruptedError):
                        c._render(*c.components(), Path(temp), 107, None, None, Mock(), Mock(), size=size,
                                  on_diagnostic=reported.update)
                    self.assertEqual(reported['vram_budget'], budget)
                    self.assertIs(reported['trial16'], total == 16384)
                    self.assertIs(reported['low_vram'], budget == '12gb')
                    expected = c.command(*c.components(), 107, size=size)
                    self.assertEqual(expected[expected.index('--vram-budget') + 1], '16gb')
                    expected[expected.index('--vram-budget') + 1] = budget
                    self.assertEqual(launch.call_args.args[0], expected)

    def test_busy_after_preflight_reaches_engine_and_reports_real_cuda_oom(self):
        self.assertTrue(self.probe_trial(b'16311, 14379, 0, 12.0')['available'])
        self.probe.side_effect = [b'13970', b'16311, 13970, 100, 12.0']
        def fail(*args, stdout, **kwargs):
            stdout.write(b'tela: CUDA out of memory\n')
            stdout.flush()
            return Mock(returncode=1, **{'poll.return_value': 1})
        facts = {}
        with tempfile.TemporaryDirectory() as temp, patch.object(c.subprocess, 'Popen', side_effect=fail) as launch:
            with self.assertRaisesRegex(ValueError, 'CUDA OOM'):
                c._render(*c.components(), Path(temp), 1450, None, None, Mock(), Mock(),
                          size=c.media.canvas('custom_720x1280'), on_diagnostic=facts.update)
            launch.assert_called_once()
        self.assertTrue(facts['engine_started'])
        self.assertEqual(facts['gpu_utilization_pct'], 100)
        self.assertEqual(facts['gpu_free_mib'], 13970)
        self.assertEqual(facts['engine_error'], 'cuda_oom')


class RealitaCTests(unittest.TestCase):
    def _replay(self, events, *, failure=None, job_deadline=None):
        """One engine poll per (elapsed second, log snapshot); no real GPU, clock or WSL."""
        proc = Mock(returncode=1 if failure else 0)
        proc.poll.side_effect = [None] * (len(events) + 1) if failure else [None] * len(events) + [0, 0]
        facts = {}
        with tempfile.TemporaryDirectory() as temp, patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_preflight', return_value=dict(available=True, free_mib=4112, trial16=True)), \
                patch.object(c.lab, '_check_node'), patch.object(c.subprocess, 'Popen', return_value=proc), \
                patch.object(c, 'ResourceSamples') as samples, patch.object(c, 'time') as clock, \
                patch.object(c, '_log', side_effect=[s for _, s in events] + [events[-1][1]]):
            samples.return_value.finish.return_value = {}
            clock.monotonic.side_effect = [0, *(t for t, _ in events), events[-1][0]]
            with self.assertRaisesRegex(c.RenderTimeout, failure) if failure else nullcontext():
                c._render(*c.components(), Path(temp), 1229, None, None, Mock(), Mock(),
                          size=c.media.canvas('custom_1080x1920'), on_diagnostic=facts.update,
                          job_deadline=job_deadline)
            self.assertEqual(proc.kill.called, bool(failure))
            self.assertEqual(facts['engine_killed'], bool(failure))
            self.assertNotIn('engine_error', facts)
            proc.wait.assert_called_with()
            return facts

    def test_fifty_second_hd_advances_beyond_original_1800s_with_rounded_progress(self):
        self.assertEqual(c.media._plan_c(50818 * 48), (1220, 1229))
        full = trace(1229).replace('src=576x768 dst=1056x1408', 'src=576x1024 dst=864x1536')
        chunk68 = full.split('native_chunk 69/')[0]
        chunk69 = full.split('native_chunk 70/')[0]
        self.assertEqual(c._progress(chunk68)[1], c._progress(chunk69)[1])
        result = self._replay([(0, ''), (224, 'dit_stream resident=4/50'),
                               (1783, chunk68), (1798, chunk69), (1802.64, chunk69), (1920, full)])
        self.assertTrue(result['ledger_verified'])
        self.assertEqual(result['chunks'], 73)
        # Even if both milestones display 81%, a new chunk restarts the idle timer.
        self._replay([(1, chunk68), (1600, chunk69), (2000, full)])

    def test_repeats_regressions_and_unrelated_output_do_not_extend_idle_timeout(self):
        self._replay([(0, ''), (1800, 'heartbeat')], failure='render_stalled')
        self._replay([(100, 'native_chunk 69/73'), (1000, 'native_chunk 69/73\nheartbeat'),
                      (1850, 'native_chunk 68/73'), (1900, 'native_chunk 69/73')], failure='render_stalled')

    def test_even_advancing_renders_respect_part_and_cumulative_limits(self):
        self._replay([(t, f'native_chunk {i}/73') for i, t in enumerate((1200, 2400, 3600, 4800, 6000, 7200), 1)],
                     failure='render_limit')
        self._replay([(100, 'native_chunk 69/73'), (200, 'native_chunk 70/73')],
                     failure='render_limit', job_deadline=200)

    def test_207s_song_and_300s_boundary_count_audio_not_alignment_padding(self):
        for seconds, count, chunks in ((207, 4969, 293), (300, 7213, 425)):
            samples = seconds * 48000
            target, padded = c.media._plan_c(samples)
            self.assertEqual((target, padded, (padded - 5) // 17 + 1), (seconds * 24, count, chunks))
            info = dict(samples=samples, target_frames=target, frame_count=padded)
            self.assertEqual(c._part_ranges(info, auto_split=False, continuous_ms=c.LONG_MAX_MS), [(0, info)])
            if seconds == 207:
                parts = c._part_ranges(info)
                self.assertEqual([p['samples'] / 48000 for _, p in parts], [51.75] * 4)
            c._audit(trace(count), count)
            for engine, size in [(c.long_engine(), c.media.DEFAULT_CANVAS),
                                 (Path('legacy'), c.media.canvas('vertical_single'))]:
                cmd = c.command(engine, Path('unused'), count, size=size)
                self.assertEqual(cmd[cmd.index('--frames') + 1], str(count))
                self.assertEqual('--latent-upscaler' in cmd, not size.single_pass)
            with self.assertRaises(ValueError):
                c.command(Path('legacy'), Path('unused'), count)
        target, padded = c.media._plan_c(samples + 1)
        self.assertEqual(padded, 7213)
        with self.assertRaisesRegex(ValueError, '300 秒'):
            c._part_ranges(dict(samples=samples + 1, target_frames=target, frame_count=padded),
                           auto_split=False, continuous_ms=c.LONG_MAX_MS)

    def test_long_hd_requires_the_exact_side_by_side_pair(self):
        def spec(data):
            return len(data), hashlib.sha256(data).hexdigest()
        builds = {c.diagnostics.LONG_ENGINE_BUILD: {'tela.exe': spec(b'exe'), 'tela.dll': spec(b'dll')}}
        with tempfile.TemporaryDirectory() as root, patch.object(c, 'ROOT', Path(root).resolve()), \
                patch.object(c, 'ENGINE_PAIRS', builds):
            engine = c.long_engine()
            self.assertEqual(c.continuous_limit_ms(), 154625)
            self.assertEqual(c.continuous_limit_ms(single_pass=True), 300000)
            engine.parent.mkdir(parents=True)
            engine.write_bytes(b'exe')
            engine.with_suffix('.dll').write_bytes(b'bad')
            self.assertEqual(c.continuous_limit_ms(), 154625)
            engine.with_suffix('.dll').unlink()
            engine.with_suffix('.dll').write_bytes(b'dll')
            self.assertEqual(c.continuous_limit_ms(), 300000)
            (engine.parent / 'extra.dll').write_bytes(b'other')
            self.assertEqual(c.continuous_limit_ms(), 154625)

    def test_unbroken_song_selects_addon_only_for_long_hd_and_rechecks_before_lease(self):
        args = Namespace(action='run', confirm_rights=True, exclusive_gpu=True, image=None,
                         audio=None, prompt='test', output=None, auto_split=False)
        info = dict(samples=207*48000, target_frames=4968, duration=207, frame_count=4969)
        lease = Mock(return_value=nullcontext())
        with tempfile.TemporaryDirectory() as temp, patch.object(c, 'ROOT', Path(temp).resolve()), \
                patch.object(c.media, 'prepare_c', return_value=info), patch.object(c, 'readiness', return_value=''), \
                patch.object(c, 'continuous_limit_ms', return_value=300000), \
                patch.object(c, '_engine_build', return_value=c.diagnostics.DUAL_ENGINE_BUILD) as build, \
                patch.object(c.lab, '_trial_lock', return_value=nullcontext()), \
                patch.object(c.shutil, 'disk_usage', return_value=Namespace(free=9*1024**3)), \
                patch.object(c, '_render') as render, patch.object(c.media, 'finish', return_value={}), \
                patch.object(c.media, 'finish_parts') as join:
            def run():
                c.run_checked(args, gpu_lease=nullcontext, node_lease=lease, on_stage=Mock(), check_desktop=Mock())
            args.size_id = 'custom_720x1280'
            with self.assertRaisesRegex(ValueError, '引擎校验失败'):
                run()
            lease.assert_not_called()
            render.assert_not_called()
            for mode, label, engine in [
                ('custom_720x1280', c.diagnostics.LONG_ENGINE_BUILD, c.long_engine()),
                ('vertical_single', c.diagnostics.DUAL_ENGINE_BUILD, c.components()[0]),
            ]:
                args.size_id, build.return_value = mode, label
                run()
                render.assert_called_once()
                self.assertEqual(render.call_args.args[0], engine)
                self.assertEqual(render.call_args.args[3], 4969)
                lease.assert_called_once_with(render_seconds=c._part_timeout(4969))
                lease.reset_mock()
                render.reset_mock()
            join.assert_not_called()

    def test_continuous_never_splits_or_silently_discards_the_end(self):
        self.assertEqual(c.CONTINUOUS_MAX_MS, 154625)
        for samples in (1, 60 * 48000 + 1, 150 * 48000, 154625 * 48):
            target, padded = c.media._plan_c(samples)
            info = dict(samples=samples, target_frames=target, frame_count=padded)
            self.assertEqual(c._part_ranges(info, auto_split=False), [(0, info)])
            self.assertEqual(c._part_ranges(info), c._part_ranges(info, auto_split=True))
        self.assertEqual((target, padded), (3711, 3711))
        self.assertEqual((2 + 5 * ((padded - 5) // 17), round(padded * 40 / 24)), (1092, 6185))
        self.assertEqual(c.media._plan_c(samples + 1), (3712, 3728))
        self.assertGreater(round(3728 * 40 / 24), 6200)
        for invalid in ('false', 0, None):
            with self.assertRaisesRegex(ValueError, '自动分段'):
                c._part_ranges(info, auto_split=invalid)

    def test_continuous_over_limit_rejected_at_preflight_and_render_before_gpu(self):
        args = Namespace(action='prepare', confirm_rights=True, exclusive_gpu=True, image=None,
                         audio=None, prompt='test', auto_split=False)
        gpu = Mock()
        info = dict(samples=154625 * 48 + 1, target_frames=3712, frame_count=3728)
        with tempfile.TemporaryDirectory() as temp, patch.object(c, 'ROOT', Path(temp)), \
                patch.object(c.media, 'prepare_c', return_value=info), patch.object(c, 'readiness') as check:
            for args.action in ('prepare', 'run'):
                with self.assertRaisesRegex(ValueError, '^原声.*154.625 秒.*开启自动分段'):
                    c.run_checked(args, gpu_lease=gpu, node_lease=Mock(), on_stage=Mock(), check_desktop=Mock())
        gpu.assert_not_called()
        check.assert_not_called()

    def test_continuous_one_render_with_scaled_watchdog_for_both_modes(self):
        self.assertEqual(c._idle_timeout(1450), 1800)
        self.assertGreater(c._idle_timeout(3711), 4500)
        self.assertEqual(c._part_timeout(1450), 7200)
        for size_id in ('portrait_hd', 'vertical_single'):
            args = Namespace(action='prepare', confirm_rights=True, exclusive_gpu=True, image=None,
                             audio=None, prompt='test', auto_split=False, size_id=size_id, output=None)
            lease = Mock(return_value=nullcontext())
            info = dict(samples=3711 * 2000, duration=154.625, target_frames=3711, frame_count=3711)
            with self.subTest(size_id=size_id), tempfile.TemporaryDirectory() as temp, patch.object(c, 'ROOT', Path(temp)), \
                    patch.object(c.media, 'prepare_c', return_value=info), patch.object(c, 'readiness', return_value=''), \
                    patch.object(c, '_engine_build', return_value='ok'), patch.object(c.lab, '_trial_lock', return_value=nullcontext()), \
                    patch.object(c.shutil, 'disk_usage', return_value=Namespace(free=10*1024**3)), \
                    patch.object(c, '_render') as render, patch.object(c.media, 'finish', return_value={}) as finish, \
                    patch.object(c.media, 'finish_parts') as join:
                self.assertEqual(c.run_checked(args)['part_count'], 1)
                render.assert_not_called()
                args.action = 'run'
                c.run_checked(args, gpu_lease=nullcontext, node_lease=lease, on_stage=Mock(), check_desktop=Mock())
                lease.assert_called_once_with(render_seconds=c._part_timeout(3711))
                render.assert_called_once()
                self.assertEqual(render.call_args.args[3], 3711)
                self.assertEqual(render.call_args.kwargs['size'].id, size_id)
                finish.assert_called_once()
                self.assertEqual(finish.call_args.args[1], info)
                join.assert_not_called()

    def test_parts_balance_up_to_thirty_minutes_without_losing_a_sample(self):
        for samples in (1, 2880000, 2880001, 300 * 48000, 1800 * 48000):
            total, padded = c.media._plan_c(samples)
            ranges = c._part_ranges(dict(samples=samples, target_frames=total, frame_count=padded))
            self.assertEqual(len(ranges), (samples + 2879999) // 2880000)
            self.assertLessEqual(c._render_budget(ranges), 86400)
            self.assertGreaterEqual(c._render_budget(ranges), 1800 * len(ranges))
            self.assertEqual(sum(p['target_frames'] for _, p in ranges), total)
            pos = 0
            for offset, part in ranges:
                self.assertEqual(offset, pos)
                self.assertEqual(offset % 2000, 0)
                self.assertLessEqual(part['frame_count'], 1450)
                pos += part['samples']
            self.assertEqual(pos, samples)

    def test_five_minute_audio_one_job_five_serial_runs_and_one_original_master(self):
        args = Namespace(action='run', confirm_rights=True, exclusive_gpu=True, image=None, audio=None,
                         output=None, prompt='test', seed=123, start_ms=150000, duration_ms=300000)
        def prepare(image, audio, folder, **kwargs):
            self.assertEqual((kwargs['start_ms'], kwargs['duration_ms']), (150000, 300000))
            (folder / 'ref.png').touch()
            with wave.open(str(folder / 'master.wav'), 'wb') as out:
                out.setparams((2, 2, 48000, 0, 'NONE', ''))
                for i in range(1, 6):
                    out.writeframesraw(bytes([i]) * (48000 * 4 * 60))
            return dict(samples=300 * 48000, duration=300, target_frames=7200, frame_count=7213)
        runs = []
        def render(engine, weight, work, frames, node, cancelled, report, desktop, **kwargs):
            self.assertEqual((frames, kwargs['seed']), (1450, 123))
            with wave.open(str(work / 'voice.wav'), 'rb') as voice:
                runs.append(voice.readframes(1)[0])
                voice.setpos(2880000)
                self.assertEqual(voice.readframes(1), bytes(4))
            report('正在解码画面', 87)
        lease = Mock(return_value=nullcontext())
        progress = Mock()
        with tempfile.TemporaryDirectory() as temp, patch.object(c, 'ROOT', Path(temp)), \
                patch.object(c.media, 'prepare_c', side_effect=prepare), \
                patch.object(c, 'readiness', return_value=''), patch.object(c, '_engine_build', return_value='ok'), \
                patch.object(c.shutil, 'disk_usage', return_value=Namespace(free=10*1024**3)), \
                patch.object(c.lab, '_trial_lock', return_value=nullcontext()), \
                patch.object(c, '_render', side_effect=render), \
                patch.object(c.media, 'finish_parts', return_value=dict(duration=300)) as finish:
            result = c.run_checked(args, gpu_lease=nullcontext, node_lease=lease, on_stage=progress, check_desktop=Mock())
        self.assertEqual(runs, [1, 2, 3, 4, 5])
        lease.assert_called_once_with(render_seconds=36240)
        self.assertEqual(result['duration'], 300)
        self.assertEqual(len(finish.call_args.args[0]), 5)
        values = [call.args[1] for call in progress.call_args_list]
        self.assertEqual(values, sorted(values))

    def test_single_reference_marker_and_explicit_prompt_override(self):
        self.assertEqual(c.compose_prompt(c.PROMPT_PRESETS['follow'], ''), c.DEFAULT_PROMPT)
        self.assertIn('reference image framing', c.DEFAULT_PROMPT)
        for key in ('follow', 'wide', 'half', 'close'):
            text = c.PROMPT_PRESETS[key]
            self.assertNotIn('<Picture', text)
            self.assertIn('lip movements', text)
            self.assertIn('No zoom', text)
            self.assertIn('no cuts', text)
            if key != 'close':
                self.assertNotIn('close-up', text)
        self.assertEqual(c.compose_prompt('<Picture 1> 全身固定机位', ' <picture  1> 微笑 '),
                         '<Picture 1> 全身固定机位 微笑')
        self.assertEqual(c.compose_prompt('', '  保持全景  '), '<Picture 1> 保持全景')
        for system, prompt in (('', ' \n'), ('<Picture 1>', '<Picture 1>'), ('\0', 'ok'), ('ok', None)):
            with self.assertRaisesRegex(ValueError, '^请'):
                c.compose_prompt(system, prompt)

    def test_seed_must_be_an_explicit_positive_integer(self):
        for seed in (0, -1, 4294967296, True, 1.0, '42', None):
            with self.subTest(seed=seed), self.assertRaisesRegex(ValueError, 'Seed'):
                c.command(*c.components(), 107, seed=seed)

    def test_submitted_seed_and_private_prompt_reach_both_engine_profiles(self):
        def intercept(command, *, cwd, **kwargs):
            self.assertEqual(command.count('--seed'), 1)
            self.assertEqual(command[command.index('--seed') + 1], str(expected_seed))
            self.assertEqual(command[command.index('--prompt') + 1], '@prompt.txt')
            self.assertNotIn('微笑', repr(command))
            self.assertEqual((cwd / 'prompt.txt').read_text(encoding='utf8'), expected_prompt)
            raise InterruptedError  # Stop at the subprocess boundary.

        for fields, expected_seed, expected_prompt in (
            ({}, 42, c.DEFAULT_PROMPT + ' 微笑'),
            ({'system_prompt': '固定全景', 'seed': 1}, 1, '<Picture 1> 固定全景 微笑'),
            ({'system_prompt': '', 'size_id': 'portrait_single', 'seed': c.MAX_SEED}, c.MAX_SEED, '<Picture 1> 微笑'),
        ):
            args = Namespace(action='run', confirm_rights=True, exclusive_gpu=True, image=None, audio=None,
                             prompt='微笑', **fields)
            with self.subTest(fields=fields), tempfile.TemporaryDirectory() as temp, \
                    patch.object(c, 'ROOT', Path(temp)), patch.object(c, 'readiness', return_value=''), \
                    patch.object(c, '_engine_build', return_value=c.diagnostics.ENGINE_BUILD), \
                    patch.object(c.shutil, 'disk_usage', return_value=Namespace(free=5*1024**3)), \
                    patch.object(c.media, 'prepare_c', return_value=dict(frame_count=107, target_frames=96, duration=4)), \
                    patch.object(c.lab, '_trial_lock', return_value=nullcontext()), patch.object(c, '_env', return_value={}), \
                    patch.object(c.lab, '_gpu_preflight', return_value=dict(available=True, free_mib=15000)), \
                    patch.object(c.subprocess, 'Popen', side_effect=intercept) as launch:
                with self.assertRaises(InterruptedError):
                    c.run_checked(args, gpu_lease=nullcontext, node_lease=lambda **kw: nullcontext(),
                                  on_stage=Mock(), check_desktop=Mock())
                launch.assert_called_once()
                self.assertFalse(launch.call_args.kwargs['cwd'].exists())

    def test_portable_engine_uses_shared_tokenizer_for_both_recipes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, 'ROOT', Path(tmp).resolve() / '数字人 OCV'):
            (c.ROOT / 'runtime/realita/bin').mkdir(parents=True)
            tokenizer = c.ROOT / 'runtime/tela/assets/qwen2-tokenizer'
            tokenizer.mkdir(parents=True)
            (tokenizer / 'vocab.json').touch()
            engine, weight = c.components()
            self.assertEqual(engine, c.ROOT / 'runtime/realita/bin/tela.exe')
            for size in (c.media.canvas('portrait_single'), c.media.DEFAULT_CANVAS):
                with self.subTest(size=size.id):
                    cmd = c.command(engine, weight, 141, size=size, low_vram=True)
                    self.assertEqual(cmd.count('--tokenizer'), 1)
                    self.assertEqual(cmd[cmd.index('--tokenizer') + 1], str(tokenizer))

    def test_engine_pairs_reject_mixing_and_same_size_replacements(self):
        def spec(content):
            return len(content), hashlib.sha256(content).hexdigest()

        pairs = {name: {'tela.exe': spec(exe), 'tela.dll': spec(dll)}
                 for name, exe, dll in [('old', b'abc', b'123'), ('new', b'defg', b'4567')]}
        with tempfile.TemporaryDirectory() as temp, patch.object(c, 'ENGINE_PAIRS', pairs):
            binary = Path(temp).resolve() / 'tela.exe'
            dll = binary.with_suffix('.dll')
            binary.write_bytes(b'abc')
            self.assertFalse(c._engine_build(binary, False))
            dll.write_bytes(b'123')
            self.assertEqual(c._engine_build(binary, True), 'old')
            dll.write_bytes(b'4567')
            self.assertFalse(c._engine_build(binary, False))
            self.assertFalse(c._engine_build(binary, True))
            binary.write_bytes(b'defg')
            self.assertEqual(c._engine_build(binary, True), 'new')
            dll.write_bytes(b'4568')
            self.assertFalse(c._engine_build(binary, True))
            dll.write_bytes(b'4567')
            (binary.parent / 'other.dll').write_bytes(b'')
            self.assertFalse(c._engine_build(binary, True))

    def test_single_profiles_use_regular_four_step_windows_only(self):
        self.assertEqual({key: (s.width, s.height) for key, s in c.media.SINGLE_CANVASES.items()}, {
            'portrait_single': (576, 768), 'landscape_single': (1024, 576),
            'vertical_single': (576, 1024), 'square_single': (768, 768),
        })
        for key, size in c.media.SINGLE_CANVASES.items():
            with self.subTest(size=key):
                self.assertTrue(size.single_pass)
                self.assertIs(c.media.canvas(key), size)
                self.assertFalse(c.media.canvas(f'custom_{size.width}x{size.height}').single_pass)
                self.assertEqual((size.base_width, size.base_height), (size.width, size.height))
                self.assertEqual(size.width % 32 + size.height % 32, 0)
                cmd = c.command(*c.components(), 141, size=size)
                resolution = f'{size.width}x{size.height}'
                self.assertEqual(cmd[cmd.index('--size')+1], resolution)
                self.assertEqual(cmd[cmd.index('--ref')+1], 'ref.png:' + resolution)
                self.assertNotIn('--latent-upscaler', cmd)
                self.assertIn('voice.wav', cmd)
                self.assertEqual(cmd[cmd.index('--knots')+1].count(','), 4)
                self.assertEqual(cmd[cmd.index('--shift')+1], '5/3')
                self.assertEqual(cmd[cmd.index('--vram-budget')+1], '10gb')
                with patch.dict(os.environ, SystemRoot='system', OCV_H3_LAB_STREAM='fp8'):
                    env = c._env(Path('tela.exe'), Path('work'), single_pass=True)
                self.assertNotIn('OCV_H3_LAB_STREAM', env)
                self.assertNotIn('OCV_H3_LAB_PREFETCH', env)

    def test_single_ledger_checks_window_count_audio_and_absence_of_second_pass(self):
        size = c.media.canvas('vertical_single')
        for frames, count in [(107, 1), (141, 2), (1450, 17), (3711, 44)]:
            steps = [] if count == 1 else [f'window_step phase=joint step={i}/4 windows={count}' for i in range(1, 5)]
            log = '\n'.join(['schedule source=explicit --knots steps=4 shift=5/3 s0=first',
                             'audio_refs count=1 mode=forced ref_t=178', *steps,
                             'clip i=1/1 guide=none out=raw.mp4 hit=0'])
            c._audit(log, frames, size=size)
            with self.assertRaises(ValueError):
                c._audit(log, frames)
            for invalid in (log.replace('mode=forced', 'mode=auto'), log.replace('steps=4', 'steps=6'),
                            log + '\nlatent_upscaler src=foo', log + '\nnative_chunk 1/7',
                            log + '\nwindow_step phase=seq', log.replace('hit=0', 'hit=1')):
                with self.assertRaises(ValueError):
                    c._audit(invalid, frames, size=size)
            if count > 1:
                with self.assertRaises(ValueError):
                    c._audit(log.replace(steps[-1], ''), frames, size=size)

    def test_canvas_controls_both_passes_reference_progress_and_audit(self):
        expected = {
            'portrait_hd': (576, 768, 1056, 1408), 'portrait_lite': (384, 512, 768, 1024),
            'landscape_hd': (1024, 576, 1536, 864), 'landscape_lite': (512, 288, 1024, 576),
            'vertical_hd': (576, 1024, 864, 1536), 'vertical_lite': (288, 512, 576, 1024),
        }
        self.assertEqual(set(c.media.CANVASES), set(expected))
        for key, (bw, bh, w, h) in expected.items():
            with self.subTest(key=key):
                size = c.media.canvas(key)
                self.assertTrue(all(n > 0 and n % 32 == 0 for n in (bw, bh, w, h)))
                self.assertEqual(bw * h, bh * w)
                self.assertLess(bw, w)
                self.assertEqual(size.public()['ratio'], {'portrait': '3:4', 'landscape': '16:9',
                                                         'vertical': '9:16'}[key.split('_')[0]])
                cmd = c.command(*c.components(), 481, size=size)
                self.assertEqual(cmd[cmd.index('--ref')+1], f'ref.png:{w}x{h}')
                self.assertEqual(cmd[cmd.index('--size')+1], f'{bw}x{bh}')
                self.assertTrue(cmd[cmd.index('--latent-upscaler')+1].endswith(f':4+2:size={w}x{h}'))
                step = f'src={bw}x{bh} dst={w}x{h}'
                log = trace(481).replace('src=576x768 dst=1056x1408', step)
                c._audit(log, 481, size=size)
                with self.assertRaisesRegex(ValueError, '记录不完整'):
                    c._audit(log.replace(step, 'src=32x32 dst=32x32'), 481, size=size)
                self.assertIn(f'{w} × {h}', c._progress(f'latent_upscaler {step}', size=size)[0])

    def test_duration_and_ledger(self):
        for count in (107, 124, 481, 1450, 3711):
            log = trace(count)
            cmd = c.command(Path('a'), Path('b'), count)
            self.assertEqual(cmd[cmd.index('--frames') + 1], str(count))
            c._audit(log, count)
            for text in ('native_chunk 2/', 'mode=fp8', 'history=continuous', 'out=raw.mp4', 'prefetch=100'):
                with self.assertRaises(ValueError):
                    c._audit(log.replace(text, 'bad'), count)
        for count in (0, 22, 108, 1440, 3728):
            with self.assertRaises(ValueError):
                c.command(Path('a'), Path('b'), count)

    def test_engine_is_not_the_lip_sync_profile(self):
        engine, weight = c.components()
        self.assertNotEqual(engine, c.ROOT / 'runtime/tela/bin/tela.exe')
        cmd = c.command(engine, weight, 1450)
        for flag, arg in {'--checkpoint':str(weight), '--audio':'voice.wav','--size':'576x768',
                          '--frames':'1450','--window-frames':'107','--window-overlap':'22',
                          '--ref':'ref.png:1056x1408', '--prompt':'@prompt.txt'}.items():
            self.assertEqual(cmd[cmd.index(flag)+1], arg)
        self.assertEqual(cmd.count('--ref'), 1)
        self.assertIn(':0.65:fold', cmd[cmd.index('--lora')+1])
        self.assertIn('4+2:size=1056x1408', cmd[cmd.index('--latent-upscaler')+1])
        with self.assertRaises(ValueError):
            c.tela.layout(1056,1408,60)
        with patch.dict(os.environ, {'SystemRoot':'system', 'SECRET_TEST':'not inherited'}):
            env = c._env(engine, Path('work'))
        self.assertNotIn('SECRET_TEST', env)
        self.assertEqual(env['OCV_H3_LAB_STREAM'],'fp8')
        self.assertEqual(env['OCV_H3_LAB_PREFETCH'],'1')

    def test_lease_recall_reaps_before_return(self):
        proc = Mock()
        proc.poll.return_value = None
        gate = Mock()
        gate.check_live.side_effect = ValueError('recalled')
        with tempfile.TemporaryDirectory() as temp, patch.object(c.subprocess, 'Popen', return_value=proc), \
                patch.object(c, '_env', return_value={}), \
                patch.object(c.lab, '_gpu_check', return_value=21000) as check:
            with self.assertRaisesRegex(ValueError, 'recalled'):
                c._render(*c.components(), Path(temp), 107, gate, lambda: False, Mock(), Mock())
            check.assert_called_once_with(gate)
            cmd = c.subprocess.Popen.call_args.args[0]
            self.assertEqual(cmd[cmd.index('--vram-budget') + 1], '16gb')
            proc.kill.assert_called_once()
            proc.wait.assert_called_once()
        self.assertEqual(c._progress('native_chunk 2/7 denoise_ms=12')[0], '高清细化 · 第 2/7 块')

    def test_match_rejects_substitution_and_honours_cancel(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'model'
            path.write_bytes(b'1234')
            pair = (4, hashlib.sha256(b'1234').hexdigest())
            self.assertTrue(c._match(path, pair, True, None))
            path.write_bytes(b'1235')
            self.assertFalse(c._match(path, pair, True, None))
            with self.assertRaises(InterruptedError):
                c._match(path, pair, True, lambda: True)
