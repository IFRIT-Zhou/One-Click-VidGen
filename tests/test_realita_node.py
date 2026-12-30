"""Offline contract for Realita's optional RayWorker interlock. No shell, cloud or GPU."""
from contextlib import ExitStack
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

with patch('backend.app.config._parse_env_lines', return_value={}):
    from backend.app import realita_node as node
    from backend.app.cloud_client import CloudConfig


JOB = 'ab' * 16


class LeaseTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.patch = lambda name, **kw: use(patch.object(node, name, **kw))
        self.running = self.patch('_running', return_value=True)
        self.enabled = self.patch('_enabled', return_value=True)
        self.free = self.patch('_idle', return_value=21000)
        self.client = self.patch('cloud_client_for').return_value
        self.client.config = CloudConfig(node.DEFAULT_CLOUD_API_BASE_URL)
        self.rt = dict(healthy=True, heartbeat_fresh=True, scheduler_ready=True, state='sleeping')
        self.queue = dict(active_jobs=0, queue_depth=0)
        self.services = {}
        self.events = []
        self.available = True
        self.cancel = threading.Event()
        self.marker, self.holder = Mock(pid=4242), Mock()
        self.marker.poll.return_value = self.holder.poll.return_value = None
        self.marker.stdin.close.side_effect = lambda: self.events.append('marker-closed')
        self.holder.stdin.close.side_effect = lambda: self.events.append('released')

        def request(method, path, **kw):
            self.assertEqual(method, 'GET')
            self.assertFalse(kw['allow_redirects'])
            if path == node._SUMMARY:
                self.events.append('summary')
                return dict(runtime=self.rt, ray=dict(dispatcher=self.queue), services=self.services)
            self.assertEqual((path, kw['params']), (node._CAPS, {'tela_protocol': 'ocv-h3/1'}))
            self.events.append('available' if self.available else 'blocked')
            return dict(node_ready=self.available, accepting_jobs=self.available,
                        protocol='ocv-h3/1', engine='tela')

        def boot(gate, job_id):
            self.assertEqual(job_id, JOB)
            self.available = False
            self.events.append('locked')
            gate.marker, gate.holder = self.marker, self.holder
            gate.last = time.monotonic()

        self.boot = use(patch.object(node._Gate, 'start', autospec=True, side_effect=boot))
        self.client._json_request.side_effect = request
        self.holder.wait.side_effect = lambda **_kw: setattr(self, 'available', True)
        self.spawn = self.patch('_spawn', side_effect=AssertionError('unexpected process'))
        use(patch.object(node.subprocess, 'check_output', side_effect=AssertionError('unexpected probe')))

    def lease(self):
        return node.lease(1, JOB, self.cancel.is_set)

    def dedicated(self, *, held=False):
        self.rt.update(mode='dedicated', policy='dedicated', on_demand=True, tts_node='10.250.0.20',
                       tts_state='ready', tts_blocked_reason=None, blocked_reason=None,
                       model_ready=True, audio_ready=True, desktop_yield_v1=True, h3_pending=False,
                       h3_state='local' if held else 'ready', state='error' if held else 'ready', healthy=not held)
        self.services.update(
            tts=dict(node_ip='10.250.0.20', probe_fresh=True, healthy=True, ready=True, state='ready'),
            h3=dict(node_ip='10.250.0.3', probe_fresh=True, healthy=not held, ready=not held,
                    state='blocked' if held else 'ready', container_running=True, desktop_hold=held))

    def test_no_wsl_no_cloud_and_no_holder(self):
        self.running.return_value = False
        with patch.object(node.lab, '_gpu_preflight', return_value={'available': True}) as check:
            self.assertEqual(node.preflight(1), {'available': True})
            check.assert_called_once_with(c_trial=True)
        with self.lease() as gate:
            self.assertIsNone(gate)
        self.client._json_request.assert_not_called()
        self.boot.assert_not_called()

    def test_opt_in_idle_preflight_does_not_take_lock_or_touch_cloud(self):
        self.assertEqual(node.preflight(1), dict(available=True, free_mib=21000,
                                                exclusive=False, coordinated=True))
        self.free.side_effect = OSError('sensitive')
        report = node.preflight(1)
        self.assertFalse(report['available'])
        self.assertNotIn('sensitive', report['reason'])
        self.boot.assert_not_called()
        self.client._json_request.assert_not_called()

    def test_reject_untrusted_job_account_or_endpoint(self):
        for bad in ('h3-' + JOB, JOB+' ', JOB.upper(), None):
            with self.assertRaises(node.NodeError), node.lease(1, bad):
                self.fail()
        self.enabled.return_value = False
        with self.assertRaises(node.NodeError), self.lease():
            self.fail()
        self.enabled.return_value = True
        self.client.config = CloudConfig('http://localhost:8000')
        with self.assertRaises(node.NodeError), self.lease():
            self.fail()
        self.boot.assert_not_called()
        self.client._json_request.assert_not_called()

    def test_idle_is_required_before_lock(self):
        for item, k, v in ((self.rt, 'healthy', False), (self.rt, 'heartbeat_fresh', False),
                           (self.rt, 'scheduler_ready', False), (self.rt, 'state', 'video'),
                           (self.queue, 'active_jobs', 1), (self.queue, 'queue_depth', 1),
                           (self.queue, 'active_jobs', False)):
            with patch.dict(item, {k: v}), self.assertRaises(node.NodeError), self.lease():
                self.fail()
        self.available = False
        with self.assertRaises(node.NodeError), self.lease():
            self.fail()
        self.boot.assert_not_called()

    def test_long_render_window_preserves_release_and_rejects_invalid_budgets(self):
        for deadline in (1799, True, 86401, '9000'):
            with self.assertRaises(node.NodeError), node.lease(1, JOB, render_seconds=deadline):
                self.fail('invalid budget admitted')
        with node.lease(1, JOB, render_seconds=9240) as gate:
            self.assertEqual(gate.render_seconds, 9240)
        self.assertEqual(self.events[-1], 'available')

    def test_order_and_verified_restore(self):
        with self.lease() as gate:
            gate.check_live()
            gate.check(timeout=3)
            self.events.append('reaped')
        self.assertEqual(self.events, ['summary', 'available', 'locked', 'blocked', 'summary',
                                       'reaped', 'marker-closed', 'released', 'available'])

    def test_dedicated_borrows_only_idle_video_and_releases_in_order(self):
        self.dedicated()
        self.queue.update(active_jobs=1, queue_depth=3)  # independent primary TTS
        self.assertEqual(node.idle_mode(1), 'dedicated')
        self.boot.assert_not_called()
        boot = self.boot.side_effect

        def lock(gate, job_id):
            boot(gate, job_id)
            self.dedicated(held=True)

        self.boot.side_effect = lock
        with self.lease() as gate:
            self.assertEqual(gate.mode, 'dedicated')
            self.assertIsNotNone(gate.cloud_last)
            gate.check_live()
            self.events.append('reaped')
        self.assertTrue(gate.stop.is_set())
        self.assertEqual(self.events[-4:], ['reaped', 'marker-closed', 'released', 'available'])

    def test_dedicated_rejects_legacy_demand_failover_and_stale_probes(self):
        self.dedicated()
        del self.rt['desktop_yield_v1']
        with self.assertRaises(node.CoordinationUnavailable):
            node.idle_mode(1)
        self.dedicated()
        video = self.services['h3']
        for source, field, value in (
                (self.rt, 'desktop_yield_v1', 1), (self.rt, 'h3_pending', True),
                (self.rt, 'h3_pending', 0), (self.rt, 'h3_pending', None),
                (self.rt, 'h3_state', 'running'), (self.rt, 'mode', 'tts'),
                (self.rt, 'tts_node', '10.250.0.3'), (self.rt, 'blocked_reason', 'blocked'),
                (self.rt, 'tts_state', 'starting'), (self.rt, 'heartbeat_fresh', False),
                (video, 'probe_fresh', False), (video, 'desktop_hold', True),
                (video, 'node_ip', '10.250.0.20'), (self.services['tts'], 'healthy', False)):
            with self.subTest(field=field, value=value), patch.dict(source, {field: value}), \
                    self.assertRaises(node.NodeError), self.lease():
                self.fail()
        self.boot.assert_not_called()

    def test_caps_off_alone_is_not_evidence_of_our_dedicated_lock(self):
        self.dedicated()
        with self.assertRaises(node.NodeError), self.lease():
            self.fail()
        self.assertEqual(self.events[-3:], ['marker-closed', 'released', 'available'])
        self.dedicated(held=True)
        for field, value in (('h3_pending', True), ('h3_state', 'blocked'),
                             ('mode', 'idle'), ('scheduler_ready', False)):
            with patch.dict(self.rt, {field: value}), self.assertRaises(node.NodeError):
                node._require_idle(self.client, held='dedicated')
        with self.assertRaises(node.NodeError):
            node._require_idle(self.client, held='sleeping')

    def test_revocation_lost_heartbeat_marker_or_extra_distro(self):
        for reason in ('yield', 'stale', 'marker', 'distro', 'permission', 'cancel'):
            with self.subTest(reason=reason), self.assertRaises(node.NodeError):
                with self.lease() as gate:
                    if reason == 'yield':
                        gate.lost.set()
                    if reason == 'stale':
                        gate.last -= 5
                    if reason == 'marker':
                        self.marker.poll.return_value = 0
                    if reason == 'distro':
                        self.running.side_effect = OSError('sensitive')
                    if reason == 'permission':
                        self.enabled.return_value = False
                    if reason == 'cancel':
                        self.cancel.set()
                    try:
                        gate.check()
                        self.fail()
                    finally:
                        self.events.append('reaped')
            self.assertEqual(self.events[-4:], ['reaped', 'marker-closed', 'released', 'available'])
            self.running.side_effect = None
            self.enabled.return_value = True
            self.marker.poll.return_value = None
            self.cancel.clear()

    def test_live_video_recall_and_stalled_cloud_watchdog(self):
        self.dedicated(held=True)
        for key, value in (('h3_pending', True), ('heartbeat_fresh', False),
                           ('mode', 'dedicated_switching'), ('tts_node', '10.250.0.3')):
            with self.subTest(key=key), patch.dict(self.rt, {key: value}):
                gate = node._Gate(1, None, 'dedicated')
                gate.marker, gate.holder = self.marker, self.holder
                gate.last = time.monotonic()
                with patch.object(gate.stop, 'wait', side_effect=[False, True]):
                    gate.monitor(self.client)
                    self.assertTrue(gate.lost.wait(1))
                with self.assertRaises(node.NodeError):
                    gate.check_live()
        gate.lost.clear()
        gate.cloud_last = time.monotonic() - 16
        with self.assertRaises(node.NodeError):
            gate.check_live()

    def test_exception_in_engine_survives_recovery_failure(self):
        with self.assertRaisesRegex(RuntimeError, 'engine'), self.lease():
            self.client._json_request.side_effect = OSError('private')
            raise RuntimeError('engine')
        self.assertIn('released', self.events)

    def test_second_cloud_check_refuses_and_releases(self):
        old = self.boot.side_effect

        def busy(*args):
            old(*args)
            self.queue.update(active_jobs=1)
        self.boot.side_effect = busy
        with self.assertRaises(node.NodeError), self.lease():
            self.fail()
        self.assertEqual(self.events[-3:], ['marker-closed', 'released', 'available'])

    def test_cloud_failure_does_not_expose_response(self):
        self.client._json_request.side_effect = RuntimeError('secret token')
        with self.assertRaises(node.NodeError) as error, self.lease():
            self.fail()
        self.assertNotIn('secret', str(error.exception))
        self.boot.assert_not_called()

    def test_recovery_failure_is_not_success(self):
        with self.assertRaisesRegex(node.NodeError, '恢复'), self.lease():
            self.client._json_request.side_effect = RuntimeError('secret token')
        self.marker.wait.assert_called_once()
        self.holder.wait.assert_called_once()

    def test_release_waits_for_both_readiness_and_acceptance(self):
        def caps(ready, accepting):
            return dict(node_ready=ready, accepting_jobs=accepting, engine='tela', protocol='ocv-h3/1')
        self.client._json_request.side_effect = [caps(False, False), caps(True, False), caps(True, True)]
        with patch.object(node.time, 'sleep') as pause:
            node._restored(self.client)
            self.assertEqual(pause.call_count, 2)
        self.client._json_request.side_effect = [caps(True, False)] * 12
        with patch.object(node.time, 'sleep'), self.assertRaisesRegex(node.NodeError, '恢复'):
            node._restored(self.client)


class GuardTests(unittest.TestCase):
    def test_explicit_local_policy_only(self):
        with tempfile.TemporaryDirectory() as td, patch.object(sys, 'platform', 'win32'), \
                patch.object(node, 'local_user', return_value={'id': 7}), \
                patch.object(node, 'local_auth_enabled', return_value=True) as local, \
                patch.object(node, '_CONFIG', Path(td).resolve() / 'node.json'):
            self.assertFalse(node._enabled(7))
            for bad in ['[]', '{}', 'invalid', '{"schema":1,"rayworker_idle_yield":1}',
                        '{"schema":true,"rayworker_idle_yield":true}',
                        '{"schema":1,"rayworker_idle_yield":true,"exe":"x"}',
                        '{"schema":1,"rayworker_idle_yield":false,"rayworker_idle_yield":true}']:
                node._CONFIG.write_text(bad, encoding='utf8')
                self.assertFalse(node._enabled(7))
            node._CONFIG.write_text('{"schema":1,"rayworker_idle_yield":true}', encoding='utf8')
            self.assertTrue(node._enabled(7))
            self.assertFalse(node._enabled(25))
            local.return_value = False
            self.assertFalse(node._enabled(7))

    def test_windows_probes_require_exactly_one_distro_and_one_idle_card(self):
        with patch.object(sys, 'platform', 'win32'), patch.object(node, '_system') as system, \
                patch.object(node.subprocess, 'check_output') as read:
            system.return_value.exists.return_value = True
            read.return_value = b''
            self.assertFalse(node._running())
            read.return_value = 'RayWorker\r\n'.encode('utf-16-le')
            self.assertTrue(node._running())
            read.return_value = b'RayWorker\nUbuntu'
            with self.assertRaises(node.NodeError):
                node._running()
            read.return_value = b'20000, 12'
            self.assertEqual(node._idle(), 20000)
            for row in [b'19999, 0', b'21000, 13', b'21000, 3\n22000, 0', b'N/A, 0']:
                read.return_value = row
                with self.assertRaises(ValueError):
                    node._idle()

    def test_holder_source_compiles_and_unknown_messages_fail_closed(self):
        compile(node._HOLDER, '<fixed-holder>', 'exec')  # never execute it in these tests
        for trace in ([b'LOCKED\n', b'YIELD\n'], [b'REFUSED\n'], [], [b'BAD\n']):
            gate = node._Gate(1, None)
            gate.holder = Mock(stdout=iter(trace))
            gate._observe()
            with self.assertRaises(node.NodeError):
                gate.check_live()
