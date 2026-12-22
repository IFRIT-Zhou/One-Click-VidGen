"""Private temp roots only. Linux subprocesses + CPU FFmpeg; no actual Tela or GPU."""
import base64
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

if sys.platform == "linux":
    import pwd
    here = Path(__file__).resolve().parent
    sys.path[:0] = [str(here), str(here.parents[1] / "docs/cluster/Tela42_20261215")]
    from tela42_node import TelaNode, _ROUTE, _WEIGHTS, _RUNTIME


_FAKE = """#!/usr/bin/python3 -I
from pathlib import Path
import os, sys, time, wave, shutil
assert os.geteuid() != 0 and 'ADMIN_SECRET' not in os.environ
assert os.environ['COMFYUI_MODELS'] == 'off'
assert Path(os.environ['TELA_CACHE']) == Path.cwd() / 'cache'
assert sys.argv[1] == 'render' and sys.argv[-1] == 'raw.mp4'
assert '--prompt' in sys.argv and '@prompt.txt' in sys.argv
assert Path('prompt.txt').read_text() == 'test $(ignored) /still/data'
assert Path('ref.png').is_file()
state = Path.cwd().parent
root = state.parent
with (state / 'calls').open('a') as f:
    ref = 'none'
    if Path('input.wav').exists():
        ref = 'voice.wav' if Path('voice.wav').exists() else 'input.wav'
        assert ref in sys.argv
        with wave.open(ref) as w:
            ref += ':' + str(w.getnframes())
    print(ref, file=f)
for _ in range(200):
    if not (root / 'wait').exists():
        break
    time.sleep(.03)
if (root / 'reject').exists():
    sys.exit(1)
shutil.copyfile(root / 'fake.mp4', 'raw.mp4')
"""


@unittest.skipUnless(sys.platform == "linux", "requires Linux file and process semantics")
class NodeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not Path("/usr/bin/ffmpeg").is_file():
            raise unittest.SkipTest("CPU FFmpeg is required")
        fake = tempfile.TemporaryDirectory()
        cls.addClassCleanup(fake.cleanup)
        def output(name, *args):
            path = Path(fake.name) / name
            subprocess.run(["/usr/bin/ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                            "-i", "color=c=blue:s=512x512:r=24", *args, "-threads", "1", str(path)],
                           env={"CUDA_VISIBLE_DEVICES": "-1"}, timeout=15, check=True)
            return path.read_bytes()
        cls.picture = output("test.png", "-frames:v", "1")
        cls.movie = output("fake.mp4", "-frames:v", "22", "-c:v", "libx264")

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.root.chmod(0o755)
        self.account = pwd.getpwnam("nobody") if not os.getuid() else pwd.getpwuid(os.getuid())
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        if os.getuid() == 0:
            os.chown(self.state, self.account.pw_uid, self.account.pw_gid)
        sizes = patch.dict(_WEIGHTS, {name: len(b"fixture") for name in _WEIGHTS})
        sizes.start()
        self.addCleanup(sizes.stop)
        files = [self.root / "models" / name for name in _WEIGHTS]
        files.extend(self.root / "runtime" / name for name in _RUNTIME)
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            path.write_bytes(b"fixture")
            path.chmod(0o644)
        self.engine = self.root / "runtime/bin/tela"
        self.engine.parent.mkdir(parents=True)
        self.engine.write_text(_FAKE)
        self.engine.chmod(0o755)
        movie = self.root / "fake.mp4"
        movie.write_bytes(self.movie)
        movie.chmod(0o644)
        for path in self.root.rglob("*"):
            if path.is_dir() and path != self.state:
                path.chmod(0o755)
        self.node = TelaNode(self.root, user=self.account.pw_name)
        self.spec = dict(_ROUTE, prompt="test $(ignored) /still/data", fps=24, num_frames=22,
                         duration_seconds=0.8, width=512, height=512, seed=42,
                         reference_image_asset_id="h3asset_" + "b"*32, reference_audio_lipsync=False)
        self.req = dict(job_id="h3job_" + "a"*32, attempt_token="1"*32, spec=self.spec,
                        image_b64=base64.b64encode(self.picture).decode())
        self.pause = self.root / "wait"
        self.calls = self.state / "calls"
        self.output = self.state / (self.req["job_id"] + ".mp4")
        self.assertTrue(self.node.ready())

    def wait(self, predicate):
        for _ in range(200):
            if predicate():
                return
            time.sleep(0.04)
        self.fail("private test process did not respond")

    def terminal(self, req=None):
        req = req or self.req
        self.wait(lambda: self.node.poll(req)["status"] != "running")
        self.assertFalse(self.node.busy())
        return self.node.poll(req)

    def voice(self, lip):
        source = io.BytesIO()
        with wave.open(source, "wb") as wav:
            wav.setparams((1, 2, 48000, 0, "NONE", ""))
            wav.writeframes(b"\0\0"*8000)
        self.req["audio_b64"] = base64.b64encode(source.getvalue()).decode()
        self.spec.update(reference_audio_asset_id="h3asset_" + "c"*32,
                         reference_audio_lipsync=lip)

    def test_async_reconnect_replay_delivery_and_corruption(self):
        self.pause.touch()
        self.assertFalse(self.node.owns(self.req))
        self.assertFalse(self.node.owns(dict(self.req, attempt_token="a"*64)))
        self.assertEqual(self.node.submit(self.req)["status"], "running")
        self.node = TelaNode(self.root, user=self.account.pw_name)
        self.assertTrue(self.node.owns(self.req))
        self.assertTrue(self.node.busy())
        self.assertEqual(self.node.submit(self.req), self.node.poll(self.req))
        with self.assertRaisesRegex(RuntimeError, "STALE_ATTEMPT"):
            self.node.submit(dict(self.req, spec=dict(self.spec, seed=43)))
        with self.assertRaisesRegex(RuntimeError, "STALE_ATTEMPT"):
            self.node.cancel(dict(self.req, attempt_token="0"*32))
        with self.assertRaisesRegex(RuntimeError, "H3_BUSY"):
            self.node.submit(dict(self.req, job_id="h3job_" + "f"*32))
        self.pause.unlink()
        done = self.terminal()
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["metadata"]["num_frames"], 22)
        self.assertGreater(done["timings"]["execution_seconds"], 0)
        self.assertEqual(done, self.node.cancel(self.req))
        self.engine.unlink()  # rollback must not prevent delivery/replay
        self.assertFalse(self.node.ready())
        self.assertEqual(done, self.node.submit(self.req))
        self.assertEqual(self.calls.read_text(), "none\n")
        self.assertFalse(list(self.state.glob("render-*")))
        item = self.node.result(self.req)
        self.assertEqual(item["metadata"], done["metadata"])
        self.assertEqual(base64.b64decode(item["data_b64"]), self.output.read_bytes())
        self.assertEqual(self.output.stat().st_uid, self.account.pw_uid)
        self.assertNotIn("ignored", next(self.state.glob("*.json")).read_text())
        self.output.write_bytes(b"x" * item["bytes"])
        failure = dict(status="failed", error_code="RESULT_VALIDATION_FAILED", engine="tela",
                       job_id=self.req["job_id"], attempt_token=self.req["attempt_token"])
        self.assertEqual(self.node.result(self.req), failure)
        self.output.unlink()
        self.assertEqual(self.node.result(self.req), failure)
        self.output.symlink_to(self.root / "fake.mp4")
        self.assertEqual(self.node.result(self.req), failure)
        self.assertEqual(done, self.node.submit(self.req))

    def test_cancel_tombstone_and_running_process(self):
        other = dict(self.req, job_id="h3job_" + "f"*32)
        self.assertEqual(self.node.poll(other)["status"], "unknown")
        cancelled = self.node.cancel(other)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.node.submit(other), cancelled)
        self.assertFalse(self.calls.exists())
        self.pause.touch()
        self.node.submit(self.req)
        self.wait(self.calls.exists)
        self.assertTrue(self.node.cancel(self.req)["cancel_requested"])
        self.assertEqual(self.terminal()["status"], "cancelled")
        self.assertEqual(self.node.submit(self.req)["status"], "cancelled")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.calls.read_text(), "none\n")

    def test_rhythm_uses_unmodified_wav_lip_pads_only_on_explicit_true(self):
        for number, lip in enumerate((False, True)):
            self.req["job_id"] = "h3job_" + str(number)*32
            self.voice(lip)
            self.node.submit(self.req)
            self.assertEqual(self.terminal()["status"], "succeeded")
        self.assertEqual(self.calls.read_text(), "input.wav:8000\nvoice.wav:44000\n")

    def test_invalid_input_cannot_start_or_mutate_state(self):
        too_big = self.picture[:16] + struct.pack(">II", 5000, 5000) + self.picture[24:]
        requests = [dict(self.req, image_b64=base64.b64encode(too_big).decode()),
                    dict(self.req, image_b64="invalid"), dict(self.req, audio_b64="AAAA"),
                    dict(self.req, job_id="../bad"), dict(self.req, attempt_token="0"*31)]
        for key, value in [("engine", "legacy"), ("reference_audio_lipsync", 1),
                           ("num_frames", 345), ("reference_audio_lipsync", True)]:
            requests.append(dict(self.req, spec=dict(self.spec, **{key: value})))
        for req in requests:
            with self.assertRaises(RuntimeError):
                self.node.submit(req)
        self.voice(False)
        self.req["audio_b64"] = "AAAA"
        with self.assertRaises(RuntimeError):
            self.node.submit(self.req)
        self.assertFalse(self.node.owns(self.req))
        self.assertFalse(self.node.busy())
        self.assertFalse(self.calls.exists())

    def test_failed_tool_never_rerenders(self):
        (self.root / "reject").touch()
        self.node.submit(self.req)
        failed = self.terminal()
        self.assertEqual(failed["error_code"], "ENGINE_ERROR")
        self.assertEqual(self.node.submit(self.req), failed)
        with self.assertRaises(RuntimeError):
            self.node.result(self.req)
        self.assertEqual(self.calls.read_text(), "none\n")

    def test_private_directory_and_no_symlink_lock_or_journal(self):
        self.assertFalse(TelaNode(self.root, user="root").ready())
        self.state.chmod(0o755)
        self.assertFalse(self.node.ready())
        self.state.chmod(0o700)
        (self.state / "gpu.lock").symlink_to(self.engine)
        with self.assertRaises(RuntimeError):
            self.node.busy()
        (self.state / "gpu.lock").unlink()
        (self.state / (self.req["job_id"] + ".json")).symlink_to(self.engine)
        with self.assertRaises(RuntimeError):
            self.node.submit(self.req)
        self.assertFalse(self.calls.exists())

    def test_readiness_rejects_partial_install(self):
        path = self.root / "models" / next(iter(_WEIGHTS))
        path.write_bytes(b"short")
        self.assertFalse(self.node.ready())
        with self.assertRaisesRegex(RuntimeError, "TELA_NOT_READY"):
            self.node.submit(self.req)
        self.assertFalse(self.node.owns(self.req))
        self.assertFalse(self.node.busy())


if __name__ == "__main__":
    unittest.main()
