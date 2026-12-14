from contextlib import ExitStack
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from tools.local_service_watchdog import monitor, _tasks_running, _track_process, STALE_SECONDS


class LocalServiceWatchdogTest(unittest.TestCase):
    def test_status_timeout_is_not_idle_and_paused_confirmation_is_not_a_worker(self):
        with patch('tools.local_service_watchdog.build_opener') as opener:
            response = MagicMock()
            opener.return_value.open.return_value.__enter__.return_value = response
            response.read.return_value = b'{"ok":true,"active_task_count":1,"active_tasks":[{"status":"running"}]}'
            self.assertTrue(_tasks_running())
            response.read.return_value = b'{"ok":true,"active_task_count":1,"active_tasks":[{"status":"waiting_confirmation"}]}'
            self.assertFalse(_tasks_running())
            response.read.side_effect = TimeoutError()
            self.assertIsNone(_tasks_running())

    @unittest.skipUnless(os.name == "nt", "Windows process handles")
    def test_handle_tracks_lifetime_without_signalling_the_child(self):
        with ExitStack() as handles, subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ) as child:
            alive = _track_process(child.pid, handles)
            self.assertTrue(alive())
            child.stdin.close()
            child.wait(timeout=10)
            self.assertFalse(alive())

    def test_loading_stall_never_stops_live_host_then_respects_running_job(self):
        self.assertGreaterEqual(STALE_SECONDS, 30)
        with tempfile.TemporaryDirectory() as folder:
            heartbeat = Path(folder) / "launcher_own.heartbeat"
            heartbeat.touch()
            host = Mock(side_effect=[True, True, False, False, False])
            with (
                patch("tools.local_service_watchdog._tasks_running", side_effect=[True, None, False]) as jobs,
                patch("tools.local_service_watchdog._terminate_process_tree") as terminate,
            ):
                monitor(heartbeat, [101, 202], stale_after=.01, poll_interval=.002,
                        host_alive=host, services={101:lambda: True, 202:lambda: False})
            self.assertEqual(host.call_count, 5)
            self.assertEqual(jobs.call_count, 3)
            terminate.assert_called_once_with(101, None)

    def test_heartbeat_recovers_during_status_probe(self):
        with tempfile.TemporaryDirectory() as folder:
            heartbeat = Path(folder) / "launcher_own.heartbeat"
            heartbeat.touch()
            def probe():
                if jobs.call_count == 1:
                    os.utime(heartbeat, (10, 10))
                return False
            with (
                patch("tools.local_service_watchdog._tasks_running", side_effect=probe) as jobs,
                patch("tools.local_service_watchdog._terminate_process_tree") as terminate,
            ):
                monitor(heartbeat, [101], stale_after=.01, poll_interval=.002,
                        host_alive=lambda: False, services={101:lambda: True})
            self.assertEqual(jobs.call_count, 2)
            terminate.assert_called_once_with(101, None)

    def test_launcher_sees_active_studio_without_project_paths(self):
        from backend.app import main, video_studio
        with (patch.object(main.store, 'active_job_summary', return_value=[]),
              patch.object(main.edit_store, 'active_job_summary', return_value=[]),
              patch.object(video_studio, 'ACTIVE', {'private-project-1', 'private-project-2'})):
            state = main.runtime_state()
            self.assertEqual(state['active_task_count'], 2)
            self.assertNotIn('private-project', str(state))
            video_studio.ACTIVE.clear()
            self.assertEqual(main.runtime_state()['active_task_count'], 0)

    def test_stale_heartbeat_terminates_only_supplied_pids(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            heartbeat = Path(temp_dir) / "launcher.heartbeat"
            heartbeat.write_text("alive", encoding="utf-8")
            with patch("tools.local_service_watchdog._terminate_process_tree") as terminate:
                worker = threading.Thread(
                    target=monitor,
                    args=(heartbeat, [101, 202]),
                    kwargs={"stale_after": 0.05, "poll_interval": 0.01},
                )
                worker.start()
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive())
                self.assertEqual([call.args[0] for call in terminate.call_args_list], [101, 202])

    def test_stale_heartbeat_keeps_services_when_another_launcher_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            heartbeat = Path(temp_dir) / "launcher_own.heartbeat"
            heartbeat.write_text("alive", encoding="utf-8")
            with (
                patch("tools.local_service_watchdog._has_live_peer_heartbeat", return_value=True),
                patch("tools.local_service_watchdog._terminate_process_tree") as terminate,
            ):
                monitor(
                    heartbeat,
                    [101, 202],
                    stale_after=0.02,
                    poll_interval=0.005,
                )
                terminate.assert_not_called()
                self.assertFalse(heartbeat.exists())


if __name__ == "__main__":
    unittest.main()
