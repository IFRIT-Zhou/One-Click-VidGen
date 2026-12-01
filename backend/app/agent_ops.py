"""智能体协作：等待动态项目变化（长轮询，只读，不启动任何任务）。

AI 预算与操作记录已改为全局，见 agent_budget.py（不再绑定项目）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from . import video_studio as studio
from .image_layer_packs import owned_project

router = APIRouter(prefix='/api/video-studio')
_wait_slots = threading.BoundedSemaphore(4)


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

    Pass back the returned `cursor` as `since` (named cursor, not token: MCP redacts fields called token). Without `since` it returns the current state at once.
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
                                    'cursor': since, 'waited_seconds': round(time.monotonic() - started, 1)}
                        time.sleep(1.5)
                        continue
                token = _encode({'h': hashes, 'l': len(logs), 'p': [head['status'], head['revision'], head['export_status']],
                                 't': head['task_running']})
                result = {'changed': changed, 'timed_out': False, 'project': head, 'cursor': token,
                          'waited_seconds': round(time.monotonic() - started, 1)}
                if not fresh:
                    result['removed_shot_ids'] = removed
                    if include_logs:
                        result['new_logs'] = new_logs
                        result['logs_skipped'] = skipped
                else:
                    result['note'] = '首次调用：返回当前全部镜头状态；之后把 cursor 作为 since 传回即可只等变化'
                return result
            if time.monotonic() - started >= timeout:
                return {'changed': [], 'timed_out': True, 'project': {'task_running': running}, 'cursor': since,
                        'waited_seconds': round(time.monotonic() - started, 1)}
            time.sleep(1.5)
    finally:
        _wait_slots.release()
