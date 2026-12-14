from __future__ import annotations

import argparse
from contextlib import ExitStack
from http.client import HTTPException
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable
from urllib.request import ProxyHandler, build_opener


STALE_SECONDS = 30.0


def _track_process(pid: int, handles: ExitStack) -> Callable[[], bool]:
    """Keep a handle to the original process, not just a reusable PID."""
    import _winapi

    handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
    handles.callback(_winapi.CloseHandle, handle)
    return lambda: _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT


def _tasks_running() -> bool | None:
    # A busy backend can time out. An unavailable status is not an idle response.
    try:
        with build_opener(ProxyHandler({})).open(
                "http://127.0.0.1:8010/api/runtime-state", timeout=3) as response:
            state = json.loads(response.read(1048576))
        if state.get("ok") is True and type(state.get("active_task_count")) is int:
            count = state["active_task_count"]
            tasks = state.get("active_tasks")
            # A paused confirmation has no worker and can stay pending indefinitely.
            if isinstance(tasks, list) and len(tasks) == count:
                return any(task.get("status") != "waiting_confirmation" for task in tasks)
            return count > 0
    except (OSError, ValueError, AttributeError, HTTPException):
        pass
    return None


def _append_log(path: Path | None, message: str) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass


def _terminate_process_tree(pid: int, log_path: Path | None) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        completed = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        _append_log(log_path, f"taskkill pid={pid} exit={completed.returncode}")
        return
    try:
        os.kill(pid, 15)
        _append_log(log_path, f"terminated pid={pid}")
    except ProcessLookupError:
        pass


def _has_live_peer_heartbeat(heartbeat: Path, stale_after: float) -> bool:
    """Return whether another launcher is still actively using shared services."""
    now = time.time()
    try:
        own_path = heartbeat.resolve(strict=False)
        candidates = heartbeat.parent.glob("launcher_*.heartbeat")
    except OSError:
        return False

    for candidate in candidates:
        try:
            if candidate.resolve(strict=False) == own_path:
                continue
            age = now - candidate.stat().st_mtime
        except OSError:
            continue
        if age <= stale_after:
            return True
    return False


def monitor(
    heartbeat: Path,
    pids: list[int],
    *,
    stale_after: float = STALE_SECONDS,
    poll_interval: float = 0.5,
    log_path: Path | None = None,
    host_alive: Callable[[], bool] | None = None,
    services: dict[int, Callable[[], bool]] | None = None,
) -> None:
    """Stop only this launcher's service PIDs after its heartbeat disappears."""
    last_mtime_ns: int | None = None
    last_change = time.monotonic()
    _append_log(log_path, f"watching heartbeat={heartbeat} pids={pids}")
    held = None
    while True:
        try:
            mtime_ns = heartbeat.stat().st_mtime_ns
        except OSError:
            mtime_ns = None
        if mtime_ns is not None and mtime_ns != last_mtime_ns:
            last_mtime_ns = mtime_ns
            last_change = time.monotonic()
            if held:
                _append_log(log_path, "heartbeat recovered; services retained")
                held = None
        if time.monotonic() - last_change < stale_after:
            time.sleep(poll_interval)
            continue
        # START /B launches us directly from the cmd.exe that writes the
        # heartbeat. Loading large local models can stall that loop for seconds.
        reason = None
        host_running = host_alive is not None and host_alive()
        if host_running:
            reason = "launcher host still alive"
        elif services is not None and pids and pids[0] in services and services[pids[0]]():
            active = _tasks_running()
            if active is not False:
                reason = "backend busy" if active else "backend status unavailable"
        if not host_running and _has_live_peer_heartbeat(heartbeat, stale_after):
            _append_log(log_path, "another launcher is active, leaving shared services running")
            break
        if reason:
            if held != reason:
                _append_log(log_path, f"heartbeat delayed; {reason}; keeping services")
            held = reason
            time.sleep(min(stale_after, 5))
            continue
        # A status check may have blocked while the launcher resumed.
        try:
            if heartbeat.stat().st_mtime_ns != last_mtime_ns:
                continue
        except OSError:
            pass
        _append_log(log_path, "launcher heartbeat stopped; no active launcher remains, cleaning shared services")
        for pid in pids:
            if services is not None and (pid not in services or not services[pid]()):
                _append_log(log_path, f"skipping exited or unverified service pid={pid}")
                continue
            _terminate_process_tree(pid, log_path)
        break

    try:
        heartbeat.unlink(missing_ok=True)
    except OSError:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="One-Click VidGen local service lifetime watchdog")
    parser.add_argument("--heartbeat", required=True, type=Path)
    parser.add_argument("--pid", action="append", type=int, default=[])
    parser.add_argument("--log", type=Path)
    parser.add_argument("--stale-after", type=float, default=STALE_SECONDS)
    args = parser.parse_args()
    pids = list(dict.fromkeys(pid for pid in args.pid if pid > 0))
    if not pids:
        return 2
    with ExitStack() as handles:
        host = None
        services = None
        if os.name == "nt":
            services = {}
            try:
                host = _track_process(os.getppid(), handles)
            except OSError as exc:
                _append_log(args.log, f"cannot track launcher host: {exc}")
            for pid in pids:
                try:
                    services[pid] = _track_process(pid, handles)
                except OSError as exc:
                    _append_log(args.log, f"cannot track service pid={pid}: {exc}")
        monitor(args.heartbeat, pids, stale_after=max(3.0, args.stale_after),
                log_path=args.log, host_alive=host, services=services)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
