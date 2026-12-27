"""AI 预算与 AI 操作记录（全局，不绑定项目）。

管的是 AI 通过 MCP 做的所有事：动态视频、图文视频、图片工作室、Vibe……
- 预算：每天上限（每天 0 点自动清零）与总上限（用户手动清零），每项留空表示不限。只有界面能修改。
- 记录：AI 每次修改或生成都登记一条（项目、操作、估算用量、结果），可按项目筛选。
MCP 适配层在提交前调用 POST /api/agent/activity 登记并扣减；超出返回 409 AGENT_BUDGET_EXCEEDED，不发送原请求。
数据在 workspace/agent_activity/<用户>/ 下，不写任何项目记录。
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import require_user
from . import agent_production_receipts as receipts
from . import agent_supervision as supervision

router = APIRouter(prefix='/api/agent')
ROOT = Path(__file__).resolve().parents[2] / 'workspace' / 'agent_activity'
DIMENSIONS = {'image_requests': ('出图（总）', '张'), 'vibe_image_requests': ('其中 Vibe 动效出图', '张'),
              'paid_video_shots': ('付费动态视频', '镜'), 'paid_tts_requests': ('付费配音', '次'),
              'language_tasks': ('规划/改写任务', '次'), 'full_jobs': ('整期制作', '期')}
PERIODS = {'daily': '今天', 'total': '累计'}
MAX_LINES = 20000
_lock = threading.Lock()


def _today() -> str:
    return time.strftime('%Y-%m-%d')


def _dir(user_id) -> Path:
    folder = ROOT / str(int(user_id))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _write_json(path: Path, data):
    tmp = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _state(user_id) -> dict:
    try:
        data = json.loads((_dir(user_id) / 'budget.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    limits = {p: {k: _limit((data.get('limits') or {}).get(p, {}).get(k)) for k in DIMENSIONS} for p in PERIODS}
    used = {p: {k: max(0, int(((data.get('used') or {}).get(p) or {}).get(k) or 0)) for k in DIMENSIONS} for p in PERIODS}
    day = data.get('day')
    if day != _today():  # a new day: the daily counters start again
        used['daily'] = {k: 0 for k in DIMENSIONS}
        day = _today()
    return {'limits': limits, 'used': used, 'day': day, 'reset_at': data.get('reset_at'),
            'updated_at': data.get('updated_at')}


def _limit(value):
    return value if type(value) is int and value >= 0 else None


def _save(user_id, state):
    _write_json(_dir(user_id) / 'budget.json', state)


def _view(state: dict) -> dict:
    remaining = {p: {k: (None if state['limits'][p][k] is None else max(0, state['limits'][p][k] - state['used'][p][k]))
                     for k in DIMENSIONS} for p in PERIODS}
    return {**state, 'remaining': remaining,
            'labels': {k: {'name': v[0], 'unit': v[1]} for k, v in DIMENSIONS.items()}, 'periods': PERIODS,
            'limited': any(v is not None for p in PERIODS for v in state['limits'][p].values())}


def _append(user_id, row: dict):
    path = _dir(user_id) / 'activity.jsonl'
    with path.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')
    try:
        if path.stat().st_size > 8 * 1024 * 1024:  # keep reads fast; history is archived, never deleted
            path.replace(path.with_name(f'activity.{time.strftime("%Y%m%d-%H%M%S")}.jsonl'))
    except OSError:
        pass


def _entries(user_id) -> list[dict]:
    entries: dict[str, dict] = {}
    folder = _dir(user_id)
    archives = sorted(p.name for p in folder.glob('activity.*.jsonl'))
    for name in archives[-1:] + ['activity.jsonl']:
        try:
            lines = (folder / name).read_text(encoding='utf-8').splitlines()[-MAX_LINES:]
        except OSError:
            continue
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not row.get('id'):
                continue
            if row.get('update'):
                if row['id'] in entries:
                    entries[row['id']].update({k: v for k, v in row.items() if k not in {'id', 'update'}})
            else:
                entries[row['id']] = row
    return list(entries.values())


# ---------------------------------------------------------------- models

class PeriodLimits(BaseModel):
    model_config = ConfigDict(extra='forbid')
    image_requests: int | None = Field(default=None, ge=0, le=100000)
    vibe_image_requests: int | None = Field(default=None, ge=0, le=100000)
    paid_video_shots: int | None = Field(default=None, ge=0, le=100000)
    paid_tts_requests: int | None = Field(default=None, ge=0, le=100000)
    language_tasks: int | None = Field(default=None, ge=0, le=100000)
    full_jobs: int | None = Field(default=None, ge=0, le=100000)


class BudgetEdit(BaseModel):
    model_config = ConfigDict(extra='forbid')
    daily: PeriodLimits = Field(default_factory=PeriodLimits)
    total: PeriodLimits = Field(default_factory=PeriodLimits)


class Reservation(BaseModel):
    model_config = ConfigDict(extra='forbid')
    operation: str = Field(max_length=120)
    label: str = Field(default='', max_length=300)
    units: dict[str, int] = Field(default_factory=dict)
    project: str = Field(default='', max_length=120)
    project_kind: str = Field(default='', max_length=40)
    shot_ids: list[str] = Field(default_factory=list, max_length=200)
    plan_id: str = Field(default='', max_length=120)
    estimate_note: str = Field(default='', max_length=300)


class Outcome(BaseModel):
    model_config = ConfigDict(extra='forbid')
    status: str = Field(pattern=r'^(submitted|failed|unknown)$')
    message: str = Field(default='', max_length=500)
    result_ref: str = Field(default='', pattern=r'^(?:(?:tts|vid|vd|batch)_[0-9a-f]{16}|[0-9a-f]{12}|[0-9a-f]{32})?$')
    result_revision: int | None = Field(default=None, ge=0)


class Reset(BaseModel):
    model_config = ConfigDict(extra='forbid')
    period: str = Field(default='total', pattern=r'^(daily|total|all)$')


# ---------------------------------------------------------------- endpoints

@router.get('/budget')
def get_budget(request: Request):
    user = require_user(request)['id']
    with _lock:
        return _view(_state(user))


@router.put('/budget')
def set_budget(data: BudgetEdit, request: Request):
    """Changed by the person in the OCV interface only; not exposed to agents through MCP."""
    user = require_user(request)['id']
    with _lock:
        state = _state(user)
        state['limits'] = {'daily': data.daily.model_dump(), 'total': data.total.model_dump()}
        state['updated_at'] = time.time()
        _save(user, state)
        return _view(state)


# ---------------------------------------------------------------- working preferences (for the AI only)

CONFIRM_MODES = {
    'each_step': '每个关键节点都停下来请用户确认：配音定稿、分镜方案、出图结果、导出成片前。',
    'before_cost': '只在提交收费生成（出图、出视频、付费规划等）前请用户确认，其余步骤放手做。',
    'autopilot': '一键直出：用户已预先同意在「AI 预算」范围内自动完成全部步骤，不必中途停下；超出预算仍会被拒绝。',
}


class Preferences(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirm_mode: str = Field(default='each_step', pattern=r'^(each_step|before_cost|autopilot)$')
    note: str = Field(default='', max_length=1000, description='用户的其他工作习惯，原话或简述')


def _preferences(user_id) -> dict:
    try:
        raw = json.loads((_dir(user_id) / 'preferences.json').read_text(encoding='utf-8'))
        updated = raw.pop('updated_at', None)
        data = Preferences.model_validate(raw).model_dump()
    except (OSError, ValueError, AttributeError):
        data, updated = Preferences().model_dump(), None
    return {**data, 'production_supervision': supervision.enabled(_dir(user_id)),
            'meaning': CONFIRM_MODES[data['confirm_mode']], 'set_by_user': updated is not None,
            'updated_at': updated}


@router.get('/preferences')
def get_preferences(request: Request):
    """How the user wants the AI to work (confirmation checkpoints). Default: confirm at each checkpoint."""
    return _preferences(require_user(request)['id'])


@router.put('/preferences')
def set_preferences(data: Preferences, request: Request):
    """Saved by the AI only after the user said so; the hard spending limit stays the UI-only budget."""
    user = require_user(request)['id']
    with _lock:
        _write_json(_dir(user) / 'preferences.json', {**data.model_dump(), 'updated_at': time.time()})
    return _preferences(user)


@router.get('/supervision')
def get_supervision(request: Request, id: str = '', revision: int = 0):
    """Local account's switch and recent film reviews. Opening the panel never runs a model."""
    root = _dir(require_user(request)['id'])
    return supervision.read(root, id, revision)


@router.put('/supervision')
def set_supervision(data: supervision.Setting, request: Request):
    """Workbench only. Deliberately not a writable MCP preference."""
    root = _dir(require_user(request)['id'])
    with _lock:
        _write_json(root / supervision.SETTINGS, data.model_dump())
    return data


@router.post('/supervision/reviews')
def review_production(data: supervision.Review, request: Request):
    root = _dir(require_user(request)['id'])
    with _lock:
        return supervision.record(root, data, _write_json)


class SetupChoices(BaseModel):
    """Expressed intent only. Never proof of authentication, permission, or a paid order."""
    model_config = ConfigDict(extra='forbid')
    status: Literal['completed', 'skipped']
    language: Literal['keep', 'personal', 'pool', 'later'] = 'keep'
    video: Literal['keep', 'personal', 'local', 'pool', 'later'] = 'keep'
    assets: Literal['keep', 'configure', 'later'] = 'keep'


def _setup_signals(user):
    from . import ocv_mcp_endpoint as endpoint
    from .cloud_client import cloud_client_for

    return dict(
        cloud_signed_in=endpoint._readiness_flag(
            lambda: cloud_client_for(int(user)).session_snapshot()['authenticated']),
        services=endpoint._personal_services(),
        has_asset_roots=bool(endpoint._settings().get('upload_roots')),
    )


@router.get('/setup')
def agent_setup(request: Request):
    """No provider checks, automatic sign-in, permission grants or calls to models."""
    user = require_user(request)['id']
    try:
        choices = SetupChoices.model_validate_json((_dir(user) / 'setup.json').read_bytes())
    except FileNotFoundError:
        choices = None
    except (ValueError, OSError) as exc:
        raise HTTPException(500, '初次设置记录无法读取，请保留原文件') from exc
    return dict(first_run=choices is None, completed=choices is not None,
                user_choices=choices.model_dump() if choices else None,
                preferences=_preferences(user), **_setup_signals(user),
                next_step=('仅首次设置或整片委托时简问接口或号池、整片监督和素材目录，可跳过。'
                           '整片强烈建议开启监督，能查漏镜和静图替代；已明确关闭则尊重选择。'
                           if choices is None else '已有记录，不重复询问。按当前实际可用服务和用户授权工作。'),
                notice='偏好不代表已切换服务、已登录或已授权。监督和素材目录由用户在 AI 助手修改。')


@router.put('/setup')
def save_agent_setup(data: SetupChoices, request: Request):
    user = require_user(request)['id']
    with _lock:
        if data.status == 'skipped':
            data = SetupChoices(status='skipped')
        _write_json(_dir(user) / 'setup.json', data.model_dump())
    return {'completed': True, 'user_choices': data.model_dump(), 'settings_changed': False}


@router.post('/budget/reset-usage')
def reset_usage(request: Request, data: Reset | None = None):
    user = require_user(request)['id']
    period = (data or Reset()).period
    with _lock:
        state = _state(user)
        for p in (PERIODS if period == 'all' else [period]):
            state['used'][p] = {k: 0 for k in DIMENSIONS}
        if period in {'total', 'all'}:
            state['reset_at'] = time.time()  # earlier requests no longer refund into the new total
        _save(user, state)
        return _view(state)


@router.post('/activity')
def reserve(data: Reservation, request: Request):
    """Called by the MCP adapter right before submitting: checks the budget and records the AI action."""
    user = require_user(request)['id']
    units = {k: max(0, int(v)) for k, v in data.units.items() if k in DIMENSIONS and v}
    if units.get('vibe_image_requests'):  # Vibe images are a subset of all images: always counted in the total too
        units['image_requests'] = max(units.get('image_requests', 0), units['vibe_image_requests'])
    with _lock:
        state = _state(user)
        over = []
        for period, period_name in PERIODS.items():
            for key, amount in units.items():
                limit = state['limits'][period][key]
                if limit is not None and state['used'][period][key] + amount > limit:
                    name, unit = DIMENSIONS[key]
                    left = max(0, limit - state['used'][period][key])
                    over.append(f'{name}（{period_name}上限 {limit} {unit}）本次需要 {amount}，剩余 {left}')
        if over:
            raise HTTPException(409, {'code': 'AGENT_BUDGET_EXCEEDED', 'units': units, 'remaining': _view(state)['remaining'],
                                      'message': '超出用户设定的 AI 预算：' + '；'.join(over) + '。未提交。',
                                      'next_action': '请如实告诉用户需要多少、还剩多少，由用户在 OCV「AI 助手 → AI 预算」中调高上限，'
                                                     '或缩小本次范围；不要拆成多次小请求绕过预算。'})
        for period in PERIODS:
            for key, amount in units.items():
                state['used'][period][key] += amount
        if units:
            _save(user, state)
        entry = {'id': uuid.uuid4().hex, 'time': time.time(), 'operation': data.operation, 'label': data.label,
                 'units': units, 'project': data.project, 'project_kind': data.project_kind, 'shot_ids': data.shot_ids,
                 'plan_id': data.plan_id, 'estimate_note': data.estimate_note, 'status': 'submitting',
                 'day': state['day'], 'reset_at': state.get('reset_at')}
        _append(user, entry)
        return {'entry_id': entry['id'], 'units': units, 'budget': _view(state)}


@router.post('/activity/{entry_id}/result')
def record_result(entry_id: str, data: Outcome, request: Request):
    user = require_user(request)['id']
    with _lock:
        entry = next((e for e in reversed(_entries(user)) if e['id'] == entry_id), None)
        if entry is None:
            raise HTTPException(404, '操作记录不存在')
        refunded = {}
        if data.status == 'failed' and entry.get('status') == 'submitting':
            # OCV rejected the request (4xx): nothing was sent upstream. Refund only into the same
            # day / the same total period the request was counted in.
            state = _state(user)
            for key, amount in (entry.get('units') or {}).items():
                if key not in DIMENSIONS:
                    continue
                if entry.get('day') == state['day']:
                    state['used']['daily'][key] = max(0, state['used']['daily'][key] - amount)
                if entry.get('reset_at') == state.get('reset_at'):
                    state['used']['total'][key] = max(0, state['used']['total'][key] - amount)
                refunded[key] = amount
            if refunded:
                _save(user, state)
        result = {}
        if data.status == 'submitted' and data.result_ref:
            result = {'result_ref': data.result_ref, 'result_revision': data.result_revision}
        _append(user, {'id': entry_id, 'update': True, 'status': data.status, 'message': data.message,
                       'finished_at': time.time(), 'refunded': refunded, **result})
    return {'ok': True, 'refunded': refunded}


def _saved_receipts(user):
    try:
        raw = json.loads((_dir(user) / 'production-receipts.json').read_text(encoding='utf-8'))
        return [receipts.SavedReceipt.model_validate(row) for row in raw[:5]]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError) as exc:
        raise HTTPException(500, '制作回执读取失败，请保留原记录') from exc


@router.get('/production-receipts')
def production_receipts(request: Request):
    """Recent AI activity and the last five explicit deliveries, scoped to this local account."""
    user = int(require_user(request)['id'])
    with _lock:
        entries, saved = _entries(user), _saved_receipts(user)
    # Never hold the budget lock when looking up projects or checking output files.
    recent, *reports = receipts.render(request, user, entries, saved)
    return {'recent': recent, 'reports': reports}


@router.post('/production-receipts')
def save_production_receipt(data: receipts.ProductionSelection, request: Request):
    """Record references and an external self-declaration only. No files, text or costs from AI."""
    user = int(require_user(request)['id'])
    with _lock:
        entries, saved = _entries(user), _saved_receipts(user)
        receipt = receipts.SavedReceipt(id=uuid.uuid4().hex[:12], time=time.time(), **data.model_dump())
        _write_json(_dir(user) / 'production-receipts.json', [r.model_dump() for r in [receipt, *saved[:4]]])
    return receipts.render(request, user, entries, [receipt], include_recent=False)[0]


@router.get('/activity')
def activity(request: Request, project: str = '', limit: int = 100, include_edits: bool = True):
    user = require_user(request)['id']
    with _lock:
        rows = _entries(user)
        state = _state(user)
    if project:
        rows = [r for r in rows if r.get('project') == project]
    if not include_edits:
        # Voice design consumes a provider slot, not a paid synthesis. It is not a local edit.
        rows = [r for r in rows if r.get('units') or r.get('operation') == 'ocv_agent_voice_design_create']
    projects = {}
    for r in rows:
        if r.get('project'):
            projects[r['project']] = r.get('project_kind') or ''
    totals = {}
    for r in rows:
        if r.get('status') in {'submitted', 'unknown', 'submitting'}:
            for k, v in (r.get('units') or {}).items():
                totals[k] = totals.get(k, 0) + v
    return {'items': rows[-max(1, min(limit, 1000)):][::-1], 'count': len(rows), 'totals': totals,
            'projects': [{'id': k, 'kind': v} for k, v in projects.items()], 'budget': _view(state)}


@router.get('/video-projects')
def video_projects(request: Request, search: str = '', offset: int = 0, limit: int = 20):
    """Compact, paged list of dynamic video projects for AI assistants (newest first).
    Reads record files directly (no status repair, no writes); a few hundred bytes per project."""
    from . import video_studio as studio
    user = int(require_user(request)['id'])
    rows = []
    for path in (studio.ROOT / str(user)).glob('*/record.json'):
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        settings = record.get('settings') or {}
        name = str(settings.get('name') or '')
        if search and search.lower() not in (name + ' ' + str(record.get('id', ''))).lower():
            continue
        shots = record.get('shots') or []
        rows.append({'id': record.get('id'), 'name': name, 'status': record.get('status'),
                     'revision': record.get('revision'), 'updated_at': record.get('updated_at'),
                     'ratio': settings.get('ratio'), 'shot_count': len(shots),
                     'video_shots': sum(1 for s in shots if s.get('kind') == 'video'),
                     'duration': round(float(shots[-1].get('end') or 0), 1) if shots else 0,
                     'exported': (record.get('export') or {}).get('status') == 'completed' or record.get('status') == 'completed'})
    rows.sort(key=lambda r: r.get('updated_at') or 0, reverse=True)
    offset, limit = max(0, offset), max(1, min(limit, 100))
    return {'items': rows[offset:offset + limit], 'total': len(rows), 'offset': offset,
            'next_offset': offset + limit if offset + limit < len(rows) else None}
