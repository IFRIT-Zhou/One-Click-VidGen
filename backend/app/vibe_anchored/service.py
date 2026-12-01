"""锚定原图动效 (anchored-original animation) for one saved shot.

The storyboard picture itself is the animation: it is built quickly from its own pixels, the
camera follows the narration, charts grow, and the last frame is the storyboard exactly.

Two explicitly chosen modes:
  full   — one language call on the project's language route (element/cue binding) and one
           image request on the project's image route (clean background). No Vibe API key.
  camera — no model or image calls: the picture stays as it is; a slow steady push-in and light ambience only.

Results go into the regular Vibe preview store, so the existing adopt / undo flow applies.
Nothing here edits the project record.
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import vibe_preview as previews, video_studio as studio
from ..auth import require_user
from ..image_layer_packs import owned_project
from ..vibe_files import publish

router = APIRouter(prefix='/api/video-studio')
ENGINE = 'anchored'
_lock = threading.RLock()
_active: dict = {}             # (project, shot) -> (job_id, stop event)
_render_lock = threading.Lock()  # local analysis + rendering: one at a time (CPU heavy)
_terminal = {'completed', 'failed', 'stopped'}
MAX_ACTIVE = 2


class AnchoredRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['full', 'camera'] = 'full'
    camera: Literal['still', 'push', 'follow'] | None = None  # None: still for full, push for camera-only
    image_route_key: str | None = Field(default=None, max_length=200)
    confirm_cost: bool = False


def _root(project):
    p = previews._safe(project, project / 'assets' / 'vibe_anchored')
    p.mkdir(parents=True, exist_ok=True)
    return p


def _pointer(project, sid):
    return _root(project) / ('latest-' + previews._hash(sid)[:32] + '.json')


def _write(path, obj):
    tmp = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    try:
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
        publish(tmp, path, replace=True)
    finally:
        tmp.unlink(missing_ok=True)


def _job(project, job_id):
    if not re.fullmatch('[a-f0-9]{32}', job_id or ''):
        raise HTTPException(404, '锚定动效任务不存在')
    return previews._safe(project, _root(project) / job_id / 'task.json', file=True)


def _read_job(project, job_id):
    return previews._read_json(_job(project, job_id), 1024 * 1024)


def _update(path, **values):
    with _lock:
        task = previews._read_json(path, 1024 * 1024)
        task.update(values, updated_at=time.time())
        _write(path, task)
        return task


def _record(project):
    with studio.LOCK:
        return previews._read_json(previews._safe(project, project / 'record.json', file=True), 32 * 1024 ** 2)


def _shot(record, sid):
    shot = next((s for s in record.get('shots', []) if s.get('id') == sid), None)
    if shot is None:
        raise HTTPException(404, '分镜不存在')
    return shot


def _language_label(parameters):
    from ..language_routing import uses_cloud_language
    if uses_cloud_language(parameters):
        return '账号号池语言模型'
    try:
        from ..gemini_client import language_model
        return '本项目语言模型 · ' + language_model()
    except Exception:  # noqa: BLE001 - label only
        return '本项目语言模型'


def _image_route(project, user):
    from ..vibe_image_route import resolve
    try:
        return resolve(project, user)
    except (ValueError, RuntimeError, IndexError, KeyError, OSError) as exc:
        raise HTTPException(409, str(exc)) from None
    except HTTPException as exc:
        raise HTTPException(409, str(exc.detail)) from None


def _busy(project, sid):
    from .. import vibe_cloud
    with vibe_cloud._lock:
        if (str(project), sid) in vibe_cloud._active:
            return '本镜云端动效正在运行，请等待或停止后再试'
    with _lock:
        if (str(project), sid) in _active:
            return '本镜锚定动效正在制作，请等待或停止后再试'
        if len(_active) >= MAX_ACTIVE:
            return '已有两个锚定动效任务在制作，请稍后再试'
    return None


# ---------------------------------------------------------------- worker

def _collect(project, sid, folder):
    """Snapshot this shot (picture, cues, narration slice) into the job folder."""
    stamp, im_hash, a_hash, audio, start, end, _ = previews._snapshot(project, sid)
    record = _record(project)
    shot = _shot(record, sid)
    image = previews._safe(project, studio._storyboard_image_path(project, shot), file=True)
    case = folder / 'case'
    (case / 'work').mkdir(parents=True)
    source = 'source' + image.suffix.lower()
    shutil.copyfile(image, case / source)
    if previews._stream_hash(case / source, 64 * 1024 ** 2) != im_hash:
        raise RuntimeError('核心分镜图在读取时发生变化，请重试')
    digest, seek = previews._audio(audio, start, end, folder / 'narration.wav')
    if digest != a_hash:
        raise RuntimeError('配音在读取时发生变化，请重试')
    cues = []
    for i, x in enumerate(shot.get('source_subtitles') or []):
        a, b = max(0.0, float(x['start']) - start), min(end, float(x['end'])) - start
        if b > a:
            cues.append({'cue': f'c{i + 1}', 'start': round(a, 3), 'end': round(b, 3), 'text': x.get('text', '')})
    if not cues:
        raise RuntimeError('本镜没有可用字幕，无法按旁白安排画面')
    (case / 'shot.json').write_text(json.dumps({
        'tag': sid, 'project': project.name, 'shot_id': sid, 'duration': round(end - start, 3), 'cues': cues,
        'source': source, 'audio': str((folder / 'narration.wav').resolve()), 'audio_start': seek,
    }, ensure_ascii=False, indent=1), encoding='utf-8')
    return case, stamp, im_hash, record.get('creation_parameters') or {}


def _worker(project, sid, job_id, user, mode, image_config, image_route, event, camera=None):
    path = _job(project, job_id)
    folder = path.parent
    started = time.monotonic()

    def check():
        if event.is_set():
            raise InterruptedError('已停止' + ('；已提交的图片请求可能仍会计费，结果会留在图片工作室' if mode == 'full' else ''))

    def locked(fn, *args, **kwargs):
        while not _render_lock.acquire(timeout=0.25):
            check()
        try:
            return fn(*args, **kwargs)
        finally:
            _render_lock.release()

    try:
        from . import analyze as analyzer, director, plan as planner, render as renderer
        _update(path, status='running', stage='collect', progress=0.02, message='读取本镜画面、字幕与配音')
        case, stamp, im_hash, parameters = _collect(project, sid, folder)
        check()
        _update(path, stage='analyze', progress=0.08, message='本机识别画面里的文字、人物与图表（不调用模型）')
        rep = locked(analyzer.analyze, case)
        shot = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
        usage = {'language_calls': 0, 'image_requests': 0, 'image_task_ids': []}
        work = case / 'work'
        if mode == 'full':
            check()
            _update(path, stage='director', progress=0.2, message='语言模型判断每段旁白对应的画面元素（1 次调用）')
            director.call(case, user, parameters)
            usage['language_calls'] = 1
            _update(path, usage=usage)
            labels = director.apply(case)
            check()
            _update(path, stage='background', progress=0.3,
                    message='等待背景提取：' + (image_route or {}).get('label', '本项目图像模型') + '（1 次出图）')

            def submitted(identity):
                usage.update(image_requests=1, image_task_ids=[identity])
                _update(path, usage=usage)
            from .background import extract
            extract(case, user, image_config, image_route, cancel_check=event.is_set, on_submitted=submitted)
            plan_path, chart_path = work / 'plan_lang.json', work / 'charts_lang.json'
            plan = json.loads(plan_path.read_text(encoding='utf-8'))
            plan['camera'] = camera or 'still'
            plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
            summary = {'charts': [c['kind'] for c in labels], 'camera': plan['camera']}
        else:
            plan = dict(planner.default_plan(rep['elements'], shot['cues'], shot['duration']),
                        camera_only=True, camera=camera or 'push', source='camera-only')
            plan_path, chart_path = work / 'plan_camera.json', None
            plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
            summary = {'charts': [], 'camera': plan['camera']}
        check()
        _update(path, stage='render', progress=0.45, message='本机逐帧渲染动效')
        last = [0.0]

        def progress(fraction):
            now = time.monotonic()
            if now - last[0] > 1.5:
                last[0] = now
                _update(path, progress=round(0.45 + 0.5 * fraction, 3), message=f'本机逐帧渲染动效 {int(fraction * 100)}%')
            return event.is_set()
        report = locked(renderer.render, case, plan_path, chart_path, 'anchored', progress)
        check()
        if previews._snapshot(project, sid)[0] != stamp:
            raise RuntimeError('制作期间本镜画面、配音或字幕已变；未发布过期预览')
        out = folder / 'out'
        out.mkdir()
        shutil.copyfile(work / 'anchored_preview.mp4', out / 'preview.mp4')
        shutil.copyfile(work / 'anchored_silent.mp4', out / 'silent.mp4')
        shutil.copyfile(work / 'anchored_strip.jpg', out / 'proof.jpg')
        for name in ('preview.mp4', 'silent.mp4', 'proof.jpg'):
            if (out / name).stat().st_size == 0:
                raise RuntimeError('编码器未生成完整预览，未发布')
        preview_id = uuid.uuid4().hex
        base = f'/api/video-studio/{project.name}/vibe-previews/{preview_id}/'
        metrics = {k: report.get(k) for k in ('width', 'height', 'fps', 'duration', 'frames', 'layers',
                                              'last_frame_max_diff', 'dropped', 'total_seconds')}
        receipt = {'identity': project.name, 'shot_id': sid, 'preview_id': preview_id, 'source_sha256': im_hash,
                   'input_stamp': stamp, 'engine': ENGINE, 'anchored_mode': mode, 'renderer': renderer.RENDERER,
                   'metrics': metrics, 'preview_url': base + 'preview', 'silent_url': base + 'silent',
                   'proof_url': base + 'proof', 'cached': False, 'may_charge': mode == 'full',
                   'usage': usage, 'summary': summary, 'anchored_task_id': job_id}
        _write(out / 'receipt.json', receipt)
        store = previews._store(project)
        store.mkdir(parents=True, exist_ok=True)
        with _lock:
            check()
            publish(out, store / preview_id)
            previews._publish_pointer(project, sid, preview_id)
            _update(path, status='completed', stage='completed', progress=1.0, preview=receipt,
                    seconds=round(time.monotonic() - started, 1),
                    message='锚定动效预览已就绪；尚未采用到正式镜头')
    except InterruptedError as exc:
        _update(path, status='stopped', stage='stopped', message=str(exc))
    except HTTPException as exc:
        _update(path, status='stopped' if event.is_set() else 'failed', message=str(exc.detail)[:1200])
    except Exception as exc:  # noqa: BLE001 - reported to the task, never to the formal shot
        (folder / 'error.txt').write_text(traceback.format_exc(), encoding='utf-8')
        if event.is_set():
            _update(path, status='stopped', message='已停止')
        else:
            text = str(getattr(exc, 'detail', exc))[:600] or type(exc).__name__
            hint = '' if mode == 'camera' else '；可改用「仅镜头」（不调用模型）'
            _update(path, status='failed', message=f'锚定动效制作失败：{text}{hint}。未修改正式镜头')
    finally:
        with _lock:
            _active.pop((str(project), sid), None)


# ---------------------------------------------------------------- endpoints

@router.get('/{identity}/shots/{shot_id}/vibe-anchored-info')
def info(identity: str, shot_id: str, request: Request):
    """Read-only: which routes the full mode would use. Never calls a model."""
    project = owned_project(request, identity)
    user = int(require_user(request)['id'])
    record = _record(project)
    _shot(record, shot_id)
    parameters = record.get('creation_parameters') or {}
    route, error = None, ''
    try:
        _, route = _image_route(project, user)
    except HTTPException as exc:
        error = str(exc.detail)
    return {'language_label': _language_label(parameters), 'image_route': route, 'image_route_error': error}


@router.post('/{identity}/shots/{shot_id}/vibe-anchored-jobs', status_code=202)
def start(identity: str, shot_id: str, data: AnchoredRequest, request: Request):
    project = owned_project(request, identity)
    user = int(require_user(request)['id'])
    previews._snapshot(project, shot_id)  # validate picture, narration and subtitles before any cost
    shot = _shot(_record(project), shot_id)
    if shot.get('image_status') != 'completed' or not shot.get('image'):
        raise HTTPException(409, '请先完成本镜核心分镜图，再制作动效')
    image_config = image_route = None
    if data.mode == 'full':
        if not data.confirm_cost:
            raise HTTPException(409, '完整动效会调用 1 次语言模型和 1 次图像模型，请确认后开始')
        image_config, image_route = _image_route(project, user)
        if data.image_route_key and data.image_route_key != image_route['key']:
            raise HTTPException(409, '本项目图像模型已改变，请重新确认后开始；未提交生成')
    reason = _busy(project, shot_id)
    if reason:
        raise HTTPException(409 if '本镜' in reason else 429, reason)
    with _lock:
        if _busy(project, shot_id):
            raise HTTPException(409, '本镜已有动效任务在运行')
        job_id = uuid.uuid4().hex
        folder = _root(project) / job_id
        folder.mkdir()
        task = {'task_id': job_id, 'shot_id': shot_id, 'engine': ENGINE, 'mode': data.mode,
                'status': 'queued', 'stage': 'queued', 'progress': 0.0, 'created_at': time.time(),
                'image_route': image_route, 'usage': {'language_calls': 0, 'image_requests': 0, 'image_task_ids': []},
                'message': '已排入锚定原图动效' + ('（完整动效）' if data.mode == 'full' else '（仅镜头，不调用模型）')}
        _write(folder / 'task.json', task)
        _write(_pointer(project, shot_id), {'task_id': job_id})
        event = threading.Event()
        _active[(str(project), shot_id)] = (job_id, event)
        threading.Thread(target=_worker, args=(project, shot_id, job_id, user, data.mode, image_config, image_route, event, data.camera),
                         daemon=True, name=f'vibe-anchored-{shot_id}').start()
    return task


@router.get('/{identity}/shots/{shot_id}/vibe-anchored-job/latest')
def latest(identity: str, shot_id: str, request: Request):
    project = owned_project(request, identity)
    p = _pointer(project, shot_id)
    if not p.is_file():
        return {'available': False}
    job_id = previews._read_json(p, 4096).get('task_id', '')
    task = _read_job(project, job_id)
    if task.get('shot_id') != shot_id:
        raise HTTPException(409, '任务与当前镜头不一致')
    with _lock:
        running = (str(project), shot_id) in _active
        if task['status'] not in _terminal and not running:
            task = _update(_job(project, job_id), status='stopped', message='应用已重启；未自动重做，可重新开始')
    return {**task, 'available': True, 'running': running}


@router.post('/{identity}/shots/{shot_id}/vibe-anchored-jobs/{task_id}/stop')
def stop(identity: str, shot_id: str, task_id: str, request: Request):
    project = owned_project(request, identity)
    _job(project, task_id)
    with _lock:
        entry = _active.get((str(project), shot_id))
        if not entry or entry[0] != task_id:
            return {'stopped': False, 'message': '该任务已不在运行'}
        entry[1].set()
    return {'stopped': True, 'message': '正在停止…'}
