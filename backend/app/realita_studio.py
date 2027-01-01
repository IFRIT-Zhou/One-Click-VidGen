"""Local digital human studio. Only the server chooses the model, engine, and GPU guards."""
from __future__ import annotations

from contextlib import contextmanager
import re
import secrets
import threading
import uuid
from argparse import Namespace
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from . import editor, h3_terms, managed_comfyui, realita_c, realita_inputs, realita_media, realita_node
from . import realita_lab as lab
from . import realita_diagnostics as diagnostics
from .realita_outputs import Library
from .auth import require_user

router = APIRouter(prefix='/api/realita')
OUTPUT_DIR = lab.ROOT / 'workspace/.realita'
_LOCK = threading.RLock()
_ACTIVE = {}
_RECENT = {}


class Inputs(BaseModel):
    model_config = ConfigDict(extra='forbid')
    image_id: str = Field(pattern=r'^[a-f0-9]{10}_[a-zA-Z0-9_.-]{1,80}\.[a-z0-9]{2,5}$')
    audio_id: str = Field(pattern=r'^[a-f0-9]{10}_[a-zA-Z0-9_.-]{1,80}\.[a-z0-9]{2,5}$')
    confirm_rights: StrictBool
    size_id: str = realita_media.DEFAULT_CANVAS.id
    start_ms: int = Field(default=0, strict=True, ge=0, lt=realita_media.C_MAX_SOURCE_SECONDS * 1000)
    duration_ms: int | None = Field(default=None, strict=True, ge=1, le=realita_media.C_MAX_SECONDS * 1000)
    auto_split: StrictBool = True

    @field_validator('size_id')
    @classmethod
    def check_size(cls, value: str) -> str:
        return realita_media.canvas(value).id


class Trial(Inputs):
    exclusive_gpu: StrictBool
    prompt: str = Field(default='', max_length=500, pattern=r'^[^\x00]*$')
    # Legacy clients only supplied motion instructions. The new UI explicitly
    # sends the visible framing prompt, including an intentional empty string.
    system_prompt: str = Field(default=realita_c.PROMPT_PRESETS['follow'], max_length=1200, pattern=r'^[^\x00]*$')
    seed_locked: StrictBool = True
    seed: int = Field(default=realita_c.DEFAULT_SEED, strict=True, ge=1, le=realita_c.MAX_SEED)


def _user(request: Request) -> int:
    if request.client and request.client.host not in {'127.0.0.1', '::1', 'testclient'}:
        raise HTTPException(403, '数字人工作室仅允许在本机使用。')
    return int(require_user(request)['id'])


router.include_router(realita_inputs.make_router(_user))


def _ready() -> str:
    try:
        return realita_c.readiness()
    except (OSError, ValueError, KeyError):
        return '请检查数字人引擎与本地 Tela 组件。'


def _args(user: int, data: Inputs, output: Path | None = None) -> Namespace:
    if not data.confirm_rights:
        raise HTTPException(422, '请先确认有权使用这张图片和原声。')
    if not data.auto_split:
        limit = realita_c.continuous_limit_ms(single_pass=realita_media.canvas(data.size_id).single_pass)
        if (data.duration_ms or 0) > limit:
            raise HTTPException(422, f'不分段最多 {limit / 1000:g} 秒，请缩短选段或开启自动分段。')
    image = realita_inputs.resolve(user, data.image_id, 'image')
    audio = realita_inputs.resolve(user, data.audio_id, 'audio')
    args = Namespace(action='run' if output else 'prepare', image=image, audio=audio,
                     output=output, confirm_rights=data.confirm_rights, size_id=data.size_id,
                     start_ms=data.start_ms, duration_ms=data.duration_ms, auto_split=data.auto_split,
                     exclusive_gpu=isinstance(data, Trial) and data.exclusive_gpu,
                     prompt=data.prompt if isinstance(data, Trial) else '')
    if isinstance(data, Trial):
        args.system_prompt = data.system_prompt
        # Resolve once per job, never per window. Tela treats zero as a new random seed.
        args.seed = data.seed if data.seed_locked else 1 + secrets.randbelow(realita_c.MAX_SEED)
    return args


@router.post('/preflight')
def preflight(data: Inputs, user: int = Depends(_user)):
    args = _args(user, data)
    try:
        info = realita_c.run_checked(args)
    except ValueError as error:
        detail = str(error)
        if type(error) is ValueError and detail.startswith(('请', '角色', '原声', '图片', '音频')):
            raise HTTPException(422, detail) from None
        raise HTTPException(422, '请检查数字人组件和输入素材。') from None
    except Exception:
        raise HTTPException(422, '预检失败，请检查本机媒体工具。') from None
    realita_inputs.remember(user, data.image_id, data.audio_id)
    return {k: info[k] for k in ('width', 'height', 'duration', 'target_frames')} | {
        k: info[k] for k in ('native_width', 'native_height') if k in info
    } | {
        'size_id': data.size_id,
        **({'auto_split': data.auto_split} if 'auto_split' in data.model_fields_set else {}),
        'can_generate': 0 < info['duration'] <= realita_media.C_MAX_SECONDS,
        **({'start_ms': data.start_ms, 'duration_ms': data.duration_ms, 'part_count': info['part_count']}
           if {'start_ms', 'duration_ms'} & data.model_fields_set else {}),
    }


def busy() -> bool:
    with _LOCK:
        return bool(_ACTIVE)


def _check_key(key: str):
    if not re.fullmatch('[a-f0-9]{32}', key):
        raise HTTPException(404, '没有这个数字人任务。')


def _find(user: int, key: str) -> dict:
    _check_key(key)
    entry = _RECENT.get(user, {}).get(key)
    if entry:
        return entry[0].copy()
    restored = Library(OUTPUT_DIR, user).restored_job(key)
    if restored:
        return restored
    raise HTTPException(404, '没有这个数字人任务。')


@router.get('/status')
def status(user: int = Depends(_user)):
    reason = _ready()
    gpu = realita_node.preflight(user)
    hd_limit = realita_c.continuous_limit_ms()
    with _LOCK:
        records = _RECENT.get(user, {})
        library = Library(OUTPUT_DIR, user)
        jobs = library.history(records)
        return dict(profile='c', ready=not reason, reason=reason, gpu=gpu, jobs=jobs, busy=busy(),
                    can_delete=True, output_dir=library.relative(library.output),
                    max_duration_ms=realita_media.C_MAX_SECONDS * 1000,
                    max_continuous_ms=hd_limit, max_single_continuous_ms=realita_c.LONG_MAX_MS,
                    experimental_after_ms=realita_c.CONTINUOUS_MAX_MS, input_library=True,
                    max_audio_mib=min(realita_media.C_AUDIO_MIB, editor.editor_upload_limit('audio') // 1024**2),
                    prompt_presets=realita_c.PROMPT_PRESETS, default_seed=realita_c.DEFAULT_SEED,
                    max_seed=realita_c.MAX_SEED,
                    custom_output=True, sizes=[item.public() for item in realita_media.CANVASES.values()],
                    single_sizes=[item.public() for item in realita_media.SINGLE_CANVASES.values()],
                    default_size_id=realita_media.DEFAULT_CANVAS.id)


def _desktop_idle():
    from . import pipeline, video_studio
    if video_studio.ACTIVE or editor.edit_store.active_job_summary() or any(
            task.get('status') != 'waiting_confirmation' or task.get('step') != 'await_audio_review'
            for task in pipeline.store.active_job_summary()):
        raise ValueError('本机有其他活动任务，已停止数字人生成。')


@contextmanager
def _reserve(cancelled):
    # Cross-tool exclusion, including local Drama 3 (which uses its own FIFO).
    from . import agent_tools
    with managed_comfyui.standalone_gpu_lease(cancelled=cancelled, timeout=3):
        token = (-1, 'realita')
        with agent_tools._LOCAL_GPU:
            if agent_tools._GPU_QUEUE:
                raise ValueError('本机配音正在占用显卡，请稍后再试。')
            agent_tools._GPU_QUEUE.append(token)
        try:
            yield
        finally:
            with agent_tools._LOCAL_GPU:
                agent_tools._GPU_QUEUE.remove(token)
                agent_tools._LOCAL_GPU.notify_all()


def _execute(record: dict, args: Namespace, cancel: threading.Event, target: Path, user: int, journal):
    def stage(text: str, progress: int = 0):
        with _LOCK:
            if not cancel.is_set():
                record.update(stage=text, progress=progress, last_stage=text)
                journal.update(event=(text, progress))

    def collect(**fields):
        with _LOCK:
            for key in ('part_count', 'part_index'):
                if key in fields:
                    record[key] = fields[key]
            journal.update(metrics=fields)

    def lease():
        h3_terms.require(user)
        return _reserve(cancel.is_set)

    result = None
    reason = 'unexpected'
    error = '本机数字人生成失败，请检查模型、显卡和输入素材。'
    try:
        stage('检查素材与原声', 1)
        environment = diagnostics.snapshot()
        with _LOCK:
            journal.update(environment=environment)
        info = realita_c.run_checked(
            args, cancelled=cancel.is_set, on_stage=stage, gpu_lease=lease, check_desktop=_desktop_idle,
            on_diagnostic=collect,
            node_lease=lambda render_seconds: realita_node.lease(user, record['id'], cancel.is_set,
                                                                 render_seconds=render_seconds))
        if info.get('generated') is True and args.output.is_file() and not args.output.is_symlink():
            result = dict(duration=info['duration'], progress=100)
    except realita_c.RenderTimeout as exc:
        reason = str(exc) if str(exc) in diagnostics.RENDER_TIMEOUTS else 'render_limit'
        error = diagnostics.RENDER_TIMEOUTS[reason]
    except TimeoutError:
        reason = 'elapsed'
        error = '本机显卡正忙或生成超时，请稍后再试。'
    except realita_node.NodeError as exc:
        reason = 'node'
        error = str(exc)
    except HTTPException:
        reason = 'terms'
        error = '使用条件已变化，请重新核对 H3 许可。'
    except ValueError as exc:
        reason = 'engine' if journal.data['engine'].get('engine_exit_code') else 'invalid'
        if type(exc) is ValueError and str(exc).startswith((
                '检测到 WSL', '无法保证 WSL', '无法确认单卡', '原声', '本机有其他活动任务',
                '本机配音', '本地数字人引擎', '数字人', '本地 Tela', '未找到匹配', '请检查角色图')):
            error = str(exc)
    except Exception:
        pass  # Do not expose paths, engine output or request details to clients.
    finally:
        with _LOCK:
            library = Library(OUTPUT_DIR, user)
            try:
                if cancel.is_set():
                    record.update(status='canceled', stage='已取消')
                elif result:
                    # Cancel and publish share the same lock. A late result must not
                    # be rediscovered as a completed clip after a process restart.
                    if not library.check_stage(args.output):
                        raise OSError('invalid staging file')
                    lab.media._publish(args.output, target)
                    record.update(status='completed', stage='已完成', output_path=library.relative(target), **result)
                else:
                    record.update(status='failed', stage='生成失败', error=error)
            except OSError:
                reason = 'publish'
                record.update(status='failed', stage='保存失败', error='请检查数字人输出目录。')
            finally:
                _ACTIVE.pop(record['id'], None)
                journal.update(result=(record['status'], reason if record['status'] == 'failed' else ''))
                record['diagnostics_persisted'] = journal.persisted
                try:
                    if library.check_stage(args.output, cleanup=True):
                        args.output.unlink(missing_ok=True)
                except OSError:
                    pass  # An orphaned staging file is never offered as a clip.


@router.post('/jobs')
def submit(data: Trial, user: int = Depends(_user)):
    if not data.confirm_rights or not data.exclusive_gpu:
        raise HTTPException(422, '请确认素材授权和显卡独占窗口。')
    try:
        realita_c.compose_prompt(data.system_prompt, data.prompt)
    except ValueError:
        raise HTTPException(422, '请填写系统提示词或动作与表情。') from None
    if busy():
        raise HTTPException(409, '已有数字人任务在运行。')
    h3_terms.require(user)
    reason = _ready()
    if reason:
        raise HTTPException(409, reason)
    gpu = realita_node.preflight(user)
    if not gpu['available']:
        raise HTTPException(409, gpu['reason'])
    key = uuid.uuid4().hex
    library = Library(OUTPUT_DIR, user)
    # Stage beside the published file so the final move cannot cross volumes.
    target = library.output / f'{key}.mp4'
    args = _args(user, data, target.with_suffix('.pending.mp4'))
    size = realita_media.canvas(data.size_id)
    journal = diagnostics.Journal(library.home, key, size.id, seed=args.seed, seed_locked=data.seed_locked)
    record = dict(id=key, status='running', stage='准备生成',
                  seed=args.seed, seed_locked=data.seed_locked,
                  start_ms=data.start_ms,
                  diagnostics_available=True, created_at=journal.data['created_at'],
                  native_width=size.native_width, native_height=size.native_height,
                  size_id=size.id, width=size.width, height=size.height)
    cancel = threading.Event()
    worker = threading.Thread(target=_execute, args=(record, args, cancel, target, user, journal),
                              name='realita-local', daemon=False)
    with _LOCK:
        if busy():
            raise HTTPException(409, '已有数字人任务在运行。')
        cache = _RECENT.setdefault(user, {})
        _ACTIVE[key] = cancel
        cache[key] = record, journal
        try:
            library.prepare()
            worker.start()
        except (RuntimeError, OSError):
            del cache[key], _ACTIVE[key]
            raise HTTPException(503, '无法启动本机数字人任务。') from None
        if len(cache) > diagnostics.LIMIT:
            del cache[next(iter(cache))]
        return record.copy()


@router.get('/jobs/{key}')
def job(key: str, user: int = Depends(_user)):
    with _LOCK:
        return _find(user, key)


def _report(user, key):
    _check_key(key)
    with _LOCK:
        entry = _RECENT.get(user, {}).get(key)
        data = entry[1].report() if entry else Library(OUTPUT_DIR, user).restore(key)
    if data is None:
        raise HTTPException(404, '该任务没有可用的数字人诊断记录。')
    return data


@router.get('/jobs/{key}/logs')
def logs(key: str, user: int = Depends(_user)):
    data = _report(user, key)
    return JSONResponse({'lines': diagnostics.lines(data)}, headers={'Cache-Control': 'no-store'})


@router.get('/jobs/{key}/diagnostics')
def diagnostic_package(key: str, user: int = Depends(_user)):
    data = _report(user, key)
    if data['status'] == 'running':
        raise HTTPException(409, '请等待任务结束后导出完整诊断包。')
    return Response(diagnostics.package(data), media_type='application/zip', headers={
        'Cache-Control': 'no-store', 'Content-Disposition': f'attachment; filename="OCV-Realita-{key}.zip"'})


@router.post('/jobs/{key}/cancel')
def stop(key: str, user: int = Depends(_user)):
    with _LOCK:
        if _find(user, key)['status'] == 'running':
            _ACTIVE[key].set()
            _RECENT[user][key][0].update(status='canceling', stage='正在取消')
        return _find(user, key)


class DeleteJob(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirm: StrictBool


@router.delete('/jobs/{key}')
def delete_job(key: str, data: DeleteJob, user: int = Depends(_user)):
    if not data.confirm:
        raise HTTPException(422, '请先确认删除该任务的记录、日志和成片。')
    with _LOCK:
        record = _find(user, key)
        if key in _ACTIVE or record['status'] not in ('failed', 'canceled', 'completed'):
            raise HTTPException(409, '任务尚未结束，请等待结束后再删除。')
        try:
            Library(OUTPUT_DIR, user).remove(key)
        except OSError:
            raise HTTPException(409, '无法删除全部任务文件。请关闭正在使用成片的程序，并检查文件路径或读写权限。') from None
        _RECENT.get(user, {}).pop(key, None)
        return {'deleted': True, 'id': key}


@router.get('/jobs/{key}/clip')
def clip(key: str, user: int = Depends(_user)):
    with _LOCK:
        record = _find(user, key)
        path = Library(OUTPUT_DIR, user).clip(key)
        if record['status'] != 'completed' or path is None:
            raise HTTPException(404, '还没有可供下载的成片。')
        return FileResponse(path, media_type='video/mp4', headers={'Cache-Control': 'private, no-store'})
