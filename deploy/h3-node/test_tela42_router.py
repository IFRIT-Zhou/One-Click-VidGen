"""No Docker, Windows probes, credentials, or real GPUs."""
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from test_node3_agent import agent
from tela42_router import ROUTE, Router, gpu_available


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "tela42/state").mkdir(parents=True)
        (self.root / "tela42-enabled").touch()
        self.active = set()
        self.node = Mock()
        self.node.busy.return_value = False
        self.node.ready.return_value = True
        self.node.owns.return_value = False
        self.node.submit.return_value = {"status": "running"}
        probe = patch("tela42_router.gpu_available", return_value=True)
        self.gpu = probe.start()
        self.addCleanup(probe.stop)
        self.req = dict(engine="tela", job_id="h3job_" + "a"*32, attempt_token="1"*32,
                        spec=dict(ROUTE, reference_audio_lipsync=False))

        def docker(verb, *args, **kw):
            if verb == "start":
                self.active.add(args[-1])
            elif verb == "stop":
                self.active.remove(args[-1])
            elif verb != "update":
                raise AssertionError(verb)

        def api(path, data=None):
            if path == "/queue":
                return {"queue_running": [], "queue_pending": []}
            if path == "/system_stats":
                return {"devices": [{"type": "cuda"}]}
            raise AssertionError(path)

        settings = patch.multiple(agent, ROOT=self.root, boot_id=lambda: "boot",
            scheduler_owns_gpu=lambda: True, guard_windows_h3=Mock(),
            running=self.active.__contains__, api=api, docker=docker,
            preserve_scheduler_restart_policy=Mock(),
            _tela_router=lambda: Router(agent, self.node))
        settings.start()
        self.addCleanup(settings.stop)

    def call(self, action, **kw):
        return agent.dispatch({"action": action, **kw})

    def test_cold_native_phase_excludes_tts_until_supervisor_exit(self):
        self.call("start_h3")
        status = self.call("status")
        self.assertTrue(status["ready"] and status["h3_running"] and status["tela42_ready"])
        self.assertFalse(self.active)
        self.call("submit", **self.req)
        self.node.submit.assert_called_once()
        self.node.busy.return_value = True
        for action in ("stop_all", "stop_h3", "start_tts"):
            with self.assertRaisesRegex(RuntimeError, "H3_BUSY"):
                self.call(action)
        self.assertTrue(self.call("status")["busy"])
        self.node.busy.return_value = False
        self.call("start_tts")
        self.assertEqual(self.active, {agent.TTS})
        self.assertFalse(self.call("status")["h3_running"])

    def test_no_permission_from_stale_boot_or_desktop(self):
        self.call("start_h3")
        with patch.object(agent, "boot_id", return_value="different"):
            with self.assertRaisesRegex(RuntimeError, "PHASE_NOT_GRANTED"):
                self.call("submit", **self.req)
        agent.guard_windows_h3.side_effect = RuntimeError("WINDOWS_H3_BUSY")
        with self.assertRaisesRegex(RuntimeError, "WINDOWS_H3_BUSY"):
            self.call("submit", **self.req)
        self.node.submit.assert_not_called()

    def test_replay_and_cancel_keep_original_engine_when_disabled(self):
        self.node.owns.return_value = True
        (self.root / "tela42-enabled").unlink()
        for action in ("poll", "cancel", "result"):
            self.call(action, **self.req)
            getattr(self.node, action).assert_called_once()
        self.assertFalse(self.active)
        with self.assertRaisesRegex(RuntimeError, "ROUTE_CONFLICT"):
            self.call("poll", job_id=self.req["job_id"], attempt_token=self.req["attempt_token"])

    def test_legacy_then_native_never_overlap(self):
        self.call("prepare_dedicated_h3")
        old = dict(self.req, action="submit", engine=None, spec={"prompt": "old"})
        original = agent._legacy_dispatch
        with patch.object(agent, "_legacy_dispatch", side_effect=lambda req:
                          {"status": "legacy"} if req["action"] == "submit" else original(req)):
            self.assertEqual(agent.dispatch(old)["status"], "legacy")
        self.assertEqual(self.active, {agent.H3})
        self.call("submit", **self.req)
        self.assertFalse(self.active)
        self.node.submit.assert_called_once()

    def test_no_route_conversion_or_partial_dispatch(self):
        self.call("start_h3")
        with self.assertRaisesRegex(RuntimeError, "ROUTE_CONFLICT"):
            self.call("submit", **dict(self.req, engine=None))
        with self.assertRaisesRegex(RuntimeError, "INVALID_WORKFLOW"):
            self.call("submit", **dict(self.req, spec=ROUTE))
        with patch.object(agent, "read_job", return_value=(None, {"status": "running"})):
            with self.assertRaisesRegex(RuntimeError, "ROUTE_CONFLICT"):
                self.call("submit", **self.req)
        self.node.submit.assert_not_called()

    def test_marker_off_and_windows_block_do_not_advertise(self):
        base = dict(h3_running=False, h3_ready=False, h3_busy=False, exclusive=True, tts_running=False)
        for blocked in (False, True):
            row = Router(agent, self.node).health(dict(base, local_h3=dict(known=True, blocked=blocked)))
            self.assertEqual(row["tela42_ready"], not blocked)
            self.assertFalse(row["h3_running"])
        (self.root / "tela42-enabled").unlink()
        self.assertFalse(self.call("status")["tela42_ready"])

    def test_partial_install_preserves_legacy_but_lost_active_state_blocks(self):
        (self.root / "tela42/state").rmdir()
        with self.assertRaisesRegex(RuntimeError, "STATE_MISSING"):
            self.call("start_tts")
        (self.root / "tela42-enabled").unlink()
        self.assertNotIn("tela42_ready", self.call("status"))
        with self.assertRaisesRegex(RuntimeError, "TELA42_UNAVAILABLE"):
            self.call("submit", **self.req)
        (self.root / "tela42-phase.json").touch()
        with self.assertRaisesRegex(RuntimeError, "STATE_MISSING"):
            self.call("start_tts")

    def test_cold_health_checks_headroom_but_resident_tts_can_drain(self):
        self.gpu.side_effect = lambda host, *, idle=False: not idle
        row = dict(local_h3=dict(known=True, blocked=False), h3_running=False,
                   h3_ready=False, h3_busy=False, exclusive=True, tts_running=False)
        router = Router(agent, self.node)
        self.assertFalse(router.health(dict(row))["tela42_ready"])
        self.assertTrue(router.health(dict(row, tts_running=True))["tela42_ready"])

    def test_no_dispatch_after_free_memory_drops(self):
        self.call("start_h3")
        self.gpu.side_effect = lambda host, *, idle=False: not idle
        with self.assertRaisesRegex(RuntimeError, "RESOURCE_BLOCKED"):
            self.call("submit", **self.req)
        self.node.submit.assert_not_called()

    def test_probe_distinguishes_resident_and_idle(self):
        with patch.object(Path, "exists", return_value=True), patch.object(Path, "is_file", return_value=True), \
                patch("tela42_router.subprocess.run") as run:
            for csv, capacity, idle in (("24139, 22000, 0", True, True), ("24139, 300, 98", True, False),
                                        ("N/A", False, False), ("8192, 8000, 2", False, False)):
                run.return_value.stdout = csv
                self.assertEqual(gpu_available(agent), capacity)
                self.assertEqual(gpu_available(agent, idle=True), idle)
