"""Offline tests. No driver, Windows tools, real Launcher update or GPU required."""
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend.app import realita_system_info as info


class RealitaSystemInfoTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.root = Path(use(tempfile.TemporaryDirectory())).resolve()
        use(patch.object(info, 'ROOT', self.root))
        use(patch.object(info.sys, 'platform', 'win32'))
        self.system = self.root / 'FakeSystem32'
        use(patch.object(info, '_system_dir', return_value=self.system))
        use(patch.object(info, '_memory', return_value={'ram_total_mib': 32768, 'ram_available_mib': 17942}))
        use(patch.object(info.shutil, 'disk_usage', return_value=SimpleNamespace(free=12345 * info._MIB)))
        self.gpu = use(patch.object(info.subprocess, 'check_output', return_value=(
            b'NVIDIA GeForce RTX 5060 Ti, 12.0, 591.44, 16303, 15217, 2\r\n')))

    def write(self, filename, data):
        path = self.root / filename
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(data, encoding='utf8')

    def test_flat_snapshot_uses_fixed_binary_and_does_not_export_logs_or_machine_ids(self):
        self.write('launcher/update-channel.json',
                   '{"release_id":"2026.12.29.2","release_order":2026122902,"secret":"sensitive"}')
        self.write('runtime_logs/launcher_update.log', 'sensitive' * 10000 + '\n'
                   '[2026-12-28 18:13:13] Portable protected overlay completed: 2026.12.28.2\n'
                   '[2026-12-29 18:13:13] Portable protected overlay completed: 2026.12.29.2\n'
                   '[2026-12-29 18:13:14] Portable protected overlay completed: 2026.12.30.2 sensitive\n')
        self.write('OCV-16G/patch16.py', 'sensitive')
        self.write('backend/app/realita_lab.py', 'def _trial16_preflight(): ...')
        self.write('backend/app/realita_c.py', "'12gb' if trial16 else '16gb'")
        self.assertEqual(info.snapshot(), dict(
            release_id='2026.12.29.2', release_order=2026122902, last_overlay_release_id='2026.12.29.2',
            legacy_patch_file_present=True, trial16_code='builtin',
            gpu_count=1, gpu_name='NVIDIA GeForce RTX 5060 Ti', compute_cap='12.0', driver_version='591.44',
            gpu_total_mib=16303, gpu_free_mib=15217, gpu_utilization_pct=2, ram_total_mib=32768,
            ram_available_mib=17942, temp_free_mib=12345))
        self.assertEqual(self.gpu.call_args.args[0][0], self.system / 'nvidia-smi.exe')
        self.assertLessEqual(self.gpu.call_args.kwargs['timeout'], 2)

    def test_legacy_edits_do_not_require_a_remaining_installer(self):
        self.write('backend/app/realita_lab.py', 'def _check_16g(system): ...')
        self.write('backend/app/realita_c.py', 'command_line.index("--vram-budget")')
        report = info.snapshot()
        self.assertEqual(report['trial16_code'], 'legacy_v1')
        self.assertFalse(report['legacy_patch_file_present'])
        self.write('backend/app/realita_c.py', "'12gb' if trial16 else '16gb'")
        self.assertEqual(info.snapshot()['trial16_code'], 'mixed')
        self.write('backend/app/realita_lab.py', 'x' * 132000)
        self.assertEqual(info.snapshot()['trial16_code'], 'unknown')

    def test_probes_fail_independently_and_never_echo_untrusted_content(self):
        self.write('launcher/update-channel.json', '[123]')
        self.gpu.side_effect = subprocess.TimeoutExpired('sensitive', 2)
        report = info.snapshot()
        self.assertNotIn('release_id', report)
        self.assertNotIn('gpu_count', report)
        self.assertEqual(report['temp_free_mib'], 12345)
        self.gpu.side_effect = None
        self.gpu.return_value = b'NVIDIA GeForce RTX 5060 Ti sensitive, N/A, [N/A], 16303, N/A, 200'
        report = info.snapshot()
        self.assertNotIn('gpu_name', report)
        self.assertNotIn('gpu_utilization_pct', report)
        self.assertEqual(report['gpu_total_mib'], 16303)
        self.gpu.return_value += b'\n' + self.gpu.return_value
        report = info.snapshot()
        self.assertEqual(report['gpu_count'], 2)
        self.assertNotIn('gpu_total_mib', report)
        self.gpu.return_value = b'x' * 8193
        self.assertNotIn('gpu_count', info.snapshot())

    def test_untrusted_disk_record_is_filtered_again(self):
        self.assertEqual(info.safe_fields(None), {})
        self.assertEqual(info.safe_fields(dict(
            token='sensitive', gpu_name='NVIDIA GeForce RTX 4090\nsensitive', gpu_count=True,
            ram_available_mib=-1, compute_cap=8.9, driver_version='591.44/sensitive',
            trial16_code='sensitive', last_overlay_release_id='sensitive', release_id={'x': 1},
            legacy_patch_file_present=1, gpu_total_mib=16303)), {'gpu_total_mib': 16303})

    def test_commit_snapshot_only_retains_bounded_integer_mib(self):
        with patch.object(info, '_memory', return_value={
                'commit_available_mib': 3210, 'pagefile_path': 'sensitive', 'raw': 'sensitive'}):
            snapshot = info.snapshot()
        self.assertEqual(snapshot['commit_available_mib'], 3210)
        self.assertNotIn('sensitive', repr(snapshot))
        for value in ('3210', 'sensitive', True, -1, 3.14, 2**26 + 1, ['sensitive']):
            self.assertEqual(info.safe_fields(dict(commit_available_mib=value)), {})

    def test_resource_samples_capture_independent_minima_and_finish_returns_a_copy(self):
        samples = info.ResourceSamples()
        with patch.object(info, '_memory', side_effect=[
                dict(ram_available_mib=12000, commit_available_mib=15000, path='sensitive'),
                dict(ram_available_mib=8000, commit_available_mib=25000),
                dict(ram_available_mib=11500, commit_available_mib=4321)]), \
                patch.object(info, '_gpu', side_effect=[
                    dict(gpu_free_mib=0, gpu_name='sensitive'), dict(gpu_free_mib=1000), dict(gpu_free_mib=8000)]):
            for _ in range(3):
                samples._sample()
        expected = dict(resource_samples=3, gpu_min_free_mib=0, ram_min_available_mib=8000,
                        commit_min_available_mib=4321)
        result = samples.finish()
        self.assertEqual(result, expected)
        result.clear()
        self.assertEqual(samples.finish(), expected)
        self.gpu.assert_not_called()

    def test_resource_probe_failures_do_not_erase_minima_or_count_empty_samples(self):
        samples = info.ResourceSamples()
        denied = OSError('sensitive')
        timeout = subprocess.TimeoutExpired('sensitive', 2)
        with patch.object(info, '_memory', side_effect=[
                denied, dict(ram_available_mib=8242, commit_available_mib=12345), denied, denied,
                dict(commit_available_mib='sensitive', ram_available_mib=-1)]), \
                patch.object(info, '_gpu', side_effect=[
                    timeout, timeout, dict(gpu_free_mib=100), timeout, dict(gpu_free_mib=True, gpu_count=2)]):
            for _ in range(5):
                samples._sample()
        self.assertEqual(samples.finish(), dict(resource_samples=2, gpu_min_free_mib=100,
                                                ram_min_available_mib=8242, commit_min_available_mib=12345))
        self.assertEqual(info.ResourceSamples().finish(), {})
        self.gpu.assert_not_called()

    def test_other_platforms_skip_windows_probes(self):
        with patch.object(info.sys, 'platform', 'linux'):
            report = info.snapshot()
        self.gpu.assert_not_called()
        self.assertNotIn('ram_total_mib', report)
        self.assertEqual(report['temp_free_mib'], 12345)
