"""Configurable ComfyUI bridge used by the standalone workbench.

The bridge deliberately stores connections separately from workflow profiles:
moving a workflow to another ComfyUI server must not invalidate its node map.
Only API-format workflows are executed; browser canvas JSON contains UI state but
not the complete prompt graph expected by ComfyUI's ``/prompt`` endpoint.
"""
from __future__ import annotations

import copy
import functools
import json
import math
import mimetypes
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

import requests
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .auth import require_user
from . import local_tela


router = APIRouter(prefix="/api/comfyui")
ROOT = Path(__file__).resolve().parents[2] / "workspace" / "comfyui"
LOCK = threading.RLock()
CONNECTION_CONTEXT = threading.local()


DEFAULT_CONNECTION = {
    "mode": "external",
    "name": "本机 ComfyUI",
    "base_url": "http://127.0.0.1:8188",
    "websocket_url": "",
    "prompt_path": "/prompt",
    "history_path": "/history/{prompt_id}",
    "upload_path": "/upload/image",
    "view_path": "/view",
    "interrupt_path": "/interrupt",
}


class ConnectionRequest(BaseModel):
    mode: Literal["external"] = "external"
    name: str = Field(default="本机 ComfyUI", min_length=1, max_length=80)
    base_url: str = Field(default="http://127.0.0.1:8188", min_length=1, max_length=2048)
    websocket_url: str = Field(default="", max_length=2048)
    prompt_path: str = Field(default="/prompt", min_length=1, max_length=512)
    history_path: str = Field(default="/history/{prompt_id}", min_length=1, max_length=512)
    upload_path: str = Field(default="/upload/image", min_length=1, max_length=512)
    view_path: str = Field(default="/view", min_length=1, max_length=512)
    interrupt_path: str = Field(default="/interrupt", min_length=1, max_length=512)


class Binding(BaseModel):
    node_id: str = Field(default="", max_length=80)
    input_name: str = Field(default="", max_length=120)


class WorkflowMappings(BaseModel):
    prompt: Binding = Field(default_factory=Binding)
    image: Binding = Field(default_factory=Binding)
    audio: Binding = Field(default_factory=Binding)
    duration: Binding = Field(default_factory=Binding)
    width: Binding = Field(default_factory=Binding)
    height: Binding = Field(default_factory=Binding)
    seed: Binding = Field(default_factory=Binding)
    output_node_id: str = Field(default="", max_length=80)
    duration_mode: Literal["seconds", "frames"] = "frames"
    fps: float = Field(default=24, gt=0, le=240)
    frame_divisor: int = Field(default=1, ge=1, le=1000)
    frame_remainder: int = Field(default=0, ge=0, le=999)


class ProfileRequest(BaseModel):
    id: str = Field(default="", max_length=80)
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["image", "video", "upscale", "custom"] = "custom"
    engine: Literal["external", "managed"] = "external"
    workflow: dict[str, Any]
    mappings: WorkflowMappings = Field(default_factory=WorkflowMappings)
    resolution_preset: Literal["480p", "720p", "1080p", "custom"] = "720p"
    default_width: int = Field(default=1280, ge=32, le=8192)
    default_height: int = Field(default=720, ge=32, le=8192)
    default_seed: int = Field(default=-1, ge=-1, le=2**63 - 1)


def _user_root(user_id: int) -> Path:
    result = ROOT / str(user_id)
    result.mkdir(parents=True, exist_ok=True)
    return result


def _read_json(path: Path, fallback: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, OSError):
        return copy.deepcopy(fallback)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _saved_connection(user_id: int) -> dict[str, Any]:
    return {**DEFAULT_CONNECTION, **_read_json(_user_root(user_id) / "connection.json", {}), "mode": "external"}


def _connection(user_id: int) -> dict[str, Any]:
    captured = getattr(CONNECTION_CONTEXT, "value", None)
    if captured and captured[0] == user_id:
        return captured[1]
    return _saved_connection(user_id)


def _managed_execution(function):
    @functools.wraps(function)
    def wrapped(user_id, *args, **kwargs):
        profile = (args[1] if len(args) > 1 and isinstance(args[1], dict) else
                   video_profile(user_id, args[0] if args else kwargs["profile_id"]))
        previous = getattr(CONNECTION_CONTEXT, "value", None)
        if profile.get("runtime") == "tela":
            return function(user_id, *args, **kwargs)
        if profile.get("engine") == "managed":
            raise ValueError("内置视频已切换为 Tela，请重新选择预设")
        CONNECTION_CONTEXT.value = (user_id, {**_saved_connection(user_id), "mode": "external"})
        try:
            return function(user_id, *args, **kwargs)
        finally:
            CONNECTION_CONTEXT.value = previous
    return wrapped


def _validate_connection(value: dict[str, Any]) -> dict[str, Any]:
    parsed = urlparse(str(value.get("base_url") or ""))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("ComfyUI 地址必须是完整的 http:// 或 https:// 地址")
    if parsed.username or parsed.password:
        raise ValueError("请勿把用户名或密码写进 ComfyUI 地址")
    result = dict(value)
    result["base_url"] = str(value["base_url"]).rstrip("/")
    for key in ("prompt_path", "history_path", "upload_path", "view_path", "interrupt_path"):
        path = str(value.get(key) or "").strip()
        if not path.startswith("/"):
            raise ValueError(f"{key} 必须以 / 开头")
        result[key] = path
    websocket = str(value.get("websocket_url") or "").strip()
    if websocket and urlparse(websocket).scheme not in {"ws", "wss"}:
        raise ValueError("WebSocket 地址必须以 ws:// 或 wss:// 开头")
    return result


def _url(connection: dict[str, Any], path: str) -> str:
    return urljoin(connection["base_url"] + "/", path.lstrip("/"))


def _profiles(user_id: int) -> list[dict[str, Any]]:
    values = _read_json(_user_root(user_id) / "profiles.json", [])
    values = values if isinstance(values, list) else []
    return local_tela.profiles() + [item for item in values if item.get("engine") != "managed"
                                    and not item.get("managed_builtin")
                                    and not str(item.get("id")).startswith("ocv-h3-")]


def video_profile(user_id: int, profile_id: str) -> dict[str, Any]:
    profile_id = local_tela.canonical(profile_id)
    value = next((item for item in _profiles(user_id) if item.get("id") == profile_id), None)
    if not value:
        raise ValueError("所选 ComfyUI 工作流预设不存在，请回到画面编排重新选择")
    if value.get("kind") != "video":
        raise ValueError("所选 ComfyUI 预设不是跑视频工作流")
    if value.get("runtime") != "tela":
        _api_graph(value.get("workflow") or {})
    return value


def _api_graph(workflow: dict[str, Any]) -> dict[str, Any]:
    candidate = workflow.get("prompt") if isinstance(workflow.get("prompt"), dict) else workflow
    if "nodes" in candidate and isinstance(candidate.get("nodes"), list):
        raise ValueError("这是 ComfyUI 画布工作流。请在 ComfyUI 开启开发者模式后导出“API 格式”工作流再导入。")
    if not candidate or not all(isinstance(value, dict) and value.get("class_type") for value in candidate.values()):
        raise ValueError("无法识别工作流；需要 ComfyUI API 格式的 JSON")
    return candidate


def _node_summary(graph: dict[str, Any]) -> list[dict[str, Any]]:
    result = []
    for node_id, node in graph.items():
        meta = node.get("_meta") if isinstance(node.get("_meta"), dict) else {}
        inputs = node.get("inputs") if isinstance(node.get("inputs"), dict) else {}
        result.append({
            "id": str(node_id),
            "class_type": str(node.get("class_type") or ""),
            "title": str(meta.get("title") or node.get("class_type") or node_id),
            # Linked inputs remain selectable: mapping width/height directly on
            # a sampler intentionally replaces an upstream resolution link.
            "inputs": [str(key) for key in inputs],
        })
    return result


def _binding(graph: dict[str, Any], data: Binding, label: str, *, required: bool = False) -> tuple[dict[str, Any], str] | None:
    if not data.node_id and not data.input_name and not required:
        return None
    node = graph.get(str(data.node_id))
    if not isinstance(node, dict):
        raise ValueError(f"{label}映射的节点 {data.node_id or '（空）'} 不存在")
    inputs = node.get("inputs")
    if not isinstance(inputs, dict) or data.input_name not in inputs:
        raise ValueError(f"{label}映射的输入 {data.input_name or '（空）'} 不存在")
    return inputs, data.input_name


def _duration_value(seconds: float, mappings: WorkflowMappings) -> float | int:
    if mappings.duration_mode == "seconds":
        return round(seconds, 3)
    frames = max(1, math.ceil(seconds * mappings.fps))
    divisor = max(1, mappings.frame_divisor)
    remainder = mappings.frame_remainder % divisor
    frames += (remainder - frames) % divisor
    return frames


VIDEO_RESOLUTION_PRESETS: dict[str, tuple[int, int]] = {
    "480p": (854, 480),
    "720p": (1280, 720),
    "1080p": (1920, 1080),
}


def _video_dimensions(profile: dict[str, Any], ratio: str) -> tuple[int, int]:
    """Resolve a profile preset and orient it for the current OCV project."""
    preset = str(profile.get("resolution_preset") or "").strip().lower()
    base_width, base_height = VIDEO_RESOLUTION_PRESETS.get(
        preset,
        (
            int(profile.get("default_width") or 1280),
            int(profile.get("default_height") or 720),
        ),
    )
    if ratio not in ("16:9", "9:16"):
        from .h3_limits import parse_ratio
        parsed = parse_ratio(ratio)
        if parsed is not None:
            # Other ratios (1:1, 4:3, 3:4, 21:9…): exact proportion with no more pixels than the preset
            # (same GPU cost), sides in multiples of 16.
            from .h3_limits import same_area
            try:
                return same_area(ratio, base_width * base_height)
            except ValueError:
                pass
    landscape = ratio != "9:16"
    return (
        (max(base_width, base_height), min(base_width, base_height))
        if landscape
        else (min(base_width, base_height), max(base_width, base_height))
    )


def _available_resources() -> dict[str, float | None]:
    """Read free capacity without contacting ComfyUI or allocating GPU memory."""
    result: dict[str, float | None] = {"vram_free_gb": None, "ram_available_gb": None}
    try:
        import psutil
        result["ram_available_gb"] = round(psutil.virtual_memory().available / 1024**3, 1)
    except (ImportError, OSError):
        pass
    try:
        probe = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        )
        free_mib = float(probe.stdout.splitlines()[0].strip())
        result["vram_free_gb"] = round(free_mib / 1024, 1)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        pass
    return result


def _resource_estimate(profile: dict[str, Any], ratio: str, resolution: str, seconds: float,
                       available: dict[str, float | None], dimensions: tuple[int, int] | None = None) -> dict[str, Any]:
    """Conservative H3 planning heuristic, not a measured peak or admission guarantee."""
    chosen = dict(profile)
    if resolution in VIDEO_RESOLUTION_PRESETS:
        chosen["resolution_preset"] = resolution
    width, height = dimensions or _video_dimensions(chosen, ratio)
    mappings = WorkflowMappings.model_validate(profile.get("mappings") or {})
    frames = (local_tela.layout(width, height, seconds)[2] if profile.get("runtime") == "tela"
              else max(1, math.ceil(seconds * mappings.fps)))
    pixels = width * height / (1280 * 720)
    workload = pixels * math.sqrt(frames / 240)
    # 1080p / ~13 s must remain high-risk on a 24 GB card: this class of
    # workflow has already exhausted such a device in normal OCV use.
    vram_low = round(9 + 4.5 * workload, 1)
    vram_high = round(11 + 7 * workload, 1)
    raw_frames_gb = width * height * frames * 4 / 1024**3
    ram_low = round(5 + raw_frames_gb * 2, 1)
    ram_high = round(8 + raw_frames_gb * 5, 1)
    vram_free, ram_free = available.get("vram_free_gb"), available.get("ram_available_gb")
    risks = []
    if vram_free is not None:
        risks.append("high" if vram_free < vram_low + 2 else "caution" if vram_free < vram_high + 2 else "low")
    if ram_free is not None:
        risks.append("high" if ram_free < ram_low + 4 else "caution" if ram_free < ram_high + 4 else "low")
    risk = max(risks, key={"low": 0, "caution": 1, "high": 2}.get) if risks else "unknown"
    return {"width": width, "height": height, "frames": frames, "fps": mappings.fps,
            "vram_estimate_gb": [vram_low, vram_high], "ram_estimate_gb": [ram_low, ram_high],
            **available, "risk": risk, "heuristic": True}


def _disconnect_optional_reference(graph: dict[str, Any], node_id: str) -> None:
    """Remove an unused loader and every graph input wired to its output."""
    node_id = str(node_id or "")
    if not node_id:
        return
    for node in graph.values():
        inputs = node.get("inputs") if isinstance(node, dict) else None
        if not isinstance(inputs, dict):
            continue
        for key, value in list(inputs.items()):
            if isinstance(value, list) and value and str(value[0]) == node_id:
                inputs.pop(key, None)
    graph.pop(node_id, None)


def _patch_graph(graph: dict[str, Any], mappings: WorkflowMappings, *, prompt: str, duration: float, width: int, height: int, seed: int, image_name: str = "", audio_name: str = "") -> dict[str, Any]:
    graph = copy.deepcopy(graph)
    if audio_name and mappings.audio.node_id:
        # H3 companion audio is ignored without its paired reference video.
        # Repair only that orphaned mapped loader; paired video sound stays intact.
        for node in graph.values():
            if node.get('class_type') != 'MiniMaxH3ReferenceToVideo':
                continue
            inputs = node.get('inputs', {})
            for key, value in list(inputs.items()):
                if not key.startswith('ref_video_audios.ref_video_audio_'):
                    continue
                suffix = key.rsplit('_', 1)[-1]
                if (value == [mappings.audio.node_id, 0]
                        and f'ref_videos.ref_video_{suffix}' not in inputs):
                    free = next((i for i in range(3) if f'ref_audios.ref_audio_{i}' not in inputs), None)
                    if free is None:
                        raise ValueError('H3 独立音频参考端口已满，请检查工作流音频连接')
                    inputs[f'ref_audios.ref_audio_{free}'] = inputs.pop(key)
    values = (
        ("提示词", mappings.prompt, prompt),
        ("参考图", mappings.image, image_name),
        ("参考音频", mappings.audio, audio_name),
        ("时长", mappings.duration, _duration_value(duration, mappings)),
        ("宽度", mappings.width, width),
        ("高度", mappings.height, height),
        ("Seed", mappings.seed, seed),
    )
    for label, mapped, value in values:
        if label == "参考音频" and not value:
            _disconnect_optional_reference(graph, mapped.node_id)
            continue
        target = _binding(graph, mapped, label, required=label == "提示词")
        if target is not None:
            if label == "参考图" and not value:
                raise ValueError(f"当前预设需要{label}，请先提供")
            target[0][target[1]] = value
    if mappings.output_node_id and str(mappings.output_node_id) not in graph:
        raise ValueError(f"输出节点 {mappings.output_node_id} 不存在")
    return graph


VIDEO_OUTPUT_SUFFIXES = {".mp4", ".webm", ".mov", ".mkv", ".m4v", ".avi", ".gif"}


def _find_output_file(history: dict[str, Any], output_node_id: str, *, video_only: bool = False) -> dict[str, str] | None:
    outputs = history.get("outputs") if isinstance(history, dict) else None
    if not isinstance(outputs, dict):
        return None
    selected = outputs.get(str(output_node_id)) if output_node_id else None
    if video_only:
        # Workflows often also save a PNG preview; only a moving-picture file counts as the result.
        ordered = ([selected] if isinstance(selected, dict) else []) + list(outputs.values())
        for group in ordered:
            if not isinstance(group, dict):
                continue
            for key in ("videos", "gifs", "images", "animated"):
                for item in group.get(key) or []:
                    if (isinstance(item, dict) and item.get("filename")
                            and Path(str(item["filename"])).suffix.lower() in VIDEO_OUTPUT_SUFFIXES):
                        return {"filename": str(item["filename"]), "subfolder": str(item.get("subfolder") or ""),
                                "type": str(item.get("type") or "output")}
        return None
    groups = [selected] if isinstance(selected, dict) else list(outputs.values())
    for group in groups:
        if not isinstance(group, dict):
            continue
        for key in ("gifs", "videos", "images", "audio"):
            for item in group.get(key) or []:
                if isinstance(item, dict) and item.get("filename"):
                    return {"filename": str(item["filename"]), "subfolder": str(item.get("subfolder") or ""), "type": str(item.get("type") or "output")}
    return None


def _history_payload(connection: dict[str, Any], prompt_id: str) -> dict[str, Any] | None:
    """Read one history item; a busy local server timeout is not task failure.

    Some large video workflows block ComfyUI's HTTP handler while loading or
    offloading models. Once ``prompt_id`` is known, retrying the status GET is
    safe while resubmitting the workflow is not.
    """
    if connection.get("mode") == "managed":
        from .managed_comfyui import status
        state = status()
        if state["state"] != "ready":
            raise RuntimeError(state.get("error") or "内置引擎已停止，当前任务无法继续；请检查引擎日志后重新生成。")
    history_path = connection["history_path"].replace("{prompt_id}", prompt_id)
    try:
        response = requests.get(_url(connection, history_path), timeout=(5, 30))
    except (requests.Timeout, requests.ConnectionError):
        return None
    response.raise_for_status()
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def _queued_prompt_ids(connection: dict[str, Any]) -> tuple[set[str], set[str]] | None:
    """Return running and pending prompt ids, or ``None`` when status is unknown."""
    try:
        response = requests.get(_url(connection, "/queue"), timeout=(5, 15))
        response.raise_for_status()
        payload = response.json()
    except (requests.Timeout, requests.ConnectionError, requests.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict):
        return set(), set()

    def identities(items: Any) -> set[str]:
        result: set[str] = set()
        for item in items or []:
            if isinstance(item, (list, tuple)) and len(item) > 1:
                result.add(str(item[1]))
            elif isinstance(item, dict):
                value = item.get("prompt_id") or item.get("promptId")
                if value:
                    result.add(str(value))
        return result

    return identities(payload.get("queue_running")), identities(payload.get("queue_pending"))


def _history_failure(history: dict[str, Any]) -> str:
    """Only explicit terminal events end polling; incomplete is not failure."""
    status = history.get('status') or {}
    if not isinstance(status, dict):
        return ''
    for item in reversed(status.get('messages') or []):
        if not isinstance(item, (list, tuple)) or not item:
            continue
        if item[0] == 'execution_interrupted':
            detail = item[1] if len(item) > 1 and isinstance(item[1], dict) else {}
            node = detail.get('node_type') or detail.get('node_id')
            return 'ComfyUI 任务已中断' + (f'（节点：{node}）' if node else '') + '，不会再返回结果，请重新生成。'
        if item[0] == 'execution_error':
            return 'ComfyUI 执行失败：' + str(item[1] if len(item) > 1 else '服务端未提供详情')
    if str(status.get('status_str') or '').lower() in {'error', 'failed', 'interrupted', 'cancelled', 'canceled'}:
        return 'ComfyUI 任务已失败或中断，服务端未提供详细原因，请查看 ComfyUI 日志后重新生成。'
    return ''


def video_task_state(user_id: int, prompt_id: str, profile_id: str = "") -> str:
    """Inspect a persisted local task without ever submitting a replacement.

    ``missing`` is returned only after the task is absent from history and both
    queue buckets, followed by a second history read. This matters after a full
    ComfyUI restart: its in-memory queue/history can disappear while OCV still
    safely remembers the old prompt id.
    """
    prompt_id = str(prompt_id or "").strip()
    if not prompt_id:
        return "missing"
    if profile_id:
        profile = video_profile(user_id, profile_id)
        if profile.get("runtime") == "tela":
            return "missing"  # synchronous subprocess: no persistent server queue
        connection = {**_saved_connection(user_id), "mode": "external"}
    else:
        connection = _connection(user_id)

    def history_state(payload: dict[str, Any] | None) -> str:
        if payload is None:
            return "unknown"
        history = payload.get(prompt_id) if isinstance(payload, dict) else None
        if not isinstance(history, dict):
            return "absent"
        if _history_failure(history):
            return "failed"
        if _find_output_file(history, ""):
            return "completed"
        return "history"

    first = history_state(_history_payload(connection, prompt_id))
    if first != "absent":
        return first
    queued = _queued_prompt_ids(connection)
    if queued is None:
        return "unknown"
    running, pending = queued
    if prompt_id in running:
        return "running"
    if prompt_id in pending:
        return "pending"
    # Close the small race where a task leaves the queue between the two GETs.
    second = history_state(_history_payload(connection, prompt_id))
    return "missing" if second == "absent" else second


def _prompt_connection(user_id: int, profile_id: str) -> dict[str, Any] | None:
    profile = video_profile(user_id, profile_id)
    if profile.get("runtime") == "tela":
        return None
    return {**_saved_connection(user_id), "mode": "external"}


def cancel_prompt(user_id: int, profile_id: str, prompt_id: str) -> str:
    """Stop one prompt without touching other jobs: drop it from the pending queue, or interrupt it
    only while it is the running prompt (the prompt_id body makes newer ComfyUI ignore a mismatch).
    Returns removed / interrupted / finished / unknown."""
    connection = _prompt_connection(user_id, profile_id)
    if connection is None or not prompt_id:
        return "unknown"
    queued = _queued_prompt_ids(connection)
    if queued is None:
        return "unknown"
    running, pending = queued
    try:
        if prompt_id in pending:
            requests.post(_url(connection, "/queue"), json={"delete": [prompt_id]}, timeout=10).raise_for_status()
            return "removed"
        if prompt_id in running:
            requests.post(_url(connection, connection["interrupt_path"]), json={"prompt_id": prompt_id},
                          timeout=10).raise_for_status()
            return "interrupted"
    except requests.RequestException:
        return "unknown"
    return "finished"


def _job_path(user_id: int, job_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise HTTPException(404, "任务不存在")
    return _user_root(user_id) / "jobs" / job_id


def _save_job(path: Path, value: dict[str, Any]) -> None:
    with LOCK:
        _write_json(path / "record.json", value)


def _upload_reference(connection: dict[str, Any], source: Path) -> str:
    # A unique name per upload: tasks queued on the same ComfyUI must never read each other's inputs.
    remote_name = f"ocv-{uuid.uuid4().hex[:12]}-{source.name}"
    with source.open("rb") as stream:
        response = requests.post(
            _url(connection, connection["upload_path"]),
            files={"image": (remote_name, stream, mimetypes.guess_type(source.name)[0] or "application/octet-stream")},
            data={"type": "input", "overwrite": "false"}, timeout=120,
        )
    response.raise_for_status()
    payload = response.json()
    name = str(payload.get("name") or "")
    if not name:
        raise RuntimeError("ComfyUI 已接收图片，但没有返回文件名")
    subfolder = str(payload.get("subfolder") or "").strip("/\\")
    return f"{subfolder}/{name}" if subfolder else name


class ComfyUIStopped(RuntimeError):
    pass


@_managed_execution
def run_video_profile(user_id: int, profile_id: str, *, prompt: str, image_path: Path,
                      duration: float, ratio: str, output_path: Path, progress=None,
                      should_stop=None, seed: int = -1, existing_prompt_id: str = '',
                      on_submitted=None, audio_path: Path | None = None,
                      resolution: str = '', dimensions: tuple[int, int] | None = None,
                      interrupt_on_stop: bool = True, reference_audio_lipsync: bool = False,
                      deliver_original_voice: bool = False, tela_progress=None) -> None:
    """Run one configured video preset synchronously for a storyboard worker.

    interrupt_on_stop=False: stopping only ends local waiting; the caller removes its own prompt with
    cancel_prompt (the global /interrupt could hit another job that is running at that moment).
    """
    profile = video_profile(user_id, profile_id)
    if deliver_original_voice and not (audio_path and reference_audio_lipsync and profile.get("runtime") == "tela"):
        raise ValueError("独立对口型必须选择本地 Tela 并提供配音")
    if resolution:
        if resolution == 'custom':
            if not dimensions or any(not isinstance(value, int) or value < 32 or value > 8192 for value in dimensions):
                raise ValueError('请提供有效的自定义视频宽高（32–8192 像素）')
        elif resolution not in VIDEO_RESOLUTION_PRESETS:
            raise ValueError('不支持的视频分辨率')
        profile = {**profile, 'resolution_preset': resolution}
    width, height = dimensions or _video_dimensions(profile, ratio)
    if profile.get("runtime") == "tela":
        if existing_prompt_id:
            raise ValueError("旧任务无法通过 Tela 查询，请重新生成本镜")
        try:
            from .managed_comfyui_worker import render
            return render(profile["id"], prompt=prompt, image_path=image_path, duration=duration,
                          dimensions=(width, height), output_path=output_path, progress=progress,
                          should_stop=should_stop, seed=seed, audio_path=audio_path,
                          reference_audio_lipsync=reference_audio_lipsync,
                          deliver_original_voice=deliver_original_voice, tela_progress=tela_progress)
        except InterruptedError as exc:
            raise ComfyUIStopped("本地 Tela 生成已停止") from exc
    connection = _connection(user_id)
    mappings = WorkflowMappings.model_validate(profile.get("mappings") or {})
    actual_seed = seed if seed >= 0 else uuid.uuid4().int % (2**63 - 1)
    prompt_id = str(existing_prompt_id or '').strip()
    if prompt_id:
        if progress:
            progress(f"继续查询原 ComfyUI 任务 {prompt_id}，不会重复提交")
    else:
        if should_stop and should_stop():
            raise ComfyUIStopped("尚未提交，已停止本地生成。")
        if progress:
            progress("正在向 ComfyUI 上传核心分镜图与本镜参考配音" if audio_path else "正在向 ComfyUI 上传核心分镜图")
        image_name = _upload_reference(connection, image_path)
        audio_name = _upload_reference(connection, audio_path) if audio_path else ""
        graph = _patch_graph(_api_graph(profile["workflow"]), mappings, prompt=prompt,
                             duration=duration, width=width, height=height,
                             seed=actual_seed, image_name=image_name, audio_name=audio_name)
        client_id = "ocv-video-" + uuid.uuid4().hex
        response = requests.post(_url(connection, connection["prompt_path"]),
                                 json={"prompt": graph, "client_id": client_id}, timeout=60)
        if not response.ok:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text
            raise RuntimeError(f"ComfyUI 拒绝工作流：{detail}")
        prompt_id = str(response.json().get("prompt_id") or "")
        if not prompt_id:
            raise RuntimeError("ComfyUI 未返回 prompt_id")
        if on_submitted:
            on_submitted(prompt_id)
        if progress:
            progress(f"ComfyUI 已接收任务 {prompt_id}，等待服务端结果（可能排队或生成中）")
    deadline = time.monotonic() + 7200
    interrupted = False
    timeout_notified = False
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            if not interrupt_on_stop:
                raise ComfyUIStopped("已停止等待 ComfyUI 结果。")
            if not interrupted:
                try:
                    requests.post(_url(connection, connection["interrupt_path"]), timeout=10).raise_for_status()
                finally:
                    interrupted = True
            raise ComfyUIStopped("已请求终止 ComfyUI 当前任务。")
        payload = _history_payload(connection, prompt_id)
        if payload is None:
            if progress and not timeout_notified:
                progress("ComfyUI 正忙，状态查询超过 30 秒；任务仍在服务端运行，OCV 将继续等待且不会重复提交")
            timeout_notified = True
            time.sleep(2)
            continue
        history = payload.get(prompt_id) if isinstance(payload, dict) else None
        if isinstance(history, dict):
            failure = _history_failure(history)
            if failure:
                raise RuntimeError(failure)
            result = _find_output_file(history, mappings.output_node_id, video_only=True)
            status = history.get("status") if isinstance(history.get("status"), dict) else {}
            finished = status.get("completed") is True or str(status.get("status_str") or "").lower() == "success"
            if not result and finished:
                # The task has definitely ended (not merely "history not there yet"): no video will come.
                raise RuntimeError("ComfyUI 任务已结束，但没有输出视频（只有图片或没有任何输出）；请检查预设的输出节点")
            if result:
                if progress:
                    progress("ComfyUI 已生成结果，正在下载视频")
                downloaded = requests.get(_url(connection, connection["view_path"]),
                                          params=result, timeout=300)
                downloaded.raise_for_status()
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(downloaded.content)
                if not output_path.is_file() or output_path.stat().st_size <= 0:
                    raise RuntimeError("ComfyUI 返回了空的视频文件")
                if progress:
                    progress("ComfyUI 视频已下载到当前镜头")
                return
        time.sleep(2)
    raise TimeoutError("等待 ComfyUI 视频结果超时")


def _execute(user_id: int, job_id: str, profile: dict[str, Any], source: Path | None,
             audio_source: Path | None, values: dict[str, Any]) -> None:
    try:
        _execute_with_engine(user_id, job_id, profile, source, audio_source, values)
    except Exception as exc:
        path = _job_path(user_id, job_id)
        record = _read_json(path / "record.json", {})
        record.update(status="failed", message=str(exc))
        _save_job(path, record)


@_managed_execution
def _execute_with_engine(user_id: int, job_id: str, profile: dict[str, Any], source: Path | None,
             audio_source: Path | None, values: dict[str, Any]) -> None:
    path = _job_path(user_id, job_id)
    record = _read_json(path / "record.json", {})
    try:
        connection = _connection(user_id)
        record.update(message="正在上传参考素材" if source or audio_source else "正在提交工作流", progress=5)
        _save_job(path, record)
        image_name = _upload_reference(connection, source) if source else ""
        audio_name = _upload_reference(connection, audio_source) if audio_source else ""
        mappings = WorkflowMappings.model_validate(profile.get("mappings") or {})
        graph = _patch_graph(_api_graph(profile["workflow"]), mappings, image_name=image_name,
                             audio_name=audio_name, **values)
        client_id = "ocv-" + uuid.uuid4().hex
        response = requests.post(_url(connection, connection["prompt_path"]), json={"prompt": graph, "client_id": client_id}, timeout=60)
        if not response.ok:
            try:
                detail = response.json()
            except ValueError:
                detail = response.text
            raise RuntimeError(f"ComfyUI 拒绝工作流：{detail}")
        payload = response.json()
        prompt_id = str(payload.get("prompt_id") or "")
        if not prompt_id:
            raise RuntimeError("ComfyUI 未返回 prompt_id")
        record.update(remote_prompt_id=prompt_id, message="ComfyUI 已接收，正在生成", progress=15)
        _save_job(path, record)
        deadline = time.monotonic() + 7200
        timeout_notified = False
        while time.monotonic() < deadline:
            payload = _history_payload(connection, prompt_id)
            if payload is None:
                if not timeout_notified:
                    record.update(message="ComfyUI 正忙，状态查询超时；任务仍在运行，继续等待", progress=max(15, record.get("progress", 0)))
                    _save_job(path, record)
                timeout_notified = True
                time.sleep(2)
                continue
            history = payload.get(prompt_id) if isinstance(payload, dict) else None
            if isinstance(history, dict):
                failure = _history_failure(history)
                if failure:
                    raise RuntimeError(failure)
                output = _find_output_file(history, mappings.output_node_id)
                if output:
                    downloaded = requests.get(_url(connection, connection["view_path"]), params=output, timeout=300)
                    downloaded.raise_for_status()
                    suffix = Path(output["filename"]).suffix.lower() or ".bin"
                    destination = path / ("result" + suffix)
                    destination.write_bytes(downloaded.content)
                    record.update(status="completed", message="生成完成", progress=100, result_name=destination.name)
                    _save_job(path, record)
                    return
            time.sleep(2)
        raise TimeoutError("等待 ComfyUI 结果超时")
    except Exception as exc:
        record.update(status="failed", message=str(exc), progress=record.get("progress", 0))
        _save_job(path, record)


@router.get("")
def overview(request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    connection = _saved_connection(user_id)
    profiles = _profiles(user_id)
    return {"connection": connection, "managed_maintenance": False,
            "profiles": [{**value, "workflow": None, "nodes": [] if value.get("runtime") == "tela"
                          else _node_summary(_api_graph(value["workflow"]))} for value in profiles]}


@router.get("/resource-estimate")
def resource_estimate(request: Request, profile_id: str = Query(min_length=1, max_length=80),
                      ratio: str = "16:9",
                      resolution: str = Query(default="", max_length=12),
                      seconds: float = Query(default=10, gt=0, le=120),
                      width: int | None = Query(default=None, ge=32, le=8192),
                      height: int | None = Query(default=None, ge=32, le=8192)) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    if resolution and resolution not in {*VIDEO_RESOLUTION_PRESETS, 'custom'}:
        raise HTTPException(422, "分辨率预设无效")
    if resolution == 'custom' and not (width and height):
        raise HTTPException(422, "请填写自定义宽度与高度")
    try:
        profile = video_profile(user_id, profile_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    try:
        return _resource_estimate(profile, ratio, resolution, seconds, _available_resources(),
                                  (width, height) if resolution == 'custom' else None)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.put("/connection")
def save_connection(payload: ConnectionRequest, request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    value = _validate_connection(payload.model_dump())
    _write_json(_user_root(user_id) / "connection.json", value)
    return value


@router.post("/connection/test")
def test_connection(payload: ConnectionRequest, request: Request) -> dict[str, Any]:
    require_user(request)
    value = _validate_connection(payload.model_dump())
    started = time.monotonic()
    try:
        response = requests.get(_url(value, "/system_stats"), timeout=8)
        response.raise_for_status()
        stats = response.json()
        nodes = requests.get(_url(value, "/object_info"), timeout=15)
        nodes.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(400, f"无法连接 ComfyUI：{exc}") from exc
    return {"ok": True, "latency_ms": round((time.monotonic() - started) * 1000), "node_count": len(nodes.json()), "system": stats.get("system", {})}


@router.put("/profiles")
def save_profile(payload: ProfileRequest, request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    if payload.engine == "managed" or payload.id.startswith("ocv-h3-"):
        raise HTTPException(403, "内置视频工作流由 OCV 维护，请通过 Launcher 更新；自定义工作流请使用外部 ComfyUI。")
    try:
        graph = _api_graph(payload.workflow)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    profile_id = payload.id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", payload.id or "") else uuid.uuid4().hex[:16]
    value = {**payload.model_dump(), "id": profile_id, "workflow": graph, "updated_at": time.time()}
    # Validate every configured binding before persisting a broken preset.
    mappings = payload.mappings
    for label, binding in (("提示词", mappings.prompt), ("参考图", mappings.image), ("参考音频", mappings.audio), ("时长", mappings.duration), ("宽度", mappings.width), ("高度", mappings.height), ("Seed", mappings.seed)):
        try:
            _binding(graph, binding, label, required=label == "提示词")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if mappings.output_node_id and mappings.output_node_id not in graph:
        raise HTTPException(400, f"输出节点 {mappings.output_node_id} 不存在")
    values = _profiles(user_id)
    values = [value] + [item for item in values if not item.get("managed_builtin") and item.get("id") != profile_id]
    _write_json(_user_root(user_id) / "profiles.json", values[:50])
    return {**value, "workflow": None, "nodes": _node_summary(graph)}


@router.get("/profiles/{profile_id}")
def get_profile(profile_id: str, request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    value = next((item for item in _profiles(user_id) if item.get("id") == profile_id), None)
    if not value:
        raise HTTPException(404, "工作流预设不存在")
    return {**value, "nodes": [] if value.get("runtime") == "tela" else _node_summary(_api_graph(value["workflow"]))}


@router.post("/capture-latest")
def capture_latest(request: Request) -> dict[str, Any]:
    """Read the last queued graph, avoiding a manual API-workflow export."""
    user_id = int(require_user(request)["id"])
    connection = _connection(user_id)
    collection_path = connection["history_path"].split("/{prompt_id}", 1)[0].rstrip("/") or "/history"
    try:
        response = requests.get(_url(connection, collection_path), params={"max_items": 30}, timeout=30)
        response.raise_for_status()
        history = response.json()
    except requests.RequestException as exc:
        raise HTTPException(400, f"读取 ComfyUI 历史失败：{exc}") from exc
    candidates: list[tuple[float, str, dict[str, Any]]] = []
    for prompt_id, item in (history.items() if isinstance(history, dict) else []):
        prompt = item.get("prompt") if isinstance(item, dict) else None
        graph = prompt[2] if isinstance(prompt, list) and len(prompt) > 2 and isinstance(prompt[2], dict) else None
        if graph:
            sequence = float(prompt[0]) if isinstance(prompt[0], (int, float)) else 0
            candidates.append((sequence, str(prompt_id), graph))
    if not candidates:
        raise HTTPException(404, "ComfyUI 暂无可读取的执行历史；请先在 ComfyUI 成功提交一次工作流")
    sequence, prompt_id, graph = max(candidates, key=lambda item: item[0])
    return {"prompt_id": prompt_id, "sequence": sequence, "workflow": graph, "nodes": _node_summary(graph)}


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: str, request: Request) -> dict[str, bool]:
    user_id = int(require_user(request)["id"])
    values = _profiles(user_id)
    if any(item.get("id") == profile_id and item.get("managed_builtin") for item in values):
        raise HTTPException(403, "内置工作流由 OCV 维护，无需删除；可选择其他生成方式。")
    remaining = [value for value in values if value.get("id") != profile_id]
    if len(remaining) == len(values):
        raise HTTPException(404, "工作流预设不存在")
    _write_json(_user_root(user_id) / "profiles.json", [p for p in remaining if not p.get("managed_builtin")])
    return {"deleted": True}


@router.post("/jobs")
async def create_job(request: Request, profile_id: str = Form(...), prompt: str = Form(...), duration: float = Form(5), width: int = Form(1280), height: int = Form(720), seed: int = Form(-1), reference: UploadFile | None = File(default=None), reference_audio: UploadFile | None = File(default=None)) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    profile = next((value for value in _profiles(user_id) if value.get("id") == profile_id), None)
    if not profile:
        raise HTTPException(404, "工作流预设不存在")
    if profile.get("runtime") == "tela":
        raise HTTPException(400, "请从动态视频或 AI 图生视频使用 Tela，外部工作台只执行自定义工作流")
    if not prompt.strip():
        raise HTTPException(400, "请填写提示词")
    job_id = uuid.uuid4().hex
    path = _job_path(user_id, job_id)
    path.mkdir(parents=True, exist_ok=False)
    source = None
    if reference is not None and reference.filename:
        suffix = Path(reference.filename).suffix.lower()
        if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise HTTPException(400, "参考图仅支持 PNG、JPG 和 WebP")
        source = path / ("reference" + suffix)
        with source.open("wb") as stream:
            shutil.copyfileobj(reference.file, stream)
    audio_source = None
    if reference_audio is not None and reference_audio.filename:
        suffix = Path(reference_audio.filename).suffix.lower()
        if suffix not in {".wav", ".mp3", ".flac", ".m4a", ".ogg"}:
            raise HTTPException(400, "参考音频仅支持 WAV、MP3、FLAC、M4A 和 OGG")
        audio_source = path / ("reference_audio" + suffix)
        with audio_source.open("wb") as stream:
            shutil.copyfileobj(reference_audio.file, stream)
    actual_seed = seed if seed >= 0 else uuid.uuid4().int % (2**63 - 1)
    record = {"id": job_id, "profile_id": profile_id, "profile_name": profile.get("name"), "status": "running", "message": "准备提交", "progress": 0, "created_at": time.time(), "prompt": prompt, "duration": duration, "width": width, "height": height, "seed": actual_seed}
    _save_job(path, record)
    threading.Thread(target=_execute, args=(user_id, job_id, profile, source, audio_source, {"prompt": prompt, "duration": max(.1, duration), "width": max(32, width), "height": max(32, height), "seed": actual_seed}), daemon=True).start()
    return record


@router.get("/jobs/{job_id}")
def get_job(job_id: str, request: Request) -> dict[str, Any]:
    user_id = int(require_user(request)["id"])
    record = _read_json(_job_path(user_id, job_id) / "record.json", None)
    if not record:
        raise HTTPException(404, "任务不存在")
    if record.get("result_name"):
        record["result_url"] = f"/api/comfyui/jobs/{job_id}/result"
    return record


@router.get("/jobs/{job_id}/result")
def get_job_result(job_id: str, request: Request) -> FileResponse:
    user_id = int(require_user(request)["id"])
    path = _job_path(user_id, job_id)
    record = _read_json(path / "record.json", None)
    result = path / str((record or {}).get("result_name") or "")
    if not result.is_file() or result.parent != path:
        raise HTTPException(404, "生成结果不存在")
    return FileResponse(result, filename=result.name, headers={"Cache-Control": "no-store"})


@router.post("/interrupt")
def interrupt(request: Request) -> dict[str, bool]:
    user_id = int(require_user(request)["id"])
    connection = _connection(user_id)
    try:
        response = requests.post(_url(connection, connection["interrupt_path"]), timeout=15)
        response.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(400, f"终止请求失败：{exc}") from exc
    return {"interrupted": True}
