"""单项工具：图生视频——给一张首帧图和一段描述，直接拿到一段视频，不建项目。

- GET  /api/agent/tools/video/options          可用的出片方式（个人视频 API、本机 ComfyUI 预设）
- POST /api/agent/tools/video                  上传首帧图并开始（multipart：file + 表单字段）
- GET  /api/agent/tools/video/{task_id}        进度与结果
- GET  /api/agent/tools/video/{task_id}/file   下载 MP4
- POST /api/agent/tools/video/{task_id}/cancel 停止
- POST /api/agent/tools/video/{task_id}/resume 继续查询原任务（不会重新付费提交）

付费安全沿用项目里的同一套提交器（module6 provider.run）：提交前先落盘任务身份，结果不明时冻结、
只查询原任务，绝不自动再次提交。集群 H3 不在这里（需要报价确认，另行接入）。
文件在 workspace/agent_work/<用户>/tools/video/<任务>/，任务目录按用户隔离。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import FileResponse

from .agent_tools import WORK_ROOT, _user
from .agent_tools import read_json as _read, read_state as _state, write_state as _write

router = APIRouter(prefix='/api/agent/tools/video')
API_RATIOS = {'16:9': 16 / 9, '9:16': 9 / 16, '4:3': 4 / 3, '3:4': 3 / 4, '1:1': 1.0, '21:9': 21 / 9}
MAX_IMAGE = 30 * 1024 * 1024
COMFY_ACTIVE_PER_USER = 3
_TASK_ID = re.compile(r'^vid_[a-f0-9]{16}$')
_ACTIVE: dict[tuple[int, str], dict] = {}
_LOCK = threading.Lock()


def _folder(user: int, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id):
        raise HTTPException(400, '任务编号无效')
    return WORK_ROOT / str(user) / 'tools' / 'video' / task_id


def nearest_ratio(width: int, height: int) -> str:
    aspect = width / height
    return min(API_RATIOS, key=lambda name: abs(API_RATIOS[name] - aspect) / API_RATIOS[name])


IMAGE_FORMATS = ('image2', 'png_pipe', 'jpeg_pipe', 'webp_pipe', 'bmp_pipe', 'tiff_pipe', 'gif_pipe')


def _probe(path: Path) -> dict:
    """Read a finished clip; anything that is not a real moving video is rejected."""
    from .agent_shot_kit import _probe as probe
    try:
        info = probe(path)
    except Exception as exc:  # noqa: BLE001 - unreadable file
        raise ValueError('生成结果不是可读取的视频文件') from exc
    fmt = info.get('format') or {}
    stream = next((s for s in info.get('streams') or [] if s.get('codec_type') == 'video'), None)
    duration = float(fmt.get('duration') or (stream or {}).get('duration') or 0)
    if not stream or any(name in str(fmt.get('format_name') or '') for name in IMAGE_FORMATS) or duration <= 0.1:
        raise ValueError('生成结果不是有效视频（可能是预览图片或空文件），不会当作成片交付')
    return {'file': str(path), 'bytes': path.stat().st_size, 'width': stream.get('width'),
            'height': stream.get('height'), 'duration': round(duration, 3),
            'container': str(fmt.get('format_name') or ''),
            'brand': str((fmt.get('tags') or {}).get('major_brand') or '').strip(),
            'has_audio': any(s.get('codec_type') == 'audio' for s in info.get('streams') or [])}


MP4_BRANDS = ('isom', 'iso2', 'iso4', 'iso5', 'iso6', 'mp41', 'mp42', 'avc1', 'dash', 'msnv')


def _as_mp4(raw: Path, target: Path) -> None:
    """ComfyUI may return WebM, MOV or GIF. Deliver a real MP4 (not just a renamed file) and keep any
    sound track; the MOV and MP4 demuxers share a name, so the file brand decides."""
    from .agent_shot_kit import _probe as probe
    _probe(raw)  # rejects pictures and empty files
    info = probe(raw)
    fmt = info.get('format') or {}
    brand = str((fmt.get('tags') or {}).get('major_brand') or '').strip().lower()
    if 'mp4' in str(fmt.get('format_name') or '') and brand in MP4_BRANDS:
        raw.replace(target)
        return
    from .pipeline import ffmpeg_binary
    tmp = target.with_suffix('.tmp.mp4')
    done = subprocess.run([ffmpeg_binary(), '-v', 'error', '-y', '-i', str(raw), '-map', '0:v:0', '-map', '0:a:0?',
                           '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2',
                           '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart', '-f', 'mp4', str(tmp)],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    if done.returncode != 0 or not tmp.is_file():
        tmp.unlink(missing_ok=True)
        raise ValueError('生成结果无法转换为 MP4')
    tmp.replace(target)
    raw.unlink(missing_ok=True)


# ---------------------------------------------------------------- personal video API

def _api_config(snapshot: dict | None = None) -> dict:
    """Current personal video API settings plus one key; a resumed task must use its original key."""
    from .video_generation import _account_slots, _config_for_shot
    from .video_model_config import load_config
    config = load_config()
    if not _account_slots(config):
        raise ValueError('还没有配置视频 API：请用户在 OCV「接口与服务」保存视频 API Key')
    if snapshot:
        return _config_for_shot(config, {'video_request': snapshot})
    with _LOCK:
        busy = sum(1 for (_, _), t in _ACTIVE.items() if t.get('backend') == 'api')
    return _config_for_shot(config, {}, fallback=busy)


def _api_snapshot(config: dict) -> dict:
    snapshot = dict(protocol=config.get('protocol', 'async_task'), model=config.get('model', ''),
                    base_url=config['base_url'], submit_path=config['submit_path'],
                    query_path=config.get('query_path'), upload_path=config.get('upload_path'),
                    account_fingerprint=hashlib.sha256(config['api_key'].encode('utf-8')).hexdigest())
    if snapshot['protocol'] == 'runninghub_workflow':
        from .runninghub_workflow_video import WorkflowConfig
        workflow = WorkflowConfig.model_validate(config.get('workflow', {}))
        workflow.require_ready()
        snapshot['workflow'] = workflow.model_dump()
    return snapshot


def _api_provider(config: dict, saved: dict):
    """Same provider choice as project clips (video_generation._process_api_clip)."""
    from module6_dynamic_video import RunningHubVideoProvider
    from .ark_video_provider import ArkVideoProvider
    if (config['base_url'].rstrip('/') != saved['base_url'].rstrip('/') or config['submit_path'] != saved['submit_path']
            or config.get('query_path') != saved.get('query_path')
            or config.get('upload_path') != saved.get('upload_path')):
        raise ValueError('原任务使用另一套视频接口配置，请恢复原配置后再继续查询；不会重新付费提交')
    provider_type, extra = RunningHubVideoProvider, {}
    if saved['protocol'] == 'ark':
        provider_type, extra = ArkVideoProvider, {'model': saved.get('model')}
    elif saved['protocol'] == 'runninghub_workflow':
        from .runninghub_workflow_video import RunningHubWorkflowVideoProvider
        provider_type, extra = RunningHubWorkflowVideoProvider, {'workflow': saved.get('workflow', {})}
    return provider_type(config['api_key'], base_url=saved['base_url'], submit_path=saved['submit_path'],
                         query_path=saved.get('query_path'), upload_path=saved.get('upload_path'), **extra)


def _api_request(folder: Path, request: dict):
    from module6_dynamic_video import VideoGenerationRequest
    return VideoGenerationRequest(prompt=request['prompt'], image_paths=(folder / 'input.jpg',),
                                  output_path=folder / 'clip.mp4', duration=request['duration'],
                                  ratio=request['ratio'], resolution=request['resolution'])


def api_resume_kind(folder: Path) -> str | None:
    """'query': the provider accepted the task, continuing only fetches it (no new charge).
    'first_submit': it was stopped before ever being sent; continuing starts the first paid generation.
    None: nothing safe to continue (confirmed failure, or a submission whose outcome is unknown)."""
    task = _read(folder / 'task.json')
    if task.get('terminal'):
        return None
    if task.get('task_id'):
        return 'query'
    if task.get('status') == 'PAUSED_BEFORE_SUBMIT' and task.get('paid_submission_started') is False:
        return 'first_submit'
    return None


def api_resumable(folder: Path) -> bool:
    return api_resume_kind(folder) is not None


def _resume_fields(folder: Path) -> dict:
    kind = api_resume_kind(folder)
    return {'resume_available': kind is not None, 'resume_kind': kind}


def _run_api(folder: Path, request: dict, task: dict):
    from module6_dynamic_video import DynamicVideoStopped, DynamicVideoTaskFailed
    saved = request['api']
    provider = _api_provider(_api_config(saved), saved)
    try:
        provider.run(_api_request(folder, request), folder / 'task.json',
                     progress=lambda message: _write(folder, progress=str(message)[:300]),
                     should_stop=lambda: bool(task.get('cancelled')))
    except DynamicVideoStopped:
        submitted = bool(_read(folder / 'task.json').get('task_id'))
        return ('stopped', '已停止等待；服务商已受理的任务不会因此撤销，仍可能计费，可用 resume 继续取回结果'
                if submitted else '已停止，尚未提交给服务商，没有产生费用')
    except DynamicVideoTaskFailed as exc:
        return 'failed', str(exc)
    except Exception as exc:  # noqa: BLE001 - unknown outcome; provider.run already froze the task identity
        return 'unknown', str(exc)[:800]
    return 'completed', ''


# ---------------------------------------------------------------- local ComfyUI

def _run_comfy(folder: Path, user: int, request: dict, task: dict):
    from .comfyui_bridge import ComfyUIStopped, run_video_profile
    state = _state(folder)

    if state.get('prompt_id'):
        from .comfyui_bridge import video_task_state
        known = video_task_state(user, state['prompt_id'], request['profile_id'])
        if known in {'missing', 'failed'}:
            return 'failed', ('ComfyUI 里已找不到原任务（可能重启过）' if known == 'missing' else 'ComfyUI 原任务已失败') \
                + '；本机不计费，可直接重新提交'

    def submitted(prompt_id):
        task['prompt_id'] = prompt_id
        _write(folder, prompt_id=prompt_id)
        if task.get('cancelled'):  # the stop arrived while uploading/submitting: remove exactly this prompt now
            from .comfyui_bridge import cancel_prompt
            _write(folder, comfyui_cancel=cancel_prompt(user, request['profile_id'], prompt_id))
    raw = folder / 'comfy_output.bin'
    try:
        run_video_profile(user, request['profile_id'], prompt=request['prompt'], image_path=folder / 'input.jpg',
                          duration=request['duration'], ratio=request['ratio'], output_path=raw,
                          progress=lambda message: _write(folder, progress=str(message)[:300]),
                          should_stop=lambda: bool(task.get('cancelled')),
                          existing_prompt_id=state.get('prompt_id') or '', on_submitted=submitted,
                          resolution=request['resolution'], interrupt_on_stop=False)
    except ComfyUIStopped:
        if request['profile_id'].startswith('ocv-h3-tela-'):
            return 'cancelled', '本地 Tela 生成已停止'
        outcome = _state(folder).get('comfyui_cancel')
        return 'cancelled', ('已停止，ComfyUI 已确认移除或中断本任务' if outcome in {'removed', 'interrupted'} else
                             '已停止等待；未能确认 ComfyUI 已停止本任务，它可能仍在运行')
    except Exception as exc:  # noqa: BLE001
        return 'failed', str(exc)[:800] + '（OCV 不收费，可直接重新提交）'
    try:
        _as_mp4(raw, folder / 'clip.mp4')
    except ValueError as exc:
        return 'failed', str(exc)
    return 'completed', ''


# ---------------------------------------------------------------- worker & routes

def _worker(folder: Path, user: int, task_id: str, task: dict):
    request = _read(folder / 'request.json')
    try:
        _write(folder, status='running', error='')
        if request['backend'] == 'api':
            status, error = _run_api(folder, request, task)
        else:
            status, error = _run_comfy(folder, user, request, task)
        result = None
        if status == 'completed':
            try:
                result = _probe(folder / 'clip.mp4')
            except ValueError as exc:
                (folder / 'clip.mp4').unlink(missing_ok=True)
                status, error = 'failed', str(exc)
        final = dict(status=status, error=error, progress='', result=result)
        if request['backend'] == 'api':
            final.update(_resume_fields(folder) if status != 'failed' else {'resume_available': False, 'resume_kind': None})
    except Exception as exc:  # noqa: BLE001
        final = dict(status='unknown' if request.get('backend') == 'api' else 'failed', error=str(exc)[:800],
                     progress='', **(_resume_fields(folder) if request.get('backend') == 'api' else {}))
    # Final state and leaving _ACTIVE happen together, so a reader never sees a stale "interrupted".
    with _LOCK:
        try:
            _write(folder, **final)
        finally:
            _ACTIVE.pop((user, task_id), None)


def _launch(folder: Path, user: int, task_id: str, backend: str):
    task = {'backend': backend}
    with _LOCK:
        if (user, task_id) in _ACTIVE:
            raise HTTPException(409, '该任务正在运行')
        _ACTIVE[(user, task_id)] = task
        _write(folder, status='queued', error='')  # before the worker starts: never overwrites its result
    threading.Thread(target=_worker, args=(folder, user, task_id, task), daemon=True).start()


def _has_image_input(profile: dict) -> bool:
    image = ((profile.get('mappings') or {}).get('image') or {})
    return bool(image.get('node_id') and image.get('input_name'))


class VideoResume(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_generation: bool = Field(default=False, description=(
        '仅当 resume_kind=first_submit：这条在首次提交前就停了，继续就是第一次付费生成（创建时已计入预算）。'
        '取得用户同意后传 true'))


@router.get('/options')
def options(request: Request):
    user = _user(request)
    result = {'ratios_api': list(API_RATIOS), 'resolutions': ['480p', '720p', '1080p']}
    try:
        config = _api_config()
        protocol = config.get('protocol', 'async_task')
        result['api'] = {'available': True, 'protocol': protocol,
                         'model': config.get('model', ''), 'default_resolution': config.get('resolution', '720p'),
                         'cost': '用户自己的视频 API，每次 1 个付费请求，按服务商计费；OCV 不知道单价',
                         'duration': '整数秒，至少 4 秒；上限取决于服务商模型',
                         'image_role': ('图片作为参考图（reference_image）发送，模型通常以它为起始画面，但不保证逐像素作为第一帧'
                                        if protocol == 'ark' else
                                        '图片作为第 1 张参考图发送，是否严格作为第一帧取决于服务商模型')}
    except Exception as exc:  # noqa: BLE001
        result['api'] = {'available': False, 'reason': str(exc)[:300]}
    try:
        from .comfyui_bridge import _profiles
        from .local_tela import inventory
        missing, weights = inventory()
        tela_ready = not missing and all(item["ready"] for item in weights)
        presets = [{'profile_id': p['id'], 'name': p.get('name', p['id']), 'engine': p.get('engine', 'external'),
                    'where': ('本地 Tela，使用 OCV 所在电脑的显卡，单镜最长 14 秒' if p.get('engine') == 'managed' else
                              '用户配置的外部 ComfyUI 地址；图片会发送到那里，可能在别的机器上'),
                    'default_resolution': p.get('resolution_preset') or ('1664x936' if p.get('runtime') == 'tela' else '720p'),
                    'takes_image': _has_image_input(p),
                    **({'runtime': 'tela', 'available': tela_ready, 'max_duration': 14,
                        'prompt_format': 'h3_ref2va', 'prompt_required': '调用方先写 H3 六段式提示词，不接受普通动作描述，OCV 不另外调用语言模型。',
                        'reason': '' if tela_ready else '请先按本地 Tela 安装指引补齐运行环境与模型'}
                       if p.get('runtime') == 'tela' else {})}
                   for p in _profiles(user) if p.get('kind') == 'video']
        result['comfyui'] = {'available': any(p['takes_image'] and p.get('available', True) for p in presets), 'presets': presets,
                             'cost': 'OCV 不收费；外部 ComfyUI 若是付费服务，费用由该服务另计。本地 Tela 与项目共用显卡，串行执行',
                             'note': 'takes_image=false 的预设没有图片输入，不能用来图生视频',
                             'ratio': '任意比例，如 4:3、1:1、21:9，按预设像素数换算'}
    except Exception as exc:  # noqa: BLE001
        result['comfyui'] = {'available': False, 'reason': str(exc)[:300]}
    return result


@router.post('')
async def create(request: Request, file: UploadFile = File(...),
                 backend: Literal['api', 'comfyui'] = Form(..., description='api＝用户自己的视频 API（计费）；comfyui＝本地 Tela 或外部工作流（OCV 不收费）'),
                 prompt: str = Form(..., description='主体动作、镜头运动与节奏。Tela 需调用方提供 H3 六段式提示词，图片作参考，不锁定首帧。'),
                 duration: float = Form(..., description='秒。api 为 4–30 的整数（上限看服务商模型）；本地 Tela 为 1–14，外部工作流为 1–30'),
                 ratio: str = Form('auto', description='auto＝按首帧图选最接近的比例；api 只支持 16:9/9:16/4:3/3:4/1:1/21:9，comfyui 任意如 5:4'),
                 resolution: str = Form('', description='480p/720p/1080p，留空用设置里的默认'),
                 profile_id: str = Form('', description='comfyui 必填：ocv_agent_video_options 里的预设 profile_id')):
    user = _user(request)
    prompt, ratio, resolution = prompt.strip(), ratio.strip() or 'auto', resolution.strip()
    if backend not in {'api', 'comfyui'}:  # exact values only, same rule as the MCP cost check
        raise HTTPException(422, 'backend 只能是 api（个人视频 API）或 comfyui；集群 H3 请走项目流程')
    if not prompt or len(prompt) > 20480:
        raise HTTPException(422, '描述不能为空，且不超过 20480 字')
    if resolution and resolution not in {'480p', '720p', '1080p'}:
        raise HTTPException(422, 'resolution 只能是 480p、720p 或 1080p，留空用默认')
    data = await file.read(MAX_IMAGE + 1)
    if not data or len(data) > MAX_IMAGE:
        raise HTTPException(422, '首帧图为空或超过 30 MB')
    task_id = 'vid_' + uuid.uuid4().hex[:16]
    folder = _folder(user, task_id)
    folder.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image
        from .video_studio import _normalize_rgb_image
        source = folder / 'input.jpg'
        source.write_bytes(data)
        _normalize_rgb_image(source, strict=True)
        with Image.open(source) as image:
            width, height = image.size
        if ratio == 'auto':
            ratio = nearest_ratio(width, height)
        record = {'backend': backend, 'prompt': prompt, 'ratio': ratio, 'image_size': [width, height]}
        if backend == 'api':
            if not float(duration).is_integer() or not 4 <= duration <= 30:
                raise ValueError('个人视频 API 的时长须为 4–30 的整数秒（具体上限看服务商模型）')
            if ratio not in API_RATIOS:
                raise ValueError('个人视频 API 只支持 ' + '、'.join(API_RATIOS) + '；或用 auto 按首帧图自动选')
            config = _api_config()
            if resolution == '1080p' and config.get('protocol') not in {'ark', 'runninghub_workflow'}:
                raise ValueError('当前视频 API 只支持 480p 和 720p')
            record.update(duration=int(duration), resolution=resolution or config.get('resolution', '720p'),
                          api=_api_snapshot(config))
            from module6_dynamic_video import validate_request
            validate_request(_api_request(folder, record))
        else:
            from .comfyui_bridge import video_profile
            from .h3_limits import parse_ratio
            if not 1 <= duration <= 30:
                raise ValueError('时长须在 1–30 秒之间')
            if parse_ratio(ratio) is None:
                raise ValueError('比例写法如 16:9、4:3、1:1，或用 auto')
            if not profile_id:
                raise ValueError('本机生成需要 profile_id；用 ocv_agent_video_options 查看可用预设')
            profile = video_profile(user, profile_id)
            if profile.get("runtime") == "tela":
                from . import local_tela
                from .h3_prompt_agent import validate_standalone_h3
                from .comfyui_bridge import _video_dimensions
                profile_id = profile["id"]
                size = _video_dimensions({**profile, "resolution_preset": resolution}, ratio)
                local_tela.layout(*size, duration)
                record.update(prompt=validate_standalone_h3(prompt, duration), prompt_format='h3_ref2va')
                from . import h3_terms
                h3_terms.require(user)
                local_tela.require_ready()
            if not _has_image_input(profile):
                raise ValueError('这个 ComfyUI 预设没有图片输入，不能用来图生视频；请换一个 takes_image=true 的预设')
            with _LOCK:
                busy = sum(1 for (owner, _), t in _ACTIVE.items() if owner == user and t.get('backend') == 'comfyui')
            if busy >= COMFY_ACTIVE_PER_USER:
                raise ValueError(f'本机已有 {busy} 条在排队或生成，请等完成后再提交')
            record.update(duration=float(duration), profile_id=profile_id,
                          resolution=resolution or ('' if profile.get('runtime') == 'tela' else profile.get('resolution_preset') or '720p'))
            if record['resolution'] == 'custom':
                record['resolution'] = ''
    except HTTPException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - nothing was submitted
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(422, str(exc)[:500]) from exc
    (folder / 'request.json').write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding='utf-8')
    _write(folder, task_id=task_id, status='queued', backend=backend, ratio=ratio, duration=record['duration'],
           resolution=record['resolution'], paid=backend == 'api', created_at=time.time())
    _launch(folder, user, task_id, backend)
    return {'task_id': task_id, 'status': 'queued', 'backend': backend, 'ratio': ratio,
            'message': '已开始；用 ocv_agent_video_status 查看进度与结果。'}


def _live_state(user: int, task_id: str) -> tuple[Path, dict]:
    folder = _folder(user, task_id)
    with _LOCK:
        state = _state(folder)
        active = (user, task_id) in _ACTIVE
    if not state:
        raise HTTPException(404, '视频任务不存在')
    if state.get('status') in {'queued', 'running'} and not active:
        # OCV restarted while waiting. Never resubmit here; say what can be done.
        if state.get('backend') == 'api':
            fields = _resume_fields(folder)
            state = {**state, 'status': 'interrupted', **fields,
                     'error': {'query': 'OCV 重启，等待中断；用 resume 继续查询原任务，不会重新付费提交',
                               'first_submit': 'OCV 重启时还没提交给服务商；继续就是首次付费生成，需要 start_generation=true'
                               }.get(fields['resume_kind'], 'OCV 重启时付费提交的结果不明；为避免重复扣费不会自动重提，请用户到服务商后台核对')}
        else:
            state = {**state, 'status': 'interrupted', 'resume_available': bool(state.get('prompt_id')),
                     'error': 'OCV 重启，等待中断；用 resume 继续等本机原任务' if state.get('prompt_id')
                     else '本地任务已中断，未保存可查询的任务号；本机不计费，可直接重新提交'}
    return folder, state


@router.get('/{task_id}')
def status(task_id: str, request: Request):
    return _live_state(_user(request), task_id)[1]


@router.get('/{task_id}/file')
def video_file(task_id: str, request: Request):
    folder, state = _live_state(_user(request), task_id)
    if state.get('status') != 'completed' or not (folder / 'clip.mp4').is_file():
        raise HTTPException(404, '视频尚未生成')
    return FileResponse(folder / 'clip.mp4', media_type='video/mp4')


@router.post('/{task_id}/cancel')
def cancel(task_id: str, request: Request):
    user = _user(request)
    folder, state = _live_state(user, task_id)
    with _LOCK:
        task = _ACTIVE.get((user, task_id))
        if task is None:
            return {**state, 'message': '任务没有在运行，无需停止'}
        task['cancelled'] = True
    if state.get('backend') == 'comfyui':
        if _read(folder / 'request.json').get('profile_id', '').startswith('ocv-h3-tela-'):
            return {'task_id': task_id, 'status': 'cancelling', 'message': '正在停止本地 Tela 生成'}
        prompt_id = task.get('prompt_id') or state.get('prompt_id')
        if not prompt_id:
            return {'task_id': task_id, 'status': 'cancelling', 'comfyui': 'pending_submission',
                    'message': '正在上传或提交；拿到任务编号后会立即只取消本任务'}
        from .comfyui_bridge import cancel_prompt
        outcome = cancel_prompt(user, _read(folder / 'request.json').get('profile_id', ''), prompt_id)
        _write(folder, comfyui_cancel=outcome)
        return {'task_id': task_id, 'status': 'cancelling', 'comfyui': outcome,
                'message': {'removed': '已从 ComfyUI 队列移除本任务', 'interrupted': '已请求 ComfyUI 中断本任务',
                            'finished': '本任务已不在 ComfyUI 队列中（可能刚刚完成）'}.get(
                                outcome, '未能确认 ComfyUI 已停止本任务，它可能仍在运行')}
    return {'task_id': task_id, 'status': 'cancelling',
            'message': '停止本地等待；若服务商已受理，远端任务不会撤销，仍可能计费，之后可用 resume 取回结果'}


@router.post('/{task_id}/resume')
def resume(task_id: str, request: Request, data: VideoResume | None = None):
    user = _user(request)
    folder, state = _live_state(user, task_id)
    if (user, task_id) in _ACTIVE:
        raise HTTPException(409, '该任务正在运行')
    if state.get('status') == 'completed':
        return {**state, 'message': '已完成，无需继续'}
    if state.get('backend') == 'api':
        kind = api_resume_kind(folder)
        if kind is None:
            raise HTTPException(409, '没有可继续查询的原任务（提交结果不明或已确认失败）；为避免重复扣费不会自动重提，'
                                     '请用户到服务商后台核对后再决定是否新建')
        if kind == 'first_submit' and not (data and data.start_generation):
            raise HTTPException(409, '这条在首次提交前就停止了，继续就是第一次付费生成（不是查询结果）；'
                                     '取得用户同意后传 start_generation=true')
    elif not state.get('prompt_id'):
        raise HTTPException(409, '本机任务没有可查询的任务号；本机不计费，请直接重新提交')
    first = state.get('backend') == 'api' and api_resume_kind(folder) == 'first_submit'  # decided before starting
    _launch(folder, user, task_id, state['backend'])
    return {'task_id': task_id, 'status': 'running',
            'message': '开始首次付费生成（创建时已计入预算）' if first else '继续查询原任务，不会重新提交'}
