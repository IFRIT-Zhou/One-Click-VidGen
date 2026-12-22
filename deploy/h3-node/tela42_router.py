"""Select an engine inside node3_agent's phase_lock; no new RPC or sudo rule.

The scheduler grants an H3 phase before it knows the next quote's engine.
Represent a cold, reserved native phase without starting an idle ComfyUI.
Never use that reservation as evidence of execution, or migrate an attempt.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import time

ROUTE = dict(engine="tela", protocol="ocv-h3/1", recipe="4+2",
             workflow_revision="h3-tela42-linux-v1", model="minimax-h3")
TASK_ACTIONS = {"submit", "cancel", "poll", "result"}


def gpu_available(host, *, idle=False):
    """This recipe was verified on device zero, a 24 GiB RayWorker WSL GPU."""
    if not (Path("/dev/dxg").exists() and host.WINDOWS_POWERSHELL.is_file()):
        return False
    try:
        result = subprocess.run(
            ["/usr/lib/wsl/lib/nvidia-smi", "-i", "0",
             "--query-gpu=memory.total,memory.free,utilization.gpu",
             "--format=csv,noheader,nounits"],
            stdin=subprocess.DEVNULL, capture_output=True, check=True,
            timeout=5, text=True)
        total, free, use = map(int, result.stdout.strip().split(","))
        # Check capacity while TTS/ComfyUI is resident, headroom only after drain.
        return total >= 24000 and (not idle or 19500 <= free <= total and 0 <= use < 35)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


class Router:
    def __init__(self, host, node=None):
        self.host = host
        self.root = host.ROOT / "tela42"
        self.phase = host.ROOT / "tela42-phase.json"
        self.marker = host.ROOT / "tela42-enabled"
        if node is None:
            from tela42_node import TelaNode
            node = TelaNode(self.root)
        self.node = node

    def _enabled(self, *, idle=False):
        return (self.marker.is_file() and not self.marker.is_symlink()
                and self.host.scheduler_owns_gpu()
                and not (self.host.ROOT / "model-cache-copy.active").exists()
                and self.node.ready() and gpu_available(self.host, idle=idle))

    def _reserved(self):
        try:
            saved = json.loads(self.phase.read_text())
        except FileNotFoundError:
            return False
        boot = self.host.boot_id()
        return bool(boot and saved == {"boot": boot})

    def _reserve(self):
        boot = self.host.boot_id()
        if not boot:
            raise RuntimeError("BOOT_ID_UNKNOWN")
        self.host.atomic(self.phase, {"boot": boot})

    def health(self, report):
        desktop = report.get("local_h3") or {}
        busy = self.node.busy()
        active = busy or self._reserved()
        legacy = report["h3_running"]
        tts = report["tts_running"]
        enabled = self._enabled(idle=not (busy or legacy or tts))
        # Static availability in on-demand sleep is different from a warm GPU.
        report.update(tela42_installed=True, tela42_busy=busy,
                      tela42_ready=enabled and desktop.get("blocked") is False
                      and desktop.get("known") is True and report["exclusive"]
                      and not (active and (legacy or tts)))
        if active:
            report.update(h3_running=True, h3_busy=busy or report["h3_busy"],
                          h3_ready=enabled and not (legacy or tts),
                          exclusive=not (legacy or tts))
        return report

    def _status(self):
        status = self.host._legacy_dispatch({"action": "status"})
        busy = self.node.busy()
        active = busy or self._reserved()
        enabled = self._enabled()
        status.update(tela42_installed=True, tela42_ready=enabled,
                      tela42_busy=busy, busy=busy or status["busy"])
        if active:
            status["ready"] = (enabled or busy) and not (status["h3_running"] or status["tts_running"])
            status["h3_running"] = True
        return status

    def _start(self):
        h = self.host
        if self.node.busy():
            # Recovery: only poll/cancel the journaled attempt. No container start.
            if h.running(h.TTS) or h.running(h.H3):
                raise RuntimeError("H3_EXECUTION_UNRESOLVED")
            return {"startup_seconds": 0.0}
        if h.running(h.H3) or h.unfinished() or not self._enabled():
            self.phase.unlink(missing_ok=True)
            return h._legacy_dispatch({"action": "start_h3"})
        started = time.monotonic()
        h.guard_windows_h3()
        h.stopped_tts()
        h.preserve_scheduler_restart_policy()
        if h.running(h.TTS):
            raise RuntimeError("TTS_STILL_RUNNING")
        self._reserve()
        return {"startup_seconds": time.monotonic() - started}

    def _task(self, req):
        h, node = self.host, self.node
        action = req["action"]
        _, old = h.read_job(req)  # also validates the RPC identity
        new = node.owns(req)
        spec = req.get("spec") or {}
        native = req.get("engine") == "tela"
        if (old and native or new and not native or req.get("engine") not in (None, "tela")
                or not native and (spec.get("engine") == "tela" or "reference_audio_lipsync" in spec
                                   or spec.get("protocol") == ROUTE["protocol"])
                or not native and spec.get("workflow_revision") == ROUTE["workflow_revision"]):
            raise RuntimeError("H3_ROUTE_CONFLICT")
        if not native:
            if action == "submit" and not old:
                if node.busy():
                    raise RuntimeError("H3_BUSY")
                if self._reserved():
                    if h.running(h.TTS):
                        raise RuntimeError("TTS_STILL_RUNNING")
                    self.phase.unlink(missing_ok=True)
                    h._legacy_dispatch({"action": "start_h3"})
            return h._legacy_dispatch(req)
        if action != "submit":
            return getattr(node, action)(req)
        if (any(spec.get(k) != v for k, v in ROUTE.items())
                or type(spec.get("reference_audio_lipsync")) is not bool):
            raise RuntimeError("INVALID_WORKFLOW")
        if new:
            # The node compares the input digest under its journal lock.
            return node.submit(req)
        h.require_scheduler_owner()
        if not self._enabled():
            raise RuntimeError("TELA42_UNAVAILABLE")
        if node.busy() or h.running(h.TTS):
            raise RuntimeError("H3_BUSY")
        if not (self._reserved() or h.running(h.H3)):
            raise RuntimeError("H3_PHASE_NOT_GRANTED")
        h.guard_windows_h3()
        h.stop_h3()  # refuses unresolved jobs and foreign queue entries
        if h.running(h.H3) or h.running(h.TTS):
            raise RuntimeError("H3_BUSY")
        h.guard_windows_h3()
        if not gpu_available(h, idle=True):
            raise RuntimeError("WINDOWS_H3_RESOURCE_BLOCKED")
        self._reserve()
        return node.submit(req)

    def dispatch(self, req):
        action = req["action"]
        if action in TASK_ACTIONS:
            return self._task(req)
        if action == "status":
            return self._status()
        if action in ("start_h3", "prepare_dedicated_h3"):
            return self._start()
        if action in ("start_tts", "stop_all", "stop_h3"):
            if self.node.busy():
                raise RuntimeError("H3_BUSY")
            self.host.require_scheduler_owner()
            self.phase.unlink(missing_ok=True)
        return self.host._legacy_dispatch(req)
