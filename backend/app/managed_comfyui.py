"""Local GPU arbitration and model inventory. Legacy service routes are retired."""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import json
import hashlib
import os
from pathlib import Path
import subprocess
import threading
import time
import uuid

import requests
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .auth import require_user

PROJECT = Path(__file__).resolve().parents[2]
RUNTIME = PROJECT / "comfyui" / "engine"
DATA = PROJECT / "workspace" / "managed_comfyui"
LOCK = threading.RLock()
_GPU_CONDITION = threading.Condition(LOCK)
_STANDALONE_ACTIVE = False
_ENGINE_STARTERS = 0
START_LOCK = threading.Lock()
PROCESS = None
LOG_HANDLE = None
STATE = "stopped"
ERROR = ""
PORT = 0
LEASES = 0
LOADED_NODES = None
router = APIRouter(prefix="/api/comfyui/managed")


def maintenance_enabled():
    return os.environ.get("OCV_COMFYUI_MAINTAINER", "").strip().lower() in {"1", "true", "yes"}


def builtin_profile():
    return builtin_profiles()[0]


def builtin_profiles():
    from .local_tela import profiles
    return profiles()


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def runtime_info():
    # Older optional packages remain usable until the local migration is run.
    runtime = RUNTIME
    if not (runtime / "active.json").exists():
        runtime = PROJECT / "runtime" / "comfyui"
    active = read_json(runtime / "active.json", {})
    version = str(active.get("version") or "")
    if not version or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in version) or version in {".", ".."}:
        return None, {}
    release = runtime / "releases" / version
    manifest = read_json(release / "component.json", {})
    if manifest.get("version") != version or not (release / "python" / "python.exe").is_file() or not (release / "ComfyUI" / "main.py").is_file():
        return None, {}
    return release, manifest


def model_roots():
    config = read_json(DATA / "settings.json", {})
    roots = [PROJECT / "models" / "comfyui", RUNTIME / "models", PROJECT / "runtime" / "comfyui" / "models"]
    if config.get("model_directory"):
        roots.append(Path(config["model_directory"]))
    return roots


def model_inventory(manifest):
    result = []
    for item in manifest.get("models", []):
        relative = Path(item["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("组件模型清单包含非法路径")
        candidates = [root / relative for root in model_roots() if (root / relative).is_file()]
        # Match ComfyUI's search order; an incomplete earlier copy must not be
        # reported ready merely because a valid duplicate exists elsewhere.
        found = candidates[0] if candidates else None
        size = found.stat().st_size if found else 0
        result.append({"name": relative.name, "path": relative.as_posix(), "bytes": item.get("bytes", 0),
                       "actual_bytes": size, "found_path": str(found or ""),
                       "install_path": str(PROJECT / "models" / "comfyui" / relative),
                       "ready": bool(found and size > 0 and (not item.get("bytes") or size == item["bytes"]))})
    return result


def status():
    global STATE, ERROR
    with LOCK:
        if PROCESS is not None and PROCESS.poll() is not None and STATE in {"starting", "ready"}:
            STATE = "failed"
            ERROR = f"内置引擎已退出（代码 {PROCESS.returncode}），请查看引擎日志。"
        release, manifest = runtime_info()
        models = model_inventory(manifest)
        ready_paths = {item["path"] for item in models if item["ready"]}
        ready_profiles = [p["id"] for p in builtin_profiles() if p.get("required_models") and set(p["required_models"]).issubset(ready_paths)]
        return {"installed": release is not None, "version": manifest.get("version", ""),
                "maintenance_enabled": maintenance_enabled(),
                "state": STATE, "error": ERROR, "active_tasks": LEASES, "models": models,
                "models_ready": bool(models) and all(item["ready"] for item in models),
                "ready_profiles": ready_profiles, "any_models_ready": bool(ready_profiles),
                "model_directory": read_json(DATA / "settings.json", {}).get("model_directory", ""),
                "base_url": f"http://127.0.0.1:{PORT}" if PORT else "",
                "log_available": (DATA / "engine.log").exists()}


def node_status():
    directory = PROJECT / 'comfyui' / 'custom_nodes'
    profiles = []
    for profile in builtin_profiles():
        required = {n['class_type'] for n in profile.get('workflow', {}).values()}
        missing = sorted(required - LOADED_NODES) if LOADED_NODES is not None and STATE == 'ready' else []
        profiles.append({'id': profile['id'], 'name': profile.get('name', profile['id']),
                         'checked': LOADED_NODES is not None and STATE == 'ready', 'missing_nodes': missing})
    return {'directory': str(directory), 'profiles': profiles,
            'installed_folders': sorted(p.name for p in directory.iterdir() if p.is_dir() and not p.name.startswith('.')) if directory.is_dir() else [],
            'selflift_url': 'https://github.com/facok/comfyui-SelfLift',
            'restart_required': STATE in {'starting', 'ready'}}


def _extra_paths():
    # JSON is valid YAML; no string interpolation into YAML or shell commands.
    categories = ("checkpoints", "diffusion_models", "text_encoders", "vae", "loras", "latent_upscale_models", "upscale_models", "embeddings", "clip_vision")
    result = {}
    for index, root in enumerate(model_roots()):
        root.mkdir(parents=True, exist_ok=True) if index == 0 else None
        result[f"ocv_models_{index}"] = {"base_path": str(root.resolve()), **{name: name for name in categories}}
    plugins = PROJECT / 'comfyui' / 'custom_nodes'
    plugins.mkdir(parents=True, exist_ok=True)
    result['ocv_user_nodes'] = {'custom_nodes': str(plugins.resolve())}
    legacy_plugins = PROJECT / 'comfyui_plugins'
    if legacy_plugins.is_dir():
        result['ocv_legacy_nodes'] = {'custom_nodes': str(legacy_plugins.resolve())}
    write_json(DATA / "model_paths.yaml", result)


def verify_core_overrides(release, manifest):
    for entry in manifest.get("overrides", []):
        relative = Path(entry["path"])
        core = (release / "ComfyUI").resolve()
        target = (core / relative).resolve()
        if not target.is_relative_to(core) or not target.is_file():
            raise RuntimeError("内置引擎兼容补丁缺失或路径异常，请修复引擎组件。")
        if hashlib.sha256(target.read_bytes()).hexdigest() != entry.get("sha256"):
            raise RuntimeError("内置 H3 兼容补丁被修改或覆盖，请修复引擎组件后再运行。")


@contextmanager
def _managed_gpu_claim(*, startup=False):
    """Reserve before waiting: new standalone jobs yield to managed jobs already queued."""
    global LEASES, _ENGINE_STARTERS
    with _GPU_CONDITION:
        if startup:
            _ENGINE_STARTERS += 1
        else:
            LEASES += 1
    try:
        with _GPU_CONDITION:
            _GPU_CONDITION.wait_for(lambda: not _STANDALONE_ACTIVE)
        yield
    finally:
        with _GPU_CONDITION:
            if startup:
                _ENGINE_STARTERS -= 1
            else:
                LEASES -= 1
            _GPU_CONDITION.notify_all()


def _managed_queue_idle(process, port, timeout):
    """Read only the currently owned engine. A still-running orphan prompt can outlive its OCV lease."""
    if process is None or process.poll() is not None:
        return True
    if not port:
        return False
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.get(f'http://127.0.0.1:{port}/queue', timeout=timeout)
            response.raise_for_status()
            data = response.json()
            return (isinstance(data, dict) and
                    all(isinstance(data.get(k), list) and not data[k]
                        for k in ('queue_running', 'queue_pending')))
        except (requests.RequestException, ValueError):
            return False


@contextmanager
def standalone_gpu_lease(*, cancelled=None, timeout=120, on_wait=None):
    """Exclusive access versus this backend's managed ComfyUI jobs (not external applications).

    Never starts, unloads, or stops an engine. The caller must reap its GPU child
    before leaving this context, including on cancellation.
    """
    global _STANDALONE_ACTIVE
    deadline = time.monotonic() + timeout

    def remaining():
        if cancelled and cancelled():
            raise InterruptedError('已停止等待本地显卡')
        value = deadline - time.monotonic()
        if value <= 0:
            raise TimeoutError('本机显卡仍在执行任务，或无法确认内置引擎队列空闲；未开始本地任务')
        return value

    def busy():
        return _STANDALONE_ACTIVE or LEASES or _ENGINE_STARTERS

    while True:
        # Only standalone Tela requests report a heartbeat. Its callback can
        # write task state, so never call it while holding the shared GPU lock.
        if on_wait:
            on_wait()
        with _GPU_CONDITION:
            while busy():
                _GPU_CONDITION.wait(timeout=min(.25, remaining()))
                if on_wait:
                    break
            if busy():
                continue
            wait = remaining()
            _STANDALONE_ACTIVE = True
            process, port = PROCESS, PORT
        try:
            if _managed_queue_idle(process, port, min(1., wait)):
                remaining()
                yield
                return
        finally:
            with _GPU_CONDITION:
                _STANDALONE_ACTIVE = False
                _GPU_CONDITION.notify_all()
        with _GPU_CONDITION:
            _GPU_CONDITION.wait(timeout=min(.5, remaining()))


def ensure_ready(timeout=180, required_models=None):
    global PROCESS, LOG_HANDLE, STATE, ERROR, PORT, LOADED_NODES
    with _managed_gpu_claim(startup=True), START_LOCK:
        release, manifest = runtime_info()
        if release is None:
            raise RuntimeError("尚未安装 OCV 内置视频引擎组件；仍可使用外部 ComfyUI 或视频 API。")
        verify_core_overrides(release, manifest)
        inventory = model_inventory(manifest)
        if required_models is not None:
            known = {item["path"] for item in inventory}
            if set(required_models) - known:
                raise RuntimeError("内置工作流模型清单与组件不一致，请更新引擎组件。")
            inventory = [item for item in inventory if item["path"] in required_models]
        missing = [item["name"] for item in inventory if not item["ready"]]
        if missing:
            raise RuntimeError("H3 模型缺失或不完整：" + "、".join(missing) + "。请在生成设置的「模型安装指引」查看下载入口和存放目录，补齐后重新检查。")
        if status()["state"] == "ready":
            return status()["base_url"]
        raise RuntimeError("旧内置引擎已停用，请在动态视频中选择本地 Tela。")


def stop(*, shutdown=False):
    global PROCESS, LOG_HANDLE, STATE, PORT, LOADED_NODES
    with START_LOCK:
        if not shutdown and LEASES:
            raise RuntimeError("OCV 仍有任务正在准备或等待结果，请结束任务后再关闭引擎。")
        if PROCESS is not None and PROCESS.poll() is None:
            if not shutdown:
                session = requests.Session()
                session.trust_env = False
                try:
                    response = session.get(f"http://127.0.0.1:{PORT}/queue", timeout=5)
                    response.raise_for_status()
                    queue = response.json()
                    if queue.get("queue_running") or queue.get("queue_pending"):
                        raise RuntimeError("内置引擎仍有运行或排队任务，请先停止任务后再关闭引擎。")
                finally:
                    session.close()
            PROCESS.terminate()
            try:
                PROCESS.wait(timeout=15)
            except subprocess.TimeoutExpired:
                PROCESS.kill()
                PROCESS.wait(timeout=5)
        with LOCK:
            PROCESS, STATE, PORT = None, "stopped", 0
            LOADED_NODES = None
            if LOG_HANDLE:
                LOG_HANDLE.close()
                LOG_HANDLE = None


@contextmanager
def execution_lease(required_models=None, required_nodes=None):
    # Register before startup/upload so an empty ComfyUI queue does not mean idle.
    with _managed_gpu_claim():
        url = ensure_ready(required_models=required_models)
        missing = sorted(set(required_nodes or []) - (LOADED_NODES or set()))
        if missing:
            raise RuntimeError('此工作流缺少已加载节点：' + '、'.join(missing)
                               + '。请在 ComfyUI 工作台的「用户节点」查看安装指引，将插件放入 OCV/comfyui/custom_nodes，关闭并重新启动内置引擎后检查。')
        yield url


def _local_user(request):
    user = require_user(request)
    if request.client and request.client.host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(403, "内置引擎管理仅允许在本机操作")
    return user


@router.get("/models")
def get_model_installation(request: Request, kind: str = "comfyui", profile_id: str = ""):
    _local_user(request)
    from .model_library import installation
    return installation(kind, profile_id)


class H3Confirmation(BaseModel):
    binding: str
    permitted_region: bool = Field(strict=True)
    accepted: bool = Field(strict=True)


@router.get("/h3-terms")
def h3_terms_info(request: Request):
    from . import h3_terms
    return h3_terms.status(_local_user(request)['id'])


@router.post("/h3-terms")
def h3_terms_accept(payload: H3Confirmation, request: Request):
    from . import h3_terms
    user = _local_user(request)
    if request.headers.get('sec-fetch-site') != 'same-origin' or request.headers.get('x-ocv-dialog') != 'h3':
        raise HTTPException(403, '请在本机 OCV 页面确认 MiniMax H3 使用条件。')
    return h3_terms.confirm(user['id'], **payload.model_dump())


class TelaInstall(BaseModel):
    download: int
    full: bool = False


@router.get("/tela-migration")
def tela_plan(request: Request, full: bool = False):
    _local_user(request)
    from .tela_migration import Migration, state
    try:
        return {**Migration(PROJECT, model_roots(), full=full).plan(), **state()}
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/tela-migration")
def tela_install(payload: TelaInstall, request: Request):
    from . import h3_terms
    h3_terms.require(_local_user(request)['id'])
    from .tela_migration import Migration, start
    try:
        return start(Migration(PROJECT, model_roots(), full=payload.full), payload.download)
    except (OSError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc


class ModelFolder(BaseModel):
    kind: str = "comfyui"
    profile_id: str = ""
    path: str = ""


@router.post("/models/open-folder")
def open_model_folder(payload: ModelFolder, request: Request):
    _local_user(request)
    from .model_library import open_folder
    return open_folder(payload.kind, payload.profile_id, payload.path)


@router.post("/models/verify")
def verify_model_files(payload: ModelFolder, request: Request):
    _local_user(request)
    if payload.kind != "comfyui":
        raise HTTPException(400, "此完整校验用于本地 Tela 模型")
    from .model_library import verify_models
    return verify_models(payload.profile_id)


atexit.register(lambda: stop(shutdown=True))
