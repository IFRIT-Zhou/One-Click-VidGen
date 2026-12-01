"""智能体协作：等待变化、AI 预算与 AI 操作记录（动态视频项目）。

- wait：长轮询，任务完成/失败/状态变化或有新日志时立刻返回，只给变化的镜头。只读，不启动任何任务。
- agent-budget：人为本项目设定 AI 可用的请求上限（出图张数、付费动态镜头数、规划/改写任务数）。
  只有界面能修改上限；MCP 适配层在提交前通过 agent-activity 登记并扣减，超出则拒绝提交。
- agent-activity：AI 通过 MCP 做过的每个修改/生成操作，带估算用量和结果，供界面展示。

数据保存在项目目录 agent/ 下，不写 record.json，不改变 revision。
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import video_studio as studio
from .image_layer_packs import owned_project

router = APIRouter(prefix='/api/video-studio')
DIMENSIONS = {'image_requests': '出图', 'paid_video_shots': '付费动态镜头', 'language_tasks': '规划/改写任务'}
_lock = threading.Lock()
_wait_slots = threading.BoundedSemaphore(4)


# ---------------------------------------------------------------- storage

def _dir(project: Path) -> Path:
    folder = project / 'agent'
    folder.mkdir(exist_ok=True)
    return folder


def _write_json(path: Path, data):
    tmp = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _budget(project: Path) -> dict:
    try:
        data = json.loads((_dir(project) / 'budget.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    limits = {k: data.get('limits', {}).get(k) for k in DIMENSIONS}
    used = {k: int(data.get('used', {}).get(k) or 0) for k in DIMENSIONS}
    return {'limits': limits, 'used': used, 'reset_at': data.get('reset_at'), 'updated_at': data.get('updated_at')}


def _budget_view(state: dict) -> dict:
    remaining = {k: (None if state['limits'][k] is None else max(0, state['limits'][k] - state['used'][k])) for k in DIMENSIONS}
    return {**state, 'remaining': remaining, 'labels': DIMENSIONS,
            'limited': any(v is not None for v in state['limits'].values())}


def _append(project: Path, row: dict):
    with (_dir(project) / 'activity.jsonl').open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def _activity(project: Path, limit: int) -> list[dict]:
    path = _dir(project) / 'activity.jsonl'
    entries: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    for line in lines[-4000:]:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get('update'):
            if row['id'] in entries:
                entries[row['id']].update({k: v for k, v in row.items() if k not in {'id', 'update'}})
        else:
            entries[row['id']] = row
    return list(entries.values())[-limit:][::-1]


# ---------------------------------------------------------------- budget & activity

class Limits(BaseModel):
    model_config = ConfigDict(extra='forbid')
    image_requests: int | None = Field(default=None, ge=0, le=100000)
    paid_video_shots: int | None = Field(default=None, ge=0, le=100000)
    language_tasks: int | None = Field(default=None, ge=0, le=100000)


class BudgetEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    limits: Limits


class Reservation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation: str = Field(max_length=120)
    label: str = Field(default='', max_length=300)
    units: dict[str, int] = Field(default_factory=dict)
    shot_ids: list[str] = Field(default_factory=list, max_length=200)
    plan_id: str = Field(default='', max_length=120)
    estimate_note: str = Field(default='', max_length=300)


class Outcome(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: str = Field(pattern=r'^(submitted|failed|unknown)$')
    message: str = Field(default='', max_length=500)


@router.get('/{identity}/agent-budget')
def get_budget(identity: str, request: Request):
    project = owned_project(request, identity)
    with _lock:
        return _budget_view(_budget(project))


@router.put('/{identity}/agent-budget')
def set_budget(identity: str, data: BudgetEdit, request: Request):
    """Set by the person in the OCV interface; not exposed to agents through MCP."""
    project = owned_project(request, identity)
    with _lock:
        state = _budget(project)
        state['limits'] = data.limits.model_dump()
        state['updated_at'] = time.time()
        _write_json(_dir(project) / 'budget.json', state)
        return _budget_view(state)


@router.post('/{identity}/agent-budget/reset-usage')
def reset_usage(identity: str, request: Request):
    project = owned_project(request, identity)
    with _lock:
        state = _budget(project)
        state['used'] = {k: 0 for k in DIMENSIONS}
        state['reset_at'] = time.time()
        _write_json(_dir(project) / 'budget.json', state)
        return _budget_view(state)


@router.post('/{identity}/agent-activity')
def reserve(identity: str, data: Reservation, request: Request):
    """Called by the MCP adapter right before submitting: checks and records the AI's estimated usage."""
    project = owned_project(request, identity)
    units = {k: max(0, int(v)) for k, v in data.units.items() if k in DIMENSIONS and v}
    with _lock:
        state = _budget(project)
        over = []
        for key, amount in units.items():
            limit = state['limits'][key]
            if limit is not None and state['used'][key] + amount > limit:
                over.append(f'{DIMENSIONS[key]}本次需要 {amount}，剩余 {max(0, limit - state["used"][key])}（上限 {limit}）')
        if over:
            raise HTTPException(409, {'code': 'AGENT_BUDGET_EXCEEDED', 'units': units, 'remaining': _budget_view(state)['remaining'],
                                      'message': '超出用户为本项目设定的 AI 预算：' + '；'.join(over) + '。未提交。',
                                      'next_action': '请让用户在 OCV 项目设置「AI 预算」中调高上限，或缩小本次范围（例如只提交部分镜头）。'})
        for key, amount in units.items():
            state['used'][key] += amount
        if units:
            _write_json(_dir(project) / 'budget.json', state)
        entry = {'id': uuid.uuid4().hex, 'time': time.time(), 'operation': data.operation, 'label': data.label,
                 'units': units, 'shot_ids': data.shot_ids, 'plan_id': data.plan_id,
                 'estimate_note': data.estimate_note, 'status': 'submitting', 'reset_at': state.get('reset_at')}
        _append(project, entry)
        return {'entry_id': entry['id'], 'units': units, 'budget': _budget_view(state)}


@router.post('/{identity}/agent-activity/{entry_id}/result')
def record_result(identity: str, entry_id: str, data: Outcome, request: Request):
    project = owned_project(request, identity)
    with _lock:
        entry = next((e for e in _activity(project, 4000) if e['id'] == entry_id), None)
        if entry is None:
            raise HTTPException(404, '操作记录不存在')
        refunded = {}
        if data.status == 'failed' and entry.get('status') == 'submitting':
            # OCV rejected the request (4xx): nothing was submitted upstream.
            state = _budget(project)
            for key, amount in (entry.get('units') or {}).items():
                if entry.get('reset_at') != state.get('reset_at'):
                    continue
                state['used'][key] = max(0, state['used'][key] - amount)
                refunded[key] = amount
            if refunded:
                _write_json(_dir(project) / 'budget.json', state)
        _append(project, {'id': entry_id, 'update': True, 'status': data.status, 'message': data.message,
                          'finished_at': time.time(), 'refunded': refunded})
    return {'ok': True, 'refunded': refunded}


@router.get('/{identity}/agent-activity')
def activity(identity: str, request: Request, limit: int = 50):
    project = owned_project(request, identity)
    with _lock:
        return {'items': _activity(project, max(1, min(limit, 500))), 'budget': _budget_view(_budget(project))}


# ---------------------------------------------------------------- wait

def _row_hash(row: dict) -> str:
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]


def _encode(token: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(token, separators=(',', ':')).encode()).decode().rstrip('=')


def _decode(text: str) -> dict | None:
    if not text:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(text + '=' * (-len(text) % 4)))
        if not isinstance(data, dict) or not isinstance(data.get('h'), dict):
            return None
        if type(data.get('l')) is not int or data['l'] < 0:
            return None
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in data['h'].items()):
            return None
        return data
    except (ValueError, UnicodeError):
        return None


def _snapshot(project: Path, wanted: set[str]):
    with studio.LOCK:
        record = studio.read(project)
        running = str(project) in studio.ACTIVE
    parameters = record.get('creation_parameters') or {}
    rows = {s.get('id'): studio._shot_status_row(i, s, parameters) for i, s in enumerate(record.get('shots') or [])
            if not wanted or s.get('id') in wanted}
    head = {'status': record.get('status'), 'revision': record.get('revision'), 'task_running': running,
            'export_status': (record.get('export') or {}).get('status')}
    return record, rows, head


@router.get('/{identity}/wait')
def wait(identity: str, request: Request, since: str = '', timeout: float = 45, ids: str = '', include_logs: bool = True):
    """Block until something in this project changes (max 55 s), then return only what changed.

    Pass back the returned token as `since`. Without `since` it returns the current state at once.
    Wakes on: any listed shot's status fields, project status/revision, task running state, export status,
    and (include_logs=true) new project log lines. Read-only.
    """
    project = owned_project(request, identity)
    timeout = max(0.0, min(float(timeout), 55.0))
    wanted = {i.strip() for i in ids.split(',') if i.strip()}
    previous = _decode(since)
    if since and previous is None:
        raise HTTPException(422, '等待令牌无效：请不带 since 调用一次获取新令牌')
    if not _wait_slots.acquire(timeout=5):
        raise HTTPException(429, '同时等待的请求过多，请稍后再试或改用 shot-status')
    try:
        started = time.monotonic()
        record_path = project / 'record.json'
        last_mtime = None
        while True:
            mtime = record_path.stat().st_mtime if record_path.exists() else None
            running = str(project) in studio.ACTIVE
            if previous is None or mtime != last_mtime or running != previous.get('t'):
                last_mtime = mtime
                record, rows, head = _snapshot(project, wanted)
                logs = record.get('logs') or []
                hashes = {k: _row_hash(v) for k, v in rows.items()}
                if previous is None:
                    changed = list(rows.values())
                    new_logs, skipped = [], 0
                    fresh = True
                else:
                    fresh = False
                    changed = [rows[k] for k, h in hashes.items() if previous['h'].get(k) != h]
                    removed = [k for k in previous['h'] if k not in hashes]
                    cursor = int(previous.get('l', 0))
                    if cursor > len(logs):
                        cursor = 0
                    tail = logs[cursor:] if include_logs else []
                    skipped = max(0, len(tail) - 30)
                    new_logs = [studio._short(x, 240) for x in tail[-30:]]
                    head_changed = previous.get('p') != [head['status'], head['revision'], head['export_status']] \
                        or previous.get('t') != head['task_running']
                    if not (changed or removed or new_logs or head_changed):
                        if time.monotonic() - started >= timeout:
                            return {'changed': [], 'timed_out': True, 'project': head,
                                    'token': since, 'waited_seconds': round(time.monotonic() - started, 1)}
                        time.sleep(1.5)
                        continue
                token = _encode({'h': hashes, 'l': len(logs), 'p': [head['status'], head['revision'], head['export_status']],
                                 't': head['task_running']})
                result = {'changed': changed, 'timed_out': False, 'project': head, 'token': token,
                          'waited_seconds': round(time.monotonic() - started, 1)}
                if not fresh:
                    result['removed_shot_ids'] = removed
                    if include_logs:
                        result['new_logs'] = new_logs
                        result['logs_skipped'] = skipped
                else:
                    result['note'] = '首次调用：返回当前全部镜头状态；之后把 token 作为 since 传回即可只等变化'
                return result
            if time.monotonic() - started >= timeout:
                return {'changed': [], 'timed_out': True, 'project': {'task_running': running}, 'token': since,
                        'waited_seconds': round(time.monotonic() - started, 1)}
            time.sleep(1.5)
    finally:
        _wait_slots.release()
