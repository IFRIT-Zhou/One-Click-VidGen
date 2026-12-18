"""Opt-in, authenticated production handoff. Never starts model/media jobs."""
from __future__ import annotations

import copy
import re
import math
import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import require_user
from . import video_studio as studio
from .video_plan import normalize_shots
from .video_group_repair import validate_group_structure
from .video_motion_plan import normalize_motion_plan, render_motion_action, prompt_plan_issues
from .video_agents import audit_storyboard

router = APIRouter(prefix='/api/codex-bridge', tags=['Codex production bridge'])
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ROOT = PROJECT_ROOT / 'workspace' / 'codex_bridge'
PLUGIN_ID = 'codex_bridge'
DRAFT_FIELDS = set('project_name script content_mode video_orientation visual_style_prompt global_character_prompt story_environment_prompt reference_image_ids reference_image_notes reference_image_labels reference_image_kinds tts_engine tts_voice_id tts_speed tts_emotion tts_emotion_weight cluster_voice_type cluster_voice_id qwen_tts_voice qwen_tts_instructions image_resolution video_render_variant video_generation_backend comfyui_profile_id dynamic_text_mode scene_references_enabled'.split())
DRAFT_SERVER_PARAMETERS = {'dynamic_video': True, 'step_mode': True,
                           'dynamic_auto_advance': False, 'skip_tts': False}


def draft_parameters_schema(schema):
    # Resolve lazily: main imports this router, but defines GenerateRequest
    # before OpenAPI/schema generation. Keep types/limits tied to native inputs.
    from .main import GenerateRequest
    native = GenerateRequest.model_json_schema()['properties']
    properties = {key: copy.deepcopy(native[key]) for key in sorted(DRAFT_FIELDS)}
    for key in ('project_name', 'script'):
        properties[key].pop('default', None)
        properties[key].update(minLength=1, pattern=r'\S')
    properties['script']['maxLength'] = 12000
    properties['content_mode']['default'] = 'general'
    schema.update(type='object', properties=properties, required=['project_name', 'script'],
                  additionalProperties=False,
                  description='仅提交此处列出的可写初始参数。读取草稿的 parameters 是结果快照，不能原样回传；'
                              'dynamic_video、step_mode、dynamic_auto_advance、skip_tts 由服务端设置，不得提交。')
    schema['x-server-managed-fields'] = {
        key: {'readOnly': True, 'const': value, 'description': '服务端自动设置；不属于可写参数'}
        for key, value in DRAFT_SERVER_PARAMETERS.items()}


class StrictModel(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Draft(StrictModel):
    # Caller-chosen UUID makes retry after an uncertain network response safe.
    id: str = Field(pattern=r'^[a-f0-9]{32}$')
    revision: int = Field(default=0, ge=0)
    parameters: dict[str, Any] = Field(json_schema_extra=draft_parameters_schema)


class DraftArchive(StrictModel):
    revision: int = Field(ge=1)
    archived: bool


_TEXT_ENTRY = {'type': 'object', 'additionalProperties': False, 'required': ['text', 'owner', 'container'],
               'properties': {'text': {'type': 'string', 'maxLength': 80, 'description': '画面上出现的原文短字'},
                              'owner': {'type': 'string', 'maxLength': 160,
                                        'description': '这句字属于谁：participants 中的名字，或“画面标注”'},
                              'container': {'type': 'string', 'maxLength': 80,
                                            'description': '字出现在哪：对话气泡、手机屏幕、招牌、画面标注…'}}}
MOTION_PLAN_SCHEMA = {
    'type': 'object',
    'description': ('动态镜头的分阶段方案（version 2）。画面上可出现的字只能来自 beats[].texts 与 reference_texts；'
                    'image_prompt 须逐字写出 reference_participants 的名字及 reference_texts 每条的 text/owner/container；'
                    'video_prompt 须逐字写出 participants 的名字及全部阶段 texts 的 text/owner/container。'),
    'required': ['version', 'scene_anchor', 'participants', 'beats', 'reference_beat', 'reference_visual',
                 'reference_participants', 'reference_texts'],
    'properties': {
        'version': {'const': 2},
        'scene_anchor': {'type': 'string', 'maxLength': 2000, 'description': '本镜固定的空间与构图基础'},
        'participants': {'type': 'array', 'maxItems': 12, 'items': {'type': 'string', 'maxLength': 160},
                         'description': '本镜全部主体名称（人物、物体、图形），不重复'},
        'beats': {'type': 'array', 'minItems': 1, 'maxItems': 6, 'description': '按时间顺序的阶段，通常 2～4 个',
                  'items': {'type': 'object', 'additionalProperties': False, 'required': ['action', 'texts'],
                            'properties': {'action': {'type': 'string', 'maxLength': 4000,
                                                      'description': '这一阶段可见的变化：谁做什么、出现或消失什么'},
                                           'texts': {'type': 'array', 'maxItems': 4, 'items': _TEXT_ENTRY,
                                                     'description': '这一阶段画面上的字；上一阶段的字没列在这里就视为消失'}}}},
        'reference_beat': {'type': 'integer', 'minimum': 1, 'description': '核心分镜图对应第几个阶段（从 1 开始）'},
        'reference_visual': {'type': 'string', 'maxLength': 6000, 'description': '核心分镜图画面的具体描述（不能只写“图1”）'},
        'reference_participants': {'type': 'array', 'maxItems': 12, 'items': {'type': 'string', 'maxLength': 160},
                                   'description': '核心分镜图里出现的主体，必须是 participants 的子集'},
        'reference_texts': {'type': 'array', 'maxItems': 12, 'items': _TEXT_ENTRY,
                            'description': '核心分镜图上出现的字；owner 必须在 reference_participants 中或为“画面标注”'},
    },
}


class SpeechTurn(StrictModel):
    source_text: str = Field(min_length=1, max_length=2000, description='可在本镜字幕中逐字定位的短原文')
    speaker: str = Field(default='', max_length=200, description='原文中的发言者或想法持有者（不是配音者）')
    addressee: str = Field(default='', max_length=200)
    mode: Literal['spoken', 'thought', 'quoted', 'narration', 'unknown'] = 'unknown'
    on_screen: Literal['dialogue', 'thought', 'none', 'uncertain'] = Field(
        default='uncertain', description='dialogue/thought 表示画面角色要说出或想到它；引用与旁白为 none')
    certainty: Literal['explicit', 'contextual', 'uncertain'] = 'uncertain'
    basis: str = Field(default='', max_length=1200, description='一句原文或用户设定依据')


class ShotSemantic(StrictModel):
    message: str = Field(default='', max_length=3000, description='本镜要让观众明白什么')
    source_basis: str = Field(default='', max_length=3000)
    fact_status: Literal['fact', 'hypothetical', 'metaphorical', 'quoted', 'question', ''] = ''
    progression: str = Field(default='', max_length=3000)
    continuity_requirement: str = Field(default='', max_length=3000)
    speech_mode: Literal['none', 'dialogue', 'mixed', 'uncertain'] | None = Field(
        default=None, description='none=纯旁白说明，不加说话人、气泡或张嘴')
    speech_turns: list[SpeechTurn] = Field(default_factory=list, max_length=32)
    attribution_correction: str = Field(default='', max_length=2000, description=(
        '改动已确认的发言归属（换说话人、改为旁白、清空等）时必填：写明原文或用户设定依据；不改归属时不要填'))


class Shot(StrictModel):
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    slide_ids: list[str] = Field(min_length=1, max_length=1000)
    kind: Literal['static', 'video']
    intent: str = Field(min_length=1, max_length=3000)
    image_prompt: str = Field(min_length=1, max_length=20000)
    reference_ids: list[str] = Field(default_factory=list, max_length=8)
    motion_plan: dict[str, Any] = Field(default_factory=dict, json_schema_extra=MOTION_PLAN_SCHEMA)
    video_prompt: str = Field(default='', max_length=20000)
    evidence: str = Field(default='', max_length=6000)
    semantic: ShotSemantic | None = Field(default=None, description='可选：本镜语义与发言归属；提交后 OCV 据此核对画面文字归属')


class Plan(StrictModel):
    revision: int = Field(ge=1)
    timeline_token: str = Field(pattern=r'^[a-f0-9]{64}$')
    audio_confirmed: Literal[True]
    shots: list[Shot] = Field(min_length=1, max_length=500)


class AudioHandoff(StrictModel):
    job_id: str = Field(min_length=1, max_length=80)
    audio_confirmed: Literal[True]


class ImageReferenceContext(StrictModel):
    use_current_image: bool = False
    use_scene_reference: bool = True


class ShotPatch(StrictModel):
    id: str = Field(pattern=r'^[A-Za-z0-9_-]{1,80}$')
    kind: Literal['static', 'video'] | None = Field(default=None, description='切换动静；改为 video 须同时（或已有）提供 motion_plan')
    semantic: ShotSemantic | None = None
    intent: str | None = Field(default=None, min_length=1, max_length=3000)
    image_prompt: str | None = Field(default=None, min_length=1, max_length=20000)
    reference_ids: list[str] | None = Field(default=None, max_length=4)
    image_reference_context: ImageReferenceContext | None = None
    motion_plan: dict[str, Any] | None = Field(default=None, json_schema_extra=MOTION_PLAN_SCHEMA)
    video_prompt: str | None = Field(default=None, max_length=20000)
    evidence: str | None = Field(default=None, max_length=6000)
    image_upload_id: str | None = Field(default=None, pattern=r'^img_[a-f0-9]{64}$')

    @model_validator(mode='after')
    def explicit_values(self):
        fields = self.model_fields_set - {'id'}
        if not fields or any(getattr(self, key) is None for key in fields):
            raise ValueError('每镜至少提供一个修改字段；省略表示保持原值，不接受 null')
        return self


class ShotPatches(StrictModel):
    revision: int = Field(ge=1)
    timeline_token: str = Field(pattern=r'^[a-f0-9]{64}$')
    audio_confirmed: Literal[True]
    shots: list[ShotPatch] = Field(min_length=1, max_length=500)


def plugin_valid(folder: Path) -> bool:
    try:
        root = (PROJECT_ROOT / 'plugins').resolve()
        folder.resolve().relative_to(root)
        if (folder / 'plugin.json').stat().st_size > 256 * 1024:
            return False
        data = json.loads((folder / 'plugin.json').read_text(encoding='utf-8-sig'))
        return (folder.name == PLUGIN_ID and data.get('id') == PLUGIN_ID and
                data.get('manifest_version') == 1 and data.get('type') == 'production_bridge')
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def enabled():
    folder = PROJECT_ROOT / 'plugins' / PLUGIN_ID
    return plugin_valid(folder) and not (folder / 'disabled').exists()


def user_for(request):
    user = require_user(request)
    if not enabled():
        raise HTTPException(404, 'AI 制作桥未安装或已停用，请在插件与设置中启用')
    return user


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_record(path):
    # Do not call studio.read here: its recovery hooks can change a project.
    try:
        return json.loads((path / 'record.json').read_text(encoding='utf-8-sig'))
    except FileNotFoundError as exc:
        raise HTTPException(404, '项目不存在') from exc


def timeline_token(record, path):
    audio = str(record.get('audio') or '')
    candidate = (path / audio).resolve()
    stamp = None
    if audio and path.resolve() in candidate.parents and candidate.is_file():
        stat = candidate.stat()
        stamp = [stat.st_size, stat.st_mtime_ns]
    return digest({'scenes': record.get('scenes'), 'audio': audio, 'stamp': stamp,
                   'narration_groups': record.get('narration_groups', [])})


def brief(record):
    return {key: record.get(key) for key in ('id', 'revision', 'status', 'updated_at')} | {
        'name': record.get('settings', {}).get('name', ''), 'shot_count': len(record.get('shots', [])),
        'source_job_id': record.get('source_project', {}).get('id', '')}


def compact_pack(record, path):
    from .codex_scene_management import scene_pack
    from .codex_image_generation import effective
    keys = ('id', 'slide_ids', 'kind', 'intent', 'image_prompt', 'video_prompt', 'motion_plan', 'reference_ids',
            'image_material_numbers_bound', 'image_prompt_out_of_sync', 'image_status', 'video_status', 'prompt_refresh_note',
            'design_needs_review')
    parameters = record.get('creation_parameters') or {}
    limit = video_limit(record)
    scenes = record.get('scenes', [])
    context = record.get('context') if isinstance(record.get('context'), dict) else {}
    return {'schema_version': 1, **brief(record), 'timeline_token': timeline_token(record, path),
            'settings': {k: record.get('settings', {}).get(k) for k in ('style', 'characters', 'world', 'ratio')},
            # What the planning rules depend on; never secrets or provider credentials.
            'direction': {'dynamic_text_mode': parameters.get('dynamic_text_mode') or 'text_assisted',
                          'content_mode': parameters.get('content_mode') or '',
                          'video_backend': parameters.get('video_generation_backend') or '',
                          'presenter_mode': bool(parameters.get('presenter_mode')),
                          'presenter_reference_id': parameters.get('presenter_reference_id') or ''},
            'limits': {'max_video_seconds': limit, 'max_reference_ids_full_plan': 8,
                       'max_reference_ids_patch': 4, 'max_plan_images_per_shot': 9},
            # cut_allowed_before=false: a real gap precedes this subtitle, so it must stay in the previous shot.
            'subtitles': [{k: row.get(k) for k in ('slide_id', 'start', 'end', 'text')} |
                          {'cut_allowed_before': i == 0 or abs(float(row.get('start') or 0) - float(scenes[i - 1].get('end') or 0)) <= 0.03}
                          for i, row in enumerate(scenes)],
            # Earlier full-text understanding (only when OCV's own planner ran); write your own when absent.
            'story_context': {k: context[k] for k in ('story_type', 'logline', 'theme', 'narrative_tone', 'characters',
                                                      'continuity_rules', 'speech_attribution') if k in context},
            'narration_groups': record.get('narration_groups', []),
            'effective_image_config': effective(record),
            'references': [{k: row.get(k, '') for k in ('id', 'label', 'description', 'kind', 'source')} |
                           {'url': f"/api/codex-bridge/projects/{record['id']}/references/{row['id']}"}
                           for row in studio._material_references(record)],
            'shots': [{k: row.get(k) for k in keys if k in row} for row in record.get('shots', [])],
            'scene_assets': scene_pack(record),
            'scene_history': record.get('codex_bridge', {}).get('scene_history', []),
            'scene_bindings': [{'id': s['id'], 'scene_id': s.get('scene_reference_id'),
                                'disabled': bool(s.get('scene_reference_disabled'))} for s in record.get('shots', [])],
            'evidence': record.get('codex_bridge', {}).get('evidence', {}),
            'audio_url': f"/api/video-studio/{record['id']}/audio" if record.get('audio') else None,
            'rules': ['配音须由用户确认；字幕只读，按 slide_id 完整顺序覆盖一次',
                      f'动态镜头最长 {limit} 秒（本项目视频通道上限，见 limits.max_video_seconds）；静态镜头不限；不要自行计算或提交时间戳',
                      '不得在字幕间空隙切镜（会造成合成时间缺口），将空隙两侧字幕放入同镜',
                      '完整导入只用于无素材草案；已有素材使用 patch-validate/patch-apply 局部返修，不会生成素材',
                      '局部返修提示词图号按 reference_ids 的本次选中顺序；完整导入按项目图号',
                      '结构校验不等于内容审核；事实、素材身份与授权由创作流程单独核对']}


@router.get('/info')
def info(request: Request):
    user_for(request)
    return {'version': 1, 'name': 'AI 制作桥', 'client_path': str(PROJECT_ROOT / 'plugins' / PLUGIN_ID / 'ocv_bridge.py'),
            'skill_path': str(PROJECT_ROOT / 'plugins' / PLUGIN_ID / 'skills' / 'ocv-production-bridge' / 'SKILL.md'),
            'guide_url': '/api/codex-bridge/guide',
            'ai_guide_path': str(PROJECT_ROOT / 'plugins' / PLUGIN_ID / 'AI_GUIDE.md'),
            'ai_guide_url': '/api/codex-bridge/ai-guide',
            'ai_start': 'MCP 先调用 ocv_guide(topic="start")；旧桥接先读取 ai-guide，再查询 schema。',
            'capabilities': ['drafts', 'draft_archive', 'audio_handoff', 'compact_pack', 'validate', 'apply', 'shot_patch', 'scene_management', 'image_generation',
                             'shot_pack', 'project_image_upload', 'atomic_shot_image_patch', 'reference_preview', 'patch_verification'],
            'plugin_version': '1.6.0', 'max_image_concurrency': 7, 'upstream_task_cancel_supported': False,
            'image_capabilities': ['image_redraw', 'image_edit_current', 'image_batch', 'image_generation_config', 'image_batch_pause', 'image_cancel_pending'],
            'generates_media': True, 'generation_requires_confirmation': True, 'schema_url': '/api/codex-bridge/schema'}


@router.get('/guide')
def guide(request: Request):
    user_for(request)
    path = PROJECT_ROOT / 'plugins' / PLUGIN_ID / 'skills' / 'ocv-production-bridge' / 'SKILL.md'
    try:
        content = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError as exc:
        raise HTTPException(404, '制作桥使用指南缺失，请检查更新是否完整') from exc
    return {'name': 'ocv-production-bridge', 'skill_path': str(path), 'content': content}


@router.get('/ai-guide')
def ai_guide(request: Request, topic: Literal['start', 'capabilities', 'creation', 'protocol', 'assets', 'motion', 'workflows', 'audio', 'references', 'recovery', 'bridge', 'all'] = 'start'):
    user_for(request)
    from plugins.codex_bridge.ocv_mcp.guidance import read_guide
    try:
        return read_guide(topic, path=PROJECT_ROOT / 'plugins' / PLUGIN_ID / 'AI_GUIDE.md')
    except (OSError, ValueError) as exc:
        raise HTTPException(404, 'AI 制作说明书缺失或不完整，请检查更新') from exc


@router.get('/schema')
def schema(request: Request):
    user_for(request)
    from .codex_scene_management import SceneEdit
    from .codex_image_generation import ImageGenerate, ImageBatch, GenerationSettings, BatchControl
    return {'image_generate': ImageGenerate.model_json_schema(), 'scene_edit': SceneEdit.model_json_schema(), 'plan': Plan.model_json_schema(), 'draft': Draft.model_json_schema(), 'shot_patch': ShotPatches.model_json_schema(),
            'image_batch': ImageBatch.model_json_schema(), 'generation_settings': GenerationSettings.model_json_schema(),
            'image_batch_control': BatchControl.model_json_schema(),
            'draft_fields': sorted(DRAFT_FIELDS),
            'draft_server_managed_fields': dict(DRAFT_SERVER_PARAMETERS),
            'motion_plan_schema': MOTION_PLAN_SCHEMA,
            'problem_format': '校验失败时一次返回全部问题：problems=[{shot_id, field, rule, message}]；shot_id 为 null 表示整体问题。errors 为同内容的文字列表。',
            'motion_example': {'version': 2, 'scene_anchor': '固定构图，显示本镜空间关系',
                'participants': ['主体'], 'reference_participants': ['主体'], 'reference_texts': [],
                'reference_beat': 1, 'reference_visual': '主体处于初始状态',
                'beats': [{'action': '主体发生本镜所需的可见变化，镜头保持稳定', 'texts': []}]},
            'text_entry_example': {'text': '短标签', 'owner': '主体', 'container': '画面标注'},
            'notes': ['image_prompt 须逐字写出 reference_participants 的名字及 reference_texts 每条的 text、owner、container；video_prompt 须逐字写出 participants 的名字及全部阶段 texts 的 text、owner、container。',
                      '动态镜头时长上限按项目视频通道（pack.limits.max_video_seconds），不是固定 15 秒。',
                      'draft.parameters 只接受 draft_fields；读取结果中的 draft_server_managed_fields 不得回传，即使值未变。',
                      '静态镜头不填 motion_plan/video_prompt。动态必须填写 motion_plan。',
                      'shot_patch 只提交稳定 id 与要改的字段；可显式切换 kind（改为 video 须有 motion_plan 且不超时长上限；改为 static 时旧视频与旧导出进入历史）；禁止字幕边界、时间、素材路径和生成设置。',
                      'semantic 只提交要改的字段，未提交的字段保持原值；改动已确认的发言归属须同时填写 semantic.attribution_correction 写明依据。',
                      '局部返修 image_prompt 图号按本次 reference_ids 顺序；更换引用必须同时提交提示词。',
                      'reference_ids 支持 project、redraw 和 image-upload 返回的当前项目暂存 ID；上传不改版本，提交绑定时纳入素材库。',
                      '局部返修优先 shot-pack，参考图只读预检用 references-preview（不受生成阶段或 API 配置限制）。',
                      'image_upload_id 可与提示词、参考绑定、动态方案一起 patch-apply；一次版本更新，旧图保留。只替换图片时可仅提交此字段。',
                      'patch-apply 已含校验、备份和回读；直接检查 verification 与 readback_verified，无须再获取全片 pack。',
                      '修改 motion_plan 但省略 video_prompt 时会确定性重编视频提示词，不沿用旧文本。',
                      'video_prompt 可省略，工具按阶段方案生成；不会调用 LLM。',
                      'evidence 可保存来源位置、创作依据及表述边界，不会放进画面提示词。',
                      '参考音色用 tts_voice_id=upload:<素材id>，不能当成品旁白。']}


@router.get('/drafts')
def drafts(request: Request, include_archived: bool = False):
    user = user_for(request)
    with studio.LOCK:
        items = [read_record(p.parent) for p in (ROOT / str(user['id']) / 'drafts').glob('*/record.json')]
    return {'items': sorted([{'id': r['id'], 'revision': r['revision'], 'name': r['parameters']['project_name'],
                              'archived': bool(r.get('archived', False)),
                              'updated_at': r['updated_at']} for r in items
                            if include_archived or not r.get('archived', False)], key=lambda r: r['updated_at'], reverse=True)}


def draft_path(user, identity):
    # Reuse the host's strict identity validation, but store outside video tasks.
    studio.directory(user, identity)
    return ROOT / str(user) / 'drafts' / identity


@router.get('/drafts/{identity}')
def draft_get(identity: str, request: Request):
    user = user_for(request)
    with studio.LOCK:
        return read_record(draft_path(user['id'], identity))


@router.put('/drafts')
def draft_put(data: Draft, request: Request):
    user = user_for(request)
    from .main import GenerateRequest, list_uploads
    unknown = set(data.parameters) - DRAFT_FIELDS
    if unknown:
        managed = unknown.intersection(DRAFT_SERVER_PARAMETERS)
        detail = '不支持的初始参数：' + ', '.join(sorted(unknown))
        if managed:
            detail += '；以下字段由服务端自动设置，不得提交：' + ', '.join(sorted(managed))
        raise HTTPException(422, detail)
    raw = dict(data.parameters)
    raw.update(DRAFT_SERVER_PARAMETERS)
    raw.setdefault('content_mode', 'general')
    try:
        checked = GenerateRequest(**raw).model_dump()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not checked['project_name'].strip() or not checked['script'].strip() or len(checked['script']) > 12000:
        raise HTTPException(422, '请提供项目名和1～12000字符口播稿')
    assets = {a['id']: a for a in list_uploads(int(user['id']))}
    for identity in checked['reference_image_ids']:
        if identity not in assets or assets[identity].get('kind') != 'image':
            raise HTTPException(422, f'参考素材不属于当前用户或不存在：{identity}')
    voice = checked['tts_voice_id']
    if voice.startswith('upload:') and (voice[7:] not in assets or assets[voice[7:]].get('kind') != 'audio'):
        raise HTTPException(422, '参考音色素材不存在')
    # Store only declared inputs; no API keys, inherited account routing or server defaults.
    params = {k: checked[k] for k in raw}
    with studio.LOCK:
        path = draft_path(user['id'], data.id)
        old = read_record(path) if (path / 'record.json').exists() else None
        if old and old['parameters'] == params and data.revision in (old['revision'], old['revision'] - 1):
            return old | {'generation_started': False}
        if (old['revision'] if old else 0) != data.revision:
            raise HTTPException(409, '草稿已被修改，请重新读取 revision')
        result = {'id': data.id, 'revision': data.revision + 1, 'parameters': params,
                  'archived': bool(old and old.get('archived', False))}
        studio.save(path, result)
        return result | {'generation_started': False}


@router.put('/drafts/{identity}/archive')
def draft_archive(identity: str, data: DraftArchive, request: Request):
    user = user_for(request)
    with studio.LOCK:
        path = draft_path(user['id'], identity)
        record = read_record(path)
        if record['revision'] != data.revision:
            raise HTTPException(409, '草稿已被修改，请刷新后再操作')
        if bool(record.get('archived', False)) != data.archived:
            record['archived'] = data.archived
            record['revision'] += 1
            studio.save(path, record)
        return record | {'generation_started': False}


@router.get('/projects')
def projects(request: Request):
    user = user_for(request)
    with studio.LOCK:
        rows = [brief(read_record(p.parent)) for p in (studio.ROOT / str(user['id'])).glob('*/record.json')]
    return {'items': sorted(rows, key=lambda r: r.get('updated_at') or 0, reverse=True)}


@router.get('/audio-tasks')
def audio_tasks(request: Request, page: int = 1):
    user = user_for(request)
    from .pipeline import store
    from .video_sources import source_readiness
    data = store.list_page(user_id=int(user['id']), page=page, page_size=100)
    return {'page': page, 'total_pages': data.get('total_pages', 1), 'items': [
        {'id': r['id'], 'name': r.get('request', {}).get('project_name', ''),
         'status': r.get('status'), 'message': r.get('message', ''),
         **source_readiness(int(user['id']), r['id'], include_snapshot=False)}
        for r in data['jobs'] if r.get('request', {}).get('dynamic_video')]}


@router.get('/audio-tasks/{job_id}/readiness')
def audio_task_readiness(job_id: str, request: Request):
    from .video_sources import source_readiness
    return source_readiness(int(user_for(request)['id']), job_id)


@router.post('/from-audio')
def from_audio(data: AudioHandoff, request: Request):
    user = user_for(request)
    with studio.LOCK:
        # This host operation commits already-produced audio, not TTS generation.
        existing = studio.find_audio_storyboard(user['id'], data.job_id)
        record = (studio.sync_edited_audio(existing['id'], studio.Review(revision=existing['revision']), request)
                  if existing else studio.import_new_project(studio.ImportProject(job_id=data.job_id, from_audio_task=True), user))
        # Never auto-generate when opening an originally one-click task.
        if record.get('creation_parameters', {}).get('dynamic_auto_advance'):
            studio.editable(record, record['revision'])
            record['creation_parameters']['dynamic_auto_advance'] = False
            record['revision'] += 1
            studio.save(studio.directory(user['id'], record['id']), record)
        return compact_pack(record, studio.directory(user['id'], record['id']))


@router.get('/projects/{identity}/pack')
def pack(identity: str, request: Request):
    user = user_for(request)
    with studio.LOCK:
        path = studio.directory(user['id'], identity)
        return compact_pack(read_record(path), path)


@router.get('/projects/{identity}/references/{reference_id}')
def reference(identity: str, reference_id: str, request: Request):
    from fastapi.responses import FileResponse
    user = user_for(request)
    path = studio.directory(user['id'], identity)
    record = read_record(path)
    row = next((r for r in studio._material_references(record) if r['id'] == reference_id), None)
    target = (path / str((row or {}).get('file', ''))).resolve()
    if not row or path.resolve() not in target.parents or not target.is_file():
        raise HTTPException(404, '参考图不存在')
    return FileResponse(target)


def file_hash(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def check_edit_context(record, path, data, user_id=None, *, allow_image_edits=False):
    studio.editable(record, data.revision, allow_image_edits=allow_image_edits)
    audio = (path / str(record.get('audio') or '')).resolve()
    if not record.get('audio') or path.resolve() not in audio.parents or not audio.is_file():
        raise ValueError('缺少真实配音文件，请完成配音并确认后再规划')
    source_job_id = record.get('source_project', {}).get('id')
    if source_job_id:
        from .tts_editor import tts_editor
        if tts_editor.status(source_job_id).get('status') == 'running':
            raise HTTPException(409, '来源配音仍在修改，请完成并同步配音后重新读取资料包')
        if user_id is not None:
            try:
                source = tts_editor._project_dir(source_job_id, int(user_id))
                scenes = studio.parse_srt((source / 'other' / '最终字幕.srt').read_text(encoding='utf-8-sig'))
                same = scenes == record['scenes'] and file_hash(source/'input'/'配音.wav') == file_hash(audio)
            except (OSError, ValueError) as exc:
                raise HTTPException(409, '无法核实来源配音，请先保存配音编辑并同步') from exc
            if not same:
                raise HTTPException(409, '来源配音或字幕已修改但尚未同步，请先保存配音编辑或 from-audio，再重新读取资料包')
    if timeline_token(record, path) != data.timeline_token:
        raise HTTPException(409, '配音或字幕已改变，请重新导出资料包')
    if str(path) in studio.ACTIVE:
        raise HTTPException(409, '项目仍在后台运行，请等待完成后再导入')


class PlanProblems(ValueError):
    """All problems found in one pass, each tied to a shot, field and rule so an AI can fix them in one go."""
    def __init__(self, problems):
        self.problems = problems
        super().__init__('；'.join(p['message'] for p in problems))


def _problem(shot_id, field, rule, message):
    return {'shot_id': shot_id, 'field': field, 'rule': rule, 'message': message}


def _guess_field(message):
    for key in ('image_prompt', 'video_prompt', 'motion_plan', 'reference_ids', 'intent'):
        if key in message:
            return key
    if '动态阶段' in message or '核心参考图' in message or '阶段' in message:
        return 'motion_plan'
    if '参考图' in message or '参考素材' in message:
        return 'reference_ids'
    if '表达目的' in message:
        return 'intent'
    return None


def _audit_problems(exc):
    """audit_storyboard reports [(shot_id, [problems])] inside its message; split it per shot."""
    import ast
    text = str(exc)
    try:
        failures = ast.literal_eval(text.split('：', 1)[1])
        return [_problem(sid, _guess_field(m), 'final_audit', f'{sid}：{m}') for sid, messages in failures for m in messages]
    except (IndexError, ValueError, SyntaxError, TypeError):
        return [_problem(None, None, 'final_audit', text)]


def coverage_problems(rows, scenes):
    """Which shot breaks subtitle coverage, instead of one generic sentence."""
    order = [s['slide_id'] for s in scenes]
    index = {sid: i for i, sid in enumerate(order)}
    problems, owner, ids = [], {}, set()
    for row in rows:
        sid = row['id']
        if sid in ids:
            problems.append(_problem(sid, 'id', 'unique_id', f'{sid} 镜头 ID 重复'))
        ids.add(sid)
        unknown = [x for x in row['slide_ids'] if x not in index]
        if unknown:
            problems.append(_problem(sid, 'slide_ids', 'known_subtitles', f'{sid} 引用了不存在的字幕：' + '、'.join(unknown[:5])))
        for x in row['slide_ids']:
            if x in owner and x in index:
                where = '本镜内' if owner[x] == sid else f'与 {owner[x]}'
                problems.append(_problem(sid, 'slide_ids', 'no_duplicates', f'{sid} {where}重复包含字幕 {x}'))
            owner.setdefault(x, sid)
    missing = [x for x in order if x not in owner]
    if missing:
        problems.append(_problem(None, 'slide_ids', 'full_coverage', f'有 {len(missing)} 条字幕没有分到任何镜头：'
                                 + '、'.join(missing[:8]) + ('…' if len(missing) > 8 else '')))
    last, last_id = -1, None
    for row in rows:
        positions = [index[x] for x in row['slide_ids'] if x in index]
        if not positions:
            continue
        if positions != list(range(positions[0], positions[0] + len(positions))):
            problems.append(_problem(row['id'], 'slide_ids', 'contiguous', f"{row['id']} 的字幕不连续或顺序错乱；一镜只能包含相邻的连续字幕"))
        if positions[0] <= last:
            problems.append(_problem(row['id'], 'slide_ids', 'in_order', f"{row['id']} 的字幕排在上一镜 {last_id} 之前或与其交叠；镜头须按字幕顺序排列"))
        last, last_id = max(last, positions[-1]), row['id']
    if not problems:
        try:
            validate_group_structure(rows, scenes)
        except ValueError as exc:
            problems.append(_problem(None, 'shots', 'structure', str(exc)))
    return problems


def resolve_semantic(sid, base, provided, source_rows):
    """Merge an AI-written semantic block onto what is already known for this shot.

    Fields the AI did not send are kept (an empty or partial block never wipes a confirmed speaker);
    changing a confirmed attribution needs attribution_correction, exactly like the built-in planner.
    Returns (semantic, correction, missing_anchors)."""
    from .video_speech import compact, normalize_turns, reconcile_core_attribution
    base = narration_only(copy.deepcopy(base or {}))
    if not provided:
        return base, '', []
    provided = dict(provided)
    correction = str(provided.pop('attribution_correction', '') or '').strip()
    source_text = ''.join(str(x.get('text') or '') for x in source_rows)
    merged = {**base, **{k: v for k, v in provided.items() if k not in ('speech_turns', 'speech_mode')}}
    missing = []
    if 'speech_turns' in provided:
        turns = provided['speech_turns'] or []
        found = {compact(t['source_text']) for t in normalize_turns(turns, source_text)}
        missing = [t['source_text'] for t in turns if compact(t.get('source_text')) not in found]
        merged['speech_turns'] = turns
    else:
        merged.pop('speech_turns', None)  # reconcile restores the confirmed record
    if provided.get('speech_mode') is not None:
        merged['speech_mode'] = provided['speech_mode']
    else:
        merged.pop('speech_mode', None)
    if missing:
        return merged, correction, missing
    candidate = {'semantic': merged, 'attribution_correction': correction}
    reconcile_core_attribution({'id': sid, 'semantic': base, 'source_subtitles': source_rows}, candidate)
    return narration_only(candidate['semantic']), correction, []


def narration_only(semantic):
    """speech_mode=none means nobody speaks on screen: drop leftover turns (same as the built-in inherit)."""
    if (semantic or {}).get('speech_mode') == 'none':
        semantic = {**semantic, 'speech_turns': []}
    return semantic


# A picture number needs an explicit picture marker (图 / 图片 / 图像): “按照16:9构图”“按照3列排版” are not pictures.
# A bare number may only continue a list (“参照图1、2和图7”) and must not be a size or layout (“3列”“16:9”).
_MARK = r'(?:(?:图片|图像)\s*图?|图)\s*'
# After an explicit “图N” ordinary punctuation is fine (“参照图2：保留衣色”“参照图1.”); only a ratio continues it.
_MARKED_END = r'(?!\d)(?![:：/×xX]\s*\d)'
# A bare listed number must not be a size or layout unit (“参照图1、3列排版”).
_BARE_END = r'(?![\d:：/.×xX*%列行栏张个页格比])'
_REFERENCE = re.compile(
    r'(?:参考|参照|对照|沿用|按照|依照)\s*' + _MARK + r'(\d{1,2})' + _MARKED_END +
    r'((?:\s*[、和及与]\s*(?:' + _MARK + r'\d{1,2}' + _MARKED_END + r'|\d{1,2}' + _BARE_END + r')'
    r'|\s*[，,]\s*' + _MARK + r'\d{1,2}' + _MARKED_END + r')*)')
_NEGATION = re.compile(r'(?:不|无需|无须|不必|不要|别|勿|禁止|避免)\s*(?:再|要|必|用)?\s*$')


def reference_numbers(prompt):
    """Picture numbers a prompt asks to follow. Each mention is judged on its own: “不参照图1，改为参照图2” → [2]."""
    text = str(prompt or '')
    numbers = set()
    for match in _REFERENCE.finditer(text):
        before = re.split(r'[，,。；;：:\n]', text[:match.start()])[-1]
        if _NEGATION.search(before[-6:]):
            continue
        numbers.add(int(match.group(1)))
        numbers.update(int(n) for n in re.findall(r'\d{1,2}', match.group(2)))
    return sorted(numbers)


def known_semantic(shot, context, scenes):
    """The shot's own record, with speech attribution from the full text filled in only where none was recorded.

    A recorded attribution (turns, an explicit speech_mode such as none, or a correction) always wins."""
    own = narration_only(copy.deepcopy(shot.get('semantic') or {}))
    recorded = bool(own.get('speech_turns')) or own.get('speech_mode') is not None or bool(shot.get('attribution_correction'))
    if recorded or not (context or {}).get('speech_attribution'):
        return own
    from .video_speech import inherit_attribution
    inherited = inherit_attribution(context, {**shot, 'semantic': copy.deepcopy(own)}, scenes).get('semantic') or {}
    for key in ('speech_turns', 'speech_mode'):
        if key in inherited:
            own[key] = inherited[key]
    return own


def owner_problems(sid, row, motion=None):
    """Quoted lines in bubbles must belong to their speaker (static and dynamic shots alike)."""
    from .video_speech import plan_owner_issues, prompt_owner_issues
    issues = list(plan_owner_issues(row, motion)) if motion else []
    for field in ('image_prompt', 'video_prompt') if motion else ('image_prompt',):
        issues += [f'{field}：{m}' for m in prompt_owner_issues(row, str(row.get(field) or ''))]
    return [_problem(sid, 'motion_plan' if not m.startswith(('image_prompt', 'video_prompt')) else m.split('：')[0],
                     'speech_owner', f'{sid} {m}') for m in dict.fromkeys(issues)]


def text_mode_warnings(sid, row, motion, mode):
    """visual_first thresholds are advisory for an external planner (the built-in one retries on them)."""
    if mode != 'visual_first':
        return []
    from .video_text_policy import visual_first_plan_issues, visual_first_prompt_issues
    messages = list(visual_first_plan_issues(motion))
    for medium, field in (('image', 'image_prompt'), ('video', 'video_prompt')):
        messages += [f'{field}：{m}' for m in visual_first_prompt_issues(str(row.get(field) or ''), motion, medium=medium)]
    return [_problem(sid, None, 'visual_first', f'{sid}（少字模式建议）{m}') for m in dict.fromkeys(messages)]


def bridge_video_prompt(motion):
    """Deterministic video prompt when the AI omits one (same reference guidance as the built-in planner)."""
    from .video_director_contracts import SINGLE_REFERENCE_GUIDE
    return (SINGLE_REFERENCE_GUIDE + '\n' + '本镜主体：' + '、'.join(motion['participants']) + '。\n'
            + render_motion_action(motion) + '\n只允许阶段方案列出的文字；禁止添加字幕条、水印或将旁白转写到画面。')


def video_limit(record):
    from .video_duration_limits import max_video_duration
    return max_video_duration(record.get('creation_parameters') or {})


def compile_plan(record, path, data, user_id=None, warnings=None):
    check_edit_context(record, path, data, user_id)
    warnings = [] if warnings is None else warnings
    if record['status'] not in {'draft', 'storyboard_review', 'failed'} or any(
            s.get(k) for s in record.get('shots', []) for k in ('image', 'image_file', 'video', 'video_file', 'video_history', 'image_history')):
        raise HTTPException(409, '已有生成素材或不在草案阶段，不能整体覆盖；请使用 patch-validate/patch-apply 局部返修')
    rows = [s.model_dump(exclude={'evidence', 'semantic'}) for s in data.shots]
    provided = {s.id: s.semantic.model_dump(exclude_unset=True) for s in data.shots if s.semantic is not None}
    problems = coverage_problems(rows, record['scenes'])
    if problems:  # timing checks below need a valid grouping
        raise PlanProblems(problems)
    scenes = {s['slide_id']: s for s in record['scenes']}
    reserved = {s['id'] for s in record.get('shots',[]) if s.get('vibe_reserved')}
    limit = video_limit(record)
    mode = (record.get('creation_parameters') or {}).get('dynamic_text_mode') or 'text_assisted'
    context = record.get('context') or {}
    from .video_text_policy import motion_text_handoff_issues
    by_label = {r.get('label'): r['id'] for r in studio._material_references(record) if r.get('label')}
    existing = {s['id']: s for s in record.get('shots', [])}
    for index, row in enumerate(rows):
        sid = row['id']
        source_rows = [scenes[x] for x in row['slide_ids']]
        source_text = ''.join(str(x.get('text') or '') for x in source_rows)
        # What is already known for this shot: the same shot kept from before, else the full-text attribution.
        previous = existing.get(sid)
        same_shot = bool(previous and previous.get('slide_ids') == row['slide_ids'])
        known = {**row, 'source_subtitles': source_rows,
                 'semantic': copy.deepcopy(previous.get('semantic') or {}) if same_shot else {},
                 'attribution_correction': previous.get('attribution_correction', '') if same_shot else ''}
        base = known_semantic(known, context, record['scenes'])
        try:
            row['semantic'], correction, missing = resolve_semantic(sid, base, provided.get(sid), source_rows)
            speech = lambda sem: ((sem or {}).get('speech_turns') or [], (sem or {}).get('speech_mode'))
            if correction:
                row['attribution_correction'] = correction
            elif same_shot and previous.get('attribution_correction') and speech(row['semantic']) == speech(base):
                row['attribution_correction'] = previous['attribution_correction']  # unchanged attribution keeps its reason
        except ValueError as exc:
            row['semantic'] = base
            problems.append(_problem(sid, 'semantic.speech_turns', 'speech_change', f'{sid} {exc}'))
            missing = []
        for text in missing:
            problems.append(_problem(sid, 'semantic.speech_turns', 'speech_anchor',
                f'{sid} speech_turns 的 source_text 在本镜字幕里找不到：“{text[:40]}”；请逐字摘自本镜字幕'))
        if not row['semantic']:
            row.pop('semantic', None)
        for number in reference_numbers(row['image_prompt']):
            label = f'图{number}'
            if label not in by_label:
                problems.append(_problem(sid, 'image_prompt', 'reference_not_in_project',
                    f"{sid} image_prompt 写了参照{label}，但项目素材里没有{label}（现有：{'、'.join(sorted(by_label, key=lambda x: int(x[1:]) if x[1:].isdigit() else 99)) or '无'}）；请改用实际图号或删掉这处引用"))
            elif by_label[label] not in row['reference_ids']:
                problems.append(_problem(sid, 'reference_ids', 'reference_mentioned_not_selected',
                    f"{sid} image_prompt 写了参照{label}，但 reference_ids 没有选择它（{by_label[label]}）；请补齐绑定或删掉这处引用"))
        if row['kind'] != 'video':
            problems.extend(owner_problems(sid, row))
        row['visual_description'] = row['motion_plan'].get('reference_visual') or row['image_prompt']
        if sid in reserved:
            row.update(kind='static',action='',video_prompt='',motion_plan={})
        start, end = float(scenes[row['slide_ids'][0]]['start']), float(scenes[row['slide_ids'][-1]]['end'])
        if index == 0 and start > 0.03:
            problems.append(_problem(sid, 'slide_ids', 'no_leading_gap', '首条字幕前存在空白时间，请先在 OCV 核对配音时间轴'))
        if index and abs(start - float(scenes[rows[index-1]['slide_ids'][-1]]['end'])) > 0.03:
            problems.append(_problem(sid, 'slide_ids', 'no_gap', f"{sid} 前存在字幕时间间隙；请将间隙两侧字幕放在同一镜，避免合成错位"))
        if row['kind'] == 'video':
            if end - start > limit + 0.0001:
                problems.append(_problem(sid, 'slide_ids', 'max_duration',
                    f"{sid} 动态时长 {end-start:.3f} 秒超过{limit}秒（本项目视频通道的单镜上限），请按语义拆分或改为静态"))
            try:
                motion = normalize_motion_plan(row['motion_plan'])
            except ValueError as exc:
                problems.append(_problem(sid, 'motion_plan', 'motion_plan_format', f'{sid} motion_plan：{exc}'))
                continue
            if not motion:
                problems.append(_problem(sid, 'motion_plan', 'motion_plan_required', f"{sid} 缺少动态阶段方案（动态镜头必须填写 motion_plan）"))
                continue
            row['action'] = render_motion_action(motion)
            if not row['video_prompt'].strip():
                row['video_prompt'] = bridge_video_prompt(motion)
            for medium, field in [('image', 'image_prompt'), ('video', 'video_prompt')]:
                for issue in prompt_plan_issues(row[field], motion, medium):
                    problems.append(_problem(sid, field, 'prompt_mentions_plan', f"{sid} {field}：{issue}"))
            for issue in motion_text_handoff_issues(motion):
                problems.append(_problem(sid, 'motion_plan', 'text_registry', f'{sid} {issue}'))
            problems.extend(owner_problems(sid, row, motion))
            warnings.extend(text_mode_warnings(sid, row, motion, mode))
        elif row['motion_plan'] or row['video_prompt'].strip():
            problems.append(_problem(sid, 'motion_plan', 'static_has_motion', f"{sid} 静态镜头不应包含动态阶段/视频提示词"))
    if record.get('manual_groups') and [(r['id'], r['slide_ids']) for r in rows] != [(r['id'], r['slide_ids']) for r in record['shots']]:
        problems.append(_problem(None, 'slide_ids', 'manual_groups', '当前项目有手动分组，整体方案必须保留镜头ID与字幕范围'))
    if problems:
        raise PlanProblems(problems)
    refs = [r['id'] for r in studio._material_references(record)]
    try:
        normalized = normalize_shots(rows, record['scenes'], refs, max_duration=limit)
    except ValueError as exc:
        raise PlanProblems([_problem(None, None, 'normalize', str(exc))]) from exc
    planned_record = {**record, 'shots': normalized}
    for row in normalized:
        selected = row.get('reference_ids', row.get('reference_image_ids', []))
        scene_extra = int(bool(studio.scene_references.enabled(planned_record) and studio._scene_asset(planned_record, row)))
        previous_extra = int(studio.image_continuity.previous_shot(planned_record, row) is not None)
        total = len(selected) + scene_extra + previous_extra
        if total > 9:
            problems.append(_problem(row['id'], 'reference_ids', 'reference_count',
                f"{row['id']} 规划参考图共 {total} 张（素材 {len(selected)}、场景 {scene_extra}、上一镜 {previous_extra}），超过单镜 9 张上限；请减少引用并同步修正提示词图号。未截断素材。"))
    if problems:
        raise PlanProblems(problems)
    try:
        if reserved:
            return studio._audit_studio_shots(studio._preserve_vibe(record,normalized), set(refs))
        return audit_storyboard(normalized, set(refs))
    except PlanProblems:
        raise
    except ValueError as exc:
        raise PlanProblems(_audit_problems(exc)) from exc


def review_plan(identity, data, request, commit):
    user = user_for(request)
    with studio.LOCK:
        path = studio.directory(user['id'], identity)
        record = read_record(path)
        receipt = digest(data.model_dump())
        if record.get('codex_bridge', {}).get('receipt') == receipt and record.get('codex_bridge', {}).get('applied_revision') == record['revision']:
            return {'ok': True, 'already_applied': True, **brief(record), 'generation_started': False}
        warnings = []
        try:
            shots = compile_plan(record, path, data, user['id'], warnings)
        except PlanProblems as exc:
            return {'ok': False, 'errors': [p['message'] for p in exc.problems], 'problems': exc.problems,
                    'problem_count': len(exc.problems), 'warnings': warnings,
                    'written': False, 'generation_started': False}
        except (ValueError, KeyError, TypeError) as exc:
            return {'ok': False, 'errors': [str(exc)], 'problems': [_problem(None, None, 'other', str(exc))],
                    'written': False, 'generation_started': False}
        old = {s['id']: s for s in record.get('shots', [])}
        changed = [s['id'] for s in shots if any(s.get(k) != old.get(s['id'], {}).get(k)
                   for k in ('slide_ids', 'kind', 'image_prompt', 'video_prompt', 'motion_plan', 'reference_ids'))]
        summary = {'ok': True, 'project_id': identity, 'revision': record['revision'],
                   'shot_count': len(shots), 'dynamic_count': sum(s['kind'] == 'video' for s in shots),
                   'changed': changed, 'removed': sorted(set(old) - {s['id'] for s in shots}),
                   'warnings': warnings, 'written': False, 'generation_started': False}
        if not commit:
            return summary
        backup_id = f"{record['revision']}-{uuid.uuid4().hex}"
        backup = path / 'codex_bridge_backups' / backup_id
        studio.save(backup, copy.deepcopy(record))
        updated = copy.deepcopy(record)
        updated.update(shots=shots, revision=record['revision'] + 1, status='storyboard_review', error='')
        updated.setdefault('creation_parameters', {})['dynamic_auto_advance'] = False
        updated['codex_bridge'] = {'receipt': receipt, 'applied_revision': updated['revision'], 'backup_id': backup_id, 'at': time.time(),
                                  'evidence': {s.id: s.evidence for s in data.shots if s.evidence}}
        studio.discard_planning_resume(updated)
        updated.setdefault('logs', []).append('AI 制作桥：分镜方案已校验导入，配音与字幕未修改，等待人工确认；未启动生成。')
        studio.save(path, updated)
        actual = read_record(path)
        if actual['shots'] != shots or actual['scenes'] != record['scenes'] or actual.get('audio') != record.get('audio'):
            studio.save(path, record)
            raise HTTPException(500, '写入回读不一致，已恢复原记录')
        return summary | {'revision': actual['revision'], 'written': True, 'backup_id': backup_id}


@router.post('/projects/{identity}/validate')
def validate(identity: str, data: Plan, request: Request):
    return review_plan(identity, data, request, False)


@router.post('/projects/{identity}/apply')
def apply(identity: str, data: Plan, request: Request):
    return review_plan(identity, data, request, True)


def compile_patches(record, path, data):
    """Validate only requested designs. Never renormalize the existing timeline."""
    from .codex_shot_edit import attach_staged_references, use_replacement
    original = {s['id']: s for s in record.get('shots', [])}
    ids = [s.id for s in data.shots]
    if len(original) != len(record.get('shots', [])) or len(ids) != len(set(ids)):
        raise ValueError('镜头 ID 重复，请核对资料包与返修请求')
    unknown = set(ids) - set(original)
    if unknown:
        raise ValueError('不存在的镜头 ID：' + ', '.join(sorted(unknown)))
    updated = copy.deepcopy(record)
    attach_staged_references(path, updated, data.shots)
    target = {s['id']: s for s in updated['shots']}
    evidence = updated.setdefault('codex_bridge', {}).setdefault('evidence', {})
    refs = {r['id']: r for r in studio._material_references(updated)}
    impacts = []
    problems = []
    for patch in data.shots:
      try:
          old, row = original[patch.id], target[patch.id]
          values = patch.model_dump(exclude_unset=True, exclude={'id'})
          upload_id = values.pop('image_upload_id', None)
          correction = ''
          if 'semantic' in values:
              semantic, correction, missing = resolve_semantic(
                  patch.id, known_semantic(old, record.get('context'), record['scenes']), values['semantic'],
                  old.get('source_subtitles') or [])
              if missing:
                  raise ValueError(f'{patch.id} speech_turns 的 source_text 在本镜字幕里找不到：“{missing[0][:40]}”；请逐字摘自本镜字幕')
              values['semantic'] = semantic
          changed = {k for k, v in values.items() if v != (evidence.get(patch.id, '') if k == 'evidence' else old.get(k))}
          if upload_id:
              from .codex_shot_edit import staged_image
              target_image, metadata = staged_image(path, upload_id)
              old_image = (path / str(old.get('image') or '')).resolve()
              same_image = (old.get('bridge_image_upload_id') == upload_id and
                            old.get('image_version') == metadata['sha256'] and
                            path.resolve() in old_image.parents and old_image.is_file() and
                            file_hash(old_image) == metadata['sha256'])
              if not same_image:
                  changed.add('image_upload_id')
          if 'reference_ids' in values and old.get('redraw_selection') and (
                  old['redraw_selection'].get('reference_ids') != values['reference_ids'] or
                  old['redraw_selection'].get('use_current_image')):
              changed.add('reference_ids')
          if not changed:
              continue
          if 'reference_ids' in changed and 'image_prompt' not in values:
              raise ValueError(f'{patch.id} 更换参考图时须同时提交 image_prompt，按本次 reference_ids 顺序核对图号')
          if 'evidence' in values:
              evidence[patch.id] = values.pop('evidence')
          if 'kind' in changed:
              if studio.uses_vibe(old):
                  raise ValueError(f'{patch.id} 切换动静前请先在 OCV 撤回 Vibe 采用或取消预留')
          retire_video = 'kind' in changed and old.get('kind') == 'video'  # archived at commit, after the export
          row.update(values)
          if correction:
              row['attribution_correction'] = correction
          if 'kind' in changed:
              duration = float(row.get('duration') or 0)
              if row['kind'] == 'video':
                  ceiling = video_limit(record)
                  if duration > ceiling + 0.0001:
                      raise ValueError(f'{patch.id} 时长 {duration:.3f} 秒超过{ceiling}秒，不能改为动态；请先用 ocv_video_structure 拆分')
                  row['generation_duration'] = max(4, math.ceil(duration))
              else:
                  if values.get('motion_plan') or str(values.get('video_prompt') or '').strip():
                      raise ValueError(f'{patch.id} 改为静态时不要同时提交 motion_plan/video_prompt')
                  row.update(motion_plan={}, action='', video_prompt='', generation_duration=None, video_prompt_warnings=[])
              row['kind_adjustment'] = 'AI 局部返修改为动态' if row['kind'] == 'video' else 'AI 局部返修改为静态'
              updated.setdefault('logs', []).append(f"{patch.id}：{row['kind_adjustment']}；字幕时间轴保持不变。")
          design_changed = bool(changed - {'evidence', 'intent', 'image_upload_id'})
          if 'semantic' in changed and not design_changed:
              design_changed = True  # a new speaker record must still match the bubbles already in the prompts
          image_changed = bool(changed & {'image_prompt', 'reference_ids'})
          video_changed = bool(changed & {'motion_plan', 'video_prompt', 'kind'})
          if 'intent' in changed and not row['intent'].strip():
              raise ValueError(f'{patch.id} 表达目的不能为空')
          if design_changed:
              if not str(row.get('image_prompt') or '').strip():
                  raise ValueError(f'{patch.id} 核心图提示词不能为空')
              selected = row.get('reference_ids') or []
              if len(selected) != len(set(selected)) or any(r not in refs for r in selected):
                  raise ValueError(f'{patch.id} 参考图重复或不存在')
              for rid in selected:
                  asset = (path / str(refs[rid].get('file') or '')).resolve()
                  if path.resolve() not in asset.parents or not asset.is_file():
                      raise ValueError(f'{patch.id} 参考图文件不可用：{rid}')
              limit = 3 if studio._scene_asset(record, row) and studio.scene_references.enabled(record) else 4
              if len(selected) > limit:
                  raise ValueError(f'{patch.id} 当前最多选用 {limit} 张参考图（含场景图时预留一位）')
              if row['kind'] == 'video':
                  motion = normalize_motion_plan(row.get('motion_plan'))
                  if not motion:
                      raise ValueError(f'{patch.id} 缺少动态阶段方案，请同时补充 motion_plan')
                  if 'motion_plan' in changed:
                      row['motion_plan'] = motion
                      row['action'] = render_motion_action(motion)
                      row['visual_description'] = motion.get('reference_visual') or row['image_prompt']
                      before = old.get('motion_plan') or {}
                      image_changed |= any(before.get(k) != motion.get(k) for k in (
                          'scene_anchor', 'participants', 'reference_participants', 'reference_texts', 'reference_beat', 'reference_visual'))
                  if ('motion_plan' in changed and 'video_prompt' not in values) or not str(row.get('video_prompt') or '').strip():
                      row['video_prompt'] = bridge_video_prompt(motion)
                  for medium, field in [('image', 'image_prompt'), ('video', 'video_prompt')]:
                      issues = prompt_plan_issues(row[field], motion, medium)
                      if issues:
                          raise ValueError(f'{patch.id} {field}：' + '；'.join(issues))
                  from .video_text_policy import motion_text_handoff_issues
                  checked = row if 'semantic' in values else {**row, 'semantic': known_semantic(row, record.get('context'), record['scenes'])}
                  issues = motion_text_handoff_issues(motion) + [p['message'] for p in owner_problems(patch.id, checked, motion)]
                  if issues:
                      raise ValueError(f'{patch.id} ' + '；'.join(issues))
                  video_changed |= row.get('video_prompt') != old.get('video_prompt')
                  if row.get('video_prompt') != old.get('video_prompt'):
                      changed.add('video_prompt')
              elif row.get('motion_plan') or str(row.get('video_prompt') or '').strip():
                  raise ValueError(f'{patch.id} 静态镜头不应包含动态阶段/视频提示词')
              else:
                  checked = row if 'semantic' in values else {**row, 'semantic': known_semantic(row, record.get('context'), record['scenes'])}
                  issues = [p['message'] for p in owner_problems(patch.id, checked)]
                  if issues:
                      raise ValueError('；'.join(issues))
              # image_upload_id is a transport field, never a storyboard field.
              if changed - {'image_upload_id', 'intent', 'evidence'}:
                  # Saving a draft is not confirmation. Validate its actual design
                  # without letting the pending-review gate prevent its repair.
                  # Keep the real flag until the explicit design/confirm action.
                  candidate = copy.deepcopy(row)
                  candidate['design_needs_review'] = False
                  audit_storyboard([candidate], set(refs))
          if 'image_prompt' in values:
              # Repair uses the same local reference numbering as the native editor.
              row['image_material_numbers_bound'] = True
          if 'reference_ids' in values:
              # Native redraw choices have precedence at generation time; update
              # that saved selection too so it cannot silently retain old IDs.
              selection = copy.deepcopy(row.get('redraw_selection') or {})
              selection['reference_ids'] = list(row['reference_ids'])
              selection['use_current_image'] = False
              row['redraw_selection'] = selection
          if 'image_reference_context' in values:
              if 'image_prompt' not in values:
                  raise ValueError(f'{patch.id} 修改参考图上下文时须同时提交 image_prompt')
              row.setdefault('redraw_selection', {}).update(values['image_reference_context'])
          if 'image_prompt' in values or 'reference_ids' in values:
              selection = row.get('redraw_selection') or {}
              row['image_prompt_reference_order'] = (
                  ['current_image:' + row['id']] if selection.get('use_current_image') else []) + [
                  'reference:' + value for value in selection.get('reference_ids', row.get('reference_ids', []))]
              from .image_reference_binding import context_key
              row['image_prompt_reference_context_key'] = context_key(row)
              # Patch numbering = this request's attachment order (+ scene image / previous shot when attached).
              selection = row.get('redraw_selection') or {}
              extras = int(bool(selection.get('use_scene_reference', True) and studio.scene_references.enabled(updated)
                                and studio._scene_asset(updated, row)))
              extras += int(studio.image_continuity.previous_shot(updated, row) is not None)
              from .codex_image_generation import reference_selection_problem
              problem = reference_selection_problem(updated, row)
              if problem:
                  raise ValueError(f'{patch.id} {problem}；请减少参考图或不附带当前图')
              available = len(row['image_prompt_reference_order']) + extras
              beyond = [n for n in reference_numbers(row.get('image_prompt')) if n > available]
              if beyond:
                  raise ValueError(f"{patch.id} image_prompt 写了参照图{'、图'.join(map(str, beyond))}，但本次只附带 {available} 张图"
                                   f"（按 reference_ids 顺序为图1…图{len(row['image_prompt_reference_order'])}）；请补选参考图或改正图号")
          if image_changed:
              row['image_prompt_out_of_sync'] = bool(row.get('image') or row.get('image_file') or row.get('image_status') == 'completed')
              row['image_prompt_warnings'] = []
          if video_changed:
              row['video_prompt_warnings'] = []
          replacement = bool(upload_id and (changed & {'image_upload_id', 'image_prompt', 'reference_ids', 'motion_plan'}))
          if replacement:
              use_replacement(path, row, upload_id)
              image_changed = True
              if 'image_upload_id' not in changed:
                  changed.add('image_upload_id')
          impacts.append({'id': patch.id, 'fields': sorted(changed), 'image_needs_review': image_changed,
                          'image_replaced': replacement,
                          'video_needs_review': row['kind'] == 'video' and (image_changed or video_changed),
                          'video_retired': retire_video})
      except ValueError as exc:
        message = str(exc)
        if message.startswith('动态分镜最终校验未通过'):
            problems.extend(_audit_problems(exc))
        else:
            message = message if message.startswith(patch.id) else f"{patch.id} {message}"
            problems.append(_problem(patch.id, _guess_field(message), 'patch', message))
    if problems:
        raise PlanProblems(problems)
    return updated, impacts


def review_patches(identity, data, request, commit):
    from .codex_shot_edit import materialize_replacement, reference_preview, verification
    user = user_for(request)
    with studio.LOCK:
        path = studio.directory(user['id'], identity)
        record = read_record(path)
        uncertain = [s['id'] for s in record.get('shots', []) if s.get('video_status') != 'completed' and (
            s.get('video_status') in {'running', 'unknown'} or (not s.get('video_terminal') and
            (s.get('video_resume_available') or s.get('video_task_id') or
             (s.get('video_request') and s.get('video_execution_started') is not False))))]
        if uncertain:
            raise HTTPException(409, '仍有运行中或结果未确定的视频任务，请先在 OCV 查询或结束：' + '、'.join(uncertain))
        receipt = digest({'operation': 'shot_patch', 'payload': data.model_dump(exclude_unset=True)})
        previous = record.get('codex_bridge', {}).get('patch_receipt', {})
        if previous.get('receipt') == receipt and previous.get('revision') == record['revision']:
            # Still reject stale source audio, even when the last write was ours.
            retry = data.model_copy(update={'revision': record['revision']})
            check_edit_context(record, path, retry, user['id'])
            if previous['summary'].get('verification'):
                try:
                    checked = verification(path, record, record, set(previous['summary']['changed']),
                                           previous['summary']['verification']['audio_sha256'])
                except (OSError, ValueError) as exc:
                    raise HTTPException(409, '已提交的素材发生变化，请重新读取单镜资料包') from exc
                if checked['shots'] != previous['summary']['verification']['shots']:
                    raise HTTPException(409, '已提交的素材发生变化，请重新读取单镜资料包')
            return {**previous['summary'], 'written': False, 'already_applied': True}
        try:
            check_edit_context(record, path, data, user['id'])
            updated, impacts = compile_patches(record, path, data)
        except PlanProblems as exc:
            return {'ok': False, 'errors': [p['message'] for p in exc.problems], 'problems': exc.problems,
                    'problem_count': len(exc.problems), 'written': False, 'generation_started': False}
        except (ValueError, KeyError, TypeError) as exc:
            return {'ok': False, 'errors': [str(exc)], 'problems': [_problem(None, None, 'other', str(exc))],
                    'written': False, 'generation_started': False}
        summary = {'ok': True, 'project_id': identity, 'revision': record['revision'], 'changed': [r['id'] for r in impacts],
                   'impacts': impacts, 'written': False, 'generation_started': False,
                   'design_review_required': [s['id'] for s in updated['shots']
                                              if s['id'] in {p.id for p in data.shots} and s.get('design_needs_review')],
                   'preserved': ['audio', 'subtitles', 'timing', 'shot_order', 'generation_settings', 'asset_files']
                                + ([] if any('kind' in i['fields'] for i in impacts) else ['shot_kind'])}
        if not commit:
            summary['reference_checks'] = [reference_preview(path, updated, s) for s in updated['shots'] if s['id'] in summary['changed']]
        if not commit or not impacts:
            if commit:
                summary['verification'] = verification(path, record, record, {s.id for s in data.shots}, file_hash(path / record['audio']))
                summary['readback_verified'] = True
            return summary
        audio_hash = file_hash(path / record['audio'])
        backup_id = f"patch-{record['revision']}-{uuid.uuid4().hex}"
        studio.save(path / 'codex_bridge_backups' / backup_id, copy.deepcopy(record))
        by_id = {s['id']: s for s in updated['shots']}
        visual_change = any(i['image_needs_review'] or i['video_needs_review'] or i.get('video_retired') for i in impacts)
        if visual_change and updated.get('export'):
            updated.setdefault('codex_bridge', {}).setdefault('export_history', []).append(
                {'export': copy.deepcopy(updated['export']), 'backup_id': backup_id, 'at': time.time()})
            updated.pop('export', None)
        for impact in impacts:
            row = by_id[impact['id']]
            if impact['image_replaced']:
                old = copy.deepcopy(next(s for s in record['shots'] if s['id'] == row['id']))
                old_image = (path / str(old.get('image') or '')).resolve()
                if old.get('image') and path.resolve() in old_image.parents and old_image.is_file():
                    studio._archive_storyboard_image(path, old)
                    row['image_history'] = old['image_history']
                    row['baseline_image_prompt'] = old['baseline_image_prompt']
                materialize_replacement(path, row)
            if impact['video_needs_review']:
                studio._invalidate_shot_video(updated, row, 'AI 局部返修已更新画面方案')
            if impact.get('video_retired'):
                row['kind'] = 'video'  # the old clip belongs to the dynamic version of this shot
                studio._invalidate_shot_video(updated, row, 'AI 局部返修改为静态镜头')
                row['kind'] = 'static'
            row['prompt_refresh_note'] = ('AI 局部返修已保存。' +
                ('新图与方案已一起保存，旧图已归档，请核查新图。' if impact['image_replaced'] else
                 '旧图保留，请检查并按新提示词重绘。' if impact['image_needs_review'] else '') +
                ('旧视频保留在历史记录，请核查后重新生成或手动选用历史版本。' if impact['video_needs_review'] else '') +
                '配音、字幕、时长与其他镜头未变，未启动生成。')
        # A patch before any core image exists stays in the storyboard stage, so
        # the normal "confirm storyboard -> generate core images" path remains.
        pre_image = record['status'] in {'draft', 'storyboard_review', 'generation_ready'} and not any(
            s.get('image') for s in updated['shots'])
        if pre_image:
            pass
        elif any(i['image_needs_review'] for i in impacts):
            updated['status'] = 'image_review'
        elif any(i['video_needs_review'] for i in impacts):
            updated['status'] = 'video_review'
        if visual_change:
            updated['error'] = ''
            for key in ('reedit_shot_id', 'reedit_return_status'):
                updated.pop(key, None)
        updated.setdefault('creation_parameters', {})['dynamic_auto_advance'] = False
        updated['revision'] += 1
        summary.update(revision=updated['revision'], written=True, backup_id=backup_id)
        summary['verification'] = verification(path, record, updated, set(summary['changed']), audio_hash)
        summary['readback_verified'] = True
        updated['codex_bridge']['patch_receipt'] = {'receipt': receipt, 'revision': updated['revision'], 'summary': summary}
        studio.discard_planning_resume(updated)
        updated.setdefault('logs', []).append('AI 制作桥：局部返修 ' + '、'.join(summary['changed']) + '；素材已保留，未启动生成。')
        try:
            studio.save(path, updated)
            actual = read_record(path)
            if any(actual.get(k) != updated.get(k) for k in ('shots', 'scenes', 'audio', 'revision', 'codex_bridge', 'redraw_references')):
                raise ValueError('记录回读不一致')
            checked = verification(path, record, actual, set(summary['changed']), audio_hash)
            if checked != summary['verification']:
                raise ValueError('素材回读不一致')
        except Exception as exc:
            studio.save(path, record)
            raise HTTPException(500, '局部返修写入或回读失败，已恢复原记录') from exc
        return summary


@router.post('/projects/{identity}/patch-validate')
def patch_validate(identity: str, data: ShotPatches, request: Request):
    return review_patches(identity, data, request, False)


@router.post('/projects/{identity}/patch-apply')
def patch_apply(identity: str, data: ShotPatches, request: Request):
    return review_patches(identity, data, request, True)


from .codex_scene_management import register as register_scene_management
register_scene_management(router)
from .codex_image_generation import register as register_image_generation
register_image_generation(router)
from .codex_shot_edit import register as register_shot_edit
register_shot_edit(router)
