"""Named snapshots for local API settings. The MCP surface has no credential fields."""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from typing import Literal

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import config, service_node_config as nodes
from .auth import local_auth_enabled, require_user

class _NodeRoute(APIRoute):
    """Do not echo invalid fields (e.g. a misplaced credential) in 422 responses."""
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def protected(request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, '请核对节点参数。Key 只能在 OCV 本机的密钥栏中填写。') from None
        return protected


router = APIRouter(prefix='/api', route_class=_NodeRoute)
_lock = threading.RLock()
Kind = Literal['language', 'video']
_ID = re.compile('[0-9a-f]{16}')


class Capture(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: Kind
    name: str = Field(min_length=1, max_length=100)


class PersonalNode(nodes.NodeConfig):
    api_keys: list[str] = Field(default_factory=list, max_length=10)


def _prefix(user):
    return f'OCV_SERVICE_NODE_{int(user)}_'


def _load(user):
    # One entry per node, including its exact destinations and credentials.
    # Never store key material in MCP history, workspace JSON, or language bookmarks.
    result = {}
    prefix = _prefix(user)
    try:
        for name, value in config._parse_env_lines(config.ENV_PATH).items():
            if not value or not name.startswith(prefix):
                continue
            row = json.loads(value)
            node = PersonalNode.model_validate(row['node'])
            if (not _ID.fullmatch(node.id) or name != _key(user, node.id)
                    or not _ID.fullmatch(row['revision'])):
                raise ValueError('invalid node')
            result[node.id] = node, row['revision']
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(500, '接口节点读取失败，已保留原配置') from None
    return result


def _existing(rows, ident, request, agent):
    if ident not in rows:
        raise HTTPException(404, '未找到此节点，请刷新列表')
    node, revision = rows[ident]
    expected = request.headers.get('if-match')
    if (agent or expected is not None) and expected != revision:
        raise HTTPException(409, '此节点已变更，请重新预览本次操作')
    return node


def _new_id(rows, kind):
    if sum(n.kind == kind for n, _ in rows.values()) >= 30:
        raise HTTPException(409, '同类节点最多保存 30 个，请先整理不再使用的节点')
    return uuid.uuid4().hex[:16]


def _store(user, data, request, *, agent=False):
    with _lock:
        rows = _load(user)
        old = _existing(rows, data.id, request, agent) if data.id else None
        if old and old.kind != data.kind:
            raise HTTPException(409, '不能改变已保存节点的服务类型')
        node = PersonalNode.model_validate(data.model_dump())
        if old and old.api_keys and not node.api_keys:
            if old.base_url != node.base_url:
                raise HTTPException(409, '更换接口地址必须重新填 Key，或另存为新节点')
            if agent and any(getattr(old, k) != getattr(node, k) for k in
                             ('protocol', 'submit_path', 'query_path', 'upload_path', 'workflow')):
                raise HTTPException(409, '变更已有凭据的接口路径或协议请另存为新节点')
            node.api_keys = old.api_keys
        if _configured(node):
            try:
                nodes.activation_values(node, node.api_keys)
            except ValueError:
                raise HTTPException(422, '节点配置或 Key 不符合要求，语言仅限一个，视频最多十个且不能重复') from None
        if not old:
            node.id = _new_id(rows, node.kind)
        _write(_entry(user, node))
        return _view(user, node.kind, agent=agent, node_id=node.id)


@router.get('/service-nodes')
def list_nodes(request: Request, response: Response, kind: Kind):
    user = require_user(request)['id']
    response.headers['Cache-Control'] = 'no-store'
    with _lock:
        return _view(user, kind)


@router.get('/agent/service-nodes')
def list_agent_nodes(request: Request, response: Response, kind: Kind | None = None):
    user = require_user(request)['id']
    response.headers['Cache-Control'] = 'no-store'
    with _lock:
        return _view(user, kind, agent=True)


@router.put('/service-nodes')
def save_node(request: Request, payload: object = Body(None)):
    user = require_user(request)['id']
    # FastAPI's default 422 includes the invalid input, potentially a whole key list.
    try:
        node = PersonalNode.model_validate(payload)
    except ValidationError:
        raise HTTPException(422, '请核对节点名称、地址、模型、协议与 Key 格式') from None
    return _store(user, node, request)


@router.put('/agent/service-nodes')
def save_agent_node(data: nodes.NodeConfig, request: Request):
    return _store(require_user(request)['id'], data, request, agent=True)


@router.post('/service-nodes/capture')
def capture_node(data: Capture, request: Request):
    user = require_user(request)['id']
    _require_local()
    with _lock:
        node = _active(data.kind)
        if not node or not _configured(node):
            raise HTTPException(409, '没有可另存的现用自定义接口')
        node.name, node.id = data.name, ''
        return _store(user, node, request)


@router.delete('/service-nodes/{identity}')
def delete_node(identity: str, request: Request):
    user = require_user(request)['id']
    with _lock:
        node = _existing(_load(user), identity, request, False)
        _write({_key(user, identity): ''})
        return _view(user, node.kind)


def _require_local():
    # In account mode the legacy settings are server-wide. Don't copy another
    # user's live credentials into an account, or change everyone else's API.
    if not local_auth_enabled():
        raise HTTPException(409, '另存和切换本机接口仅适用于本地工作台模式')


def _busy():
    from . import agent_video_tool
    from .pipeline import store
    with agent_video_tool._LOCK:
        if any(t.get('backend') == 'api' for t in agent_video_tool._ACTIVE.values()):
            return True
    return any(j.get('status') == 'running' for j in store.active_job_summary())


def _activate(user, ident, request, *, agent):
    _require_local()
    from . import language_presets, video_model_config, video_studio
    with video_studio.LOCK, language_presets.LOCK, video_model_config.LOCK, _lock:
        rows = _load(user)
        node = _existing(rows, ident, request, agent)
        if video_studio.ACTIVE or _busy():
            raise HTTPException(409, '有任务正在运行，请结束后切换接口。原任务不会重新提交。')
        if not _configured(node):
            raise HTTPException(409, '请先在 OCV「接口与服务」为该节点填写 Key')
        try:
            updates = nodes.activation_values(node, node.api_keys)
        except ValueError:
            raise HTTPException(422, '节点配置无效，请重新核对') from None
        # Copy-on-activate leaves credentials and endpoints paired, even when two
        # profiles target the same host. Never append the previous pool of keys.
        live = _active(node.kind, include_inactive=True)
        legacy = ('CUSTOM_LLM_API_KEY',) if node.kind == 'language' else ('VIDEO_API_KEY', 'VIDEO_API_KEYS')
        if not live and any(os.environ.get(k, '').strip() for k in legacy):
            raise HTTPException(409, '现有接口无法安全另存，请先检查原接口的地址、模型和 Key。')
        if live and _configured(live) and not any(_same(other, live) for other, _ in rows.values()):
            live.id = _new_id(rows, live.kind)
            live.name = ('切换前 · ' + live.model)[:100]
            updates.update(_entry(user, live))
        _write(updates)
        return _view(user, node.kind, agent=agent, node_id=ident)


@router.post('/service-nodes/{identity}/activate')
def activate(identity: str, request: Request):
    return _activate(require_user(request)['id'], identity, request, agent=False)


@router.post('/agent/service-nodes/{identity}/activate')
def activate_agent_node(identity: str, request: Request):
    return _activate(require_user(request)['id'], identity, request, agent=True)


def _key(user, ident):
    return _prefix(user) + ident.upper() + '_API_KEYS'


def _entry(user, node):
    serialized = json.dumps({'revision': uuid.uuid4().hex[:16], 'node': node.model_dump()},
                            ensure_ascii=True, separators=(',', ':'))
    if len(serialized) > 30000:
        raise HTTPException(422, '单个节点配置过长，请减少固定参数或并行密钥')
    return {_key(user, node.id): serialized}


def _write(updates):
    try:
        config.save_project_env_values(updates)
    except (OSError, ValueError):
        raise HTTPException(500, '接口节点写入失败，请检查本机配置文件') from None


def _active(kind, *, include_inactive=False):
    current = nodes.current_config(kind, include_inactive=include_inactive)
    return PersonalNode.model_validate(current) if current else None


def _configured(node):
    return bool(node.api_keys) or nodes.allows_keyless(node)


def _same(left, right):
    if not left or not right or left.kind != right.kind or left.api_keys != right.api_keys:
        return False
    return all(getattr(left, k) == getattr(right, k) for k in
               (('model', 'base_url', 'thinking', 'reasoning_compat', 'reply_timeout')
                if left.kind == 'language' else
                ('model', 'base_url', 'protocol', 'submit_path', 'query_path', 'upload_path', 'resolution',
                 'concurrency_mode', 'per_key_concurrency', 'total_concurrency', 'workflow')))


def _public(node, *, agent=False):
    row = node.model_dump(exclude={'api_keys'})
    if agent:
        row.pop('workflow')
    return dict(row, configured=_configured(node), key_count=len(node.api_keys))


def _view(user, kind, *, agent=False, node_id=None):
    # In account mode only show the caller's saved nodes, never the server's
    # destination, workflow or credential matches.
    local = local_auth_enabled()
    live = {k: _active(k) if local else None for k in ([kind] if kind else ['language', 'video'])}
    rows = [dict(_public(node, agent=agent), revision=revision, active=_same(node, live[node.kind]))
            for node, revision in _load(user).values() if node.kind in live]
    result = dict(nodes=rows, current=_public(live[kind], agent=agent) if live.get(kind) else None)
    if node_id:
        result['node_id'] = node_id
    return result
