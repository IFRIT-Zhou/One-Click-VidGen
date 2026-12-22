"""CPU-only process lifecycle tests. Run on Linux; no production modules or GPUs."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event, Thread

if sys.platform == "linux":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tela42_attempt import Attempts, Busy, Conflict, audio_mode, fingerprint, run_step


@unittest.skipUnless(sys.platform == "linux", "Linux flock and process group semantics")
class AttemptTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Attempts(self.root)
        self.key = ("h3job_" + "a"*32, "1"*32)
        self.digest = fingerprint({"seed": 42}, b"image")

    def run_once(self, fn):
        return self.store.run(*self.key, self.digest, fn)

    def poll(self, **kwargs):
        return self.store.poll(*self.key, **kwargs)

    def test_distinguish_lip_rhythm_and_legacy(self):
        with_voice = dict(reference_audio_asset_id="a")
        self.assertEqual(audio_mode({}), "image")
        self.assertEqual(audio_mode(with_voice), "rhythm")
        self.assertEqual(audio_mode(dict(with_voice, reference_audio_lipsync=False)), "rhythm")
        self.assertEqual(audio_mode(dict(with_voice, reference_audio_lipsync=True)), "lip")
        for bad in [0, 1, "false", None]:
            with self.assertRaises(ValueError):
                audio_mode(dict(with_voice, reference_audio_lipsync=bad))
        with self.assertRaises(ValueError):
            audio_mode(dict(reference_audio_lipsync=True))
        with self.assertRaises(ValueError):
            fingerprint(with_voice, b"a")
        with self.assertRaises(ValueError):
            fingerprint({}, b"a", b"unexpected")
        self.assertNotEqual(fingerprint(with_voice, b"a", b"1"), fingerprint(with_voice, b"a", b"2"))

    def test_foreign_token_payload_and_replay(self):
        first = self.run_once(lambda *_: {"num_frames": 107})
        self.assertEqual(first["status"], "succeeded")
        self.assertEqual(first, self.run_once(lambda *_: self.fail("resubmitted")))
        self.assertEqual(first, self.poll(cancel=True))
        with self.assertRaises(Conflict):
            self.store.poll(self.key[0], "2"*32, cancel=True)
        with self.assertRaises(Conflict):
            self.store.run(*self.key, fingerprint({"seed":42}, b"changed"), self.fail)
        with self.assertRaises(ValueError):
            self.store.poll("../other", self.key[1])
        self.assertEqual(first, self.poll())

    def test_busy_and_queued_cancellation(self):
        with self.store.reserve_gpu():  # TTS owns the private test slot
            with self.assertRaises(Busy):
                self.run_once(self.fail)
        self.assertEqual(self.poll()["status"], "unknown")
        entered, wake = Event(), Event()
        def work(fd, check):
            entered.set()
            wake.wait(5)
            check()
            self.fail("cancelled before launch")
        worker = Thread(target=self.run_once, args=(work,))
        worker.start()
        try:
            self.assertTrue(entered.wait(3))
            self.assertEqual(self.run_once(self.fail)["status"], "running")
            self.assertTrue(self.poll(cancel=True)["cancel_requested"])
            with self.assertRaises(Busy):
                with self.store.reserve_gpu():
                    self.fail("TTS preempted owner")
        finally:
            wake.set()
            worker.join(4)
        self.assertEqual(self.poll()["status"], "cancelled")

    def wait_for(self, pred):
        for _ in range(200):
            if pred():
                return
            time.sleep(0.025)
        self.fail("timed out waiting for fixture")

    def sleeper(self, fd, check, timeout=7):
        run_step([sys.executable, "-I", "-c",
                  "import time,pathlib;pathlib.Path('started').touch();time.sleep(1.4)"],
                 self.root, {"PATH":"/usr/bin:/bin"}, fd, check, timeout=timeout)
        return {}
    def test_cancel_during_real_process(self):
        worker = Thread(target=self.run_once, args=(self.sleeper,))
        worker.start()
        self.wait_for((self.root/"started").exists)
        self.assertTrue(self.poll(cancel=True)["cancel_requested"])
        worker.join(4)
        self.assertEqual(self.poll()["status"], "cancelled")
        with self.store.reserve_gpu():
            pass
        self.assertEqual(self.run_once(self.fail)["status"], "cancelled")

    def test_timeout_and_rejected_result(self):
        failed = self.run_once(lambda fd,c: self.sleeper(fd,c,timeout=0.15))
        self.assertEqual(failed["error_code"], "ENGINE_TIMEOUT")
        self.assertEqual(failed,self.run_once(self.fail))
        def rejected(*_):
            raise ValueError("incomplete media")
        bad = self.store.run("h3job_"+"b"*32, self.key[1], self.digest, rejected)
        self.assertEqual(bad["error_code"], "RESULT_VALIDATION_FAILED")

    def test_supervisor_death_child_keeps_lease(self):
        # Child inherits the GPU descriptor and exits independently.
        pid = os.fork()
        if not pid:
            def crash(fd, check):
                # Keep the live handle until the deliberate supervisor crash.
                child = subprocess.Popen(["/usr/bin/sleep","1.2"],pass_fds=(fd,),
                                         stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
                if child.poll() is not None:
                    os._exit(75)
                os._exit(73)
            try:
                self.run_once(crash)
            finally:
                os._exit(74)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid,0)[1]),73)
        self.assertEqual(self.poll()["status"],"running")
        with self.assertRaises(Busy):
            with self.store.reserve_gpu():
                self.fail("TTS admitted over orphan")
        self.wait_for(lambda: self.poll()["status"]=="failed")
        self.assertEqual(self.run_once(self.fail)["error_code"], "WORKER_LOST")
        with self.store.reserve_gpu():
            pass


if __name__ == "__main__":
    unittest.main()
