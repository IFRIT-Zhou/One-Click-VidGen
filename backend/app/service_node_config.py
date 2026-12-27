"""Validate saved language/video nodes and build a replacement (never merged) environment."""
from __future__ import annotations

import ipaddress
import json
import os
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from module6_dynamic_video import QUERY_PATH, SUBMIT_PATH, UPLOAD_PATH
from .runninghub_workflow_video import WorkflowConfig, WorkflowNode, WorkflowOverride
from .video_model_config import _unique_keys, _validate_base, _validate_path


_ARK_TASKS = '/api/v3/contents/generations/tasks'
_VIDEO_DEFAULT = 'doubao-seedance-2-0-260128'
_STRICT = ConfigDict(extra='forbid', hide_input_in_errors=True, allow_inf_nan=False)
_CREDENTIAL = re.compile(r'api[_-]?key|token|password|passwd|secret|authorization|bearer|cookie|credential', re.I)


class _Binding(WorkflowNode):
    model_config = _STRICT


class _Override(WorkflowOverride):
    model_config = _STRICT

    @model_validator(mode='after')
    def public_setting(self):
        # Fixed inputs are visible in the editor. They must not be a second key store.
        if (_CREDENTIAL.search(self.field)
                or re.search(r'(^|[._:-])(key|auth|headers?|signature)($|[._:-])', self.field, re.I)):
            raise ValueError('固定节点参数不能包含凭据字段')
        if isinstance(self.value, str) and (
            not self.value.isprintable() or len(self.value) > 256 or _CREDENTIAL.search(self.value)
            or re.search(r'(?i)(?:^|\s)sk[-_]|://|[a-z0-9_+-]{32,}', self.value)
        ):
            raise ValueError('固定节点参数仅支持非敏感的简短设置值')
        return self


class _Workflow(WorkflowConfig):
    model_config = _STRICT
    image_nodes: list[_Binding] = Field(default_factory=list, max_length=9)
    prompt_node: _Binding | None = None
    duration_node: _Binding | None = None
    overrides: list[_Override] = Field(default_factory=list, max_length=100)


class NodeConfig(BaseModel):
    """Non-secret flat fields only. The request envelope supplies keys separately."""

    model_config = _STRICT
    kind: Literal['language', 'video']
    id: str = Field(default='', pattern=r'^(?:[0-9a-fA-F]{16})?$')
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=256)

    thinking: Literal['follow', 'disabled', 'enabled'] = 'follow'
    reasoning_compat: bool = Field(default=True, strict=True)
    reply_timeout: int = Field(default=120, ge=10, le=600, strict=True)

    protocol: Literal['async_task', 'ark', 'runninghub_workflow'] = 'async_task'
    submit_path: str = Field(default=SUBMIT_PATH, min_length=1, max_length=1024)
    query_path: str = Field(default=QUERY_PATH, min_length=1, max_length=1024)
    upload_path: str = Field(default=UPLOAD_PATH, min_length=1, max_length=1024)
    resolution: Literal['480p', '720p', '1080p'] = '720p'
    concurrency_mode: Literal['auto', 'manual'] = 'auto'
    per_key_concurrency: int = Field(default=1, ge=1, le=8, strict=True)
    total_concurrency: int = Field(default=3, ge=1, le=32, strict=True)
    workflow: _Workflow = Field(default_factory=_Workflow)

    @model_validator(mode='before')
    @classmethod
    def ark_defaults(cls, data):
        if isinstance(data, dict) and data.get('protocol') == 'ark':
            return dict(submit_path=_ARK_TASKS, query_path=_ARK_TASKS, upload_path='/api/v3',
                        per_key_concurrency=3) | data
        return data

    @field_validator('name', 'model', 'base_url', 'submit_path', 'query_path', 'upload_path')
    @classmethod
    def clean_text(cls, value):
        if not value.isprintable() or not value.strip():
            raise ValueError('节点设置不能为空或包含控制字符')
        return value.strip()

    @field_validator('base_url')
    @classmethod
    def valid_base(cls, value):
        base = _validate_base(value)
        parts = urlsplit(base)
        if '%' in parts.netloc or parts.netloc.endswith(':'):
            raise ValueError('接口主机或端口无效')
        if parts.path:
            _validate_path(parts.path)
        return base

    @field_validator('submit_path', 'query_path', 'upload_path')
    @classmethod
    def valid_path(cls, value):
        return _validate_path(value)

    @model_validator(mode='after')
    def check_protocol(self):
        if (not re.fullmatch(r'[A-Za-z0-9_.:@/+-]+', self.model) or '..' in self.model
                or not re.search('[A-Za-z0-9]', self.model)):
            raise ValueError('模型 ID 无效')
        # The old editor can submit a stale workflow even for ordinary model APIs.
        if self.kind != 'video' or self.protocol != 'runninghub_workflow':
            self.workflow = _Workflow()
        if self.kind == 'language':
            return self
        if len(self.model) > 120:
            raise ValueError('视频模型 ID 不能超过 120 个字符')
        if self.protocol == 'ark':
            parts = urlsplit(self.base_url)
            if parts.scheme != 'https' or parts.hostname != 'ark.cn-beijing.volces.com' or parts.port not in (None, 443):
                raise ValueError('火山方舟官方接口请使用 https://ark.cn-beijing.volces.com')
            if self.resolution == '1080p' and any(x in self.model.lower() for x in ('mini', 'fast')):
                raise ValueError('Seedance Mini 和 Fast 仅支持 480p、720p')
        elif self.protocol == 'runninghub_workflow':
            self.workflow.require_ready()
            self.submit_path = '/openapi/v2/run/workflow/' + self.workflow.workflow_id
            self.query_path, self.upload_path = QUERY_PATH, UPLOAD_PATH
        elif self.resolution == '1080p':
            raise ValueError('当前兼容接口仅支持 480p 和 720p')
        return self


def allows_keyless(config: NodeConfig) -> bool:
    """Only local OpenAI-compatible servers may be activated without a key."""
    if config.kind != 'language':
        return False
    host = urlsplit(config.base_url).hostname
    if host == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _check_keys(config: NodeConfig, keys: list[str]) -> None:
    maximum = 1 if config.kind == 'language' else 10
    if not isinstance(keys, list) or len(keys) > maximum or (not keys and not allows_keyless(config)):
        raise ValueError('自定义语言接口需要一个 Key，视频接口需要 1 至 10 个 Key')
    for key in keys:
        if (not isinstance(key, str) or not 1 <= len(key) <= 2048 or not key.isascii()
                or not key.isprintable() or any(c in key for c in " ,;'\"")):
            raise ValueError('请逐项填写有效的 API Key，不含空白、控制字符、引号或分隔符')
    if len(set(keys)) != len(keys):
        raise ValueError('节点内的 API Key 不应重复')


def activation_values(config: NodeConfig, keys: list[str]) -> dict[str, str]:
    """No I/O. Never append active keys or infer credentials from another provider."""
    # Revalidate mutable nested workflow fields; exclude any request-only attributes.
    config = NodeConfig.model_validate(config.model_dump(include=set(NodeConfig.model_fields)))
    _check_keys(config, keys)
    if config.kind == 'language':
        return {
            'LANGUAGE_PROVIDER': 'custom',
            'CUSTOM_LLM_API_BASE': config.base_url,
            'CUSTOM_LLM_MODEL': config.model,
            'CUSTOM_LLM_API_KEY': keys[0] if keys else '',
            'CUSTOM_LLM_THINKING_MODE': config.thinking,
            'CUSTOM_LLM_REASONING_COMPAT': '1' if config.reasoning_compat else '0',
            'CUSTOM_LLM_REPLY_TIMEOUT': str(config.reply_timeout),
        }
    return {
        'VIDEO_API_BASE_URL': config.base_url,
        'VIDEO_PROTOCOL': config.protocol,
        'VIDEO_MODEL': config.model,
        'VIDEO_RH_WORKFLOW': json.dumps(config.workflow.model_dump(), ensure_ascii=True, allow_nan=False),
        'VIDEO_SUBMIT_PATH': config.submit_path,
        'VIDEO_QUERY_PATH': config.query_path,
        'VIDEO_UPLOAD_PATH': config.upload_path,
        'VIDEO_API_KEY': keys[0],
        'VIDEO_API_KEYS': ','.join(keys[1:]),
        'VIDEO_RESOLUTION': config.resolution,
        'VIDEO_CONCURRENCY_MODE': config.concurrency_mode,
        'VIDEO_PER_KEY_CONCURRENCY': str(config.per_key_concurrency),
        'VIDEO_TOTAL_CONCURRENCY': str(config.total_concurrency),
    }


def _legacy_int(raw: str | None, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(raw or default)))
    except ValueError:
        return default


def current_config(kind: str, *, include_inactive: bool = False) -> dict | None:
    """Read the live process environment loaded by OCV. Secrets for local storage only."""
    get = os.environ.get
    try:
        if kind == 'language':
            provider = get('LANGUAGE_PROVIDER') or get('GEMINI_PROVIDER', '')
            if not include_inactive and provider.strip().lower() != 'custom':
                return None
            key = get('CUSTOM_LLM_API_KEY', '').strip()
            keys = [key] if key else []
            config = NodeConfig(
                kind='language', name='当前语言接口', base_url=get('CUSTOM_LLM_API_BASE', ''),
                model=get('CUSTOM_LLM_MODEL', ''), thinking=get('CUSTOM_LLM_THINKING_MODE', '').strip().lower() or 'follow',
                reasoning_compat=get('CUSTOM_LLM_REASONING_COMPAT', '1') == '1',
                reply_timeout=_legacy_int(get('CUSTOM_LLM_REPLY_TIMEOUT'), 120, 10, 600),
            )
        elif kind == 'video':
            keys = _unique_keys([get('VIDEO_API_KEY', ''), get('VIDEO_API_KEYS', '')])
            if not keys or not get('VIDEO_API_BASE_URL', '').strip():
                return None
            protocol = get('VIDEO_PROTOCOL') or 'async_task'
            workflow = json.loads(get('VIDEO_RH_WORKFLOW') or '{}') if protocol == 'runninghub_workflow' else {}
            config = NodeConfig(
                kind='video', name='当前视频接口', base_url=get('VIDEO_API_BASE_URL'),
                protocol=protocol, model=get('VIDEO_MODEL') or _VIDEO_DEFAULT,
                resolution=get('VIDEO_RESOLUTION', '').strip().lower() or '720p',
                concurrency_mode='manual' if get('VIDEO_CONCURRENCY_MODE', '').lower() == 'manual' else 'auto',
                per_key_concurrency=_legacy_int(get('VIDEO_PER_KEY_CONCURRENCY'), 3 if protocol == 'ark' else 1, 1, 8),
                total_concurrency=_legacy_int(get('VIDEO_TOTAL_CONCURRENCY'), 3, 1, 32),
                workflow=workflow,
                **{name: get('VIDEO_' + name.upper()) for name in ('submit_path', 'query_path', 'upload_path')
                   if get('VIDEO_' + name.upper())},
            )
        else:
            return None
        _check_keys(config, keys)
        return {**config.model_dump(), 'api_keys': keys}
    except (ValueError, RecursionError):
        # Never expose malformed legacy values (including keys or workflow JSON) to clients.
        return None
