"""Standalone, owner-scoped Qwen Voice Design. One immutable candidate per confirmed plan."""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import agent_tools, qwen_voice_design as provider

router = APIRouter(prefix='/api/agent/tools/voice-design')
_TASK_ID = re.compile(r'vd_[0-9a-f]{16}')
_lock = threading.RLock()
_active = set()
_unknown = '创建结果未确认，可能已占名额。只查原任务；无法确认请核对百炼，不自动重建。'
_account_error = '无法确认原百炼账号、业务空间或地域。请恢复创建时的配音设置和 Key，不会改用其他音色。'


class Design(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    voice_prompt: str = Field(min_length=1, max_length=500)
    preview_text: str = Field(min_length=15, max_length=200)
    language: Literal['zh', 'en'] = 'zh'


class Rename(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)


def _folder(user, task_id):
    if not _TASK_ID.fullmatch(task_id):
        raise HTTPException(404, '找不到本人的设计音色')
    path = agent_tools.WORK_ROOT.resolve() / str(int(user)) / 'tools' / 'voice_design' / task_id
    if path.resolve() != path:
        raise HTTPException(404, '设计音色目录无效')
    return path


def _regular(path):
    return path.is_file() and path.resolve() == path and path.stat().st_nlink == 1


def _read(folder):
    path = folder / 'state.json'
    try:
        if _regular(path):
            state = json.loads(path.read_text(encoding='utf-8'))
            if (isinstance(state, dict) and state.get('task_id') == folder.name
                    and str(state.get('owner')) == folder.parents[2].name):
                return state
    except (OSError, ValueError):
        pass
    raise HTTPException(404, '找不到本人的音色记录；若创建结果不明先核对百炼，不要重复提交')


def _save(folder, state):
    tmp = folder / (secrets.token_hex(12) + '.tmp')
    with tmp.open('x', encoding='utf-8') as stream:
        json.dump(state, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(folder / 'state.json')


def _tag(conn, *parts):
    data = json.dumps(parts, ensure_ascii=False).encode()
    return hmac.digest(conn.scope.encode(), data, 'sha256').hex()


def _signature(conn, state):
    return _tag(conn, 'candidate', *(state.get(k) for k in (
        'owner', 'task_id', 'voice_id', 'target_model', 'review_status', 'preview_text', 'sha256')))


def _bound(state):
    try:
        conn = provider.connection()
    except provider.VoiceDesignError:
        return None
    return conn if state.get('signature') == _signature(conn, state) else None


def _preview(folder, state):
    path = folder / 'preview.wav'
    try:
        if (state.get('sha256') and _regular(path) and path.stat().st_size == state.get('size')
                and hashlib.sha256(path.read_bytes()).hexdigest() == state['sha256']):
            return path
    except OSError:
        pass
    return None


@router.get('/options')
def options(request: Request):
    agent_tools._user(request)
    try:
        conn = provider.connection()
        reason = ''
    except provider.VoiceDesignError as exc:
        conn, reason = None, str(exc)
    return {
        'configured': bool(conn), 'reason': reason, 'region': '北京',
        'target_model': provider.TARGET_MODEL, 'languages': ['zh', 'en'],
        'limits': {'name': [1, 80], 'voice_prompt': [1, 500], 'preview_text': [15, 200]},
        'privacy': '仅向百炼发送声音描述、试音词和必要接口参数。名称仅本地保存；不需要上传照片或录音。',
        'cost': '创建免费，占一个自定义音色名额，含原始试听。换词用 Qwen 按输入和输出 Token 另计；Drama 3 本地复配须另获授权。',
        'example': {'operation': 'ocv_agent_voice_design_create', 'arguments': {'body': {
            'name': '讲解员 A', 'voice_prompt': '温暖清晰的成年女声，普通话自然，音色明亮而不尖锐。',
            'preview_text': '天色渐渐亮了，我们沿着河岸慢慢走，听见了清脆的鸟鸣。'}}},
    }


def _validate(body):
    try:
        provider.validate_text(body.voice_prompt, body.preview_text)
        return provider.connection()
    except provider.VoiceDesignError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post('/preflight', include_in_schema=False)
def preflight(request: Request, body: Design):
    user = agent_tools._user(request)
    return {'binding': _tag(_validate(body), 'prepare', user, body.model_dump())}


def _public(folder, state):
    view = {k: state[k] for k in ('name', 'task_id', 'created_at', 'status', 'review_status',
                                  'preview_text', 'language', 'error') if k in state}
    voice = 'designed:' + state['task_id']
    approved = False
    preview = _preview(folder, state)
    if state['status'] == 'running' and folder not in _active:
        view.update(status='unknown', error=_unknown)
    if state.get('voice_id'):
        if state.get('target_model') != provider.TARGET_MODEL:
            view['error'] = '返回的模型与设计目标不符，保留记录，不可复用。'
        elif not _bound(state):
            view['error'] = _account_error
        else:
            approved = state['review_status'] == 'OK'
            if state['review_status'] == 'UNDEPLOYED':
                view['error'] = '百炼审核未通过，不能用于配音。'
            elif not approved:
                view['message'] = '已创建，尚未确认审核通过；用 status 的 query.refresh=true 查原音色。'
        if not preview:
            view['preview_warning'] = '音色编号已保存，原始试听缺失或损坏，不会自动重建或补配。'
    reuse = {}
    if approved:
        reuse['qwen'] = {'engine': 'qwen', 'qwen_voice': voice}
        if preview and 3 <= state['duration'] <= 30:
            reuse['drama3'] = {'engine': 'drama3', 'tts_voice_id': voice}
            view['drama3_consent'] = '确认已获授权且符合服务条款后另传 designed_reference_confirmed=true；本地复配效果可能不同。'
        elif preview:
            view['drama3_notice'] = '试听不在 Drama 3 要求的 3–30 秒内，仍可试听或使用 Qwen。'
    view.update(kind='voice_design', voice_ref=voice, target_model=provider.TARGET_MODEL,
                preview_available=bool(preview), qwen_available=approved,
                drama3_reference_available='drama3' in reuse, reuse=reuse,
                result={'duration': state['duration'], 'sample_rate': 24000} if preview else None)
    return view


def asset_state(user: int, task_id: str):
    folder = _folder(user, task_id)
    with _lock:
        return folder, _public(folder, _read(folder))


@router.post('')
def create(request: Request, body: Design):
    user = agent_tools._user(request)
    plan = request.headers.get('x-ocv-plan-id', '')
    if not re.fullmatch('[0-9a-f]{32}', plan):
        raise HTTPException(400, '请先通过 OCV-T 准备并确认音色设计')
    task_id = 'vd_' + plan[:16]
    folder = _folder(user, task_id)
    inputs = body.model_dump()
    fingerprint = hashlib.sha256(json.dumps([plan, inputs], ensure_ascii=False).encode()).hexdigest()
    with _lock:
        if folder.exists():
            old = _read(folder)
            if old.get('fingerprint') != fingerprint:
                raise HTTPException(409, '已确认的设计内容不能修改')
            return _public(folder, old)
        conn = _validate(body)
        if request.headers.get('x-ocv-voice-scope') != _tag(conn, 'prepare', user, inputs):
            raise HTTPException(409, '配音设置或请求内容已变化，请重新准备并确认')
        state = dict(owner=user, task_id=task_id, created_at=time.time(),
                     status='running', review_status='UNKNOWN', fingerprint=fingerprint, **inputs)
        # Exclusive allocation across processes; even an interrupted reservation must not replay.
        try:
            folder.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise HTTPException(409, '该候选正在创建，请查原任务') from None
        _save(folder, state)
        _active.add(folder)
    try:
        try:
            result = provider.create(conn, body.voice_prompt, body.preview_text,
                                     'v' + secrets.token_hex(4), body.language)
        except provider.VoiceDesignUnknown:
            state.update(status='unknown', error=_unknown)
        except provider.VoiceDesignError as exc:
            state.update(status='failed', error=str(exc))
        except Exception:
            state.update(status='unknown', error=_unknown)
        else:
            # Keep the remote handle even if the subsequent local audio write fails.
            state.update(status='completed', voice_id=result['voice_id'], request_id=result['request_id'],
                         target_model=result['target_model'], review_status='DEPLOYING')
            state['signature'] = _signature(conn, state)
            _save(folder, state)
            try:
                wav, duration = provider.validate_preview(result['preview_data'])
                with (folder / 'preview.wav').open('xb') as stream:
                    stream.write(wav)
                state.update(duration=duration, size=len(wav), sha256=hashlib.sha256(wav).hexdigest())
                state['signature'] = _signature(conn, state)
            except (provider.VoiceDesignError, OSError):
                pass  # _public reports the missing preview independently of the remote result.
        with _lock:
            _save(folder, state)
            return _public(folder, state)
    finally:
        with _lock:
            _active.discard(folder)


@router.get('/list')
def candidates(request: Request, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
    user = agent_tools._user(request)
    root = _folder(user, 'vd_' + '0' * 16).parent
    entries = []
    for path in root.glob('vd_*/state.json'):
        try:
            folder = _folder(user, path.parent.name)
            entries.append((_read(folder)['created_at'], folder.name))
        except (HTTPException, KeyError):
            continue
    entries.sort(reverse=True)
    items = [asset_state(user, ident)[1] for _, ident in entries[offset:offset + limit]]
    return {'items': items, 'total': len(entries), 'offset': offset, 'limit': limit}


@router.get('/{task_id}')
def status(request: Request, task_id: str, refresh: bool = False):
    folder = _folder(agent_tools._user(request), task_id)
    with _lock:
        state = _read(folder)
        if (not refresh or folder in _active or not state.get('voice_id')
                or state['target_model'] != provider.TARGET_MODEL):
            return _public(folder, state)
        conn = _bound(state)
        if not conn:
            return _public(folder, state)
    try:
        review = provider.query(conn, state['voice_id'])
    except provider.VoiceDesignError as exc:
        return dict(_public(folder, state), refresh_error=str(exc))
    with _lock:
        latest = _read(folder)
        if latest.get('signature') == state['signature']:
            latest['review_status'] = review
            latest['signature'] = _signature(conn, latest)
            _save(folder, latest)
        return _public(folder, latest)


@router.get('/{task_id}/audio')
def audio(request: Request, task_id: str):
    folder, view = asset_state(agent_tools._user(request), task_id)
    if not view['preview_available']:
        raise HTTPException(404, '原始试听缺失或损坏，不能自动重建')
    return FileResponse(folder / 'preview.wav', media_type='audio/wav', filename=task_id + '.wav')


@router.post('/{task_id}/rename')
def rename(request: Request, task_id: str, body: Rename):
    folder = _folder(agent_tools._user(request), task_id)
    with _lock:
        state = _read(folder)
        if folder in _active or state['status'] != 'completed':
            raise HTTPException(409, '只能修改已创建候选的显示名')
        state['name'] = body.name
        _save(folder, state)
        return _public(folder, state)


def _resolve(user, ref):
    if not isinstance(ref, str) or not ref.startswith('designed:'):
        raise ValueError('请提供本人设计音色的 OCV 引用')
    try:
        folder = _folder(user, ref.removeprefix('designed:'))
        state = _read(folder)
    except HTTPException:
        raise ValueError('找不到本人的设计音色') from None
    if (state['status'] != 'completed' or state.get('review_status') != 'OK'
            or not state.get('voice_id') or state.get('target_model') != provider.TARGET_MODEL):
        raise ValueError('设计音色尚未审核通过或绑定模型不符，请先查原音色状态')
    conn = _bound(state)
    if not conn:
        raise ValueError(_account_error)
    return folder, state, conn


def resolve_qwen(user: int, ref: str):
    _, state, conn = _resolve(user, ref)
    return conn, state['voice_id'], state['target_model']


def resolve_drama(user: int, ref: str) -> tuple[Path, str]:
    folder, state, _ = _resolve(user, ref)
    path = _preview(folder, state)
    if not path or not 3 <= state['duration'] <= 30:
        raise ValueError('Drama 3 复配需要完整的 3–30 秒原始试听')
    return path, state['preview_text']
