"""Standalone Tela telemetry. No service, subprocess, network, model or GPU."""
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.app import comfyui_bridge as bridge, local_tela, managed_comfyui as gpu
from backend.app import managed_comfyui_worker as worker


class TelaProgressTests(unittest.TestCase):
    def test_monitor_only_advances_on_real_cli_milestones(self):
        events = []
        monitor = worker._TelaProgress(lambda **row: events.append(row))
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'time') as clock:
            path = Path(tmp) / 'run.log'
            clock.time.return_value = 100
            clock.monotonic.return_value = 10
            monitor.report('unknown', '等待引擎阶段信息')
            monitor.read_log(path)  # child has not opened its log
            path.write_bytes(b'--prompt secret\nactive config: steps=6 sampler=euler\r')
            monitor.read_log(path)
            self.assertEqual(events[-1]['phase'], 'loading')
            for fragment in (b'\x1b[33mstep 2/', b'6\x1b[0m    8.0 s\n'):
                with path.open('ab') as stream:
                    stream.write(fragment)
                monitor.read_log(path)
            self.assertEqual(events[-1]['phase'], 'sampling')
            self.assertIn('2/6', events[-1]['progress'])
            clock.time.return_value = 106
            clock.monotonic.return_value = 16
            with path.open('ab') as stream:
                stream.write(b'prompt: step 5/6 secret\n[tela:perf] step=2/6 ms=37\n')
            monitor.read_log(path)
            monitor.heartbeat()
            self.assertEqual(len(events), 4)
            self.assertEqual(events[-1]['heartbeat_at'], 106)
            self.assertEqual(events[-1]['last_progress_at'], 100)
            self.assertNotIn('secret', str(events))
            with path.open('ab') as stream:
                stream.write(b'[tela:perf] decode video_vae size=640x480\n')
            monitor.read_log(path)
            self.assertEqual(events[-1]['phase'], 'decoding')
            self.assertEqual(events[-1]['last_progress_at'], 106)

    def test_telemetry_is_opt_in_and_keeps_manual_progress(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, 'require_ready'), \
                patch.object(gpu, 'standalone_gpu_lease', return_value=nullcontext()) as lease:
            source = Path(tmp) / 'source.png'
            source.touch()
            events, messages = [], []

            def run(argv, env, work, check, timeout):
                if argv[-1] == 'raw.mp4':
                    for line in (b'loading  3/12 blocks', b'step 1/6', b'decode video_vae'):
                        with (work / 'run.log').open('ab') as stream:
                            stream.write(line + b'\n')
                        check()
                if argv[-1] == 'result.mp4':
                    (work / 'result.mp4').write_bytes(b'video')

            def render(**kwargs):
                bridge.run_video_profile(1, local_tela.DEFAULT, prompt='test', image_path=source,
                                         duration=5, ratio='16:9', output_path=Path(tmp) / 'clip.mp4',
                                         **kwargs)

            with patch.object(worker, '_run', side_effect=run):
                render(tela_progress=lambda **row: events.append(row))
                self.assertEqual([row['phase'] for row in events], [
                    'waiting_gpu', 'preparing', 'unknown', 'loading', 'sampling', 'decoding', 'packaging'])
                self.assertTrue(callable(lease.call_args.kwargs['on_wait']))
                with patch.object(worker, '_tela_event', side_effect=AssertionError('manual log parsed')):
                    render(progress=messages.append)
                self.assertNotIn('on_wait', lease.call_args.kwargs)
                self.assertEqual(len(messages), 2)
                self.assertIn('等待本机显卡', messages[0])
                self.assertIn('4+2', messages[1])

    def test_transient_status_write_failure_cannot_stop_inference(self):
        writes = []

        def publish(**row):
            writes.append(row)
            if len(writes) == 1:
                raise PermissionError('status locked')

        monitor = worker._TelaProgress(publish)
        with patch.object(worker, 'time') as clock:
            clock.monotonic.side_effect = [0, 1, 6]
            clock.time.side_effect = [100, 100, 106]
            monitor.report('sampling', '1/6')
            monitor.heartbeat()
            monitor.heartbeat()
        self.assertEqual(len(writes), 2)
        self.assertEqual(writes[-1]['heartbeat_at'], 106)
        self.assertEqual(writes[-1]['last_progress_at'], 100)

    def test_cancelling_a_waiter_does_not_release_manual_gpu(self):
        ticks = []
        with patch.object(gpu, 'PROCESS', None), gpu.standalone_gpu_lease():
            with self.assertRaises(InterruptedError):
                with gpu.standalone_gpu_lease(on_wait=lambda: ticks.append(True),
                                              cancelled=lambda: bool(ticks)):
                    self.fail('must not enter a second GPU lease')
            self.assertTrue(gpu._STANDALONE_ACTIVE)
        self.assertFalse(gpu._STANDALONE_ACTIVE)


if __name__ == '__main__':
    unittest.main()
