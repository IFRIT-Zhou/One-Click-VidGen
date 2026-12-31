"""Local-only MCP/application adapter; no imports of live OCV application state."""
import hashlib
import http.cookiejar
import json
import mimetypes
import re
import stat
import threading
import time
import uuid
import webbrowser
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx
from jsonschema import Draft202012Validator

from .contracts import bind, is_credential_field, check_operation_name, OperationError, SETTINGS_SERVICES, REALITA_MEDIA
from .state import State
from .guidance import discovery

UPLOAD_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.wav', '.mp3', '.m4a', '.aac',
                     '.flac', '.ogg', '.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v',
                     '.srt', '.ass', '.vtt'}
MAX_BYTES = 256 * 1024 * 1024
SETTINGS_UI = 'http://127.0.0.1:5173/'
TOOL_ASSETS = '/api/agent/tools/video/assets/list'
TOOL_TASK = re.compile(r'(?:(?:tts|vid|vd)_[0-9a-f]{16}|[0-9a-f]{32})')
# backend=comfyui is not itself proof of local processing. Keep the
# built-in names in sync with local_tela.canonical; check the live preset too.
TELA_RECIPES = {'ocv-h3-tela-42': '均衡 4+2', 'ocv-h3-tela-63': '高品质 6+3'}
TELA_LEGACY = {'ocv-h3-managed-v1': 'ocv-h3-tela-42', 'ocv-h3-aiwood-v1': 'ocv-h3-tela-63'}
CLOUD_H3_MODES = {'image': '普通图生视频', 'rhythm': '仅节奏参考（不对口型）', 'lip': '原声对口型'}
CLOUD_CONFIRM = 'ocv_agent_video_cloud_confirm'
BATCH_CONFIRM = 'ocv_agent_video_batch_confirm'
BATCH_RESUME = 'ocv_agent_video_batch_resume'
BATCH_CANCEL = 'ocv_agent_video_batch_cancel'
H3_APPROVALS = {'ocv_agent_video_create', CLOUD_CONFIRM, BATCH_CONFIRM}


def _cloud_video_mode(arguments):
    """Do not infer lipsync from a file, or silently route a premium preset to the cluster."""
    form = arguments['form']
    mode = form.get('mode')
    if mode not in CLOUD_H3_MODES:
        raise ValueError('集群 H3 需明确 form.mode：image 普通、rhythm 仅节奏、lip 原声口型')
    if (mode != 'image') != ('audio_path' in arguments):
        raise ValueError('image 不接受音频；rhythm 和 lip 必须在 local_path 同级提供 audio_path')
    if mode != 'lip' and form.get('duration') is None:
        raise ValueError('普通和仅节奏模式须填写 form.duration')
    if form.get('profile_id'):
        raise ValueError('集群 H3 仅提供 4+2，不接受本地或外部预设')
    return mode


def _multipart_fields(arguments):
    return {k: (json.dumps(v) if not isinstance(v, str) else v)
            for k, v in arguments.get('form', {}).items() if v is not None}


def _h3_scope(reply, *, quote):
    """Pin stable consent fields. The local binding also covers account, files and spec."""
    if (not isinstance(reply, dict)
            or not isinstance(reply.get('binding'), str)
            or not re.fullmatch('[a-f0-9]{64}', reply['binding'])
            or reply.get('unit') != '积分'
            or not all(isinstance(reply.get(k), str) and reply[k].strip() for k in ('service', 'account'))):
        raise ValueError('集群 H3 预检信息不完整或协议不匹配，未授权发单，请重新检查云端能力')
    expiry = reply.get('expires_at')
    if quote and not (type(expiry) in (int, float) and time.time() < expiry < 1e11):
        raise ValueError('集群 H3 正式报价已过期或缺少有效期，未提交')
    fields = ('service', 'account', 'unit', 'pricing_version', 'expires_at')
    return {k: reply[k] for k in fields if k in reply}


def _points(value):
    if not re.fullmatch(r'[0-9]{1,16}(?:\.[0-9]{1,16})?', str(value)) or Decimal(str(value)) <= 0:
        raise ValueError('无法确认集群 H3 积分上限，未提交；请先单独授权 quote_only=true 上传取报价')
    return Decimal(str(value))


def _cloud_guard(reply, arguments, *, confirm=False):
    scope = _h3_scope(reply, quote=confirm)
    form = arguments.get('form', {})
    mode = reply.get('mode')
    if (not isinstance(mode, str) or mode not in CLOUD_H3_MODES
            or (not confirm and mode != form.get('mode'))
            or any(reply.get(k) is None for k in ('width', 'height', 'duration_seconds', 'seed', 'num_frames'))):
        raise ValueError('集群 H3 预检规格不完整或模式不匹配，未提交')
    fields = ('mode', 'width', 'height', 'duration_seconds', 'seed', 'num_frames', 'upload', 'audio_samples')
    scope.update({k: reply[k] for k in fields if k in reply})
    amount_field = 'points' if confirm else 'max_points'
    amount = reply.get(amount_field)
    quote_only = not confirm and form.get('quote_only') is True
    if not confirm and reply.get('quote_only') is not quote_only:
        raise ValueError('仅报价与发单授权不一致，未提交')
    if not (quote_only and amount is None):
        _points(amount)
    scope.update({amount_field: amount, 'quote_only': quote_only})
    return {'h3_binding': reply['binding'], 'cloud_h3': clean(scope)}


def _batch_guard(reply, body):
    scope = _h3_scope(reply, quote=True)
    shots = reply.get('shots')
    if not isinstance(shots, list) or not shots or len(shots) != len(body['shots']):
        raise ValueError('批次与待确认镜头数量不符，未提交')
    preview = []
    seen = set()
    total = Decimal(0)
    fields = ('task_id', 'mode', 'points', 'after', 'width', 'height', 'duration_seconds', 'seed', 'num_frames',
              'expires_at', 'pricing_version')
    for shot, requested in zip(shots, body['shots']):
        if (not isinstance(shot, dict) or shot.get('task_id') != requested['task_id']
                or shot['task_id'] in seen or shot.get('after', []) != requested.get('after', [])
                or not isinstance(shot.get('mode'), str) or shot['mode'] not in CLOUD_H3_MODES):
            raise ValueError('批次任务、模式或依赖与预览不符，未提交')
        total += _points(shot.get('points'))
        seen.add(shot['task_id'])
        preview.append({k: shot[k] for k in fields if k in shot})
    if (total != _points(reply.get('points')) or total > _points(body['max_points'])
            or reply.get('max_points', body['max_points']) != body['max_points']):
        raise ValueError('批次正式报价合计不符或超过积分上限，未提交')
    scope.update(shots=preview, points=reply['points'], max_points=body['max_points'])
    return {'h3_binding': reply['binding'], 'cloud_h3': clean(scope)}


def _tela_profile(form):
    profile = form.get('profile_id')
    if form.get('backend') == 'comfyui':
        profile = TELA_LEGACY.get(profile, profile)
        if profile in TELA_RECIPES:
            return profile
    return None


def tool_asset(task_id):
    """A stable handle, not a bearer credential. Resolve ownership again on every access."""
    ident = 'task_' + task_id
    return {'asset_id': ident, 'uri': 'ocv://assets/' + ident, 'http_download': '/assets/' + ident}


def _task_summary(payload):
    """Keep progress and usable output handles even when full details need paging."""
    if not isinstance(payload, dict):
        return {}
    fields = ('id', 'task_id', 'kind', 'status', 'revision', 'message', 'error',
              'engine', 'backend', 'runtime', 'profile_id', 'phase', 'progress',
              'done_chunks', 'total_chunks', 'last_chunk_at', 'resource', 'gpu_task_id',
              'queue_position', 'queue_ahead', 'elapsed_seconds', 'heartbeat_at', 'last_progress_at',
              'cancel_requested', 'resume_available', 'resume_kind', 'total', 'offset', 'limit',
              'missing_ids', 'tela_queue', 'voice_ref', 'review_status', 'preview_available',
              'preview_warning', 'qwen_available', 'drama3_reference_available',
              'mode', 'billing', 'quote', 'quote_only', 'max_points', 'client_job_id',
              'batch_id', 'task_ids', 'counts', 'points', 'unit', 'expires_at')
    summary = {k: payload[k] for k in fields if k in payload}
    if 'max_continuous_ms' in payload and 'prompt_presets' in payload and isinstance(payload.get('jobs'), list):
        # The studio returns its history alongside the settings; a long history
        # should not hide the available profiles or the GPU readiness check.
        summary.update({k: v for k, v in payload.items() if k != 'jobs'})
        summary.update(job_count=len(payload['jobs']), jobs_pointer='/jobs')
    if 'last' in payload and 'directory' in payload and isinstance(payload.get('assets'), list):
        summary.update(last=payload['last'], directory=payload['directory'],
                       asset_count=len(payload['assets']), assets_pointer='/assets')
    if isinstance(payload.get('nodes'), list) and 'node_id' in payload:
        summary.update(node_id=payload['node_id'], nodes_pointer='/nodes')
    if 'supervision_review' in payload and isinstance(payload.get('warnings'), list):
        summary.update(summary=payload.get('summary'), warnings=payload['warnings'][:3],
                       warning_count=len(payload['warnings']), warnings_pointer='/warnings',
                       shots_pointer='/shots')
    if 'enabled' in payload and isinstance(payload.get('reports'), list):
        summary.update(enabled=payload['enabled'], reports_pointer='/reports')
    if 'batch_id' in payload and isinstance(payload.get('shots'), list):
        summary['task_ids'] = [s['task_id'] for s in payload['shots'] if isinstance(s, dict) and s.get('task_id')]
        summary['shots_pointer'] = '/shots'
        summary.update({k: payload[k] for k in ('completed', 'assets') if k in payload})
    engines = payload.get('engines')
    engine = engines.get('indextts25') if isinstance(engines, dict) else None
    page = engine.get('uploaded_page') if isinstance(engine, dict) else None
    if isinstance(page, dict) and isinstance(page.get('items'), list):
        summary['uploaded_page'] = {k: page[k] for k in ('total', 'offset', 'limit', 'truncated', 'next_offset') if k in page}
        summary['uploaded_page']['items_pointer'] = '/engines/indextts25/uploaded_page/items'
        if payload.get('upload_hint'):
            summary['upload_hint'] = payload['upload_hint']
    if 'energy_dbfs' in payload and isinstance(payload.get('events'), list):
        summary.update({k: payload[k] for k in ('start_s', 'duration_s', 'fps', 'frame_count', 'tempo',
                                               'energy_step_s', 'edit_suggestions') if k in payload})
        summary['event_count'] = len(payload['events'])
    result = payload.get('result')
    if isinstance(result, dict) and result.get('uri'):
        output = ('file', 'uri', 'asset_id', 'http_download', 'duration', 'duration_delta',
                  'width', 'height', 'bytes', 'has_audio', 'lipsync', 'voice_duration', 'audio_source',
                  'requested_duration', 'fps', 'frame_count', 'recommended_trim', 'mode', 'frames')
        summary['result'] = {k: result[k] for k in output if k in result}
    return summary


# The current user is re-checked on every call (owner scoping of plans/results/assets must
# follow logins immediately). Only the plugin-enabled gate is reused briefly per user, so
# consecutive tool calls pay one extra round trip instead of two. ocv_connection always re-checks.
GATE_CACHE_SECONDS = 20
SERVICE_NODE_EDITS = {'ocv_agent_service_node_save', 'ocv_agent_service_node_activate'}
CONFIRM_FORMAL_EDITS = {'ocv_video_vibe_intent','ocv_video_vibe_adopt','ocv_video_vibe_undo', *SERVICE_NODE_EDITS}
LOCAL_COMPUTE_COST = {
    'ocv_video_layer_pack_create': '本机确定性裁切与补底；不上传图片，不调用计费模型',
    'ocv_video_vibe_preview_create': '使用本机算力渲染单镜预览；不上传素材，不调用计费模型，不替换正式镜头',
    'ocv_video_vibe_intent': '本地修改生成意图，不渲染、不调用计费模型，也不采用预览',
    'ocv_video_vibe_adopt': '本地采用已核对的无声片段进入正式时间轴，不重新生成，不调用计费模型',
    'ocv_video_vibe_undo': '本地恢复采用前的镜头，不重新生成，不调用计费模型',
    'ocv_video_vibe_cloud_stop': '仅停止指定任务，不发起新生成；已提交远端请求可能仍运行或计费，不保证退款',
    'ocv_video_export': '本机合成现有素材（裁切、减速、混音、字幕），不调用计费模型，不产生费用',
    'ocv_video_storyboard_preview': '本机用核心图和最终配音合成预览，不调用计费模型，不产生费用',
    'ocv_render': '本机按现有图片、配音、字幕和 BGM 渲染成片，不重绘图片，不产生费用',
    'ocv_job_subtitle_render': '本机渲染字幕视频，不调用计费模型，不产生费用',
    'ocv_editor_create': '本机裁剪、混音与字幕合成，不调用生成模型，不产生费用',
}
# Video-studio operations whose cost depends on the project's saved routes (read from shot-status).
PROJECT_IMAGE_COST_OPS = {'ocv_video_images_generate', 'ocv_video_scene_generate', 'ocv_video_redraw', 'ocv_video_review'}
PROJECT_LANGUAGE_COST_OPS = {'ocv_video_plan', 'ocv_video_refresh_prompts', 'ocv_video_auto_split', 'ocv_video_presenter'}
PROJECT_VIDEO_COST_OPS = {'ocv_video_generate', 'ocv_video_queue_resume'}
PROJECT_COST_OPS = PROJECT_IMAGE_COST_OPS | PROJECT_LANGUAGE_COST_OPS | PROJECT_VIDEO_COST_OPS
UNPRICED = ('未逐项报价：可能调用号池（扣积分）或你自己的 API（按服务商计费）；'
            '生成前可用原生 quote/validate 操作核对，不能据此视为免费')


def _image_cost(routes):
    route = (routes or {}).get('image')
    if route == 'pool':
        if routes.get('image_method') == 'ican':
            return '原号池出图（ICAN）渠道已停用；请先请用户另选渠道，不自动转交素材或扣费。'
        method = {'apizn': '智纽 · 1K', 'running': '稳定版'}.get(routes.get('image_method'), '号池')
        return f'费用：使用 OCV 号池出图（{method}），按张扣号池积分，以服务端报价及结算为准，不另加托管费'
    if route == 'personal':
        return (f'费用：使用你自己的图像 API（{routes.get("image_profile") or "本项目个人配置"}），'
                '每张图 1 次请求，按你的服务商计费；OCV 不知道单价，只能告诉你请求次数')
    return '费用：本项目尚未选择出图渠道；提交时 OCV 会按默认出图方式或要求先选择渠道，请先用 ocv_video_image_route 或询问用户'


def _language_cost(routes):
    if (routes or {}).get('language') == 'pool':
        return '费用：使用 OCV 号池语言模型，按调用扣号池积分'
    return '费用：使用你自己的语言模型 API，按调用次数由服务商计费；OCV 不知道单价'


def _video_targets(arguments, status, queued_only=False):
    body = arguments.get('body') or {}
    rows = {r['id']: r for r in (status or {}).get('shots', [])}
    override = (body.get('options') or {}).get('backend')
    if queued_only:
        wanted = [i for i, r in rows.items() if r.get('video_queued') or r.get('video_waiting')]
    else:
        wanted = body.get('shot_ids') or [i for i, r in rows.items() if r.get('kind') == 'video' and r.get('video_status') != 'completed']
    default = (status or {}).get('routes', {}).get('video_default', 'api')
    return [(i, override or (rows.get(i) or {}).get('video_backend') or default) for i in wanted]


PAID_VIDEO = {'api', 'cloud_h3'}
# Resume calls are priced from the task they continue (engine, resume_kind), not from the flags alone.
AGENT_TASK_STATUS = {'ocv_agent_tts_resume': '/api/agent/tools/tts/',
                     'ocv_agent_video_resume': '/api/agent/tools/video/'}
LANGUAGE_TASK_OPS = {'ocv_video_plan', 'ocv_video_refresh_prompts', 'ocv_video_auto_split', 'ocv_video_presenter',
                     'ocv_video_vibe_cloud_continue_review', 'ocv_video_vibe_cloud_continue_steps'}


# Operations whose estimate needs the dynamic project's per-shot status.
VIDEO_STATUS_OPS = {'ocv_video_images_generate', 'ocv_video_review', 'ocv_video_scene_generate',
                    'ocv_video_generate', 'ocv_video_queue_resume'}
SIMPLE_UNITS = {
    'ocv_job_create': ({'full_jobs': 1}, '整期制作按 1 期计（实际出图数要规划后才知道）'),
    'ocv_job_resume': ({'full_jobs': 1}, '恢复整期任务按 1 期计'),
    'ocv_visual_redraw': ({'image_requests': 1}, '重绘 1 张'),
    'ocv_image_studio_create': ({'image_requests': 1}, '图片工作室 1 张'),
    'ocv_image_studio_layer_matte': ({'image_requests': 1}, '辅助分割 1 次出图'),
    'ocv_image_studio_layer_plate_refine': ({'image_requests': 1}, '修补底板 1 次出图'),
    'ocv_reference_analyze': ({'language_tasks': 1}, '视觉模型分析 1 次'),
    'ocv_video_agent_clean_background': ({'image_requests': 1, 'vibe_image_requests': 1}, '提取干净背景 1 张（计入出图与 Vibe 动效出图）'),
    'ocv_tts_suggest_boundaries': ({'language_tasks': 1}, '断句模型 1 次'),
}


def budget_scope(op, arguments):
    """(project id, kind) for an AI write, used to label the activity log; ('', '') when not project-bound.
    Every non-read operation is logged and checked against the global AI budget, project or not."""
    path = arguments.get('path') or {}
    if op.path.startswith('/api/video-studio/{identity}') or op.path.startswith('/api/codex-bridge/projects/{identity}'):
        return str(path.get('identity') or ''), 'video'
    if op.path.startswith('/api/image-studio/{identity}'):
        return str(path.get('identity') or ''), 'image_studio'
    if 'job_id' in path:
        return str(path['job_id']), 'job'
    return '', ''


def budget_identity(op, arguments):
    """Video project id for status-based estimates; None for other operations."""
    if op.access == 'read':
        return None
    project, kind = budget_scope(op, arguments)
    return project if kind == 'video' and project else None


def estimate_units(op, arguments, status):
    """Estimated paid requests for the AI budget: (units, note, shot_ids). Counts requests, not money."""
    body = arguments.get('body') or {}
    path = arguments.get('path') or {}
    rows = (status or {}).get('shots', [])
    name = op.name
    if name == 'ocv_realita_create':
        return {}, '本机 Realita 独占显卡，不计付费视频镜头', []
    if name in {'ocv_video_images_generate', 'ocv_video_review'}:
        todo = [r['id'] for r in rows if r.get('image_status') != 'completed']
        return {'image_requests': len(todo)}, '按尚未完成核心图的镜头数估算', todo
    if name == 'ocv_video_scene_generate':
        pending = ((status or {}).get('scene_assets') or {}).get('pending', 1)
        return {'image_requests': pending}, '按尚未完成的场景参考图数估算', []
    if name == 'ocv_video_redraw':
        return {'image_requests': 1}, '重绘 1 张', [path.get('shot_id')] if path.get('shot_id') else []
    if name == 'ocv_bridge_image_apply':
        return {'image_requests': 1}, '生成 1 张', [body['shot_id']] if body.get('shot_id') else []
    if name == 'ocv_bridge_batch_apply':
        items = body.get('items') or []
        return {'image_requests': len(items)}, f'批量生成 {len(items)} 张', [i.get('shot_id') for i in items if i.get('shot_id')]
    if name in {'ocv_video_generate', 'ocv_video_queue_resume'}:
        targets = _video_targets(arguments, status, queued_only=name == 'ocv_video_queue_resume')
        paid = [i for i, backend in targets if backend in PAID_VIDEO]
        return {'paid_video_shots': len(paid)}, '只计视频 API 与集群 H3 镜头，Tela 和外接工作流不计入此预算', [i for i, _ in targets]
    if name == 'ocv_video_vibe_design':
        if body.get('engine', 'local') == 'local':
            return {}, '', [path.get('shot_id')] if path.get('shot_id') else []
        return {'language_tasks': 1}, '模型设计 1 次', [path.get('shot_id')] if path.get('shot_id') else []
    if name == 'ocv_video_vibe_anchored_create':
        if body.get('mode', 'full') == 'camera':
            return {}, '仅镜头：不调用模型、不出图', [path.get('shot_id')] if path.get('shot_id') else []
        return ({'language_tasks': 1, 'image_requests': 1, 'vibe_image_requests': 1},
                '完整动效：1 次规划 + 1 张背景（同时计入出图总数与 Vibe 动效出图）', [path.get('shot_id')] if path.get('shot_id') else [])
    if name == 'ocv_video_vibe_cloud_create':
        units = {'language_tasks': 1}
        if body.get('max_image_requests'):
            units['image_requests'] = units['vibe_image_requests'] = int(body['max_image_requests'])
        return units, '图片按授权上限计，同时计入出图（总）与 Vibe 动效出图', [path.get('shot_id')] if path.get('shot_id') else []
    if name == 'ocv_video_vibe_cloud_continue_steps' and body.get('confirm_remaining_images') is True:
        used, limit = body.get('expected_image_requests'), body.get('expected_image_limit')
        left = max(0, limit - used) if type(used) is int and type(limit) is int else 1
        units = {'language_tasks': 1}
        if left:
            units['image_requests'] = units['vibe_image_requests'] = left
        return units, '续接沿用原剩余图片额度，按剩余张数计', [path.get('shot_id')] if path.get('shot_id') else []
    if name in LANGUAGE_TASK_OPS:
        return {'language_tasks': 1}, '按 1 次任务计（一次规划可能包含多次模型调用）', [path.get('shot_id')] if path.get('shot_id') else []
    if name == 'ocv_agent_voice_design_create':
        return {}, '免费创建一个候选，占一个百炼自定义音色名额；不计付费配音', []
    if name == 'ocv_agent_tts_create':
        engine = body.get('engine')
        if engine in {'qwen', 'cluster'}:
            return {'paid_tts_requests': 1}, f'{engine} 配音 1 次', []
        return {}, '本机配音，不计费', []
    if name == CLOUD_CONFIRM:
        return {'paid_video_shots': 1}, '集群 H3 正式发单 1 镜，积分按已确认报价结算', []
    if name == BATCH_CONFIRM:
        shots = [s['task_id'] for s in body['shots']]
        if not shots or len(set(shots)) != len(shots):
            raise ValueError('请提供不重复的待确认镜头')
        return {'paid_video_shots': len(shots)}, f'集群 H3 批次授权 {len(shots)} 镜，按各镜结算', shots
    if name == BATCH_RESUME:
        return {}, '继续已授权批次，可能派发尚未提交的付费镜头；不重复计入 AI 预算', []
    if name == 'ocv_agent_video_create':
        backend = (arguments.get('form') or {}).get('backend')
        if backend == 'cloud_h3':
            mode = _cloud_video_mode(arguments)
            if arguments['form'].get('quote_only') is True:
                return {}, '集群 H3 仅上传获取报价，不建单、不计付费视频预算', []
            return {'paid_video_shots': 1}, f'集群 H3 {CLOUD_H3_MODES[mode]} 1 镜；预算次数不是积分', []
        if backend == 'api':
            return {'paid_video_shots': 1}, '个人视频 API 1 镜', []
        if backend == 'comfyui':
            if _tela_profile(arguments['form']):
                return {}, '本地 Tela，OCV 不收费', []
            return {}, '外部 ComfyUI，OCV 不收费，外部服务可能另计费', []
        raise ValueError('backend 只能是 api、comfyui 或 cloud_h3')
    if name == 'ocv_agent_tts_resume':
        action = tts_resume_action(arguments, status)
        if action == 'local_retake':
            return {}, '本机仅补录指定句，生成新文件，原配音不变', []
        if action == 'resend_qwen':
            return {'paid_tts_requests': 1}, '重新合成结果不明的 Qwen 段落，可能重复计费，按 1 次计', []
        if action == 'cluster_first_submit':
            return {}, '集群重新投递沿用创建时已计入的 1 次付费配音', []
        return {}, '继续原任务，已在创建时计入', []
    if name == 'ocv_agent_video_resume':
        if (status or {}).get('backend') == 'cloud_h3':
            return {}, '仅恢复集群原任务，不重新提交、不新增付费视频预算', []
        return {}, '继续原任务，已在创建时计入', []
    if name in SIMPLE_UNITS:
        units, note = SIMPLE_UNITS[name]
        return dict(units), note, [path.get('shot_id')] if path.get('shot_id') else []
    return {}, '', [path.get('shot_id')] if path.get('shot_id') else []


def _video_cost(arguments, status):
    counts = {}
    for _, backend in _video_targets(arguments, status):
        counts[backend] = counts.get(backend, 0) + 1
    if not counts:
        return '费用：未找到要提交的动态镜头；以提交时 OCV 的校验为准'
    parts = []
    for backend, n in counts.items():
        if backend == 'comfyui':
            parts.append(f'{n} 镜按预设使用本地 Tela 或外部 ComfyUI：OCV 不收视频生成费，'
                         '请先核对本镜预设；外接工作流可能外发素材并另计费')
        elif backend == 'cloud_h3':
            parts.append(f'{n} 镜用集群 H3：按号池积分计费，提交前可用 ocv_cloud_quote 查询报价')
        elif backend == 'vibe':
            parts.append(f'{n} 镜当前为已采用的 Vibe 片段，重新生成会改用视频渠道，请先确认')
        else:
            parts.append(f'{n} 镜用你自己的视频 API：每镜 1 次请求，按服务商计费；OCV 不知道单价')
    return '费用：' + '；'.join(parts) + '。已提交的远端任务停止后也可能继续计费'


def project_cost(op, arguments, status):
    """Route-aware cost wording for video-studio generation; None when not applicable."""
    if op.name not in PROJECT_COST_OPS or not status:
        return None
    routes = status.get('routes') or {}
    if op.name in PROJECT_VIDEO_COST_OPS:
        return _video_cost(arguments, status)
    if op.name in PROJECT_LANGUAGE_COST_OPS:
        return _language_cost(routes)
    text = _image_cost(routes)
    if op.name == 'ocv_video_review':
        text = '提交分镜审核后会开始生成核心图；' + text
    return text


def tts_resume_action(arguments, task):
    """What an ocv_agent_tts_resume call will really do, checked against the task's own engine and
    resume_kind (the same rules the backend enforces). Raises ValueError on a mismatch, so wording,
    budget and the engine call can never disagree."""
    body = arguments.get('body') or {}
    resend, start = body.get('resend_unknown') is True, body.get('start_generation') is True
    if 'retake_sentences' in body:
        if (resend or start or not isinstance(task, dict) or task.get('status') != 'completed'
                or task.get('engine') not in {'drama3', 'indextts25'}):
            raise ValueError('指定句补录仅支持已完成的本地配音，不能与付费重试同时使用')
        result = task.get('result') or {}
        if not result.get('audio_sha256') or not result.get('sentences'):
            raise ValueError('旧任务缺少精确切点，请用 ocv_agent_tts_create 单独录制所需句子；原录音不会改变')
        indices = [change['index'] for change in body['retake_sentences']]
        for change in body['retake_sentences']:
            if change.get('emotion') is not None or change.get('emotion_weight') is not None:
                if (task['engine'] != 'indextts25' or not change.get('emotion')
                        or change.get('text') is not None or len(indices) != 1):
                    raise ValueError('指定情绪只支持本机 IndexTTS-2.5 的一条原句，需要 emotion，不能同时改稿')
        if not indices or len(set(indices)) != len(indices) or min(indices) < 1 or max(indices) > len(result['sentences']):
            raise ValueError('请按原任务的句子序号补录（index 从 1 起），不能重复、留空或超出范围')
        return 'local_retake'
    if resend and start:
        raise ValueError('resend_unknown（仅 Qwen）和 start_generation（仅集群）不能同时使用')
    if not isinstance(task, dict) or not task.get('engine'):
        if resend or start:
            raise ValueError('无法读取这个配音任务的状态，不能确认重新合成/重新投递的费用；请先 ocv_agent_tts_status')
        return 'continue'
    engine, kind = task.get('engine'), task.get('resume_kind')
    if resend:
        if engine != 'qwen':
            raise ValueError(f'resend_unknown 只用于 Qwen 配音；这个任务是 {engine}')
        return 'resend_qwen'
    if start:
        resendable = engine == 'cluster' and (kind == 'first_submit' or (kind == 'lookup' and task.get('cluster_lookup')))
        if not resendable:
            raise ValueError(f'start_generation 只用于原单不存在或查不到的集群配音；这个任务是 {engine}（resume_kind={kind}）')
        return 'cluster_first_submit'
    if engine == 'cluster' and kind == 'first_submit':
        raise ValueError('这条集群配音的原单不存在或无法确认，普通继续会被拒绝；征得用户同意后才可传 start_generation=true')
    return {'query': 'cluster_query', 'lookup': 'cluster_lookup'}.get(kind, 'continue') if engine == 'cluster' else 'continue'


def operation_cost(op, arguments, schema=None, task=None):
    body = arguments.get('body') or {}  # an explicit null body is valid
    if op.name == 'ocv_realita_create':
        return '本机 Realita，不外发、不收费。独占本机显卡，长片会增加耗时与内存占用；原生任务互斥和借卡保护仍生效。'
    if op.name == 'ocv_realita_preflight':
        return '仅在本机解码预检并记住素材，不生成、不占用生成显卡、不收费。'
    if op.name in {'ocv_image_studio_layer_matte', 'ocv_image_studio_layer_plate_refine'}:
        subject = '指定图层裁图' if op.name.endswith('_matte') else '整张清理后的底板'
        return _image_cost({'image': 'pool', 'image_method': 'apizn'}) + f'；将向智纽上传{subject}，出图 1 张，需单独同意。'
    if op.name == 'ocv_job_resume' and (arguments.get('query') or {}).get('confirm_legacy_image_cost'):
        return ('费用：继续旧版号池任务可能重新生成未完成的图片并重复扣积分，尤其是带参考图的画面。'
                '请先核对原单和账单，单独取得用户对这次风险的明确同意后才能继续。')
    if op.name == 'ocv_image_studio_create':
        route = task or {}
        provider = route.get('provider') or body.get('provider', 'custom')
        if provider == 'pool':
            cost = _image_cost({'image': 'pool', 'image_method': route.get('method') or body.get('method', 'running')})
        elif provider == 'custom':
            cost = '费用：使用你自己的图像 API，按服务商计费；OCV 不知道单价，不能套用号池积分价格'
        else:
            return UNPRICED
        return cost + '；提示词和所选参考图将发送至该渠道，计入 AI 预算出图 1 张'
    if op.name == 'ocv_agent_voice_design_create':
        return ('费用：免费创建一个候选，占一个百炼自定义音色名额；只发送声音描述、试音词及必要参数。'
                '返回原始试听，不另合成。审核通过后换词用 Qwen 按输入和输出 Token 另计。')
    if op.name == 'ocv_agent_tts_create':
        voice = str(body.get('qwen_voice') or '').strip()
        if body.get('engine') == 'drama3' and str(body.get('tts_voice_id')).startswith('designed:'):
            return '费用：Drama 3 本地复配，不外发、不计费；使用已保存的试听与原话，须确认授权及服务条款，效果可能与云端不同'
        qwen_rate = ('3.1 Flash 按输入和输出 Token' if voice.endswith('_v3.1') or voice.startswith('designed:')
                     else '基础合成按字符')
        return {'qwen': f'费用：使用你自己的阿里云 Qwen 配音 API，{qwen_rate}由服务商计费；计入 AI 预算的付费配音 1 次',
                'cluster': '费用：使用 OCV 集群配音，按字数扣号池积分（每开始的 200 字为一个计费单位，单价及结算以服务端为准）；计入 AI 预算的付费配音 1 次'}.get(
                    body.get('engine'), '费用：本机显卡配音，不计费；不写入任何项目')
    if op.name in {BATCH_CONFIRM, CLOUD_CONFIRM}:
        route = task or {}
        if not route.get('points'):
            return UNPRICED
        expiry = time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(route['expires_at']))
        count = len(route['shots']) if op.name == BATCH_CONFIRM else 1
        scope = (f"批量 {count} 镜，上限 {route['max_points']} 积分，逐镜核对依赖"
                 if op.name == BATCH_CONFIRM else CLOUD_H3_MODES[route['mode']])
        window = (f'最早报价到期 {expiry}，与确认计划准备后 10 分钟取较早者；过期后未发镜头须重新询价和确认。'
                  if op.name == BATCH_CONFIRM else f'报价到期 {expiry}，确认计划最长 10 分钟。')
        return (f"费用：集群 H3 4+2，{route['service']} {route['account']}，{scope}。"
                f"正式报价 {route['points']} 积分。{window}确认后才发单；"
                f"计入 AI 预算的付费动态视频 {count} 镜。实扣或退回以结算记录为准。")
    if op.name == BATCH_RESUME:
        return ('费用：可能派发原批次中尚未提交、已授权且报价仍有效的付费镜头，不重复计入 AI 预算。'
                '仅查进度请用 ocv_agent_video_batch_status。')
    if op.name == BATCH_CANCEL:
        return '只停止后续派发；在途镜头仍可能完成并扣积分，逐镜查状态与结算。'
    if op.name == 'ocv_agent_video_create':
        form = arguments.get('form') or {}
        if form.get('backend') == 'cloud_h3':
            mode = _cloud_video_mode(arguments)
            route = task or {}
            target = f"{route['service']} {route['account']}" if route.get('account') else '原授权的集群账号'
            sound = '、单声道音频副本' if mode != 'image' else ''
            scope = (f'费用：集群 H3 4+2，{CLOUD_H3_MODES[mode]}。预检不向集群上传；确认后向 {target} '
                     f'发送参考图副本{sound}、H3 提示词和参数。')
            if form.get('quote_only') is True:
                return scope + '仅授权上传取报价，不建单，不扣生成积分；发单须按正式报价另行确认。'
            price = f"授权上限 {route['max_points']} 积分" if route.get('max_points') else '上限未知，不可直接发单'
            return (scope + price + '。正式报价、规格与授权相符才发单；计入 AI 预算的付费动态视频 1 镜。'
                    '预算次数不是积分，实扣或退回以结算记录为准。')
        if form.get('backend') == 'api':
            return '费用：图片与提示词将发往你自己的视频 API，1 次付费请求，按服务商计费（OCV 不知道单价）；计入 AI 预算的付费动态视频 1 镜；提交后停止不会撤销远端任务'
        profile = _tela_profile(form)
        if profile:
            mode = '对口型，成片使用原配音' if arguments.get('audio_path') else '图生视频'
            return (f'费用：本地 Tela {TELA_RECIPES[profile]} {mode}，OCV 不收费。'
                    '素材仅在 OCV 所在电脑上处理，不外发，不调用付费语言模型；共用本机显卡，可能排队。')
        if form.get('backend') == 'comfyui':
            return ('费用：OCV 不收费。图片与提示词会发送到所选的外部 ComfyUI，可能在别的机器上；'
                    '若为付费服务，由该服务另计。')
        return UNPRICED
    if op.name == 'ocv_agent_tts_resume':
        action = tts_resume_action(arguments, task)
        if action == 'local_retake':
            return '费用：本机补录指定句，不计费；另存新任务，未改的句子复用原音频。'
        if action == 'cluster_first_submit':
            return ('费用：这条集群配音的原单不存在或无法确认，现在用原请求号重新投递：若原单其实存在只会找回、不会重复扣；'
                    '否则就是第一次付费提交，按字数扣号池积分。创建时已计入预算，不再重复计入')
        if action == 'resend_qwen':
            return '费用：会重新合成“提交后结果不明”的 Qwen 段落，这几段可能被重复计费；其余只继续原任务'
        return {'cluster_query': '费用：只查询原集群任务并取回结果，不新建付费任务',
                'cluster_lookup': '费用：只在发单账号的集群任务列表里按原请求号查找原单，找不到也不会新建任务（查不到不代表没有扣费）'}.get(
                    action, '费用：只继续原任务（Qwen 跳过已完成段落、本机引擎不计费），不重复付费')
    if op.name == 'ocv_agent_video_resume':
        if (task or {}).get('backend') == 'cloud_h3':
            if body.get('start_generation') is True:
                raise ValueError('集群 H3 继续不能付费提交，请查原任务和正式报价')
            return ('费用：只查原集群任务、取回或重新封装，不重新提交，不新增生成费用。'
                    '查不到原单不代表未扣积分；结果不明先核对账单。')
        if body.get('start_generation') is True:
            return '费用：这条此前从未提交，现在开始第一次付费生成（创建时已计入预算，不再重复计入）'
        return '费用：只查询并取回服务商已受理的原任务，不重新提交，不新增费用'
    if op.name == 'ocv_video_vibe_cloud_continue_steps':
        image_notice='不新增图片请求；本任务后续续接也不能重新开启图片授权'
        if body.get('confirm_remaining_images') is True:
            used,limit=body.get('expected_image_requests'),body.get('expected_image_limit')
            remaining=max(0,limit-used) if type(used) is int and type(limit) is int else '以校验后的原记录为准'
            image_notice=(f'已单独确认沿用原图片权限：最多使用原剩余 {remaining} 次图片请求，可能计费；'
                '原权限已关闭、用量已变或渠道不一致则拒绝，不增加图片额度、不切换渠道')
        return (f'手动从空响应前保存步骤继续调用 Vibe 专用模型，可能计费；明确追加 {body.get("additional_model_calls",0)} 次模型调用，'
                '原用量保留，原剩余预算仍有效，累计授权不超过50次，失败请求和交付核查均计入。'
                +image_notice+'；只制作预览，不覆盖正式镜头，不自动重试、不重放旧工具；'
                '同一request_id不会重复增加预算或重启任务')
    if op.name == 'ocv_video_vibe_cloud_continue_review':
        return (f'从已有预览继续调用 Vibe 专用模型检查与返工，可能计费；明确追加 {body.get("additional_model_calls",0)} 次模型调用，'
                '原有剩余预算仍有效，累计授权不超过50次；失败请求和独立交付审核均计入预算。'
                '复用现有素材与代码，本机重新校验和渲染，不新增图片请求、不覆盖正式镜头；同一request_id不会重复增加预算或重启任务')
    if op.name == 'ocv_video_vibe_cloud_create':
        if body.get('template_mode') == 'layered':
            budget = body['max_image_requests']
            policy_supported = 'advanced_subject_separation' in (schema or {}).get('properties', {}).get('body', {}).get('properties', {})
            return ('本镜核心图、已绑定参考图和最终字幕时间戳将发送到独立 Vibe API，设计及视觉核查可能计费；'
                    + ('已启用高级主体分离：可在本机使用 RMBG 提取主体，不启动 ComfyUI；'
                       if body.get('advanced_subject_separation') is True else
                       '默认稳定保留主体于底板，重建文字与装饰动效；本轮未启用高级主体分离，不调用 RMBG 把主体拆出；' if policy_supported else
                       '当前服务未提供主体策略开关，沿用旧原图分层行为，可在本机使用 RMBG 提取主体；')
                    + (f'背景提取沿用“本项目图像模型”的已保存渠道、模型和清晰度，图像请求上限为 {budget}，最多计费生成 1 张背景；'
                       if budget else '图像请求上限为 0，未授权背景出图；缺少可用背景时停止提示，不擅自加预算；')
                    + '对照原分镜图检查合成画面，最多一次视觉返工；视频在本机渲染，只预览、不自动采用，不自动切换渠道'
                    + ('；旧渠道任务可能仍在运行或计费，本计划明确授权用当前项目渠道另建任务，不会取消旧任务'
                       if body.get('confirm_new_image_task') else ''))
        return ('本镜核心图、已绑定参考图和最终字幕时间戳将发送到独立 Vibe API，设计及视觉核查可能计费；'
                '继承原分镜配色与背景风格，最多两轮修正；本轮不自动抠图、不调用图像模型，图像请求上限为 0；'
                '视频在本机渲染，不自动采用，不自动切换渠道')
    if op.name == 'ocv_video_agent_clean_background':
        return '调用 1 次本项目图像模型（定点删除并补全背景），可能计费；只写本镜制作包，不改项目'
    if op.name == 'ocv_video_vibe_anchored_create':
        if body.get('mode', 'full') == 'camera':
            return '仅镜头：本机渲染，不调用任何模型，不产生费用'
        return ('完整动效：调用 1 次本项目语言模型（判断旁白对应的画面元素）和 1 次本项目图像模型（提取干净背景），可能计费；'
                '识别与渲染都在本机，不需要 Vibe 专用 API；只生成预览，不替换正式镜头')
    if op.name == 'ocv_video_vibe_design':
        if body.get('engine', 'local') == 'local':
            return '仅本机提取和编排，不外发、不调用计费模型'
        return '使用本项目语言渠道，可能计费；' + ('发送版式文字和字幕，不发送图片'
            if body.get('model_input') == 'layout' else '发送缩略图和字幕')
    if op.name in LOCAL_COMPUTE_COST:
        return LOCAL_COMPUTE_COST[op.name]
    if op.access in {'edit', 'delete'}:
        return '本机修改，不调用计费模型，不产生费用'
    return UNPRICED


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def clean(value):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if is_credential_field(k) else clean(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r'(?i)\bBearer\s+[\w.\-]+', 'Bearer [REDACTED]', value)
        value = re.sub(r'\bsk-[A-Za-z0-9_-]{12,}', '[REDACTED]', value)
        value = re.sub(r'(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|password|authorization)\s*[=:]\s*)[^\s,;]+',
                       r'\1[REDACTED]', value)
    return value


def no_credentials(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if is_credential_field(key):
                raise ValueError('MCP 不接收密钥或账号凭据，请在 OCV 设置中配置后选择对应渠道')
            no_credentials(item)
    elif isinstance(value, list):
        for item in value:
            no_credentials(item)


class ApiError(Exception):
    def __init__(self, status, detail):
        self.status, self.detail = status, clean(detail)
        super().__init__(f'OCV HTTP {status}: {self.detail}')


class HttpSession:
    def __init__(self, base_url, cookie_file=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {'http', 'https'} or parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}
                or parsed.username or parsed.password or parsed.path not in {'', '/'} or parsed.query or parsed.fragment):
            raise ValueError('本版只连接本机 OCV origin，不接受远程地址、路径或 URL 凭据')
        jar = http.cookiejar.MozillaCookieJar(str(cookie_file)) if cookie_file else http.cookiejar.CookieJar()
        if cookie_file:
            jar.load(ignore_discard=True, ignore_expires=False)
        self.base_url = base_url.rstrip('/')
        self.client = httpx.Client(base_url=self.base_url, cookies=jar, follow_redirects=False,
                                   trust_env=False, timeout=httpx.Timeout(300, connect=5))

    def close(self):
        self.client.close()

    def call(self, method, path, **kwargs):
        if not path.startswith('/api/') and path != '/openapi.json':
            raise ValueError('禁止访问非 OCV 接口')
        if path in {'/api/session', '/api/codex-bridge/info', '/openapi.json'}:
            kwargs['timeout'] = 15
        with self.client.stream(method, path, **kwargs) as response:
            data = bytearray()
            for block in response.iter_bytes():
                data.extend(block)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError('OCV JSON 响应过大，请读取单镜资料或分页日志')
            try:
                payload = json.loads(data)
            except (UnicodeError, ValueError):
                payload = {'detail': 'OCV 返回非 JSON 内容'}
            if not 200 <= response.status_code < 300:
                raise ApiError(response.status_code, payload.get('detail', payload))
            return payload

    def download(self, method, path, folder, **kwargs):
        temporary = folder / (uuid.uuid4().hex + '.part')
        try:
            with self.client.stream(method, path, **kwargs) as response:
                if not 200 <= response.status_code < 300:
                    response.read()
                    try:
                        detail = response.json().get('detail')
                    except ValueError:
                        detail = '素材下载失败'
                    raise ApiError(response.status_code, detail)
                mime = response.headers.get('content-type', 'application/octet-stream').split(';')[0]
                # Preview endpoints sometimes return JSON/base64 instead of a file.
                if mime == 'application/json':
                    payload = bytearray()
                    for block in response.iter_bytes():
                        payload.extend(block)
                        if len(payload) > 16 * 1024 * 1024:
                            raise ValueError('预览 JSON 超过 16 MB')
                    return None, clean(json.loads(payload))
                extension = { 'image/jpeg': '.jpg', 'image/png': '.png', 'image/webp': '.webp',
                              'audio/wav': '.wav', 'audio/x-wav': '.wav', 'audio/mpeg': '.mp3',
                              'video/mp4': '.mp4', 'text/plain': '.txt', 'application/zip': '.zip',
                              'application/x-subrip': '.srt' }.get(mime, '.bin')
                size = 0
                with temporary.open('xb') as handle:
                    for block in response.iter_bytes():
                        size += len(block)
                        if size > MAX_BYTES:
                            raise ValueError('文件超过 256 MB 下载上限，请使用 OCV 成果目录')
                        handle.write(block)
                final = temporary.with_suffix(extension)
                temporary.replace(final)
                return final, mime
        finally:
            temporary.unlink(missing_ok=True)


def _readiness(client):
    """A missing endpoint on an older OCV means unknown, never missing credentials."""
    try:
        data = client.call('GET', '/api/ocv-mcp-endpoint/service-readiness', timeout=4)
    except (ApiError, httpx.HTTPError, ValueError, OSError):
        data = None
    data = data if isinstance(data, dict) else {}
    configured = data.get('configured')
    configured = configured if isinstance(configured, dict) else {}
    return {'cloud_authenticated': data.get('cloud_authenticated') if isinstance(data.get('cloud_authenticated'), bool) else None,
            'configured': {k: configured.get(k) if isinstance(configured.get(k), bool) else None
                           for k in SETTINGS_SERVICES}}


def _settings_frontend_ready():
    # Never navigate to an unrelated service on the dev port, or follow its redirects.
    try:
        with httpx.stream('GET', SETTINGS_UI, follow_redirects=False, trust_env=False, timeout=2) as page:
            if page.status_code != 200 or 'text/html' not in page.headers.get('content-type', ''):
                return False
            head = next(page.iter_bytes(chunk_size=8192), b'')
            return b'name="ocv-settings" content="1"' in head
    except (httpx.HTTPError, OSError):
        return False


class Adapter:
    def __init__(self, base_url, state_dir, *, cookie_file=None, upload_roots=(), upload_files=(),
                 read_only=False, allow_generation=False, allow_delete=False, transport_factory=None,
                 app_uploads=None):
        self.base_url = base_url.rstrip('/')
        self.transport_factory = transport_factory or (lambda: HttpSession(base_url, cookie_file))
        self.state = State(state_dir)
        self.upload_roots = tuple(Path(p).resolve(strict=True) for p in upload_roots)
        self.app_uploads = app_uploads
        self.import_root = Path(__file__).resolve().parents[3] / 'runtime' / 'ocv_mcp' / 'imports'
        # OCV's own AI work folders (agent kits): always allowed, they only hold files OCV or the AI made there.
        # Only the signed-in OCV user's own folder (agent_work/<user id>/) counts; see upload_file.
        self.work_root = (Path(__file__).resolve().parents[3] / 'workspace' / 'agent_work')
        self.upload_files = frozenset(Path(p).resolve(strict=True) for p in upload_files)
        self.started_at = time.time()
        if any(not p.is_file() or p.suffix.lower() not in UPLOAD_EXTENSIONS for p in self.upload_files):
            raise ValueError('单文件上传授权必须指向支持的素材文件')
        if any(not p.is_dir() for p in self.upload_roots):
            raise ValueError('上传授权根必须是目录')
        self.read_only, self.allow_generation, self.allow_delete = read_only, allow_generation, allow_delete
        self.bound, self.unavailable = {}, []
        self.schema_lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(4)
        self.dispatch_lock = threading.Lock()
        self.active = set()
        self.active_lock = threading.Lock()
        self.auth_cache = None  # (owner, plugin gate checked_at, OCV user ID, local mode)
        self.auth_lock = threading.Lock()
        self._settings_lock = threading.Lock()
        self._last_settings = {}
        try:
            self.state.maybe_prune()
        except Exception:
            pass  # Cleanup is best effort and must not block the MCP from starting.

    def authenticate(self, client, refresh=False):
        session = client.call('GET', '/api/session')
        user = session.get('user')
        if not user or user.get('id') is None:
            raise ValueError('请先登录 OCV；账号模式需提供有效 cookie-file，本地模式自动使用本地用户')
        owner = digest([self.base_url, user['id'], session.get('auth_mode')])
        with self.auth_lock:
            cached = self.auth_cache
            fresh = (not refresh and cached and cached[0] == owner
                     and time.monotonic() - cached[1] < GATE_CACHE_SECONDS)
        if not fresh:
            client.call('GET', '/api/codex-bridge/info')  # Honor native plugin enable/auth gate.
            with self.auth_lock:
                self.auth_cache = (owner, time.monotonic(), str(user['id']), session.get('auth_mode') == 'local')
        return owner

    def _local_upload_user(self, owner):
        with self.auth_lock:
            cached = self.auth_cache
        if self.app_uploads is not None and cached and cached[0] == owner and cached[3] and cached[2].isdigit():
            return cached[2]
        return None

    def _upload_roots(self, owner):
        # Explicit CLI grants are fixed. Never keep a previous copy of app grants
        # on errors or expose a local user's saved folders to an account session.
        if self._local_upload_user(owner) is None:
            return self.upload_roots
        return tuple(dict.fromkeys((*self.upload_roots, *self.app_uploads())))

    def _fixed_upload_hint(self, owner):
        if owner is None:
            return '尚未确认 OCV 连接或登录状态，只有启动时指定的授权可用。请先用 ocv_connection 检查连接，再重新预检。'
        with self.auth_lock:
            auth = self.auth_cache
        if not auth or auth[0] != owner or not auth[3]:
            return '当前不是已确认的本地用户会话，不读取本机页面的素材授权。请核对登录方式与连接参数。'
        if self.read_only:
            return '当前为只读固定连接，不会自动升级，请用户核对该客户端的授权。'
        return ('当前连接使用固定授权，单独保存目录或重启 OCV 无效。请用户在「AI 助手 → 本机直连 → '
                '素材授权未生效？检查旧连接」确认升级，完全重启 AI 工具，在新对话验证 live_uploads。'
                '未授权的文件仍需用户手选导入或保存专用目录。')

    def _agent_work_dir(self, owner):
        # A concurrent login must not lend its auto-authorized folder to an
        # already prepared request, including uploads on a submit worker.
        with self.auth_lock:
            cached = self.auth_cache
        if not cached or cached[0] != owner or not cached[2].isdigit():
            return None
        folder = self.work_root.resolve() / cached[2]
        return folder if folder.resolve() == folder else None

    def ensure_catalog(self, client, refresh=False):
        with self.schema_lock:
            if not self.bound or refresh:
                self.bound, self.unavailable = bind(client.call('GET', '/openapi.json'))

    def connect(self, refresh=False):
        client = self.transport_factory()
        try:
            owner = self.authenticate(client, refresh)
            self.ensure_catalog(client, refresh)
            return client, owner
        except Exception as exc:
            self.forget_auth(exc)
            client.close()
            raise

    def forget_auth(self, exc=None):
        """Drop the cached plugin-gate check, e.g. after plugin disable or logout (401/403/404)."""
        if exc is None or (isinstance(exc, ApiError) and exc.status in {401, 403, 404}):
            with self.auth_lock:
                self.auth_cache = None

    def allowed(self, op):
        if op.access == 'read':
            return True
        return not self.read_only and (op.access != 'generate' or self.allow_generation) and (
            op.access != 'delete' or self.allow_delete)

    def _entry_points(self):
        """Advertise only routes in this backend's schema. No provider or model probes at connect."""
        entries = {}
        bound = self.bound
        for key, check, create in (
            ('voice', 'ocv_agent_tts_voices', 'ocv_agent_tts_create'),
            ('voice_design', 'ocv_agent_voice_design_options', 'ocv_agent_voice_design_create'),
            ('image', 'ocv_image_studio_options', 'ocv_image_studio_create'),
            ('video', 'ocv_agent_video_options', 'ocv_agent_video_create'),
            ('realita', 'ocv_realita_options', 'ocv_realita_create'),
            ('project', 'ocv_creation_options', 'ocv_job_create'),
            ('reuse', 'ocv_agent_assets', None),
            ('setup', 'ocv_agent_setup', None),
            ('service_nodes', 'ocv_agent_service_nodes', None),
            ('supervision', 'ocv_agent_supervision', None),
            ('production_receipt', 'ocv_agent_production_receipts', None),
            ('toolbox', 'ocv_agent_toolbox', None),
        ):
            if check not in bound:
                continue
            entry = entries[key] = {'check': check}
            if create:
                entry['create_enabled'] = create in bound and self.allowed(bound[create][0])
                if create in bound:
                    entry['create'] = create
                    if key == 'video':
                        entry['accepts_audio_path'] = 'audio_path' in bound[create][1]['properties']
                        form = bound[create][1]['properties'].get('form', {}).get('properties', {})
                        if 'cloud_h3' in form.get('backend', {}).get('enum', []) and 'mode' in form:
                            entry['cloud_h3'] = '先查 options.cloud_h3 的实时能力及 H3 许可；不是本地显卡'
                            if CLOUD_CONFIRM in bound and self.allowed(bound[CLOUD_CONFIRM][0]):
                                entry['cloud_confirm'] = CLOUD_CONFIRM
                            if BATCH_CONFIRM in bound and self.allowed(bound[BATCH_CONFIRM][0]):
                                entry['batch_confirm'] = BATCH_CONFIRM
        if 'realita' in entries:
            for action in ('inputs', 'upload', 'preflight', 'status', 'logs', 'cancel', 'file', 'diagnostics'):
                name = 'ocv_realita_' + action
                if name in bound and self.allowed(bound[name][0]):
                    entries['realita'][action] = name
        if 'ocv_uploads' in bound and 'ocv_agent_music_analyze' in bound:
            entries['music'] = {'check': 'ocv_uploads', 'analyze': 'ocv_agent_music_analyze'}
        if 'voice' in entries and 'ocv_agent_tts_audition' in bound:
            entries['voice']['audition'] = 'ocv_agent_tts_audition'
        if 'voice_design' in entries:
            for action in ('list', 'status', 'audio', 'rename'):
                name = 'ocv_agent_voice_design_' + action
                if name in bound and self.allowed(bound[name][0]):
                    entries['voice_design'][action] = name
        for key, action, name in (
            ('setup', 'save', 'ocv_agent_setup_save'),
            ('service_nodes', 'save', 'ocv_agent_service_node_save'),
            ('service_nodes', 'activate', 'ocv_agent_service_node_activate'),
            ('supervision', 'review', 'ocv_agent_supervision_review'),
            ('production_receipt', 'save', 'ocv_agent_production_receipt_save'),
        ):
            if key in entries and name in bound and self.allowed(bound[name][0]):
                entries[key][action] = name
        if 'ocv_uploads' in bound and 'ocv_agent_seam_check' in bound:
            entries['seams'] = {'check': 'ocv_uploads', 'analyze': 'ocv_agent_seam_check'}
        return entries

    def status(self):
        client, owner = self.connect(refresh=True)
        try:
            readiness = _readiness(client)
        finally:
            client.close()
        work = self._agent_work_dir(owner)
        roots = self._upload_roots(owner)
        live = self._local_upload_user(owner) is not None
        return {'connected': True, 'base_url': self.base_url, 'operations': len(self.bound), 'ai_guide': discovery(),
                'entry_points': self._entry_points(),
                'entry_note': '仅验证本次连接，未制作。check 是 ocv_read 的 operation。create_enabled 只表示接口权限，非用户授权；'
                              '按需查模型、许可、渠道和预算。人物对口型还需本地 Tela 预设可用并支持原声。',
                'service_readiness': readiness,
                'read_only': self.read_only, 'generation_enabled': self.allow_generation,
                'delete_enabled': self.allow_delete, 'unavailable_operations': self.unavailable,
                'ui_automation': False, 'remote_connections': False,
                'upload_roots': [str(p) for p in roots],
                'agent_work_root': str(work) if work else None,
                'asset_hint': 'agent_work_root 已是本人的工作目录，无需追加账号。续作用 ocv_agent_assets 按任务号取 result.uri，不猜路径或扩大授权。',
                'upload_files': [str(p) for p in sorted(self.upload_files)],
                'live_uploads': live, 'accepts_import_uri': live,
                'upload_policy_loaded_at': time.time() if live else self.started_at,
                'upload_policy_fingerprint': digest([sorted(map(str, roots)), sorted(map(str, self.upload_files))]),
                'upload_policy_reload': ('AI 助手保存的上传目录在预检和提交时刷新，不撤销另行指定的固定授权。可请用户手选文件并复制 ocv://imports/ 引用；本机导入不代表同意外发。启动参数变更需重连。'
                                         if live else self._fixed_upload_hint(owner))}

    def open_settings(self, service):
        """Explicit tool only. Neither connecting nor reading an operation opens the browser."""
        if service not in SETTINGS_SERVICES:
            raise ValueError('仅支持 language、images、video、tts')
        skip = {'service': service, 'opened': False}
        if self.read_only:
            return {**skip, 'reason': 'read_only'}
        with self._settings_lock:
            client, owner = self.connect(refresh=True)
            try:
                readiness = _readiness(client)
            finally:
                client.close()
            configured = readiness['configured'][service]
            if readiness['cloud_authenticated'] is True:
                return {**skip, 'reason': 'cloud_signed_in'}
            if configured is True:
                return {**skip, 'reason': 'configured'}
            if configured is not False or readiness['cloud_authenticated'] is not False:
                return {**skip, 'reason': 'unknown', 'message': '无法确认是否缺配置，未打开浏览器。'}
            if self.base_url not in ('http://127.0.0.1:8010', 'http://localhost:8010') or not _settings_frontend_ready():
                return {**skip, 'reason': 'ui_unavailable', 'message': '未确认本机工作台入口，请用户从 OCV 工作台打开对应设置。'}
            url = SETTINGS_UI + '#ocv-settings=' + service
            recent = self._last_settings.get(service)
            if recent and recent[0] == owner and time.monotonic() - recent[1] < 60:
                return {**skip, 'reason': 'already_opened', 'url': url}
            try:
                opened = webbrowser.open(url, new=2)
            except (OSError, webbrowser.Error):
                opened = False
            if not opened:
                return {**skip, 'reason': 'browser_unavailable', 'url': url,
                        'message': '未能唤起浏览器，请用户在 OCV 电脑上打开此链接。'}
            self._last_settings[service] = (owner, time.monotonic())
            return {'service': service, 'opened': True, 'url': url,
                    'message': '已请求浏览器打开设置。由用户本人填写，切勿把密钥发到聊天。保存后只读复查。'}

    def upload_preflight(self, local_path):
        owner = None
        try:
            try:  # learn the signed-in user so their own OCV work folder is recognised; read-only
                client, owner = self.connect()
                client.close()
            except Exception:  # noqa: BLE001 - without OCV only explicitly authorised paths qualify
                owner = None
            file = self.upload_file({'local_path': local_path}, owner)
            return {'allowed': True, 'bytes': file.stat().st_size, 'upload_started': False}
        except (OSError, ValueError, RuntimeError) as exc:
            live = self._local_upload_user(owner) is not None
            return {'allowed': False, 'reason': clean(str(exc)) if isinstance(exc, ValueError) else '文件不存在或不可读取',
                    'upload_started': False,
                    'next_action': ('先核对文件、格式和大小。缺授权时请用户在「AI 助手 → AI 权限」只选本次文件并复制引用，或保存专用目录后再次预检；不绕过白名单。'
                                    if live else self._fixed_upload_hint(owner))}

    def operations(self, group='', offset=0, limit=30):
        client, _ = self.connect()
        client.close()
        rows = [{'name': op.name, 'description': op.description, 'access': op.access,
                 'enabled': self.allowed(op), 'transfer': op.transfer}
                for op, _ in self.bound.values() if not group or op.name.startswith('ocv_' + group)]
        return {'total': len(rows), 'items': rows[offset:offset+limit],
                'next_offset': offset+limit if offset+limit < len(rows) else None}

    def describe(self, operation):
        check_operation_name(operation)
        client, _ = self.connect()
        client.close()
        op, schema = self.operation_contract(operation)
        return {'name': op.name, 'description': op.description, 'access': op.access,
                'enabled': self.allowed(op), 'input_schema': schema,
                'method': op.method, 'endpoint': op.path,
                'workflow': 'read' if op.access == 'read' else 'prepare -> review -> commit -> receipt -> native task status',
                'warning': '保留原生权限、revision、时间轴和素材校验；无法得知尚未保存的页面编辑。'}

    def operation_contract(self, operation):
        check_operation_name(operation)
        if operation not in self.bound:
            raise OperationError(operation, 'OPERATION_UNAVAILABLE',
                f'当前 OCV 未提供 {operation} 的可用接口或完整参数契约。',
                '请调用 ocv_connection 刷新目录，并从 ocv_operations 选择可用操作；'
                '若刚更新软件，请加载新版 OCV 服务后重新连接 MCP。')
        return self.bound[operation]

    def validate(self, operation, arguments):
        op, schema = self.operation_contract(operation)
        no_credentials(arguments)
        if operation == 'ocv_agent_service_node_save':
            body = arguments.get('body')
            if not isinstance(body, dict) or clean(body) != body:
                raise ValueError('只提交公开节点参数，Key 请在 OCV 工作台填写。')
            try:
                url = urlsplit(str(body.get('base_url', '')))
                if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
                        or url.password is not None or url.query or url.fragment or url.port == 0):
                    raise ValueError
            except ValueError:
                raise ValueError('请填写无账号、口令、查询串及锚点的 http(s) 节点地址。') from None
        if operation == 'ocv_bridge_draft_save':
            parameters_schema = schema['properties']['body']['properties']['parameters']
            body = arguments.get('body')
            parameters = body.get('parameters') if isinstance(body, dict) else None
            if isinstance(parameters, dict):
                managed = set(parameters).intersection(parameters_schema.get('x-server-managed-fields', {}))
                if managed:
                    raise ValueError('参数不符合 OCV 契约：以下草稿字段由服务端自动设置，不得提交：'
                                     + ', '.join(sorted(managed)) + '；请仅提交 parameters.properties 中的可写字段。')
        errors = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda e: str(e.path))
        if errors and operation in SERVICE_NODE_EDITS:
            raise ValueError('节点参数不符合契约，请核对节点编号和公开字段，不要填写任何凭据。')
        if errors:
            shown = errors[:20]
            raise ValueError(f'参数不符合 OCV 契约（共 {len(errors)} 处' + ('，仅列前 20 处' if len(errors) > 20 else '') + '）：'
                             + '; '.join(f'{list(e.path)}: {e.message}' for e in shown))
        for value in arguments.get('path', {}).values():
            if not isinstance(value, (str, int)) or str(value) in {'.', '..'} or re.search(r'[/\\%?#\x00-\x1f]', str(value)):
                raise ValueError('路径参数包含非法字符')
        if not self.allowed(op):
            raise ValueError('此操作未获 MCP 启动配置授权；请由用户开启写入/生成/删除权限')
        if operation == 'ocv_realita_create':
            body = arguments['body']
            if 'system_prompt' in body and not re.sub(
                    r'<\s*Picture\s+1\s*>', '', body['system_prompt'] + ' ' + body.get('prompt', ''), flags=re.I).strip():
                raise ValueError('请填写系统提示词或动作与表情；跟随原图时可省略 system_prompt。')
        if op.name=='ocv_video_vibe_design' and arguments.get('body',{}).get('engine')=='model' and arguments['body'].get('confirm_model') is not True:
            raise ValueError('模型设计将向项目语言渠道发送本镜资料，可能计费。必须先取得用户同意并传 confirm_model=true，或使用 local。')
        if operation == 'ocv_agent_video_create':
            form = arguments['form']
            if form['backend'] == 'cloud_h3':
                _cloud_video_mode(arguments)
                if form.get('quote_only') is True and CLOUD_CONFIRM not in self.bound:
                    raise ValueError('本机缺少独立集群视频报价确认接口，请先升级并重连，未上传')
            elif form.get('mode') or form.get('quote_only'):
                raise ValueError('mode 与 quote_only 仅适用于显式选择的 cloud_h3，不自动变更渠道')
            elif 'audio_path' in arguments:
                if form['backend'] != 'comfyui' or form.get('profile_id') not in TELA_RECIPES:
                    raise ValueError('独立对口型只能使用本地 Tela 4+2 或 6+3')
            elif form.get('duration') is None:
                raise ValueError('图生视频需要 form.duration，只有提供 audio_path 时可省略')
        return op

    def route(self, op, args):
        path = op.path
        for key, value in args.get('path', {}).items():
            path = path.replace('{' + key + '}', quote(str(value), safe=''))
        if '{' in path:
            raise ValueError('缺少路径参数')
        return path

    def _import_info(self, uri, owner):
        # User-pasted opaque handle, not a browseable folder or a public asset.
        # Only the settings page publishes/removes the sidecar. Never use an
        # original path from it, even if a local file has been changed.
        uid = self._local_upload_user(owner)
        match = re.fullmatch(r'ocv://imports/([0-9a-f]{32})', uri)
        if not uid or not match:
            raise ValueError('本连接未获该文件授权，请核对当前本机连接和完整的导入引用')
        folder = self.import_root / uid
        stem = match[1]
        def checked(path, directory=False):
            info = path.lstat()
            if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not (stat.S_ISDIR(info.st_mode) if directory else
                            stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
                raise ValueError
            return info.st_size
        try:
            for path in (self.import_root.parent, self.import_root, folder):
                checked(path, directory=True)
            sidecar = folder / (stem + '.json')
            if not 0 < checked(sidecar) <= 4096:
                raise ValueError
            meta = json.loads(sidecar.read_text(encoding='utf-8'))
            if (not isinstance(meta['name'], str) or not 1 <= len(meta['name']) <= 255
                    or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f\ud800-\udfff]', meta['name'])
                    or type(meta['bytes']) is not int):
                raise ValueError
            ext = Path(meta['name']).suffix.lower()
            file = folder / (stem + ext)
            if (ext not in UPLOAD_EXTENSIONS or not re.fullmatch('[0-9a-f]{64}', meta['sha256'])
                    or not 0 < checked(file) == meta['bytes'] <= 100 * 1024 * 1024):
                raise ValueError
            return file, meta['sha256']
        except (KeyError, TypeError, OSError, ValueError, RecursionError):
            raise ValueError('导入引用已撤销、文件变化或不属于当前用户，请核对后重新选择') from None

    def upload_file(self, arguments, owner=None):
        local = str(arguments['local_path'])
        if local.startswith('ocv://imports/'):
            return self._import_info(local, owner)[0]
        if local.startswith('ocv://assets/'):
            # A file this user downloaded through MCP earlier (e.g. an image-studio result): only their own.
            file, _mime = self.asset_file(local.removeprefix('ocv://assets/'), expected_owner=owner)
            if file.suffix.lower() not in UPLOAD_EXTENSIONS or file.stat().st_size > 100 * 1024 * 1024:
                raise ValueError('不支持该上传文件类型或文件过大')
            return file
        raw = Path(local)
        if not raw.is_absolute():
            raise ValueError('上传路径必须是绝对路径')
        file = raw.resolve(strict=True)
        # OCV's AI work folders hold only files OCV or the AI made there, but only the current user's own.
        own = self._agent_work_dir(owner)
        in_work = bool(own) and own in file.parents
        if self.import_root in file.parents:
            raise ValueError('导入副本只接受本人分享的 ocv://imports/ 引用，不能通过磁盘路径访问')
        if file not in self.upload_files and not in_work and not any(root in file.parents for root in self._upload_roots(owner)):
            raise ValueError('文件不在用户授权的上传目录内')
        if not file.is_file() or file.suffix.lower() not in UPLOAD_EXTENSIONS:
            raise ValueError('不支持该上传文件类型')
        if file.stat().st_size > 100 * 1024 * 1024:
            raise ValueError('单次上传上限 100 MB；具体入口可能有更低限制')
        return file

    def _upload_parts(self, op, arguments, owner):
        # Both inputs use the same owner/allowlist checks. Hash the exact bytes
        # that will be sent, including the optional narration, in fixed order.
        sources = {'file': self.upload_file(arguments, owner)}
        if op.name == 'ocv_agent_video_create' and 'audio_path' in arguments:
            audio = self.upload_file({'local_path': arguments['audio_path']}, owner)
            if audio.suffix.lower() not in {'.wav', '.mp3', '.m4a', '.aac', '.flac', '.ogg'}:
                raise ValueError('audio_path 需要 WAV、MP3、M4A、AAC、FLAC 或 OGG 音频')
            sources['reference_audio'] = audio
        parts, hashes = {}, []
        for field, file in sources.items():
            limit = (30 if op.name == 'ocv_agent_video_create' else 100) * 1024 * 1024
            if op.name == 'ocv_realita_upload':
                if file.suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp'}:
                    limit = 30 * 1024 * 1024
                elif file.suffix.lower() not in {'.wav', '.mp3', '.m4a', '.aac', '.flac', '.ogg'}:
                    raise ValueError('数字人只接受角色图片或原声音频。')
            with file.open('rb') as handle:
                data = handle.read(limit + 1)
            if len(data) > limit:
                raise ValueError(f'上传文件超过 {limit // 1024 // 1024} MB')
            hashes.append(hashlib.sha256(data).hexdigest())
            filename = file.name if op.name == 'ocv_realita_upload' else 'upload' + file.suffix.lower()
            parts[field] = (filename, data,
                            mimetypes.guess_type(file.name)[0] or 'application/octet-stream')
        # Recheck after reading both inputs: revocation while opening a second
        # (potentially large) file must also invalidate the first one.
        for (field, file), sha in zip(sources.items(), hashes):
            source = arguments['local_path' if field == 'file' else 'audio_path']
            if source.startswith('ocv://imports/'):
                if (file, sha) != self._import_info(source, owner):
                    raise ValueError('导入副本内容已变化，请撤销后重新选择')
            elif not source.startswith('ocv://assets/') and self.upload_file({'local_path': source}, owner) != file:
                raise ValueError('素材路径在读取时发生变化，未提交')
        return parts, hashes[0] if len(hashes) == 1 else digest(hashes)

    @staticmethod
    def _check_tela(client, op, profile):
        options = client.call('GET', '/api/agent/tools/video/options')
        access = options.get('h3_access') or {}
        if access.get('accepted') is not True:
            if access.get('needs_confirmation'):
                raise OperationError(op.name, 'H3_CONFIRMATION_REQUIRED',
                    '本地 Tela 需要本人确认 MiniMax H3 地区和许可，尚未提交。',
                    '请本人在 OCV「AI 助手 → MiniMax H3 使用条件」查看并确认；确认后重新预检，不要代用户确认或切换付费渠道。')
            raise OperationError(op.name, access.get('code') or 'H3_TERMS_UNAVAILABLE',
                access.get('message') or '无法核实 MiniMax H3 使用条件，请更新并重启 OCV。',
                '未提交。请检查 ocv_agent_video_options 的 h3_access；不要自动改用其他渠道。')
        if op.name == 'ocv_realita_create':
            # Realita uses its own C engine, not a regular short-video recipe or queue.
            return
        presets = options.get('comfyui', {}).get('presets', [])
        preset = next((p for p in presets if p.get('profile_id') == profile), {})
        if preset.get('runtime') != 'tela' or preset.get('available') is not True:
            raise OperationError(op.name, 'TELA_UNAVAILABLE', preset.get('reason') or '本地 Tela 预设不可用。',
                                 '未提交。请先核对本地 Tela 安装指引。')
        # Advisory snapshot, checked again before commit. Do not fingerprint
        # volatile occupancy: only the backend can atomically admit this task.
        queue = options.get('tela_queue') or {}
        if queue.get('available_slots') == 0:
            raise OperationError(op.name, 'TELA_QUEUE_FULL', '本地 Tela 等待队列已满，本次未提交。',
                                 '先用 ocv_agent_video_status 或 ocv_agent_assets 查询已有任务，等有空位再核对。'
                                 '不要重复提交已有任务，也不要擅自切换付费渠道。')

    def _realita_guard(self, client, owner, op, body):
        # Only the user's dedicated library is in scope. A legacy editor upload
        # id or a guessed path may work in the UI but is not an MCP file grant.
        assets = client.call('GET', '/api/realita/inputs').get('assets', [])
        selected = {}
        for kind in ('image', 'audio'):
            asset = next((item for item in assets if item.get('kind') == kind and
                          item.get('id') == body[kind + '_id']), None)
            if not asset:
                raise ValueError('数字人素材不存在、类型不符或已被替换。请从 ocv_realita_inputs 重新选择。')
            selected[kind] = {k: asset[k] for k in ('id', 'name', 'size')}
        if op.name == 'ocv_realita_preflight':
            return {'inputs': selected}

        # Native preflight remembers the last pair. Never invoke it from a read
        # or silently run it again to approve a different selection.
        selection = {k: body[k] for k in REALITA_MEDIA}
        fingerprint = digest(['ocv_realita_preflight', {'body': selection}])
        receipt = self.state.recent_submission(owner, 'ocv_realita_preflight', fingerprint, max_age=86400)
        check = (receipt or {}).get('data') or {}
        if (check.get('can_generate') is not True
                or any(check.get(k) != selection[k] for k in ('size_id', 'start_ms', 'duration_ms', 'auto_split'))
                or not all(isinstance(check.get(k), (int, float)) and check[k] > 0
                           for k in ('part_count', 'target_frames', 'duration'))
                or not body['auto_split'] and check['part_count'] != 1):
            raise ValueError('请先用相同素材、尺寸、选段和分段方式完成 ocv_realita_preflight（24 小时内），核对实际时长后再生成。')
        status = client.call('GET', '/api/realita/status')
        if status.get('ready') is not True:
            raise ValueError(status.get('reason') or '本机数字人组件未就绪。')
        if status.get('busy') is not False:
            raise ValueError('已有本机数字人任务，请先核对 ocv_realita_options.jobs，不要重复提交。')
        gpu = status.get('gpu') or {}
        if gpu.get('available') is not True:
            raise ValueError(gpu.get('reason') or '本机显卡暂不可用，请核对 ocv_realita_options。')
        if 'ocv_agent_video_options' in self.bound:
            self._check_tela(client, op, None)
        return {'inputs': selected, 'realita': check}

    def guard(self, client, op, arguments, owner):
        path = arguments.get('path', {})
        if op.name in {'ocv_realita_create', 'ocv_realita_preflight'}:
            return self._realita_guard(client, owner, op, arguments['body'])
        if op.name in SERVICE_NODE_EDITS:
            identity = path.get('identity') or arguments.get('body', {}).get('id')
            if not identity:
                return {'service_node_action': '只保存公开草稿，不切换、不复制 Key'}
            if not re.fullmatch('[0-9a-f]{16}', str(identity)):
                raise ValueError('节点编号无效，请重新查询。')
            listing = client.call('GET', '/api/agent/service-nodes')
            node = next((n for n in listing.get('nodes', []) if n.get('id') == identity), None)
            if not node or not re.fullmatch('[0-9a-f]{16}', str(node.get('revision', ''))):
                raise ValueError('节点不存在或未提供版本，请刷新节点列表。')
            activating = op.name == 'ocv_agent_service_node_activate'
            if activating and not node.get('configured'):
                raise ValueError('请先在 OCV「接口与服务」为该节点填写 Key，再重新预览。')
            return {'service_node': {k: node.get(k) for k in
                    ('id', 'name', 'kind', 'model', 'base_url', 'protocol', 'revision')},
                    'service_node_action': ('切换本机后续任务使用的接口，不自动生成或切换号池' if activating
                                            else '修改已保存节点，不切换生效')}
        if op.name == 'ocv_video_vibe_cloud_stop':
            # This endpoint targets an immutable task ID and checks ownership.
            # Unrelated project edits must not prevent stopping that old task.
            result = {k: path[k] for k in ('identity', 'shot_id', 'task_id')}
        elif 'identity' in path and ('/video-studio/' in op.path or '/codex-bridge/projects/' in op.path):
            record = client.call('GET', '/api/codex-bridge/projects/' + quote(str(path['identity']), safe='') + '/pack')
            result = {k: record.get(k) for k in ('id', 'revision', 'status', 'timeline_token')}
        elif 'job_id' in path:
            record = client.call('GET', '/api/jobs/' + quote(str(path['job_id']), safe=''))
            # Guard between preparation and submission. Atomic endpoint guards
            # still apply; this is not a replacement for a backend transaction.
            if op.name == 'ocv_job_cancel':
                result = {k: record.get(k) for k in ('id', 'created_at', 'run_id')}
                result['configuration'] = digest({k: v for k, v in record.get('request', {}).items() if not k.startswith('_')})
            elif op.name == 'ocv_tts_cancel':
                task = client.call('GET', '/api/jobs/' + quote(str(path['job_id']), safe='') + '/tts-editor/status')
                result = {'id': record.get('id'), 'task_id': task.get('task', {}).get('task_id')}
            else:
                result = {k: record.get(k) for k in ('id', 'status', 'updated_at', 'step')}
        else:
            result = {}
        if op.name == 'ocv_agent_video_create':
            profile = _tela_profile(arguments['form'])
            if profile:
                self._check_tela(client, op, profile)
        elif op.name == CLOUD_CONFIRM:
            endpoint = self.route(op, arguments).removesuffix('/cloud-confirm') + '/cloud-confirmation'
            result.update(_cloud_guard(client.call('GET', endpoint), arguments, confirm=True))
        elif op.name == BATCH_CONFIRM:
            checked = client.call('POST', '/api/agent/tools/video/batch/preflight', json=arguments['body'])
            result.update(_batch_guard(checked, arguments['body']))
        elif op.name == 'ocv_agent_video_resume':
            task = self._agent_task(client, op, arguments)
            if (task or {}).get('backend') == 'cloud_h3':
                if (arguments.get('body') or {}).get('start_generation') is True:
                    raise ValueError('集群 H3 继续只恢复原任务，不支持 start_generation')
                result['cloud_recover'] = True
        elif op.name == 'ocv_image_studio_create':
            result['image_route'] = client.call('POST', '/api/image-studio/preflight', json=arguments['body'])
        elif op.name == 'ocv_agent_voice_design_create':
            result['voice_binding'] = client.call('POST', '/api/agent/tools/voice-design/preflight',
                                                  json=arguments['body'])['binding']
        elif op.name == 'ocv_agent_tts_resume' and 'retake_sentences' in (arguments.get('body') or {}):
            tts_resume_action(arguments, self._agent_task(client, op, arguments))
        if op.transfer == 'upload':
            files, result['upload_sha256'] = self._upload_parts(op, arguments, owner)
            if op.name == 'ocv_agent_video_create' and arguments['form']['backend'] == 'cloud_h3':
                # Loopback OCV only. Neither this read-only check nor a failed commit guard
                # may submit assets, quote or generate on the remote service.
                checked = client.call('POST', '/api/agent/tools/video/cloud-preflight',
                                      data=_multipart_fields(arguments), files=files)
                result.update(_cloud_guard(checked, arguments))
        return result

    def compact(self, owner, payload, *, asset_list=False):
        payload = clean(payload)
        text = json.dumps(payload, ensure_ascii=False)
        if len(text) <= 18000:
            return {'data': payload}
        ident = self.state.put_result(owner, payload)
        summary = _task_summary(payload)
        if asset_list:
            # Keep the next pointer relative to this stored response, not the
            # original query's offset in all of the user's tasks.
            remaining = 16000 - len(json.dumps(summary, ensure_ascii=False))
            items = summary['items'] = []
            for row in payload.get('items', []):
                brief = _task_summary(row)
                remaining -= len(json.dumps(brief, ensure_ascii=False)) + 2
                if remaining < 0:
                    summary['next_page'] = {'result_id': ident, 'pointer': '/items', 'offset': len(items)}
                    break
                items.append(brief)
        return {'result_id': ident, 'summary': summary, 'characters': len(text),
                'root_keys': list(payload)[:80] if isinstance(payload, dict) else None,
                'instruction': '使用 ocv_result 按 JSON pointer 读取字段或分页列表；完整结果未丢弃。'}

    def execute(self, client, owner, op, arguments, upload_sha256=None, *, prepared_headers=None):
        kwargs = {'params': arguments.get('query', {})}
        if prepared_headers:
            kwargs['headers'] = prepared_headers
        if 'body' in arguments:
            kwargs['json'] = arguments['body']
        path = self.route(op, arguments)
        if op.transfer == 'upload':
            # Freeze the exact bytes inspected in prepare, rather than streaming
            # a mutable source file after the guard check.
            try:
                files, current_hash = self._upload_parts(op, arguments, owner)
                if current_hash != upload_sha256:
                    raise ValueError('上传内容在确认后变化')
            except (OSError, RuntimeError, ValueError) as exc:
                # No transport call yet. A revoked grant is a definite local
                # refusal, not an unknown paid submission that holds budget.
                reason = str(exc) if isinstance(exc, ValueError) else '无法读取已授权的文件'
                raise ApiError(409, reason + '；未发送文件') from None
            kwargs.update(data=_multipart_fields(arguments), files=files)
        if op.transfer == 'download':
            folder = self.state.folder / 'assets' / owner
            folder.mkdir(parents=True, exist_ok=True)
            file, mime_or_payload = client.download(op.method, path, folder, **kwargs)
            return {'asset': self.state.add_asset(owner, file, mime_or_payload)} if file else self.compact(owner, mime_or_payload)
        payload = client.call(op.method, path, **kwargs)
        if op.name == 'ocv_realita_options':
            # The native UI can delete history and files; the agent cannot.
            payload = {**payload, 'can_delete': False}
        asset_list = op.name in {'ocv_agent_assets', 'ocv_agent_voice_design_list'}
        if asset_list or op.name in {'ocv_agent_video_status', 'ocv_agent_tts_status', 'ocv_agent_video_create',
                                     'ocv_agent_video_resume', CLOUD_CONFIRM,
                                     'ocv_agent_voice_design_create', 'ocv_agent_voice_design_status',
                                     'ocv_agent_voice_design_rename'}:
            for row in payload.get('items', []) if asset_list else [payload]:
                task_id = row.get('task_id', '')
                if row.get('status') == 'completed' and row.get('result') and TOOL_TASK.fullmatch(task_id):
                    row['result'].update(tool_asset(task_id))
        elif op.name == 'ocv_image_studio_list':
            for row in payload.get('items', []):
                if row.get('status') == 'completed' and TOOL_TASK.fullmatch(row.get('id', '')):
                    row['asset'] = tool_asset(row['id'])
        elif op.name == 'ocv_creation_options':
            # /settings historically includes recent cross-project text and
            # local script names: expose only public creation choices.
            payload = {'tts': payload.get('tts', {}), 'model_options': payload.get('model_options', []),
                       'visual_modes': payload.get('visual_prompt', {}).get('modes', {})}
        elif op.name == 'ocv_vibe_model':
            payload = {k: payload[k] for k in ('base_url', 'model', 'max_image_requests', 'configured', 'source',
                'generation_policy','image_generation_enabled','effective_max_image_requests') if k in payload}
        return self.compact(owner, payload, asset_list=asset_list)

    def read(self, operation, arguments):
        check_operation_name(operation)
        client, owner = self.connect()
        try:
            op = self.validate(operation, arguments)
            if op.access != 'read':
                raise ValueError('写操作必须先 prepare，再 commit')
            return self.execute(client, owner, op, arguments)
        except ApiError as exc:
            self.forget_auth(exc)
            raise
        finally:
            client.close()

    def _film_hint(self, client, operation, arguments):
        """A live, non-blocking reminder, not part of the approval or cost guard."""
        if 'ocv_agent_supervision' not in self.bound or 'ocv_agent_preferences' not in self.bound:
            return {}
        body = arguments.get('body') or {}
        delivery = operation == 'ocv_video_export' or (
            operation == 'ocv_agent_production_receipt_save' and 'export' in body.get('external', []))
        planning = operation == 'ocv_job_create' or (
            operation == 'ocv_video_images_generate' and not body.get('shot_ids'))
        if not (delivery or planning):
            return {}
        try:
            prefs = client.call('GET', '/api/agent/preferences')
        except (ApiError, httpx.RequestError, ValueError):
            return {'supervision_note': '整片监督状态未核验，请查 ocv_agent_preferences。'}
        if not isinstance(prefs, dict) or prefs.get('production_supervision') is not True:
            return {}
        message = ('对照原方案按已入片时间线登记 delivery，检查动态镜头是否漏剪或被静图替换；'
                   '外剪未上报时说明未核验，不用任务数推算。'
                   if delivery else '先按定稿登记 plan，普通场景优先 OCV 动态视频，原理与精确数据用 Vibe。'
                   '尊重用户指定形式，展示前中后段分工及预计费用，再批量制作。')
        return {'supervision_note': '整片监督已开启。仅整片新制或重排：' + message +
                ' 使用 ocv_agent_supervision_review；展示不等于生成授权。'}

    def prepare(self, operation, arguments, request_id):
        check_operation_name(operation)
        if not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
            raise ValueError('request_id 必须为 8～100 位字母、数字、下划线或连字符')
        client, owner = self.connect()
        try:
            cost_schema = None
            if operation == 'ocv_video_vibe_cloud_create' and isinstance(arguments.get('body'), dict):
                _, schema = self.operation_contract(operation)
                cost_schema = schema
                mode = schema.get('properties', {}).get('body', {}).get('properties', {}).get('template_mode', {})
                if mode.get('default') == 'shotcraft' and 'template_mode' not in arguments['body']:
                    # Apply only while preparing a new approval. commit() must
                    # execute saved plans exactly as originally approved.
                    arguments = {**arguments, 'body': {**arguments['body'], 'template_mode': 'shotcraft'}}
            op = self.validate(operation, arguments)
            if op.access == 'read':
                raise ValueError('读取操作直接使用 ocv_read')
            if operation in {'ocv_realita_preflight', 'ocv_realita_create'}:
                # Normalize the same selection in both plans. In particular the native
                # preflight only reports part_count when start/duration is explicit.
                fields = self.bound[operation][1]['properties']['body']['properties']
                optional = ('size_id', 'start_ms', 'auto_split', 'system_prompt', 'prompt', 'seed', 'seed_locked')
                defaults = {k: fields[k]['default'] for k in optional if 'default' in fields.get(k, {})}
                arguments = {**arguments, 'body': {'duration_ms': None, **defaults, **arguments['body']}}
            guard = self.guard(client, op, arguments, owner)
            plan = self.state.prepare(owner, request_id, digest([operation, arguments]), operation, arguments, guard)
            saved = json.loads(plan['guard'])
            expires = plan['created'] + 600
            if op.name in {CLOUD_CONFIRM, BATCH_CONFIRM}:
                expires = min(expires, saved['cloud_h3']['expires_at'])
            return {**self.receipt_data(owner, plan), 'description': op.description, 'arguments': clean(arguments),
                    **self._film_hint(client, operation, arguments),
                    'guard': {k: v for k, v in saved.items()
                              if k not in {'voice_binding', 'h3_binding'}},
                    'state_changed_since_prepare': guard != saved,
                    'requires_confirmation': op.access in {'generate', 'delete'} or op.name in CONFIRM_FORMAL_EDITS,
                    'cost': self.cost(client, op, arguments, cost_schema, saved if 'cloud_h3' in guard else guard),
                    'ai_budget': self.budget_preview(client, op, arguments),
                    'native_validation': '尚未提交原生接口；业务条件仍以提交时的 OCV 校验为准',
                    'expires_at': expires}
        finally:
            client.close()

    def _agent_task(self, client, op, arguments):
        """Current state of the standalone tool task a resume refers to (None when unreadable)."""
        route = AGENT_TASK_STATUS.get(op.name)
        task_id = (arguments.get('path') or {}).get('task_id')
        if not route or not task_id:
            return None
        try:
            return client.call('GET', route + quote(str(task_id), safe=''))
        except Exception:  # noqa: BLE001
            return None

    def cost(self, client, op, arguments, schema=None, guard=None):
        if op.name in H3_APPROVALS:
            return operation_cost(op, arguments, schema, (guard or {}).get('cloud_h3'))
        if op.name == 'ocv_image_studio_create':
            return operation_cost(op, arguments, schema, (guard or {}).get('image_route'))
        if op.name in AGENT_TASK_STATUS:
            return operation_cost(op, arguments, schema, self._agent_task(client, op, arguments))
        identity = (arguments.get('path') or {}).get('identity')
        if op.name in PROJECT_COST_OPS and identity:
            try:
                status = client.call('GET', '/api/video-studio/' + quote(str(identity), safe='') + '/shot-status')
                text = project_cost(op, arguments, status)
                if text:
                    return text
            except Exception:  # noqa: BLE001 - older OCV without shot-status, or a transient read error
                pass
        return operation_cost(op, arguments, schema)

    def _status(self, client, identity):
        try:
            return client.call('GET', '/api/video-studio/' + quote(str(identity), safe='') + '/shot-status')
        except Exception:  # noqa: BLE001
            return None

    def _estimate(self, client, op, arguments):
        """(units, note, shots, ok). ok=False when a status-based estimate could not be read."""
        status = None
        if op.name in AGENT_TASK_STATUS:
            status = self._agent_task(client, op, arguments)
            if status is None and (arguments.get('body') or {}).get('resend_unknown') is True:
                return {}, '', [], False
        if op.name in VIDEO_STATUS_OPS:
            identity = budget_identity(op, arguments)
            status = self._status(client, identity) if identity else None
            if not isinstance(status, dict) or not isinstance(status.get('shots'), list):
                return {}, '', [], False
        units, note, shots = estimate_units(op, arguments, status)
        return units, note, shots, True

    def budget_preview(self, client, op, arguments):
        if op.access == 'read':
            return None
        units, note, _, ok = self._estimate(client, op, arguments)
        try:
            budget = client.call('GET', '/api/agent/budget')
        except Exception:  # noqa: BLE001 - older OCV without the global AI budget
            budget = None
        if not ok or not isinstance(budget, dict) or not isinstance(budget.get('remaining'), dict):
            return {'estimate': units, 'note': note or ('无法读取镜头状态，提交时会再次核验' if not ok else '')}
        over = [f'{p}:{k}' for p, rows in budget['remaining'].items() for k, v in units.items()
                if isinstance(rows, dict) and rows.get(k) is not None and v > rows[k]]
        return {'estimate': units, 'note': note, 'remaining': budget['remaining'], 'limits': budget.get('limits'),
                'would_exceed': over,
                'message': ('提交时将因超出 AI 预算被拒绝；请用户调高预算或缩小范围' if over else
                            '在预算内' if budget.get('limited') else '用户未设 AI 预算上限')}

    def reserve(self, client, op, arguments, plan_id):
        """Record the AI action and enforce the user's global budget. Returns (entry_id or None, rejection or None).
        Paid operations are refused when the budget cannot be verified; plain edits are still allowed (unlogged)."""
        if op.access == 'read':
            return None, None
        project, kind = budget_scope(op, arguments)
        unavailable = {'code': 'AGENT_BUDGET_UNAVAILABLE',
                       'message': '无法核验 AI 预算，未提交可能收费的操作；请确认 OCV 后台已更新并重启后重试。'}
        paid = op.access == 'generate'
        try:
            units, note, shots, ok = self._estimate(client, op, arguments)
            if not ok:
                return None, unavailable if paid else None
            row = client.call('POST', '/api/agent/activity',
                              json={'operation': op.name, 'label': op.description[:300], 'units': units,
                                    'project': project[:120], 'project_kind': kind,
                                    'shot_ids': [str(s) for s in shots if s][:200], 'plan_id': plan_id,
                                    'estimate_note': note[:300]})
            if not isinstance(row, dict) or not row.get('entry_id'):
                return None, unavailable if paid else None
            return row['entry_id'], None
        except ApiError as exc:
            if exc.status == 409 and isinstance(exc.detail, dict) and exc.detail.get('code') == 'AGENT_BUDGET_EXCEEDED':
                return None, exc.detail
            return None, unavailable if paid else None
        except Exception:  # noqa: BLE001
            return None, unavailable if paid else None

    def outcome(self, client, op, arguments, entry_id, status, message='', *, result=None):
        if not entry_id:
            return
        try:
            body = {'status': status, 'message': str(message)[:500]}
            # Older backends reject extra fields. Bind only IDs actually returned by
            # the native submission (a TTS retake can return a *new* task).
            if result and 'ocv_agent_production_receipts' in self.bound:
                payload = result.get('data') or result.get('summary')
                if isinstance(payload, dict):
                    if op.name in {'ocv_agent_voice_design_create', 'ocv_agent_tts_create', 'ocv_agent_tts_resume',
                                   'ocv_agent_video_create', 'ocv_agent_video_resume', CLOUD_CONFIRM}:
                        ref = payload.get('task_id')
                    elif op.name in {'ocv_image_studio_create', 'ocv_image_studio_resume', 'ocv_realita_create',
                                     'ocv_job_create', 'ocv_editor_create', 'ocv_video_export'}:
                        ref = payload.get('id') or payload.get('job_id')
                    else:
                        ref = None
                    batch_id = payload.get('batch_id')
                    if (op.name in {BATCH_CONFIRM, BATCH_RESUME} and isinstance(batch_id, str)
                            and re.fullmatch('batch_[a-f0-9]{16}', batch_id)):
                        body['result_ref'] = batch_id
                    elif isinstance(ref, str) and (TOOL_TASK.fullmatch(ref) or re.fullmatch('[a-f0-9]{12}', ref)):
                        body['result_ref'] = ref
                        if op.name == 'ocv_video_export' and type(payload.get('revision')) is int:
                            body['result_revision'] = payload['revision']
            client.call('POST', f'/api/agent/activity/{entry_id}/result', json=body)
        except Exception:  # noqa: BLE001 - activity log is best effort
            pass

    def receipt_data(self, owner, plan):
        with self.active_lock:
            active = plan['id'] in self.active
        result = {'plan_id': plan['id'], 'request_id': plan['request_id'], 'operation': plan['operation'],
                  'status': plan['status'], 'adapter_request_running': active}
        if plan['result']:
            result['result'] = json.loads(plan['result'])
        if plan['status'] == 'submitting' and not active:
            result['warning'] = '提交结果尚未确认（可能在另一连接执行或连接已中断）；请查原生任务状态，不会自动重发。'
        if plan['operation'] == BATCH_CONFIRM and plan['status'] in {'submitting', 'submitted', 'unknown'}:
            scope = json.loads(plan['guard'])['cloud_h3']
            result.update(batch_id='batch_' + plan['id'][:16], cloud_h3=scope,
                          task_ids=[row['task_id'] for row in scope['shots']],
                          note='按 batch_id 查 ocv_agent_video_batch_status；按 task_ids 取 ocv_agent_assets。'
                               '回执丢失不得重新建批；批次继续可能派发已授权的付费镜头。')
        elif (plan['operation'] in {'ocv_agent_video_create', CLOUD_CONFIRM}
                and plan['status'] in {'submitting', 'submitted', 'unknown'}
                and 'cloud_h3' in json.loads(plan['guard'])):
            scope = json.loads(plan['guard'])['cloud_h3']
            result['task_id'] = (json.loads(plan['arguments'])['path']['task_id']
                                 if plan['operation'] == CLOUD_CONFIRM else 'vid_' + plan['id'][:16])
            result['cloud_h3'] = scope
            result['note'] = ('仅授权上传报价，未授权生成。请查原任务的正式报价，另行确认后再发单。'
                              if scope['quote_only'] else
                              '按 task_id 查 ocv_agent_video_status，核对正式报价及实扣或退回。回执丢失只恢复原单；'
                              '查不到不等于未扣费，禁止自动重投。')
        elif (plan['operation'] == 'ocv_agent_voice_design_create'
                and plan['status'] in {'submitting', 'submitted', 'unknown'}):
            result['task_id'] = 'vd_' + plan['id'][:16]
            result['note'] = ('按 task_id 查 ocv_agent_voice_design_status，query.refresh=true 只查原音色。'
                              '提交不代表审核通过；若查不到记录请核对百炼，不自动重建。')
        elif plan['operation'] == 'ocv_realita_create' and plan['status'] in {'submitting', 'submitted', 'unknown'}:
            key = result.get('result', {}).get('data', {}).get('id')
            if isinstance(key, str) and re.fullmatch('[0-9a-f]{32}', key):
                result.update(task_id=key, note='按 path.key=task_id 查 ocv_realita_status；completed 后取 ocv_realita_file。')
            else:
                result['note'] = '等待原回执；仍不确定请核对 ocv_realita_options.jobs，禁止自动重复提交。'
        elif plan['status'] == 'submitted' and plan['operation'] == 'ocv_agent_setup_save':
            result['note'] = '已记录首次设置选择，不代表登录、切换接口、授权目录或修改监督开关。'
        elif plan['status'] == 'submitted' and plan['operation'] in SERVICE_NODE_EDITS:
            result['note'] = ('已切换个人节点，不改变项目号池选择，未调用模型。'
                              if plan['operation'] == 'ocv_agent_service_node_activate' else
                              '节点已保存，未切换。若 configured=false，请用户在本机「接口与服务」刷新节点并补填 Key。')
        elif plan['status'] == 'submitted' and plan['operation'] == 'ocv_agent_supervision_review':
            result['note'] = '制作监督已登记。向用户展示摘要与未解决事项；不是授权、已审片证明或生成任务。'
        elif plan['status'] == 'submitted' and plan['operation'] == 'ocv_agent_production_receipt_save':
            result['note'] = '制作回执已保存。向用户提供 result.data.id（长结果取 result.summary.id），可在「AI 助手 → AI 制作回执」核对。仅 completed 标为 OCV 已完成；external 是自述，实扣查账单。'
        elif plan['status'] == 'submitted':
            result['note'] = '这是原生接口提交回执，不代表配音、图片、视频或渲染任务已经完成；继续查询相应 status/get/logs。'
        return result

    def commit(self, plan_id, confirmed=False):
        client, owner = self.connect()
        transferred = False
        try:
            plan = self.state.get(owner, plan_id)
            if plan['status'] != 'prepared':
                return self.receipt_data(owner, plan)
            args = json.loads(plan['arguments'])
            op = self.validate(plan['operation'], args)
            if time.time() > plan['created'] + 600:
                raise ValueError('预览已过期，请核对当前状态后使用新的 request_id 准备')
            if (op.access in {'generate', 'delete'} or op.name in CONFIRM_FORMAL_EDITS) and not confirmed:
                raise ValueError('此操作必须取得用户对本计划的明确授权后 confirmed=true')
            guard = self.guard(client, op, args, owner)
            with self.dispatch_lock:
                latest = self.state.get(owner, plan_id)
                if latest['status'] != 'prepared':
                    return self.receipt_data(owner, latest)
                if guard != json.loads(plan['guard']):
                    if op.name in SERVICE_NODE_EDITS:
                        raise ValueError('接口节点已变化，请重新预览地址和模型并确认。')
                    if 'cloud_h3' in guard:
                        raise ValueError('集群 H3 的账号、服务、输入、规格或报价已变化，未提交；请重新准备并确认。')
                    if op.name == 'ocv_agent_voice_design_create':
                        raise ValueError('百炼配音设置已变化，本次未提交。请重新准备并确认音色设计。')
                    if op.name == 'ocv_image_studio_create':
                        raise ValueError('出图渠道或配置已变化，本次未提交。请重新核对 ocv_image_studio_options 并预检。')
                    raise ValueError('项目/最终配音/上传文件在预览后已变化，请重新读取并准备；未提交')
                if not self.slots.acquire(blocking=False):
                    raise ValueError('MCP 同时提交请求已达 4 个，请稍后查询并重试同一计划')
                if not self.state.claim(owner, plan_id):
                    self.slots.release()
                    return self.receipt_data(owner, self.state.get(owner, plan_id))
            entry_id, rejected = self.reserve(client, op, args, plan_id)
            if rejected:
                self.slots.release()
                self.state.finish(owner, plan_id, 'failed', {'http_status': 409, 'error': rejected})
                return self.receipt_data(owner, self.state.get(owner, plan_id))
            with self.active_lock:
                self.active.add(plan_id)

            def submit():
                try:
                    if op.name == 'ocv_job_cancel' and guard.get('run_id'):
                        args.setdefault('query', {})['expected_run_id'] = guard['run_id']
                    extra = {}
                    if op.name in SERVICE_NODE_EDITS and 'service_node' in guard:
                        extra['prepared_headers'] = {'If-Match': guard['service_node']['revision']}
                    elif op.name == 'ocv_agent_voice_design_create':
                        extra['prepared_headers'] = {'X-OCV-Plan-Id': plan_id,
                                                     'X-OCV-Voice-Scope': guard['voice_binding']}
                    elif op.name in H3_APPROVALS and 'h3_binding' in guard:
                        extra['prepared_headers'] = {'X-OCV-Plan-Id': plan_id,
                                                     'X-OCV-H3-Binding': guard['h3_binding'],
                                                     'X-OCV-Prepared-At': str(plan['created'])}
                    result = self.execute(client, owner, op, args, guard.get('upload_sha256'), **extra)
                    final = 'submitted'
                    if op.name == 'ocv_agent_voice_design_create':
                        # This synchronous route may have recorded a provider timeout or refusal
                        # while still returning HTTP 200 and an inspectable local candidate.
                        candidate = result.get('data') or result.get('summary') or {}
                        if candidate.get('status') in ('unknown', 'failed'):
                            final = candidate['status']
                    self.state.finish(owner, plan_id, final, result)
                    self.outcome(client, op, args, entry_id, final, result=result)
                except ApiError as exc:
                    self.forget_auth(exc)
                    # Server 5xx can occur after side effects; never blindly retry.
                    final = 'failed' if 400 <= exc.status < 500 else 'unknown'
                    self.state.finish(owner, plan_id, final, {'http_status': exc.status, 'error': exc.detail})
                    self.outcome(client, op, args, entry_id, final, exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail, ensure_ascii=False))
                except Exception as exc:
                    self.state.finish(owner, plan_id, 'unknown',
                                      {'error': clean(str(exc)), 'advice': '查询原生任务/素材状态；禁止把网络超时当作未提交而自动重试'})
                    self.outcome(client, op, args, entry_id, 'unknown', str(exc))
                finally:
                    client.close()
                    with self.active_lock:
                        self.active.discard(plan_id)
                    self.slots.release()

            worker = threading.Thread(target=submit, name='ocv-mcp-submit', daemon=True)
            try:
                worker.start()
            except Exception:
                with self.active_lock:
                    self.active.discard(plan_id)
                self.slots.release()
                self.state.finish(owner, plan_id, 'failed', {'error': '提交工作线程未启动；没有发送请求'})
                raise
            transferred = True
            return self.receipt_data(owner, self.state.get(owner, plan_id))
        finally:
            if not transferred:
                client.close()

    def receipt(self, plan_id):
        client, owner = self.connect()
        client.close()
        return self.receipt_data(owner, self.state.get(owner, plan_id))

    def discard(self, plan_id):
        client, owner = self.connect()
        client.close()
        return {'discarded': self.state.discard(owner, plan_id),
                'note': '只丢弃尚未提交的 MCP 计划。运行任务请使用原生 cancel/stop 操作。'}

    def result(self, result_id, pointer='', offset=0, limit=20):
        client, owner = self.connect()
        client.close()
        value = self.state.get_result(owner, result_id)
        if pointer:
            if not pointer.startswith('/'):
                raise ValueError('pointer 必须是 JSON pointer，如 /shots/0 或 /logs')
            walked = ''
            for raw in pointer[1:].split('/'):
                key = raw.replace('~1', '/').replace('~0', '~')
                if isinstance(value, list):
                    if not re.fullmatch(r'\d+', key) or int(key) >= len(value):
                        raise ValueError(f'JSON pointer {pointer} 在 {walked or "/"} 处无效：这里是长度 {len(value)} 的列表，'
                                         f'请使用 0～{max(0, len(value) - 1)} 的序号。')
                    value = value[int(key)]
                elif isinstance(value, dict):
                    if key not in value:
                        keys = list(value)[:40]
                        raise ValueError(f'JSON pointer {pointer} 在 {walked or "/"} 处找不到字段 {key!r}；'
                                         f'可用字段：{", ".join(map(str, keys))}{" …" if len(value) > 40 else ""}')
                    value = value[key]
                else:
                    raise ValueError(f'JSON pointer {pointer} 在 {walked or "/"} 处已是 {type(value).__name__} 值，不能继续向下读取。')
                walked += '/' + raw
        if isinstance(value, list):
            items, size = [], 0
            for item in value[offset:offset+limit]:
                count = len(json.dumps(item, ensure_ascii=False))
                if size + count > 18000:
                    if not items:
                        return {'total': len(value), 'oversized_item_pointer': pointer + '/' + str(offset),
                                'keys': list(item)[:80] if isinstance(item, dict) else None,
                                'instruction': '单项较大，请继续读取该 pointer 下的具体字段'}
                    break
                items.append(item)
                size += count
            next_offset = offset + len(items)
            return {'items': items, 'total': len(value),
                    'next_offset': next_offset if next_offset < len(value) else None}
        if isinstance(value, str) and len(value) > 18000:
            return {'text': value[offset:offset+18000], 'characters': len(value),
                    'next_offset': offset+18000 if offset+18000 < len(value) else None}
        if len(json.dumps(value, ensure_ascii=False)) > 18000:
            return {'keys': list(value), 'instruction': '结果仍较大，请使用更具体的 JSON pointer'}
        return {'data': value}

    def asset_file(self, asset_id, *, expected_owner=None):
        """A downloaded or finished asset of the signed-in user only, including full HTTP transfers."""
        client, owner = self.connect()
        try:
            if expected_owner and owner != expected_owner:
                raise ValueError('当前用户已变化，请切回原账号后重新核对素材')
            if asset_id.startswith('task_'):
                return self._finished_asset(client, owner, asset_id[5:])
        finally:
            client.close()
        item = self.state.asset(owner, asset_id)
        path = Path(item['filename']).resolve()
        if self.state.folder / 'assets' / owner not in path.parents or not path.is_file():
            raise ValueError('素材不可用或路径无效')
        return path, item['mime']

    def _finished_asset(self, client, owner, task_id):
        # No copies of large MP4s on each status check. Authorize via the live index,
        # and only serve the canonical fixed output, never an arbitrary returned path.
        if not TOOL_TASK.fullmatch(task_id):
            raise ValueError('单项素材编号无效')
        rows = client.call('GET', TOOL_ASSETS, params={'ids': task_id}).get('items', [])
        if (len(rows) != 1 or rows[0].get('task_id') != task_id or rows[0].get('status') != 'completed'
                or not rows[0].get('result')):
            raise ValueError('找不到当前用户已完成的素材')
        session = client.call('GET', '/api/session')
        user = (session.get('user') or {}).get('id')
        if not str(user).isdigit() or digest([self.base_url, user, session.get('auth_mode')]) != owner:
            raise ValueError('当前用户已变化，请重新查询素材')
        if task_id.startswith('vd_'):
            root, sub, mime = self.work_root, Path('tools/voice_design') / task_id / 'preview.wav', 'audio/wav'
        elif task_id.startswith('tts_'):
            root, sub, mime = self.work_root, Path('tools/tts') / task_id / 'audio.wav', 'audio/wav'
        elif task_id.startswith('vid_'):
            root, sub, mime = self.work_root, Path('tools/video') / task_id / 'clip.mp4', 'video/mp4'
        else:
            root, sub, mime = self.work_root.parent / 'image_studio', Path(task_id) / 'result.png', 'image/png'
        path = root.resolve() / str(user) / sub
        if (not path.is_file() or path.resolve() != path or
                Path(rows[0]['result'].get('file', '')).resolve() != path):
            raise ValueError('素材不可用或路径无效，请重新查询任务或使用下载操作')
        return path, mime

    def asset(self, asset_id):
        path, mime = self.asset_file(asset_id)
        if path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError('内联预览上限 8 MB。与 OCV 在同一台电脑时直接用下载回执里的 path；'
                             '通过 HTTP 连接时 GET <MCP 地址去掉 /mcp>/assets/<asset_id>（同一个 Bearer 令牌）取回完整文件')
        return path, mime
