"""Linux staging runner for one native Tela attempt. Not an RPC or a service.

The caller owns the scheduler lease, authenticates assets and builds the plan
from trusted node settings. Never accept paths, commands or env from a request.
Use the same private local state directory for all work on one GPU.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager


class Busy(RuntimeError):
    pass


class Conflict(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def audio_mode(spec):
    """Missing switch is legacy conditioning, never implicit lip sync."""
    lip = spec.get("reference_audio_lipsync", False)
    voice = bool(spec.get("reference_audio_asset_id"))
    if type(lip) is not bool or (lip and not voice):
        raise ValueError("invalid lip sync flag")
    return "lip" if lip else "rhythm" if voice else "image"


def fingerprint(spec, picture, voice=None):
    """Bind the immutable spec and actual unpadded source assets."""
    mode = audio_mode(spec)
    if (mode != "image") != (voice is not None):
        raise ValueError("reference audio mismatch")
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, allow_nan=False,
                                      separators=(",", ":")).encode())
    for data in (picture, voice):
        if data is not None:
            digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest()


def _save(path, data):
    # A submit record must survive a supervisor failure before any child starts.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        folder = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        Path(name).unlink(missing_ok=True)


class Attempts:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def _lock(self, name, wait):
        fd = os.open(self.root / name, os.O_WRONLY | os.O_CREAT | os.O_APPEND |
                     os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "ab") as f:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise PermissionError("INVALID_LOCK")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise Busy("GPU_RESERVED") from exc
            # Close, do not LOCK_UN: the child shares the open file description.
            yield f.fileno()

    def reserve_gpu(self):
        """H3 and TTS participants must both hold this during exclusive use."""
        return self._lock("gpu.lock", False)

    def _path(self, job, token):
        if not re.fullmatch(r"h3job_[0-9a-f]{32}", job) or not re.fullmatch(r"[0-9a-f]{32}", token):
            raise ValueError("invalid attempt identity")
        return self.root / (job + ".json")

    def _load(self, path, token):
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_size > 65536):
                raise PermissionError("INVALID_JOURNAL")
            row = json.load(stream)
        if row["attempt_token"] != token or row["job_id"] != path.stem:
            raise Conflict("attempt mismatch")
        return row

    def _inspect(self, path, row, cancel=False):
        if row is None:
            return {"status": "unknown"}
        if row["status"] == "running":
            if cancel and not row["cancel_requested"]:
                row["cancel_requested"] = True
                _save(path, row)
            try:
                with self.reserve_gpu():
                    # Only finalise after even the inherited descriptor is gone.
                    # An uncommitted file cannot be treated as a successful render.
                    row.update(status="failed", error_code="WORKER_LOST")
                    _save(path, row)
            except Busy:
                pass
        return row

    def poll(self, job, token, *, cancel=False):
        path = self._path(job, token)
        with self._lock("journal.lock", True):
            return self._inspect(path, self._load(path, token), cancel)

    def run(self, job, token, digest, execute):
        """Execute once in a supervisor; concurrent RPCs can poll/cancel.

        execute(fd, check) is internal node code. It must pass the lease fd to
        every tool, reap children and return only fully validated metadata.
        """
        path = self._path(job, token)
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("invalid fingerprint")
        with ExitStack() as stack:
            with self._lock("journal.lock", True):
                row = self._load(path, token)
                if row is not None:
                    if row["fingerprint"] != digest:
                        raise Conflict("payload changed")
                    return self._inspect(path, row)
                lease = stack.enter_context(self.reserve_gpu())
                row = dict(status="running", job_id=job, attempt_token=token,
                           fingerprint=digest, cancel_requested=False, engine="tela", recipe="4+2")
                _save(path, row)

            def check():
                if self._load(path, token)["cancel_requested"]:
                    raise Cancelled()

            try:
                check()
                metadata = execute(lease, check)
                changes = dict(status="succeeded", metadata=metadata)
            except Cancelled:
                changes = dict(status="cancelled")
            except subprocess.TimeoutExpired:
                changes = dict(status="failed", error_code="ENGINE_TIMEOUT")
            except ValueError:
                changes = dict(status="failed", error_code="RESULT_VALIDATION_FAILED")
            except (OSError, subprocess.CalledProcessError):
                changes = dict(status="failed", error_code="ENGINE_ERROR")
            with self._lock("journal.lock", True):
                row = self._load(path, token)
                if row["cancel_requested"]:
                    changes = dict(status="cancelled")
                row.update(changes)
                _save(path, row)
                # A poller observing the terminal row may immediately test the
                # GPU fence. Release it before readers leave the journal lock.
                stack.close()
                return row


def run_step(argv, cwd, env, lease, check, *, timeout, log=subprocess.DEVNULL):
    """Supervise a single foreground node tool without signalling a saved PID."""
    check()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                          stdout=log, stderr=subprocess.STDOUT, pass_fds=(lease,),
                          start_new_session=True) as proc:
        try:
            while True:
                check()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout)
                try:
                    code = proc.wait(timeout=min(0.2, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                except ProcessLookupError:
                    proc.wait()
        if code:
            raise subprocess.CalledProcessError(code, argv)
        check()
