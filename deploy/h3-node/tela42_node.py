"""Private Linux RPC adapter for native Tela 4+2. No service or enable switch.

The caller is the single-threaded node3_agent under its phase lock. It owns
the scheduler lease and must check the other engines before new submissions.
Install tela42_plan.py next to this module, not in the worker's writable tree.
root is a fixed operator path containing runtime/, models/ and a pre-created,
local state/ (0700, owned by the unprivileged renderer). Keep its journals on
rollback: existing attempts must still be queried through this adapter.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import struct
import subprocess
import tempfile
import time
import wave

from tela42_attempt import Attempts, Busy, Conflict, _save, audio_mode, fingerprint, run_step
from tela42_plan import CHECKPOINT, ENCODER, LORA, UPSCALER, build
from tela42_result import MAX_BYTES, validate_result


_ROUTE = dict(protocol="ocv-h3/1", engine="tela", recipe="4+2",
              workflow_revision="h3-tela42-linux-v1", model="minimax-h3")
# Full SHA-256 verification belongs to installation. Readiness checks the same
# manifest by byte count without scanning 59 GB on each scheduler heartbeat.
_WEIGHTS = {
    CHECKPOINT: 20970379616, ENCODER: 27141342152, LORA: 1956171984, UPSCALER: 690592992,
    "vae/minimax_h3_audio_vae_fp32.safetensors": 605254808,
    "vae/minimax_h3_video_vae_fp16.safetensors": 5207808496,
    "vae/minimax_h3_video_vae_int8_convrot.safetensors": 2811065184,
}
_RUNTIME = ("lib/libtela.so", "assets/h3-act-scales.safetensors",
            "assets/qwen3vl-act-scales.safetensors", "assets/qwen2-tokenizer/merges.txt",
            "assets/qwen2-tokenizer/vocab.json", "assets/qwen2-tokenizer/tokenizer_config.json")
_ENV = dict(PATH="/usr/bin:/bin", LANG="C.UTF-8", CUDA_VISIBLE_DEVICES="-1")


def _decode(value, limit):
    if not isinstance(value, str) or len(value) > 4 * ((limit + 2) // 3):
        raise ValueError
    data = base64.b64decode(value, validate=True)
    if not 0 < len(data) <= limit:
        raise ValueError
    return data


def _inputs(req):
    spec = req["spec"]
    if (not isinstance(spec, dict) or any(spec.get(k) != v for k, v in _ROUTE.items())
            or type(spec.get("reference_audio_lipsync")) is not bool
            or not isinstance(spec.get("prompt"), str) or len(spec["prompt"]) > 12000
            or "\0" in spec["prompt"]):
        raise ValueError
    mode = audio_mode(spec)
    if ("audio_b64" in req) != (mode != "image"):
        raise ValueError
    for key in ("reference_image_asset_id", "reference_audio_asset_id"):
        if key == "reference_audio_asset_id" and spec.get(key) is None:
            continue
        if not re.fullmatch(r"h3asset_[0-9a-f]{32}", spec[key]):
            raise ValueError
    # The head normalises all supported source formats to a single PNG.
    picture = _decode(req["image_b64"], 20 * 1024 * 1024)
    if not picture.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or len(picture) < 33:
        raise ValueError
    w, h = struct.unpack_from(">II", picture, 16)
    if not 0 < w * h <= 16_000_000:
        raise ValueError
    voice = None
    if mode != "image":
        voice = _decode(req["audio_b64"], 2 * 1024 * 1024)
        with wave.open(io.BytesIO(voice), "rb") as wav:
            frames = wav.getnframes()
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2
                    or wav.getframerate() != 48000 or wav.getcomptype() != "NONE"
                    or not 0 < frames <= round(spec["duration_seconds"] * 48000)
                    or len(wav.readframes(frames)) != frames * 2):
                raise ValueError
    return spec, picture, voice


def _public(row):
    data = {k: row[k] for k in ("status", "job_id", "engine", "recipe", "error_code",
                                 "metadata", "cancel_requested") if k in row}
    if "job_id" in row:
        data["prompt_id"] = "tela42-" + row["job_id"]
    if row["status"] == "running":
        data["stage"] = "cancelling" if row["cancel_requested"] else "generating"
    if "metadata" in row:
        data["metadata"] = dict(row["metadata"])
        data["timings"] = {"execution_seconds": data["metadata"].pop("execution_seconds")}
    return data


def _regular(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError
    return info


class _Store(Attempts):
    """Use only existing private state. Never recreate a lost journal root."""

    def __init__(self, root):
        info = root.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or root.resolve(strict=True) != root):
            raise PermissionError
        self.root = root
        for name in ("gpu.lock", "journal.lock"):
            path = root / name
            if os.path.lexists(path):
                _regular(path)

    def owns(self, job, token):
        # Routing also asks about old ComfyUI jobs (tokens up to 64 chars).
        # Never trust a token for ownership. The actual read/mutation below
        # still requires this attempt's exact 32-character native token.
        if not re.fullmatch(r"h3job_[0-9a-f]{32}", job) or not re.fullmatch(r"[0-9a-f]{32,64}", token):
            raise ValueError
        path = self.root / (job + ".json")
        if not os.path.lexists(path):
            return False
        _regular(path)
        return True  # A stale token must not send an existing job to ComfyUI.

    def busy(self):
        try:
            with self.reserve_gpu():
                return False
        except Busy:
            return True

    def cancel(self, job, token):
        path = self._path(job, token)
        with self._lock("journal.lock", True):
            row = self._load(path, token)
            if row is None:
                # A delayed submit must not start after cancellation was acknowledged.
                row = dict(status="cancelled", cancel_requested=True, job_id=job,
                           attempt_token=token, engine="tela", recipe="4+2")
                _save(path, row)
                return row
            return self._inspect(path, row, cancel=True)

    def deliver(self, job, row):
        if row["status"] != "succeeded":
            raise RuntimeError("RESULT_NOT_READY")
        metadata = _public(row)["metadata"]
        path = self.root / (job + ".mp4")
        info = _regular(path)
        if not 0 < info.st_size == metadata["bytes"] <= MAX_BYTES:
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(fd)):
                raise ValueError
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size or hashlib.sha256(data).hexdigest() != metadata["sha256"]:
            raise ValueError
        return dict(metadata=metadata, bytes=len(data), sha256=metadata["sha256"],
                    data_b64=base64.b64encode(data).decode("ascii"))


def _render(store, job, inputs, plan, lease, check):
    spec, picture, voice = inputs
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="render-", dir=store.root) as folder:
        work = Path(folder)
        (work / "cache").mkdir(mode=0o700)
        (work / "input.png").write_bytes(picture)
        (work / "prompt.txt").write_text(spec["prompt"], encoding="utf-8")
        if voice is not None:
            (work / "input.wav").write_bytes(voice)
        for step in plan["steps"]:
            if step[0] == "ffmpeg":
                # Force local, single-format demuxing; never auto-open playlists.
                kind = {"input.png": "png_pipe", "input.wav": "wav", "raw.mp4": "mov"}
                i = step.index("-i")
                argv = step[:i] + ["-protocol_whitelist", "file", "-f", kind[step[i+1]]]
                if step[i+1] == "input.png":
                    argv += ["-max_pixels", "16000000"]
                argv += step[i:]
                env, limit = _ENV, 90
            else:
                argv = step
                env = dict(_ENV, HOME=folder, LD_LIBRARY_PATH="/usr/lib/wsl/lib",
                           PATH="/usr/bin:/bin:/usr/lib/wsl/lib", CUDA_VISIBLE_DEVICES="0",
                           **plan["env"])
                env["TELA_CACHE"] = str(work / "cache")
                limit = 900
            # Bound the foreground tool even if its Python supervisor disappears.
            try:
                run_step(["/usr/bin/timeout", "--foreground", "-k", "8s", str(limit), *argv],
                         work, env, lease, check, timeout=limit + 12)
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 124:
                    raise subprocess.TimeoutExpired(argv, limit) from None
                raise
        output = work / "result.mp4"
        metadata = validate_result(output, spec)
        check()
        with output.open("rb") as stream:
            os.fsync(stream.fileno())
        # Publish only this attempt's validated file; never replace an old output.
        os.link(output, store.root / (job + ".mp4"), follow_symlinks=False)
    return dict(metadata, execution_seconds=round(time.monotonic() - start, 3))


def _reply(fd, value):
    with os.fdopen(fd, "w", encoding="ascii") as channel:
        json.dump(value, channel, allow_nan=False)


class TelaNode:
    def __init__(self, root, *, user="rayworker"):
        self.root = Path(root)
        self.user = user

    def ready(self):
        try:
            return self._call("ready")
        except RuntimeError:
            return False

    def busy(self):
        return self._call("busy")

    def owns(self, req):
        return self._call("owns", req)

    def submit(self, req):
        return self._call("submit", req)

    def poll(self, req):
        return self._call("poll", req)

    def cancel(self, req):
        return self._call("cancel", req)

    def result(self, req):
        return self._call("result", req)

    def _installed(self):
        tools = [self.root / "runtime/bin/tela", Path("/usr/bin/ffmpeg"),
                 Path("/usr/bin/ffprobe"), Path("/usr/bin/timeout")]
        files = {self.root / "models" / name: size for name, size in _WEIGHTS.items()}
        files.update({self.root / "runtime" / name: None for name in _RUNTIME})
        return (all(p.is_file() and os.access(p, os.X_OK) for p in tools)
                and all(p.is_file() and os.access(p, os.R_OK)
                        and (p.stat().st_size == size if size else p.stat().st_size > 0)
                        for p, size in files.items())
                and os.access(self.root / "state", os.W_OK | os.X_OK))

    def _dispatch(self, action, req, channel):
        store = _Store(self.root / "state")
        if action == "ready":
            return self._installed()
        if action == "busy":
            return store.busy()
        job, token = req["job_id"], req["attempt_token"]
        exists = store.owns(job, token)
        if action == "owns":
            return exists
        if action == "cancel":
            return _public(store.cancel(job, token))
        row = store.poll(job, token)
        if action == "poll":
            return _public(row)
        if action == "result":
            try:
                return store.deliver(job, row)
            except (ValueError, FileNotFoundError):
                # This is an identity-checked, finished attempt with a proven
                # missing/corrupt output. Other I/O errors remain recoverable.
                return dict(status="failed", error_code="RESULT_VALIDATION_FAILED",
                            engine="tela", job_id=job, attempt_token=token)
        if action != "submit":
            raise ValueError
        if row["status"] == "cancelled" and "fingerprint" not in row:
            return _public(row)
        inputs = _inputs(req)
        spec, _, voice = inputs
        digest = fingerprint(*inputs)
        if row["status"] != "unknown":
            if row["fingerprint"] != digest:
                raise Conflict()
            return _public(row)
        if not self._installed():
            raise RuntimeError("TELA_NOT_READY")
        plan = build(spec, has_voice=voice is not None, lipsync=spec["reference_audio_lipsync"],
                     models=str(self.root / "models"), tela=str(self.root / "runtime/bin/tela"))

        def launch(lease, check):
            # Attempts.run has fsynced the journal and acquired the inherited
            # GPU lease. Do not acknowledge until the supervisor really exists.
            if os.fork():
                try:
                    data = dict(status="running", cancel_requested=False, job_id=job,
                                engine="tela", recipe="4+2")
                    _reply(channel, {"ok": _public(data)})
                finally:
                    # Only the detached child may finish this Attempts.run;
                    # do not unwind this copy, even on a lost acknowledgement.
                    os._exit(0)
            # No SSH descriptors, reply pipe or phase lock during inference.
            self._detached = True
            signal.alarm(0)
            for name in os.listdir("/proc/self/fd"):
                fd = int(name)
                if fd > 2 and fd != lease:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            return _render(store, job, inputs, plan, lease, check)

        return _public(store.run(job, token, digest, launch))

    def _call(self, action, req=None):
        # The privileged adapter never opens a worker-controlled file. Fork
        # before dropping privileges so the phase lock covers the handoff even
        # if SSH exits between receiving a request and persisting its attempt.
        reader, writer = os.pipe()
        try:
            pid = os.fork()
        except OSError:
            os.close(reader)
            os.close(writer)
            raise RuntimeError("TELA_RPC_FAILED") from None
        if pid == 0:
            self._detached = False
            try:
                os.close(reader)
                os.setsid()
                with open(os.devnull, "rb+") as devnull:
                    for fd in (0, 1, 2):
                        os.dup2(devnull.fileno(), fd)
                account = pwd.getpwnam(self.user)
                if not account.pw_uid or not self.root.is_absolute():
                    raise PermissionError
                if os.geteuid() == 0:
                    os.setgroups([])
                    os.setgid(account.pw_gid)
                    os.setuid(account.pw_uid)
                if os.getuid() != account.pw_uid or os.geteuid() != account.pw_uid:
                    raise PermissionError
                os.chdir("/")
                os.umask(0o077)
                os.environ.clear()
                os.environ.update(_ENV)
                signal.alarm(120)
                value = self._dispatch(action, req, writer)
                if not self._detached:
                    _reply(writer, {"ok": value})
            except BaseException as exc:
                if self._detached:
                    os._exit(1)  # Poll will detect a lost supervisor; never re-submit.
                error = {Busy: "H3_BUSY", Conflict: "STALE_ATTEMPT"}.get(type(exc), "TELA_RPC_FAILED")
                if isinstance(exc, ValueError):
                    error = "INVALID_TELA_PAYLOAD"
                if isinstance(exc, RuntimeError) and str(exc) in ("RESULT_NOT_READY", "TELA_NOT_READY"):
                    error = str(exc)
                _reply(writer, {"error": error})
            finally:
                os._exit(0)
        os.close(writer)
        try:
            with os.fdopen(reader, "rb") as channel:
                reply = json.load(channel)
        except (ValueError, OSError):
            raise RuntimeError("TELA_RPC_FAILED") from None
        finally:
            os.waitpid(pid, 0)
        if "ok" not in reply:
            raise RuntimeError(reply.get("error", "TELA_RPC_FAILED"))
        return reply["ok"]
