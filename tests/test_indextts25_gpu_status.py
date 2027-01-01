"""Offline health checks: never invoke the real GPU, models or cloud services."""
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from backend.app import indextts25_local as local
from backend.app import main


class IndexTTSGPUStatusTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.system = Path(use(tempfile.TemporaryDirectory())).resolve()
        self.binary = self.system / "nvidia-smi.exe"
        use(patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": "0"}))
        use(patch.object(local, "_gpu_cache", (0.0, "unknown")))
        use(patch("backend.app.realita_system_info._system_dir", return_value=self.system))
        use(patch.object(local.sys, "platform", "win32"))
        self.run = use(patch.object(local.subprocess, "run"))

    def test_windows_no_tool_and_no_driver_vs_tool_missing_alone(self):
        self.assertEqual(local.tts25_gpu_status(), "unavailable")
        (self.system / "nvcuda.dll").touch()
        self.assertEqual(local._probe_nvidia(), "unknown")
        self.run.assert_not_called()

    def test_multiple_gpus_and_cached_result(self):
        self.binary.touch()
        self.run.return_value = subprocess.CompletedProcess([], 0, b"0\r\n1\r\n", b"")
        with patch.object(local.time, "monotonic", return_value=1) as now:
            self.assertEqual(local.tts25_gpu_status(), "detected")
            self.assertEqual(local.tts25_gpu_status(), "detected")
            self.run.assert_called_once()
            self.assertEqual(self.run.call_args.args[0][0], str(self.binary))
            self.assertLessEqual(self.run.call_args.kwargs["timeout"], 1)
            now.return_value = 125
            self.run.return_value = subprocess.CompletedProcess([], 1, b"", b"No devices were found")
            self.assertEqual(local.tts25_gpu_status(), "unavailable")
            self.assertEqual(self.run.call_count, 2)

    def test_driver_error_and_ambiguous_errors_are_not_equivalent(self):
        self.binary.touch()
        self.run.return_value = subprocess.CompletedProcess([], 9, b"", b"Driver Not Loaded")
        self.assertEqual(local._probe_nvidia(), "unavailable")
        self.run.return_value = subprocess.CompletedProcess([], 1, b"", b"temporarily busy")
        self.assertEqual(local._probe_nvidia(), "unknown")
        self.run.side_effect = subprocess.TimeoutExpired("nvidia-smi", 1)
        self.assertEqual(local.tts25_gpu_status(), "unknown")
        self.assertEqual(local.tts25_gpu_status(), "unknown")
        self.assertEqual(self.run.call_count, 3)

    def test_explicitly_hidden_devices_do_not_trigger_driver_calls(self):
        self.binary.touch()
        for mask in ("", "-1"):
            with patch.dict(os.environ, {"CUDA_VISIBLE_DEVICES": mask}):
                self.assertEqual(local.tts25_gpu_status(), "unavailable")
        self.run.assert_not_called()

    def test_health_distinguishes_resource_readiness_from_gpu_availability(self):
        with patch.object(main, "load_indextts25_config") as load, \
                patch("backend.app.release_version.release_info", return_value={}), \
                patch.object(main, "_launcher_tasks", return_value=[]), \
                patch.object(main, "db_status", return_value={}), \
                patch.object(main, "drama3_ready", return_value=False), \
                patch.object(main, "language_provider_status", return_value={}), \
                patch.object(main, "local_tts_component_status", return_value={}):
            load.return_value.ready = True
            health = main.health()
        self.assertIs(health["tts25_online"], True)
        self.assertEqual(health["tts25_gpu_status"], "unavailable")
        self.run.assert_not_called()
