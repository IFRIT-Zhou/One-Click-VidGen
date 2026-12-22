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
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import wave
from fractions import Fraction
from pathlib import Path

from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from .agent_tools import WORK_ROOT, _user
from . import agent_cloud_h3 as cloud
from . import agent_h3_batch as batch
from .cloud_client import CloudApiError
from .agent_tools import read_json as _read, read_state as _state, write_state as _write

router = APIRouter(prefix='/api/agent/tools/video')
API_RATIOS = {'16:9': 16 / 9, '9:16': 9 / 16, '4:3': 4 / 3, '3:4': 3 / 4, '1:1': 1.0, '21:9': 21 / 9}
MAX_IMAGE = 30 * 1024 * 1024
MAX_VOICE = 30 * 1024 * 1024
COMFY_ACTIVE_PER_USER = 3
_TASK_ID = re.compile(r'^vid_[a-f0-9]{16}$')
_ACTIVE: dict[tuple[int, str], dict] = {}
_LOCK = threading.Lock()
_TELA_DISPATCHING = False


def _waiting_limit() -> int:
    """Only the built-in standalone lane. Never adjust GPU concurrency or another backend's quota."""
    try:
        return max(1, min(100, int(os.environ.get('OCV_AGENT_TELA_QUEUE_LIMIT', '20'))))
    except ValueError:
        return 20


def _tela_tasks() -> list[tuple[int, str]]:
    # Insertion order is admission order. All queue operations are under _LOCK.
    return [key for key, task in _ACTIVE.items() if task.get('tela')]


def _tela_capacity() -> dict:
    keys = _tela_tasks()
    running = int(bool(keys and _ACTIVE[keys[0]].get('running')))
    waiting = len(keys) - running
    limit = _waiting_limit()
    return dict(concurrency=1, running=running, waiting=waiting, waiting_limit=limit,
                available_slots=max(0, limit - waiting))


def _position(key: tuple[int, str]) -> dict:
    keys = _tela_tasks()
    ahead = keys.index(key)
    return dict(queue_ahead=ahead, queue_position=ahead + (0 if _ACTIVE[keys[0]].get('running') else 1))


def _folder(user: int, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id):
        raise HTTPException(400, '任务编号无效')
    return WORK_ROOT / str(user) / 'tools' / 'video' / task_id


def nearest_ratio(width: int, height: int) -> str:
    aspect = width / height
    return min(API_RATIOS, key=lambda name: abs(API_RATIOS[name] - aspect) / API_RATIOS[name])


IMAGE_FORMATS = ('image2', 'png_pipe', 'jpeg_pipe', 'webp_pipe', 'bmp_pipe', 'tiff_pipe', 'gif_pipe')


def _prepare_voice(folder: Path, data: bytes) -> float:
    """Bound decoding, then measure PCM samples rather than trusting container metadata."""
    from .pipeline import ffmpeg_binary
    source, voice = folder / 'recording.bin', folder / 'narration.wav'
    source.write_bytes(data)
    try:
        # Decode slightly past the limit to detect overlong audio, never truncate it silently.
        subprocess.run([ffmpeg_binary(), '-nostdin', '-v', 'error', '-xerror',
                        '-protocol_whitelist', 'file', '-format_whitelist', 'wav,mp3,flac,ogg,aac,mov',
                        '-i', str(source), '-map', '0:a:0', '-t', '14.1', '-map_metadata', '-1',
                        '-ac', '2', '-ar', '48000', '-c:a', 'pcm_s16le', str(voice)],
                       capture_output=True, check=True, timeout=30)
        with wave.open(str(voice), 'rb') as audio:
            seconds = audio.getnframes() / audio.getframerate()
    except (subprocess.SubprocessError, wave.Error, EOFError) as exc:
        raise ValueError('配音无法解码，请使用有效的 WAV、MP3、M4A、AAC、FLAC 或 OGG 音频') from exc
    finally:
        source.unlink(missing_ok=True)
    if not 1 <= seconds <= 14:
        raise ValueError(f'本地 Tela 对口型需要 1–14 秒配音，请先{"分段" if seconds > 14 else "补足时长"}；未生成视频')
    return seconds


def _clip_timing(stream: dict, duration: float, requested: float | None, *, has_audio=False) -> dict:
    """Describe the delivered video stream. Never infer a frame count from the container's audio tail."""
    fps = None
    for name in ('avg_frame_rate', 'r_frame_rate'):
        try:
            rate = Fraction(str(stream.get(name)))
            if rate > 0:
                fps = round(float(rate), 6)
                break
        except (ValueError, ZeroDivisionError, OverflowError):
            pass
    frames = str(stream.get('nb_frames', ''))
    count = int(frames) if frames.isdecimal() and int(frames) > 0 else None
    try:
        picture = float(stream.get('duration'))
    except (ValueError, TypeError):
        picture = 0
    if not picture > 0:
        try:
            picture = float(int(stream['duration_ts']) * Fraction(str(stream['time_base'])))
        except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
            picture = 0
    trim = None
    if picture > 0 or not has_audio:
        end = min(duration, picture if picture > 0 else duration, requested or duration)
        trim = {'start': 0, 'end': round(end, 6)}
    return dict(fps=fps, frame_count=count, requested_duration=requested,
                recommended_trim=trim)


def _probe(path: Path, *, voice_duration: float | None = None, requested: float | None = None) -> dict:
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
    audio = [s for s in info.get('streams') or [] if s.get('codec_type') == 'audio']
    if voice_duration is not None:
        # Container duration alone can hide a short picture track or missing narration tail.
        if (len(audio) != 1 or abs(float(audio[0].get('duration') or 0) - voice_duration) > .025
                or abs(float(stream.get('duration') or 0) - voice_duration) > 1 / 24 + .001):
            raise ValueError('对口型成片缺少原声或音画时长与配音不符，未交付')
    return {'file': str(path), 'bytes': path.stat().st_size, 'width': stream.get('width'),
            'height': stream.get('height'), 'duration': round(duration, 3),
            **_clip_timing(stream, duration, voice_duration or requested, has_audio=bool(audio)),
            'container': str(fmt.get('format_name') or ''),
            'brand': str((fmt.get('tags') or {}).get('major_brand') or '').strip(),
            'has_audio': bool(audio)}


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
                + '；OCV 本机不计费，外部服务是否收费请先核实，不会自动重提'

    def tela_progress(**fields):
        # A heartbeat proves the worker is alive, not that another step was sampled.
        running = fields['phase'] != 'waiting_gpu'
        with _LOCK:
            if running and not task.get('running'):
                fields['started_at'] = time.time()
            task['running'] = running
            _write(folder, status='running' if running else 'queued', **fields)

    def submitted(prompt_id):
        task['prompt_id'] = prompt_id
        _write(folder, prompt_id=prompt_id)
        if task.get('cancelled'):  # the stop arrived while uploading/submitting: remove exactly this prompt now
            from .comfyui_bridge import cancel_prompt
            _write(folder, comfyui_cancel=cancel_prompt(user, request['profile_id'], prompt_id))
    raw = folder / 'comfy_output.bin'
    voice = folder / 'narration.wav' if request.get('lipsync') else None
    try:
        run_video_profile(user, request['profile_id'], prompt=request['prompt'], image_path=folder / 'input.jpg',
                          duration=request['duration'], ratio=request['ratio'], output_path=raw,
                          progress=None if task.get('tela') else lambda message: _write(folder, progress=str(message)[:300]),
                          **({'tela_progress': tela_progress} if task.get('tela') else {}),
                          should_stop=lambda: bool(task.get('cancelled')),
                          existing_prompt_id=state.get('prompt_id') or '', on_submitted=submitted,
                          audio_path=voice, reference_audio_lipsync=bool(voice), deliver_original_voice=bool(voice),
                          resolution=request['resolution'], interrupt_on_stop=False)
    except ComfyUIStopped:
        if request['profile_id'].startswith('ocv-h3-tela-'):
            return 'cancelled', '本地 Tela 生成已停止'
        outcome = _state(folder).get('comfyui_cancel')
        return 'cancelled', ('已停止，ComfyUI 已确认移除或中断本任务' if outcome in {'removed', 'interrupted'} else
                             '已停止等待；未能确认 ComfyUI 已停止本任务，它可能仍在运行')
    except Exception as exc:  # noqa: BLE001
        return 'failed', str(exc)[:800] + ('（本地 Tela，OCV 不收费）' if task.get('tela') else
                                           '（OCV 不收费，外部服务可能另计，请核实原任务后再决定是否重做）')
    try:
        _as_mp4(raw, folder / 'clip.mp4')
    except ValueError as exc:
        return 'failed', str(exc)
    return 'completed', ''


# ---------------------------------------------------------------- worker & routes

def _worker(folder: Path, user: int, task_id: str, task: dict):
    request = _read(folder / 'request.json')
    try:
        if task.get('tela'):
            _write(folder, phase='waiting_gpu', progress='已轮到本任务，等待本机显卡', heartbeat_at=time.time())
        else:
            _write(folder, status='running', error='')
        if request['backend'] == 'api':
            status, error = _run_api(folder, request, task)
        else:
            status, error = _run_comfy(folder, user, request, task)
        result = None
        if status == 'completed':
            try:
                result = _probe(folder / 'clip.mp4', requested=request['duration'],
                                voice_duration=request['duration'] if request.get('lipsync') else None)
                if request.get('lipsync'):
                    result.update(lipsync=True, audio_source='original', voice_duration=request['duration'])
            except ValueError as exc:
                (folder / 'clip.mp4').unlink(missing_ok=True)
                status, error = 'failed', str(exc)
        final = dict(status=status, error=error, progress='', result=result)
        if request['backend'] == 'api':
            final.update(_resume_fields(folder) if status != 'failed' else {'resume_available': False, 'resume_kind': None})
    except Exception as exc:  # noqa: BLE001
        final = dict(status='unknown' if request.get('backend') == 'api' else 'failed', error=str(exc)[:800],
                     progress='', **(_resume_fields(folder) if request.get('backend') == 'api' else {}))
    if task.get('tela'):
        final.update(phase=final['status'], finished_at=time.time())
    # Final state and leaving _ACTIVE happen together, so a reader never sees a stale "interrupted".
    with _LOCK:
        try:
            _write(folder, **final)
        finally:
            _ACTIVE.pop((user, task_id), None)


def _dispatch_tela():
    """One consumer, shared by both recipes and by all local users. The project GPU lease still applies."""
    global _TELA_DISPATCHING
    while True:
        with _LOCK:
            keys = _tela_tasks()
            if not keys:
                _TELA_DISPATCHING = False
                return
            key = keys[0]
            task = _ACTIVE[key]
            task['claimed'] = True
        try:
            _worker(task['folder'], *key, task)
        except Exception:
            # A failed state-file write must not strand the entire queue or replay this job.
            logging.exception('单项 Tela 任务结束异常：%s', key[1])
            with _LOCK:
                _ACTIVE.pop(key, None)


def _launch(folder: Path, user: int, task_id: str, backend: str, *, initial=None):
    global _TELA_DISPATCHING
    key = (user, task_id)
    tela = (initial or {}).get('runtime') == 'tela'
    task = {'backend': backend, 'tela': tela, 'folder': folder}
    with _LOCK:
        if key in _ACTIVE:
            raise HTTPException(409, '该任务正在运行')
        if tela:
            capacity = _tela_capacity()
            if not capacity['available_slots']:
                raise HTTPException(422, f"本地 Tela 等待队列已满（{capacity['waiting_limit']} 条），"
                                         "未创建任务。请稍后提交，或先取消不需要的排队任务。")
        elif backend == 'comfyui' and initial is not None:
            busy = sum(owner == user and t['backend'] == 'comfyui' and not t.get('tela')
                       for (owner, _), t in _ACTIVE.items())
            if busy >= COMFY_ACTIVE_PER_USER:
                raise HTTPException(422, f'外接工作流已有 {busy} 条在排队或生成，请等完成后再提交')
        # Admit, persist and publish the task as one operation. Rejected requests leave no phantom state.
        _write(folder, status='queued', error='', **(initial or {}))
        _ACTIVE[key] = task
        try:
            if tela:
                position = _position(key)
                if not _TELA_DISPATCHING:
                    threading.Thread(target=_dispatch_tela, daemon=True, name='ocv-agent-tela').start()
                    _TELA_DISPATCHING = True
                return position
            threading.Thread(target=_worker, args=(folder, user, task_id, task), daemon=True).start()
            return {}
        except Exception:
            _ACTIVE.pop(key, None)
            raise


def _has_image_input(profile: dict) -> bool:
    image = ((profile.get('mappings') or {}).get('image') or {})
    return bool(image.get('node_id') and image.get('input_name'))


class VideoResume(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start_generation: bool = Field(default=False, description=(
        '仅当 resume_kind=first_submit：这条在首次提交前就停了，继续就是第一次付费生成（创建时已计入预算）。'
        '取得用户同意后传 true'))


def _tela_access(user: int) -> dict:
    """Summarise the current account's human-only gate; never expose its binding or receipt."""
    from . import h3_terms
    entry = 'AI 助手 → MiniMax H3 使用条件'
    try:
        current = h3_terms.status(user)
    except HTTPException as exc:
        return dict(code='H3_TERMS_UNAVAILABLE', accepted=False, needs_confirmation=False,
                    settings_path=entry, message=str(exc.detail))
    if current['blocked']:
        return dict(code='H3_REGION_BLOCKED', accepted=False, needs_confirmation=False,
                    settings_path=entry, message='当前地区不能使用 MiniMax H3，请改用其他模型。')
    if not current['accepted']:
        return dict(code='H3_CONFIRMATION_REQUIRED', accepted=False, needs_confirmation=True,
                    settings_path=entry, message=h3_terms.REQUIRED)
    return dict(code='H3_ACCEPTED', accepted=True, needs_confirmation=False, settings_path=entry, message='')


@router.get('/options')
def options(request: Request):
    user = _user(request)
    access = _tela_access(user)
    result = {'ratios_api': list(API_RATIOS), 'resolutions': ['480p', '720p', '1080p'], 'h3_access': access}
    result['cloud_h3'] = cloud.options(user, access)
    with _LOCK:
        result['tela_queue'] = _tela_capacity()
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
                    **({'runtime': 'tela', 'available': tela_ready and access['accepted'], 'max_duration': 14,
                        'installed': tela_ready, 'needs_confirmation': access['needs_confirmation'],
                        'supports_lipsync': True, 'lipsync_input': '可选配音 1–14 秒，MCP 顶层 audio_path；时长跟随原声，不用填 duration',
                        'prompt_format': 'h3_ref2va', 'prompt_required': '调用方先写 H3 六段式提示词，不接受普通动作描述，OCV 不另外调用语言模型。',
                        'reason': access['message'] or ('' if tela_ready else '请先按本地 Tela 安装指引补齐运行环境与模型')}
                       if p.get('runtime') == 'tela' else {})}
                   for p in _profiles(user) if p.get('kind') == 'video']
        result['comfyui'] = {'available': any(p['takes_image'] and p.get('available', True) for p in presets), 'presets': presets,
                             'cost': 'OCV 不收费；外部 ComfyUI 若是付费服务，费用由该服务另计。本地 Tela 与项目共用显卡，串行执行',
                             'note': 'takes_image=false 的预设没有图片输入，不能用来图生视频',
                             'ratio': '任意比例，如 4:3、1:1、21:9，按预设像素数换算'}
    except Exception as exc:  # noqa: BLE001
        result['comfyui'] = {'available': False, 'reason': str(exc)[:300]}
    return result


def _cloud_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except (CloudApiError, cloud.tools.ClusterAccountChanged):
        raise HTTPException(409, '无法在当前账号核实集群能力或原订单，未重新发单。请核对登录和网络。') from None


async def _cloud_input(request, user, file, reference_audio, mode, resolution, duration, prompt, seed, quote_only,
                       *, preflight=False):
    image = await file.read(MAX_IMAGE + 1)
    audio = await reference_audio.read(MAX_VOICE + 1) if reference_audio is not None else None
    return await run_in_threadpool(_cloud_call, cloud.prepare, user, _folder, None if preflight else request.headers,
                                   image=image, audio=audio, mode=mode, resolution=resolution, duration=duration,
                                   prompt=prompt, seed=seed, quote_only=quote_only)


@router.post('/cloud-preflight', include_in_schema=False)
async def cloud_preflight(request: Request, file: UploadFile = File(...), prompt: str = Form(...),
                          backend: Literal['cloud_h3'] = Form(...), mode: str = Form(...),
                          reference_audio: UploadFile | None = File(None), resolution: str = Form(''),
                          duration: float | None = Form(None), seed: int = Form(42), quote_only: bool = Form(False),
                          ratio: Literal['auto'] = Form('auto'), profile_id: Literal[''] = Form('')):
    return await _cloud_input(request, _user(request), file, reference_audio, mode, resolution, duration, prompt,
                              seed, quote_only, preflight=True)


@router.post('/batch/preflight', include_in_schema=False)
def batch_preflight(request: Request, body: batch.Batch):
    return _cloud_call(batch.prepare, _user(request), _folder, body)


@router.post('/batch/confirm')
def batch_confirm(request: Request, body: batch.Batch):
    return _cloud_call(batch.prepare, _user(request), _folder, body, request.headers)


@router.get('/batch/{batch_id}')
def batch_status(request: Request, batch_id: str):
    return _cloud_call(batch.action, _user(request), _folder, batch_id)


@router.post('/batch/{batch_id}/resume')
def batch_resume(request: Request, batch_id: str):
    return _cloud_call(batch.action, _user(request), _folder, batch_id, 'resume')


@router.post('/batch/{batch_id}/cancel')
def batch_cancel(request: Request, batch_id: str):
    return _cloud_call(batch.action, _user(request), _folder, batch_id, 'cancel')


@router.get('/{task_id}/cloud-confirmation', include_in_schema=False)
def cloud_confirmation(request: Request, task_id: str):
    user = _user(request)
    return _cloud_call(cloud.confirmation, _folder(user, task_id), user)


@router.post('/{task_id}/cloud-confirm')
def cloud_confirm(request: Request, task_id: str):
    user = _user(request)
    return _cloud_call(cloud.confirmation, _folder(user, task_id), user, request.headers)


@router.post('')
async def create(request: Request, file: UploadFile = File(...),
                 backend: Literal['api', 'comfyui', 'cloud_h3'] = Form(..., description='api 个人付费；comfyui 本机或外部工作流；cloud_h3 集群积分，仅在能力就绪时使用'),
                 mode: Literal['image', 'rhythm', 'lip'] | None = Form(None, description='集群必填：无声参考图、节奏、原声口型'),
                 seed: int = Form(42, ge=0, le=4294967295, description='集群种子'),
                 quote_only: bool = Form(False, description='集群仅授权上传询价，不发单；再用 cloud_confirm 确认'),
                 prompt: str = Form(..., description='主体动作、镜头运动与节奏。Tela 需调用方提供 H3 六段式提示词，图片作参考，不锁定首帧。'),
                 duration: float | None = Form(None, description='仅对口型可省略（按原声时长）。api 为 4–30 的整数秒；本地 Tela 为 1–14，外部工作流为 1–30'),
                 reference_audio: UploadFile | None = File(None, description='本地 Tela 配音或集群 rhythm/lip 音频，最多 30 MiB'),
                 ratio: str = Form('auto', description='auto＝按首帧图选最接近的比例；api 只支持 16:9/9:16/4:3/3:4/1:1/21:9，comfyui 任意如 5:4'),
                 resolution: str = Form('', description='集群按 options 指定宽x高，如 1664x936；其他 480p/720p/1080p'),
                 profile_id: str = Form('', description='comfyui 必填：ocv_agent_video_options 里的预设 profile_id')):
    user = _user(request)
    prompt, ratio, resolution = prompt.strip(), ratio.strip() or 'auto', resolution.strip()
    if backend == 'cloud_h3':
        if profile_id or ratio != 'auto':
            raise HTTPException(422, '集群请用 resolution 指定尺寸，不能套用本机预设或比例。')
        return await _cloud_input(request, user, file, reference_audio, mode, resolution, duration, prompt,
                                  seed, quote_only)
    if mode is not None or quote_only:
        raise HTTPException(422, '集群专属参数不可用于本地或个人 API。')
    if backend not in {'api', 'comfyui'}:  # exact values only, same rule as the MCP cost check
        raise HTTPException(422, 'backend 只能是 api、comfyui 或 cloud_h3')
    if reference_audio is not None:
        from .local_tela import RECIPES
        if backend != 'comfyui' or profile_id not in RECIPES:
            raise HTTPException(422, '独立对口型仅支持本地 Tela 4+2 或 6+3，不向其他渠道发送配音')
    elif duration is None:
        raise HTTPException(422, '未提供对口型配音，请填写视频时长 duration')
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
            if duration is not None and not 1 <= duration <= 30:
                raise ValueError('时长须在 1–30 秒之间')
            if parse_ratio(ratio) is None:
                raise ValueError('比例写法如 16:9、4:3、1:1，或用 auto')
            if not profile_id:
                raise ValueError('本机生成需要 profile_id；用 ocv_agent_video_options 查看可用预设')
            profile = video_profile(user, profile_id)
            if reference_audio is not None:
                if profile.get('runtime') != 'tela' or profile['id'] != profile_id:
                    raise ValueError('独立对口型仅支持本地 Tela')
                audio_data = await reference_audio.read(MAX_VOICE + 1)
                if not audio_data or len(audio_data) > MAX_VOICE:
                    raise ValueError('配音为空或超过 30 MB')
                seconds = await run_in_threadpool(_prepare_voice, folder, audio_data)
                if duration is not None and not abs(duration - seconds) <= 1 / 24:
                    raise ValueError(f'配音实际为 {seconds:.3f} 秒，与 duration 不符。请省略 duration 或先剪好配音')
                duration = seconds
                record['lipsync'] = True
            if profile.get("runtime") == "tela":
                from . import local_tela
                from .h3_prompt_agent import validate_standalone_h3
                from .comfyui_bridge import _video_dimensions
                profile_id = profile["id"]
                size = _video_dimensions({**profile, "resolution_preset": resolution}, ratio)
                local_tela.layout(*size, duration)
                record.update(prompt=validate_standalone_h3(prompt, duration, lipsync=reference_audio is not None),
                              prompt_format='h3_ref2va')
                from . import h3_terms
                h3_terms.require(user)
                local_tela.require_ready()
            if not _has_image_input(profile):
                raise ValueError('这个 ComfyUI 预设没有图片输入，不能用来图生视频；请换一个 takes_image=true 的预设')
            record.update(duration=float(duration), profile_id=profile_id,
                          runtime='tela' if profile.get('runtime') == 'tela' else 'external',
                          resolution=resolution or ('' if profile.get('runtime') == 'tela' else profile.get('resolution_preset') or '720p'))
            if record['resolution'] == 'custom':
                record['resolution'] = ''
        (folder / 'request.json').write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding='utf-8')
        initial = dict(task_id=task_id, backend=backend, ratio=ratio, duration=record['duration'],
                       resolution=record['resolution'], paid=backend == 'api', lipsync=bool(record.get('lipsync')),
                       created_at=time.time())
        if backend == 'comfyui':
            initial.update(runtime=record['runtime'], profile_id=record['profile_id'])
        if record.get('runtime') == 'tela':
            initial.update(phase='queued', progress='等待前面的单项 Tela 任务')
        position = _launch(folder, user, task_id, backend, initial=initial)
    except HTTPException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - nothing was submitted
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(422, str(exc)[:500]) from exc
    return {'task_id': task_id, 'status': 'queued', 'backend': backend, 'ratio': ratio,
            **position, 'message': '已接收；用 ocv_agent_video_status 查看进度与结果。'}


def _live_state(user: int, task_id: str) -> tuple[Path, dict]:
    folder = _folder(user, task_id)
    with _LOCK:
        state = _state(folder)
        key = (user, task_id)
        active = key in _ACTIVE
        if active and _ACTIVE[key].get('tela'):
            state.update(_position(key))
            if _ACTIVE[key].get('cancelled'):
                state.update(cancel_requested=True, progress='正在停止本地 Tela 任务')
    if not state:
        raise HTTPException(404, '视频任务不存在')
    if state.get('backend') == 'cloud_h3':
        return folder, cloud.snapshot(folder, state)
    if state.get('status') in {'queued', 'running'} and not active:
        # OCV restarted while waiting. Never resubmit here; say what can be done.
        if state.get('backend') == 'api':
            fields = _resume_fields(folder)
            state = {**state, 'status': 'interrupted', **fields,
                     'error': {'query': 'OCV 重启，等待中断；用 resume 继续查询原任务，不会重新付费提交',
                               'first_submit': 'OCV 重启时还没提交给服务商；继续就是首次付费生成，需要 start_generation=true'
                               }.get(fields['resume_kind'], 'OCV 重启时付费提交的结果不明；为避免重复扣费不会自动重提，请用户到服务商后台核对')}
        elif state.get('runtime') == 'tela':
            state.update(status='interrupted', phase='interrupted', progress='', resume_available=False,
                         error='OCV 已重启，这条本地 Tela 任务已中断，不会自动重做。请核对已有素材后决定是否重新生成。')
        else:
            state = {**state, 'status': 'interrupted', 'resume_available': bool(state.get('prompt_id')),
                     'error': 'OCV 重启，等待中断；用 resume 继续等本机原任务' if state.get('prompt_id')
                     else '本地任务已中断，未保存可查询的任务号；本机不计费，可直接重新提交'}
    if state.get('runtime') == 'tela' and isinstance(state.get('created_at'), (int, float)):
        end = time.time() if active else state.get('finished_at') or state.get('updated_at')
        if isinstance(end, (int, float)):
            state['elapsed_seconds'] = round(max(0, end - state['created_at']), 2)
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
    if state.get('backend') == 'cloud_h3':
        return _cloud_call(cloud.recover, folder, user, cancel=True)
    with _LOCK:
        task = _ACTIVE.get((user, task_id))
        if task is None:
            latest = _state(folder) if state.get('status') in {'queued', 'running'} else state
            return {**latest, 'message': '任务没有在运行，无需停止'}
        if task.get('tela') and not task.get('claimed'):
            _write(folder, status='cancelled', phase='cancelled', progress='', finished_at=time.time(),
                   error='已取消排队，未启动本地 Tela 生成')
            del _ACTIVE[(user, task_id)]
            return {'task_id': task_id, 'status': 'cancelled', 'message': '已从本地 Tela 等待队列移除，未启动生成'}
        task['cancelled'] = True
        if task.get('tela'):
            return {'task_id': task_id, 'status': 'cancelling', 'message': '正在停止本地 Tela 任务，请查询最终状态'}
    if state.get('backend') == 'comfyui':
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
    if state.get('backend') == 'cloud_h3':
        if data and data.start_generation:
            raise HTTPException(409, '集群 H3 继续只查原单，不允许发单。')
        return _cloud_call(cloud.recover, folder, user)
    if (user, task_id) in _ACTIVE:
        raise HTTPException(409, '该任务正在运行')
    if state.get('status') == 'completed':
        return {**state, 'message': '已完成，无需继续'}
    if state.get('runtime') == 'tela':
        raise HTTPException(409, '本地 Tela 没有可继续查询的远端任务，不会自动重做。请先核对已有素材。')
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


# Read-only inventory across the standalone tools. Use the same task IDs and
# download operations as the individual tools; never trust a recorded path.
_OUTPUTS = {
    'voice_design': ('preview.wav', 'ocv_agent_voice_design_audio'),
    'tts': ('audio.wav', 'ocv_agent_tts_audio'),
    'video': ('clip.mp4', 'ocv_agent_video_file'),
    'image': ('result.png', 'ocv_image_studio_file'),
}


def _asset_file(root: Path, path: Path) -> bool:
    """Reject links/junctions redirecting any part of a user's asset path."""
    try:
        return path.is_file() and path.resolve(strict=True) == root.resolve(strict=True) / path.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False


def _asset_input(kind, root, folder, state, include_text):
    if kind == 'voice_design':
        source = {'text': state.get('preview_text')}
        summary = {}
    elif kind == 'image':
        source = state
        summary = {k: source[k] for k in ('provider', 'method', 'rh_model', 'ratio', 'resolution',
                                          'transparent_background') if k in source}
        summary['reference_count'] = len(source['references']) if isinstance(source.get('references'), list) else 0
    else:
        source = _read(folder / 'request.json') if _asset_file(root, folder / 'request.json') else {}
        fields = ('engine', 'sentence_count', 'chunk_count', 'retake_of') if kind == 'tts' else (
            'backend', 'runtime', 'profile_id', 'ratio', 'resolution', 'duration', 'lipsync')
        summary = {k: state[k] for k in fields if k in state}
    text = source.get('text' if kind in ('tts', 'voice_design') else 'prompt')
    if isinstance(text, str):
        summary['characters'] = len(text)
        if include_text:
            summary['preview'] = text[:96]
    return summary


def _asset_output(kind, root, folder, state):
    if kind == 'voice_design' and not state.get('preview_available'):
        return None
    name, operation = _OUTPUTS[kind]
    path = folder / name
    if state.get('status') != 'completed' or not _asset_file(root, path):
        return None
    try:
        size = path.stat().st_size
    except OSError:  # Removed between listing and reading the metadata.
        return None
    if not size:
        return None
    result = state if kind == 'image' else state.get('result')
    if not isinstance(result, dict):
        return None
    keys = ('width', 'height', 'duration', 'has_audio', 'lipsync', 'voice_duration', 'sample_rate', 'duration_delta',
            'fps', 'frame_count', 'requested_duration')
    meta = {k: result[k] for k in keys if isinstance(result.get(k), (int, float))}
    if kind == 'video' and result.get('audio_source') in ('original', 'generated', 'none'):
        meta['audio_source'] = result['audio_source']
    trim = result.get('recommended_trim')
    if isinstance(trim, dict) and all(isinstance(trim.get(k), (int, float)) for k in ('start', 'end')):
        meta['recommended_trim'] = {k: trim[k] for k in ('start', 'end')}
    params = {'identity': folder.name, 'name': name} if kind == 'image' else {'task_id': folder.name}
    return {**meta, 'file': str(path), 'bytes': size,
            'download': {'operation': operation, 'arguments': {'path': params}}}


@router.get('/assets/list')
def assets(request: Request, kind: Literal['all', 'tts', 'image', 'video', 'voice_design'] = 'all',
           ids: str = '', offset: int = 0, limit: int = 20, include_text: bool = False):
    """List only this user's saved tasks. Explicit ID batches preserve the caller's order."""
    from . import agent_tools, agent_voice_design, image_studio
    user = _user(request)
    if not 1 <= limit <= 50 or offset < 0:
        raise HTTPException(422, 'limit 需在 1–50 之间，offset 不得为负')
    sources = {
        'tts': (agent_tools.WORK_ROOT, Path(str(user), 'tools', 'tts'), agent_tools._TASK_ID),
        'voice_design': (agent_tools.WORK_ROOT, Path(str(user), 'tools', 'voice_design'),
                         agent_voice_design._TASK_ID),
        'image': (image_studio.ROOT, Path(str(user)), re.compile(r'[a-f0-9]{32}')),
        'video': (WORK_ROOT, Path(str(user), 'tools', 'video'), _TASK_ID),
    }
    wanted = [i.strip() for i in ids.split(',')] if ids else []
    if len(wanted) > 50 or any(not any(p.fullmatch(i) for _, _, p in sources.values()) for i in wanted):
        raise HTTPException(422, 'ids 应为逗号分隔的单项任务编号，一次最多 50 个')
    wanted = list(dict.fromkeys(wanted))
    found = {}
    for media, (root, relative, pattern) in sources.items():
        if kind not in ('all', media):
            continue
        base = root / relative
        if not base.is_dir() or base.resolve() != root.resolve() / relative:
            continue
        # Only the task-level records, never synthesis work folders or provider responses.
        for task_id in wanted or (p.name for p in base.iterdir()):
            if not pattern.fullmatch(task_id):
                continue
            folder = base / task_id
            record = folder / ('record.json' if media == 'image' else 'state.json')
            if not _asset_file(root, record):
                continue
            if media == 'image':
                with image_studio.LOCK:
                    state = _read(record)
                    if state.get('status') in ('queued', 'running') and (user, task_id) not in image_studio.ACTIVE:
                        state['status'] = 'failed'  # Same restart behavior as Image Studio history.
            else:
                # Use only the local snapshot: browsing assets must never refresh a cloud review.
                lookup = {'tts': agent_tools._live_state, 'video': _live_state,
                          'voice_design': agent_voice_design.asset_state}[media]
                try:
                    _, state = lookup(user, task_id)
                except HTTPException as exc:
                    if exc.status_code == 404:
                        continue
                    raise
            if (state.get('id' if media == 'image' else 'task_id') != task_id
                    or not isinstance(state.get('created_at', 0), (int, float))):
                continue
            # Avoid retaining full sentence/chunk timelines while sorting long histories.
            if media == 'tts' and isinstance(state.get('result'), dict):
                state['result'] = {key: state['result'][key] for key in ('duration', 'sample_rate', 'duration_delta')
                                   if key in state['result']}
            found[task_id] = (media, root, folder, state)
    order = ([i for i in wanted if i in found] if wanted else
             sorted(found, key=lambda i: (found[i][-1].get('created_at', 0), i), reverse=True))
    items = []
    for task_id in order[offset:offset + limit]:
        media, root, folder, state = found[task_id]
        result = _asset_output(media, root, folder, state)
        extra = {}
        if media == 'video' and state.get('backend') == 'cloud_h3':
            extra.update({key: state[key] for key in ('mode', 'quote', 'billing', 'budget_shots',
                          'resume_kind', 'resume_available', 'remote_status', 'job_id',
                          'dispatched', 'batch_id') if key in state})
        if media == 'voice_design':
            extra = {k: state[k] for k in ('name', 'voice_ref', 'review_status') if k in state}
            extra['preview_available'] = result is not None
            extra['qwen_available'] = bool(state.get('qwen_available'))
            extra['drama3_reference_available'] = bool(result and state.get('drama3_reference_available'))
        items.append({'task_id': task_id, 'kind': media, 'status': state.get('status'),
                      'created_at': state.get('created_at'),
                      **extra,
                      **{k: state[k] for k in ('phase', 'queue_position', 'queue_ahead', 'elapsed_seconds',
                                               'heartbeat_at', 'last_progress_at', 'cancel_requested')
                         if media == 'video' and k in state},
                      'input': _asset_input(media, root, folder, state, include_text),
                      'result': result})
    return {'items': items, 'total': len(found), 'offset': offset, 'limit': limit,
            'missing_ids': [i for i in wanted if i not in found]}
