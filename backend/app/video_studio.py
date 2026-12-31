"""Persisted first-stage video storyboard workspace."""
import copy
import json
import math
import hashlib
import re
import shutil
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Literal
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from .auth import require_user
from .cloud_image_channel import DEFAULT_IMAGE_SIZE, ICAN_RETIRED, ImageSize, apizn_canvas
from .video_plan import parse_srt, normalize_shots, edit_structure, plan_storyboard, planning_fingerprint
from .video_sources import list_sources, source_project, copy_assets, narration_groups
from . import video_scene_references as scene_references
from . import image_request_control as image_control
from . import shot_image_continuity as image_continuity
from . import storyboard_reference_snapshot as reference_snapshots
from .video_text_policy import normalize_text_mode
from .video_duration_limits import max_video_duration
from .language_routing import project_language_scope, uses_cloud_language

router = APIRouter(prefix='/api/video-studio')


def has_vibe_output(shot):
    """The chosen output is local animation, even if its formal file went missing."""
    return shot.get('kind') == 'video' and (shot.get('video_request') or {}).get('backend') == 'vibe'

def uses_vibe(shot):
    return bool(shot.get('vibe_reserved')) or has_vibe_output(shot)


def _preserve_vibe(record, shots):
    """A planner returns design fields only. Preserve trusted per-shot local choices,
    never accept a client's media path or silently remap an immutable adopted clip."""
    before = {s['id']:s for s in record.get('shots',[]) if uses_vibe(s)}
    if not before:
        return shots
    after = {s['id']:s for s in shots}
    for identity, old in before.items():
        new = after.get(identity)
        if new is None or new.get('slide_ids') != old.get('slide_ids'):
            raise ValueError(f'镜头 {identity} 已选用 Vibe，修改其字幕分组前请先撤回采用或取消预留；其他镜头可正常编辑')
        # Server-originated image/clip paths and undo history are not writable
        # plan fields. Only clean plan fields from the normalizer overlay them.
        merged = {**copy.deepcopy(old), **new}
        for key in ('video', 'video_version', 'video_attempt', 'video_request', 'video_status',
                    'video_backend', 'video_history', 'vibe_reserved', 'kind', 'kind_adjustment'):
            if key in old:
                merged[key] = copy.deepcopy(old[key])
            else:
                merged.pop(key,None)
        if old.get('image') and old.get('image_prompt') != new.get('image_prompt'):
            merged['image_prompt_out_of_sync'] = True
        if old.get('vibe_reserved'):
            merged.update(action='',video_prompt='',video_prompt_warnings=[])
            merged.pop('motion_plan',None)
        elif new.get('kind') == 'static' and has_vibe_output(old):
            # The local planner authored a core image, not new model prompts.
            for field in ('action','video_prompt','motion_plan','video_prompt_warnings'):
                if field in old:
                    merged[field] = copy.deepcopy(old[field])
        merged['warning'] = ''
        merged['generation_duration'] = None if merged['kind']=='static' else max(4,math.ceil(merged['duration']))
        new.clear()
        new.update(merged)
    return shots


def _audit_studio_shots(shots, reference_ids):
    from .video_agents import audit_storyboard
    # Vibe has a core-image contract, not an H3/Seedance motion prompt.
    candidates = [dict(s,kind='static',action='',video_prompt='') if uses_vibe(s) else s for s in shots]
    audited = audit_storyboard(candidates,reference_ids)
    return [dict(original,audit=row['audit'],image_prompt_warnings=row['image_prompt_warnings'])
            if uses_vibe(original) else row for original,row in zip(shots,audited)]

def _keep_unedited_mixed_assets(record, shots):
    """The audio editor can return a produced project to storyboard review.
    Rechecking the same design must not erase unaffected neighbors' clips."""
    if not any(uses_vibe(s) for s in record.get('shots', [])):
        return
    old = {s['id']: s for s in record.get('shots', [])}
    for row in shots:
        before = old.get(row['id'], {})
        if uses_vibe(before) or not (before.get('image') or before.get('video')):
            continue
        if (before.get('kind') == row['kind'] and before.get('slide_ids') == row['slide_ids'] and
                all((before.get(k) or '') == (row.get(k) or '') for k in ('image_prompt','video_prompt','action')) and
                before.get('reference_ids',[]) == row.get('reference_ids',[])):
            for key in before.keys()-row.keys():
                if key.startswith(('image','video','redraw_')) or key in {'audio_timing_adjustment','baseline_image_prompt'}:
                    row[key] = copy.deepcopy(before[key])


def _project_video_duration_blockers(record, shots):
    from .video_duration_limits import validate_video_duration
    positions = {shot['id']: index + 1 for index, shot in enumerate(record.get('shots', []))}
    blockers = []
    for offset, shot in enumerate(shots):
        if shot.get('kind') != 'video' or uses_vibe(shot):
            continue
        parameters = {**record.get('creation_parameters', {})}
        backend = (shot.get('video_generation_options') or {}).get('backend')
        if backend:
            parameters['video_generation_backend'] = backend
            if (shot.get('video_generation_options') or {}).get('profile_id'):
                parameters['comfyui_profile_id'] = shot['video_generation_options']['profile_id']
        try:
            validate_video_duration(shot['duration'], parameters,
                                    requested_duration=shot.get('generation_duration'))
        except ValueError as exc:
            index = positions.get(shot['id'], offset + 1)
            seconds = shot.get('duration')
            duration_label = (f"{seconds:.3f}".rstrip('0').rstrip('.')
                              if isinstance(seconds, (int, float)) and math.isfinite(seconds) else str(seconds))
            message = f"第 {index:02d} 镜（{duration_label} 秒）：{str(exc).removeprefix('本镜')}"
            blockers.append(dict(shot_id=shot['id'], index=index, message=message))
    return blockers


def _validate_project_video_durations(record, shots):
    # Explicit mixed-route opt-out allows planning/image review of long shots.
    # Preserve legacy review checks otherwise; submission always checks real caps.
    mixed_planning = record.get('creation_parameters', {}).get('dynamic_cluster_duration_recommended') is False
    validation_record = ({**record, 'creation_parameters': {'video_generation_backend': 'api'}}
                         if mixed_planning else record)
    validation_shots = ([{**shot, 'video_generation_options': {'backend': 'api'}} for shot in shots]
                        if mixed_planning else shots)
    blockers = _project_video_duration_blockers(validation_record, validation_shots)
    if blockers:
        raise ValueError('；'.join(item['message'] for item in blockers))


def _preserve_generation_options(record, shots, split_source=None):
    """Planning normalization must not reset an explicitly saved execution route."""
    previous = {shot['id']: shot for shot in record['shots']}
    for shot in shots:
        old = previous.get(shot['id'], split_source or {})
        if 'video_generation_options' in old:
            shot['video_generation_options'] = copy.deepcopy(old['video_generation_options'])
        for key in ('presenter_override', 'presenter_plan_status'):
            if key in old:
                shot[key] = copy.deepcopy(old[key])
        if shot['id'] in previous:
            for key in ('presenter_previous_motion', 'presenter_generated_motion'):
                if key in old:
                    shot[key] = copy.deepcopy(old[key])
        parameters = {**record.get('creation_parameters', {})}
        backend = (shot.get('video_generation_options') or {}).get('backend')
        if backend:
            parameters['video_generation_backend'] = backend
            if (shot.get('video_generation_options') or {}).get('profile_id'):
                parameters['comfyui_profile_id'] = shot['video_generation_options']['profile_id']
        from .video_duration_limits import max_request_duration
        maximum = max_request_duration(parameters)
        if shot.get('kind') == 'video':
            shot['warning'] = (f'本镜超过当前通道的 {maximum} 秒上限，请沿字幕边界拆分后再生成；配音与字幕会保留。'
                               if maximum is not None and float(shot.get('generation_duration') or 0) > maximum else '')
    return _preserve_vibe(record,shots)
ROOT = Path(__file__).resolve().parents[2] / 'workspace' / 'video_studio'
LOCK = threading.RLock()
ACTIVE = set()
CANCEL_EVENTS = {}
IMAGE_EDITS = set()
VIDEO_STAGE_STATUSES = {'video_generation_ready', 'video_generating', 'video_stopping', 'video_review',
                        'exporting', 'export_failed', 'completed'}

def image_edit_key(record_id, asset_id):
    return f'{record_id}:{asset_id}'

def project_has_image_edits(record_id):
    prefix = f'{record_id}:'
    return any(str(item).startswith(prefix) for item in IMAGE_EDITS)

class PlanningStopped(Exception):
    pass

class Create(BaseModel):
    name: str = Field(default='动态视频草案', max_length=100)
    srt: str = Field(min_length=1, max_length=300000)
    style: str = Field(default='', max_length=10000)
    characters: str = Field(default='', max_length=10000)
    world: str = Field(default='', max_length=10000)
    ratio: str = '16:9'
    dynamic_text_mode: Literal['text_assisted', 'visual_first', 'medical_paper'] = 'text_assisted'
    scene_references_enabled: bool = True

class Edit(BaseModel):
    revision: int
    shots: list[dict]

class ImportProject(BaseModel):
    job_id: str = Field(min_length=1, max_length=80)
    name: str = Field(default='', max_length=100)
    style: str = Field(default='生动清晰的简笔画风格', max_length=10000)
    characters: str = Field(default='', max_length=10000)
    world: str = Field(default='', max_length=10000)
    ratio: str = Field(default='16:9', pattern=r'^(16:9|9:16)$')
    from_audio_task: bool = False
    dynamic_text_mode: Literal['text_assisted', 'visual_first', 'medical_paper'] = 'text_assisted'
    scene_references_enabled: bool = True

class Structure(BaseModel):
    revision: int
    action: str
    index: int
    boundary: int | None = None

class Review(BaseModel):
    revision: int


class PresenterEdit(Review):
    enabled: bool = True
    speaker: str = Field(default='', max_length=500)


class AutoSplit(Review):
    include_neighbors: bool = False

class ProjectSettingsEdit(Review):
    name: str = Field(max_length=100)
    style: str = Field(default='', max_length=10000)
    characters: str = Field(default='', max_length=10000)
    world: str = Field(default='', max_length=10000)
    dynamic_text_mode: Literal['text_assisted', 'visual_first', 'medical_paper'] = 'visual_first'
    scene_references_enabled: bool = True
    video_generation_backend: Literal['api', 'comfyui', 'cloud_h3'] = 'api'
    comfyui_profile_id: str = Field(default='', max_length=80)
    comfyui_h3_prompt_agent: bool = False
    comfyui_reference_audio: bool = False
    presenter_mode: bool = False
    presenter_reference_id: str = Field(default='', max_length=200)
    dynamic_auto_advance: bool = False
    parameters: dict[str, Any] = Field(default_factory=dict)


class StoryboardConfirmation(Review):
    regenerate_shot_id: str | None = Field(default=None, max_length=100)
    confirm_adjusted_designs: bool = False

class DesignConfirmation(Review):
    shot_id: str

class StoryboardRedraw(BaseModel):
    revision: int
    prompt: str = Field(min_length=1, max_length=20000)
    reference_ids: list[str] = Field(default_factory=list, max_length=8)
    use_current_image: bool = False
    use_scene_reference: bool = True
    image_resolution: str | None = Field(default=None, pattern=r'^(1k|2k|4k)$')
    size: ImageSize | None = None


class ShotPromptRefresh(Review):
    basis: str = Field(pattern=r'^(action|image|full)$')
    action: str = Field(default='', max_length=20000)
    image_prompt: str = Field(default='', max_length=20000)
    action_only: bool = False


class ShotMotionEdit(Review):
    intent: str | None = Field(default=None, max_length=20000)
    kind: Literal['static', 'video']
    action: str = Field(default='', max_length=20000)
    video_prompt: str = Field(default='', max_length=20000)
    reference_audio_enabled: bool = True
    reference_audio_lipsync: bool = True
    presenter_speaking: bool | None = None


def _normalize_rgb_image(image: Path, *, strict: bool = False) -> bool:
    """Flatten transparent model output onto white and make .jpg honest JPEG."""
    from PIL import Image, ImageOps
    try:
        with Image.open(image) as source:
            actual_format = source.format
            transposed = ImageOps.exif_transpose(source)
            has_alpha = transposed.mode in {'RGBA', 'LA'} or (
                transposed.mode == 'P' and 'transparency' in transposed.info)
            if has_alpha:
                rgba = transposed.convert('RGBA')
                flattened = Image.new('RGBA', rgba.size, (255, 255, 255, 255))
                flattened.alpha_composite(rgba)
                output = flattened.convert('RGB')
            else:
                output = transposed.convert('RGB')
            changed = has_alpha or actual_format != 'JPEG' or source.mode != 'RGB'
            if changed:
                temporary = image.with_name(image.name + '.rgb.tmp')
                output.save(temporary, format='JPEG', quality=95, subsampling=0)
                temporary.replace(image)
            return changed
    except Exception:
        if strict:
            raise
        return False


def _image_configs(record, user_id=None):
    import module4_video_render as visual
    parameters = record.get('creation_parameters', {})
    snapshot = parameters.get('image_profile_snapshot')
    if parameters.get('use_cloud_image_pool'):
        if parameters.get('method') == 'ican':
            raise ValueError(ICAN_RETIRED)
        if user_id is None:
            raise ValueError('使用云端图像号池需要先登录账户；未改用个人 API。')
        from .cloud_client import cloud_client_for
        try:
            runtime = cloud_client_for(int(user_id)).image_pool_runtime()
            base = str(runtime.get('base_url') or '').strip().rstrip('/')
            token = str(runtime.get('access_token') or '').strip()
            if not base or not token:
                raise ValueError('missing runtime')
        except Exception as exc:
            if getattr(exc, 'code', '') == 'CLOUD_LOGIN_REQUIRED':
                raise ValueError(str(visual.CloudImageLoginRequired())) from exc
            raise ValueError('云端图像号池登录状态不可用，请检查云端连接并重新登录；未改用个人 API。') from exc
        from .cloud_image_channel import configure_channel
        configs = [configure_channel({
            'endpoint': base + '/image-pool/generate',
            'query_url': base + '/image-pool/query',
            'upload_url': base + '/image-pool/media/upload',
            'account_url': base + '/image-pool/account-status',
            'ratio': record.get('settings', {}).get('ratio') or '16:9',
            'resolution': str(parameters.get('image_resolution') or ('1k' if parameters.get('method') == 'apizn' else '2k')),
            'api_key': token, 'refresh_token': runtime.get('refresh_token', ''),
            'cloud_user_id': runtime.get('cloud_user_id', ''),
            'cloud_session_store_path': runtime.get('cloud_session_store_path', ''),
            'cloud_base_url': base, 'account_label': '云端号池', 'cloud_pool': '1',
        }, parameters.get('method', 'running'), parameters.get('size'))]
    elif isinstance(snapshot, dict):
        from .image_profiles import profile_provider_configs
        configs = profile_provider_configs(snapshot)
    else:
        try:
            configs = visual._provider_configs()
        except RuntimeError as exc:
            raise ValueError('本项目还没有选择出图渠道：请在「项目设置 · 本项目图像模型」里选择号池或已配置的个人 API，保存后再生成。') from exc
    if not configs:
        raise ValueError('请先在接口与服务中配置可用的图像 API')
    ratio = str(record.get('settings', {}).get('ratio') or '16:9')
    return [{**config, 'ratio': ratio} for config in configs]


def _image_route_label(configs):
    """Describe the resolved request, never credentials, URLs or global defaults."""
    labels = []
    for config in configs:
        if config.get('cloud_pool') == '1':
            if config.get('method') == 'apizn':
                label = f"智纽号池 · GPT Image 2.5 · 1K · {config.get('size') or DEFAULT_IMAGE_SIZE}"
            elif config.get('method') == 'ican':
                label = "ICAN 号池（已停用）"
            else:
                label = f"稳定版号池 · 服务端分配模型 · {str(config.get('resolution') or '2k').upper()} · {config.get('ratio') or '16:9'}"
        else:
            size = (config.get('size') or 'auto') if config.get('protocol') == 'openai_sync' else str(config.get('resolution') or '1k').upper()
            label = f"个人 API · {config.get('model') or '接口默认模型'} · {size} · {config.get('ratio') or '16:9'}"
        if label not in labels:
            labels.append(label)
    return '；'.join(labels)


def _material_references(record):
    catalog = {}
    for source, rows in (('project', record.get('references', [])), ('redraw', record.get('redraw_references', []))):
        for row in rows:
            catalog.setdefault(str(row['id']), {**row, 'source': source})
    return list(catalog.values())


def _shot_reference_paths(path, record, shot):
    catalog = {str(row.get('id')): row for row in _material_references(record)}
    result = []
    for reference_id in shot.get('reference_ids', shot.get('reference_image_ids', [])):
        row = catalog.get(str(reference_id))
        candidate = path / str((row or {}).get('file') or '')
        if not row or not candidate.is_file() or path.resolve() not in candidate.resolve().parents:
            raise ValueError('镜头参考素材不存在，请重新选择素材')
        result.append(str(candidate.resolve()))
    return result


def _scene_asset(record, shot):
    if shot.get('scene_reference_disabled'):
        return None
    return next((asset for asset in record.get('scene_assets', [])
                 if asset['id'] == shot.get('scene_reference_id') and not asset.get('disabled')), None)


def _bind_material_numbers(record, shot, prompt):
    """Translate project labels to this request's selected material order once."""
    if shot.get('image_material_numbers_bound'):
        return prompt
    catalog = {row['id']: row for row in _material_references(record)}
    rename = {catalog[identity].get('label', ''): f'图{index + 1}'
              for index, identity in enumerate(shot.get('reference_ids', [])) if identity in catalog}
    # “参照图片2/图像2” is the same project picture as “图2”; rewrite all spellings to this request's number.
    return re.sub(r'(?:图片|图像|图)\s*(\d+)(?!\d)', lambda match: rename.get('图' + match[1], match[0]), prompt)


def _image_inputs(path, record, shot, prompt, references=None, use_scene=True):
    """One input contract for first generation and subsequent image edits."""
    paths = list(references if references is not None else _shot_reference_paths(path, record, shot))
    # Filter both automatic and explicitly selected old scene files at the
    # actual generation boundary, not merely in the scene library UI.
    blocked = set()
    for item in record.get('scene_assets', []):
        old = [r.get('image') for r in item.get('bridge_image_history', [])]
        if item.get('disabled') or shot.get('scene_reference_disabled'):
            old.append(item.get('image'))
        blocked.update(str((path / value).resolve()) for value in old if value)
    paths = [value for value in paths if str(Path(value).resolve()) not in blocked]
    prompt = scene_references.strip_scene_hint(prompt)
    if references is None:
        prompt = _bind_material_numbers(record, shot, prompt)
    asset = _scene_asset(record, shot) if use_scene and scene_references.enabled(record) else None
    if asset:
        if asset.get('image_status') != 'completed':
            raise ValueError('关联场景参考尚未生成，请先完成场景参考')
        scene_path = str(_storyboard_image_path(path, asset).resolve())
        if scene_path not in paths:
            paths.append(scene_path)
        prompt = scene_references.scene_prompt(prompt, paths.index(scene_path) + 1)
    prompt, paths = image_continuity.bind_previous(path, record, shot, prompt, paths)
    if len(paths) > 9:
        raise ValueError('核心图最多接收 9 张参考图（含场景参考与上一镜核心图），请减少可选参考图')
    return prompt, paths, asset


def _image_version(path, item):
    item['image_version'] = hashlib.sha256(_storyboard_image_path(path, item).read_bytes()).hexdigest()


def _prepare_scene_assets(path, record, pool, cancelled):
    if not scene_references.enabled(record):
        record['scene_references_status'] = 'disabled'
        return
    with LOCK:
        record['scene_references_status'] = 'planning'
        record['logs'].append('场景协调员：核对各核心分镜共用的空间，只绑定相关镜头。')
        save(path, record)
    # Retrying images continues the accepted scene design. Shot prompt edits and
    # uploaded replacements must not trigger new scene identities or paid images.
    if record.get('scene_assets'):
        indices = {shot['id']: index for index, shot in enumerate(record['shots'])}
        plan = {'scenes': [{
            'scene_id': asset.get('scene_id', asset['id']),
            'name': asset.get('name', asset['id']),
            'members': [indices[value] for value in asset.get('used_by', []) if value in indices],
            'reference_prompt': asset.get('image_prompt', ''),
            'reference_ids': asset.get('reference_ids', []),
            'reason': asset.get('reason', ''), 'existing_asset_id': asset['id'],
        } for asset in record['scene_assets']]}
    elif isinstance(record.get('scene_reference_plan'), dict):
        plan = record['scene_reference_plan']
    else:
        plan = scene_references.plan_references(path, record)
    if cancelled.is_set():
        raise PlanningStopped()
    existing = {asset['id']: asset for asset in record.get('scene_assets', [])}
    assets = []
    for entry in plan['scenes']:
        used_by = [record['shots'][index]['id'] for index in entry['members']]
        fingerprint = hashlib.sha256(json.dumps({
            'prompt': entry['reference_prompt'], 'members': used_by,
            'reference_ids': entry.get('reference_ids', []),
            'style': record['settings'].get('style', ''), 'world': record['settings'].get('world', ''),
            'ratio': record['settings'].get('ratio', '16:9')}, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]
        identity = entry.get('existing_asset_id') or 'scene_ref_' + fingerprint
        asset = existing.get(identity) or {
            'id': identity, 'asset_kind': 'scene_reference', 'image_status': 'pending',
            'image_prompt': (entry['reference_prompt'].strip() +
                '\n场景资产：不添加具体主角、字幕、对话气泡及临时特效；常驻群体仅在场景方案明确要求时保留。'),
            'reference_ids': list(entry.get('reference_ids', [])),
            'image_material_numbers_bound': True,
            'image': f'assets/scene_references/{identity}.jpg'}
        asset.update(scene_id=entry['scene_id'], name=entry.get('name') or entry['scene_id'],
                     used_by=used_by, reason=entry['reason'])
        asset.setdefault('baseline_image_prompt', asset['image_prompt'])
        assets.append(asset)
    with LOCK:
        old_assets = list(record.get('scene_assets') or [])
        retained_ids = {asset['id'] for asset in assets}
        archived = record.setdefault('scene_asset_archive', [])
        archived.extend(asset for asset in old_assets if asset['id'] not in retained_ids)
        record.update(scene_reference_plan=plan, scene_assets=assets, scene_references_status='generating')
        for shot in record['shots']:
            shot.pop('scene_reference_id', None)
            shot['image_prompt'] = scene_references.strip_scene_hint(shot.get('image_prompt'))
        for asset in assets:
            for shot in record['shots']:
                if not asset.get('disabled') and not shot.get('scene_reference_disabled') and shot['id'] in asset['used_by']:
                    shot['scene_reference_id'] = asset['id']
        record['logs'].append(f'场景参考：找到 {len(assets)} 个共用空间；已生成的场景会复用。' if assets
                              else '场景参考：没有明确共用的空间，本轮无需额外生成场景图。')
        save(path, record)
    import module4_video_render as visual
    for asset in assets:
        if asset.get('disabled'):
            continue
        if cancelled.is_set():
            raise PlanningStopped()
        target = path / asset['image']
        if asset.get('image_status') == 'completed' and target.is_file() and target.stat().st_size:
            if not asset.get('image_version'):
                _image_version(path, asset)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with LOCK:
            asset.update(image_status='running', image_error='')
            record['logs'].append(f'场景参考：正在生成“{asset["name"]}”无人场景图。')
            save(path, record)
        try:
            rendered = visual._render_poster_with_retry({
                'macro_scene_id': asset['id'], 'progress_label': '场景参考 · ' + asset['name'],
                'image_prompt': asset['image_prompt'], 'character_ids': [],
                'reference_image_ids': asset.get('reference_ids', []),
                'reference_image_paths': _shot_reference_paths(path, record, asset), 'reference_binding_version': 1,
                '_cloud_slot': f'video:{path.name}:scene:{asset["id"]}',
                '_output_path': str(target.resolve()), '_cancel_event': cancelled}, pool)
            if cancelled.is_set():
                raise image_control.ImageWaitStopped()
            if not rendered.is_file() or not rendered.stat().st_size:
                raise ValueError('场景接口没有返回有效图片')
            _normalize_rgb_image(rendered)
            with LOCK:
                asset.update(image_status='completed', image_error='')
                _image_version(path, asset)
                record['logs'].append(f'场景参考：“{asset["name"]}”已生成，供 {len(asset["used_by"])} 个相关镜头使用。')
                save(path, record)
        except Exception as exc:
            with LOCK:
                asset.update(image_status='pending' if isinstance(exc, image_control.ImageWaitStopped) else 'failed',
                             image_error=str(exc))
                save(path, record)
            if isinstance(exc, image_control.ImageWaitStopped):
                raise PlanningStopped() from exc
            raise ValueError(f'场景参考“{asset["name"]}”生成失败：{exc}；可重试场景参考，已完成资产会保留') from exc
    with LOCK:
        for shot in record['shots']:
            asset = _scene_asset(record, shot)
            if asset:
                number = len(shot.get('reference_ids', shot.get('reference_image_ids', []))) + 1
                shot['image_prompt'] = scene_references.scene_prompt(shot.get('image_prompt'), number)
        record['scene_references_status'] = 'completed'
        save(path, record)


def _find_shot(record, shot_id):
    shot = next((row for row in record.get('shots', []) + record.get('scene_assets', [])
                 if str(row.get('id')) == shot_id), None)
    if shot is None:
        raise HTTPException(404, '核心分镜不存在')
    return shot


def _storyboard_image_path(path, shot):
    image = path / str(shot.get('image') or '')
    if not shot.get('image') or not image.is_file() or path.resolve() not in image.resolve().parents:
        raise HTTPException(404, '核心分镜图不存在')
    return image


def _archive_storyboard_image(path, shot):
    try:
        image = _storyboard_image_path(path, shot)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        # New split shots have no original image to archive. Allocate their
        # first image only when a render/upload is ready to be committed.
        image = path / 'assets' / 'storyboards' / f'{uuid.uuid4().hex}.jpg'
        image.parent.mkdir(parents=True, exist_ok=True)
        shot['image'] = str(image.relative_to(path)).replace('\\', '/')
        return image
    history_dir = path / 'assets' / 'storyboard_history' / str(shot['id'])
    history_dir.mkdir(parents=True, exist_ok=True)
    archived = history_dir / f'{time.time_ns()}{image.suffix.lower()}'
    shutil.copy2(image, archived)
    history = list(shot.get('image_history') or [])
    history.append({'image': str(archived.relative_to(path)).replace('\\', '/'),
                    'prompt': str(shot.get('image_prompt') or ''), 'created_at': time.time(),
                    'image_origin': shot.get('image_origin', 'generated'),
                    'image_applied_prompt': shot.get('image_applied_prompt', shot.get('image_prompt', '')),
                    'scene_reference_used_version': shot.get('scene_reference_used_version', ''),
                    'image_reference_snapshot': copy.deepcopy(shot.get('image_reference_snapshot'))})
    shot['image_history'] = history
    shot.setdefault('baseline_image_prompt', str(shot.get('image_prompt') or ''))
    return image


def _invalidate_shot_video(record, shot, reason):
    """Keep paid artifacts on disk, but prevent a stale clip from being reused."""
    record.pop('export', None)
    if record.get('status') in {'completed', 'export_failed'}:
        record['status'] = 'video_review'
    if uses_vibe(shot):
        # Never silently switch this shot back to a paid video model, including
        # after redrawing its core image. A local animation has its own prompts.
        if shot.get('vibe_reserved'):
            shot['vibe_reserved']['original_image_changed'] = True
        else:
            shot['design_needs_review'] = True
            shot['design_review_confirmed'] = False
        record.setdefault('logs',[]).append(f'{shot["id"]}：{reason}；已保留 Vibe 选择，请核对画面。')
        return False
    if shot.get('kind') != 'video' or not any(shot.get(key) for key in (
            'video_request', 'video_task_id', 'video', 'video_version')):
        return False
    history = list(shot.get('video_history') or [])
    history.append({key: copy.deepcopy(shot.get(key)) for key in (
        'video_attempt', 'video_task_id', 'video_state_file', 'video_request', 'video',
        'video_error', 'video_version', 'video_status')})
    history[-1].update(invalidated_at=time.time(), invalidated_reason=reason)
    shot['video_history'] = history
    for key in ('video_task_id', 'video_state_file', 'video_request', 'video', 'video_version'):
        shot.pop(key, None)
    shot.update(video_status='pending', video_error='', video_terminal=False,
                video_resume_available=False, video_not_submitted=True,
                video_execution_started=False)
    shot['video_design_changed'] = not reason.startswith(('用户要求重新生成', '已取消'))
    record.pop('export', None)
    record['logs'].append(f'{shot["id"]}：{reason}，原动态片段已保留但不再用于合成。')
    return True


def _image_language_scope(path, record):
    """Resolve routing inside each image worker; thread contexts are not inherited."""
    parameters = planning_parameters(record)
    user_id = int(path.parent.name) if uses_cloud_language(parameters) else None
    return project_language_scope(user_id, parameters)


def _start_storyboard_redraw(path, record, shot, data, configs, reference_paths, scene_version=''):
    import module4_video_render as visual
    shot_id = str(shot['id'])
    edit_key = image_edit_key(record['id'], shot_id)
    IMAGE_EDITS.add(edit_key)
    shot['image_task'] = {'status': 'running', 'action': 'redraw', 'message': '正在重绘核心分镜图'}
    route = _image_route_label(configs)
    shot['image_task']['route'] = route
    record['last_image_route'] = route
    record['logs'].append(f'{shot_id} 开始重绘，使用 {len(reference_paths)} 张参考图；图像路由：{route}。')
    continuity_hint = image_continuity.HINT.search(data.prompt)
    if continuity_hint:
        record['logs'].append(f'{shot_id}：' + continuity_hint.group(0).strip())
    save(path, record)

    def worker():
        temporary = path / 'assets' / 'storyboard_redraw' / f'{shot_id}_{time.time_ns()}.jpg'
        temporary.parent.mkdir(parents=True, exist_ok=True)
        macro = {'macro_scene_id': shot_id, 'progress_label': f'{shot_id}（重绘）',
                 'image_prompt': data.prompt.strip(), 'reference_image_paths': reference_paths,
                 'reference_image_ids': [], 'reference_binding_version': 1,
                 '_output_path': str(temporary.resolve())}
        if reference_paths:
            macro['image_prompt'] = (
                f'【参考图编号】本次附带的第 1 至第 {len(reference_paths)} 张图片依次对应图1至图{len(reference_paths)}；'
                '提示词中提及图N时，必须严格以第N张参考图作为形象或画面依据。\n' + data.prompt.strip())
        try:
            frozen_references, reference_entries = reference_snapshots.capture_reference_inputs(
                path, record, shot, reference_paths,
                selection_ids=getattr(data, 'reference_ids', None),
                use_current_image=bool(getattr(data, 'use_current_image', False)))
            macro['reference_image_paths'] = frozen_references
            pool = visual.shared_runninghub_account_pool(
                configs, namespace='video_storyboard_redraw', retry_power_exhausted=True,
            )
            with _image_language_scope(path, record):
                rendered = visual._render_poster_with_retry(macro, pool)
            if not rendered.is_file() or rendered.stat().st_size <= 0:
                raise FileNotFoundError('图像模型返回完成，但没有找到重绘图片')
            _normalize_rgb_image(rendered)
            with LOCK:
                latest = read(path)
                live_shot = _find_shot(latest, shot_id)
                image = _archive_storyboard_image(path, live_shot)
                shutil.copy2(rendered, image)
                saved_prompt = image_continuity.strip_hint(data.prompt)
                live_shot.update(image_prompt=saved_prompt, image_status='completed', image_error='',
                                 image_route=route,
                                 image_prompt_warnings=[],
                                 image_origin='reference_redraw' if reference_paths else 'prompt_redraw',
                                 image_applied_prompt=saved_prompt, image_prompt_out_of_sync=False,
                                 image_material_numbers_bound=True,
                                 scene_reference_used_version=scene_version,
                                 image_task={'status': 'completed', 'action': 'redraw', 'message': '重绘完成，请检查效果'})
                _image_version(path, live_shot)
                live_shot['image_reference_snapshot'] = reference_snapshots.make_snapshot(
                    live_shot['image_version'], reference_entries)
                _invalidate_shot_video(latest, live_shot, '核心分镜图已重绘')
                latest['revision'] += 1
                latest['logs'].append(f'{shot_id} 重绘完成。')
                save(path, latest)
        except Exception as exc:
            with LOCK:
                latest = read(path)
                live_shot = _find_shot(latest, shot_id)
                live_shot['image_task'] = {'status': 'failed', 'action': 'redraw', 'message': str(exc)}
                latest['revision'] += 1
                latest['logs'].append(f'{shot_id} 重绘失败：{exc}')
                save(path, latest)
        finally:
            temporary.unlink(missing_ok=True)
            with LOCK:
                IMAGE_EDITS.discard(edit_key)
    threading.Thread(target=worker, daemon=True).start()


def _start_storyboard_images(path, record, configs, *, scenes_only=False):
    import module4_video_render as visual
    cancelled = threading.Event()
    record.pop('cloud_login_required', None)
    record.pop('error', None)
    CANCEL_EVENTS[str(path)] = cancelled
    ACTIVE.add(str(path))

    def worker():
        try:
            with LOCK:
                route = _image_route_label(configs)
                record['last_image_route'] = route
                record['logs'].append(f'图像路由：{route}。')
                for shot in record['shots']:
                    shot['image_prompt'] = _bind_material_numbers(record, shot, shot.get('image_prompt', ''))
                    shot['image_material_numbers_bound'] = True
                save(path, record)
            pool = visual.shared_runninghub_account_pool(
                configs, namespace='video_storyboard', retry_power_exhausted=True,
            )
            # Scene coordination also calls the LLM, before image submission.
            with _image_language_scope(path, record):
                _prepare_scene_assets(path, record, pool, cancelled)
            if cancelled.is_set():
                raise PlanningStopped()
            pending = [
                (index, shot) for index, shot in enumerate(record['shots'], start=1)
                if shot.get('image_status') != 'completed' or not shot.get('image')
            ] if not scenes_only else []
            per_key = visual._positive_env_int('RUNNINGHUB_PER_KEY_CONCURRENCY', 1)
            uses_cloud_pool = any(config.get('cloud_pool') == '1' for config in configs)
            max_workers = visual._poster_worker_count(configs, len(pending))
            with LOCK:
                if not scenes_only:
                    record['logs'].append(
                    (f'核心分镜图云端号池并行生成：本轮最多同时生成 {max_workers} 张，服务器调度。'
                     if uses_cloud_pool else
                     f'核心分镜图启用并行生成：{len(configs)} 个 API，'
                     f'每个 API 并行 {per_key}，本轮最多同时生成 {max_workers} 张。')
                    )
                save(path, record)

            def generate_one(index, shot):
                if cancelled.is_set():
                    return 'cancelled'
                with LOCK:
                    shot.update(image_status='running', image_error='', image_requested_route=route)
                    if uses_cloud_pool:
                        pending_order = shot.setdefault('pending_image_order', uuid.uuid4().hex)
                    record['logs'].append(f'核心分镜图 {index}/{len(record["shots"])}：正在生成 {shot["id"]}')
                    save(path, record)
                # A fixed shot ID survives re-planning. The renderer treats an
                # existing output as completed, so each new generation needs its
                # own destination. Old records keep their original file intact.
                generation_id = uuid.uuid4().hex
                target = path / 'assets' / 'storyboards' / f'{shot["id"]}_{generation_id}.jpg'
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    prompt, references, scene = _image_inputs(path, record, shot, shot.get('image_prompt'))
                    frozen_references, reference_entries = reference_snapshots.capture_reference_inputs(
                        path, record, shot, references)
                    macro = {
                        'macro_scene_id': str(shot['id']),
                        'progress_label': f'核心分镜图 {index}/{len(record["shots"])}',
                        'image_prompt': prompt, 'reference_image_ids': [],
                        'reference_image_paths': frozen_references, 'reference_binding_version': 1,
                        '_output_path': str(target.resolve()), '_cancel_event': cancelled,
                    }
                    if uses_cloud_pool:
                        macro['_cloud_slot'] = f'video:{path.name}:shot:{pending_order}'
                    with LOCK:
                        # Automatic input numbers belong only to this image request,
                        # not to the later video request (whose core image is 图1).
                        shot['image_prompt'] = image_continuity.strip_hint(prompt)
                        if scene:
                            scene_number = references.index(str(_storyboard_image_path(path, scene).resolve())) + 1
                            record['logs'].append(f'镜头 {index} 使用场景参考“{scene["name"]}”（图{scene_number}）。')
                        continuity_hint = image_continuity.HINT.search(prompt)
                        if continuity_hint:
                            record['logs'].append(f'镜头 {index}：' + continuity_hint.group(0).strip())
                        save(path, record)
                    # ThreadPoolExecutor does not propagate ContextVar routing.
                    with _image_language_scope(path, record):
                        rendered = visual._render_poster_with_retry(macro, pool)
                    if not rendered.is_file() or rendered.stat().st_size <= 0:
                        raise FileNotFoundError('图像模型返回完成，但没有找到新生成的核心分镜图')
                    _normalize_rgb_image(rendered)
                    with LOCK:
                        if cancelled.is_set():
                            raise image_control.ImageWaitStopped()
                        shot.update(image_status='completed', image='assets/storyboards/' + rendered.name,
                                    image_route=route,
                                    image_error='', image_origin='generated',
                                    image_generation_id=generation_id,
                                    image_applied_prompt=shot.get('image_prompt', ''), image_prompt_out_of_sync=False,
                                    scene_reference_used_version=scene.get('image_version', '') if scene else '')
                        _image_version(path, shot)
                        shot['image_reference_snapshot'] = reference_snapshots.make_snapshot(
                            shot['image_version'], reference_entries)
                        shot.pop('pending_image_order', None)
                        record['logs'].append(f'核心分镜图 {index}/{len(record["shots"])}：生成完成')
                        save(path, record)
                except Exception as exc:
                    with LOCK:
                        if uses_cloud_pool:
                            shot['pending_image_order'] = pending_order
                        if isinstance(exc, visual.CloudImageLoginRequired):
                            cancelled.set()
                            record['cloud_login_required'] = True
                            record['error'] = str(exc)
                        if isinstance(exc, (visual.CloudImagePaused, image_control.ImageWaitTimeout)):
                            cancelled.set()
                            record.setdefault('error', str(exc))
                        stopped = isinstance(exc, image_control.ImageWaitStopped)
                        if stopped and not record.get('error'):
                            record['error'] = str(exc)
                        shot.update(image_status='pending' if stopped or isinstance(exc, visual.CloudImageLoginRequired) else 'failed',
                                    image_error=str(exc))
                        record['logs'].append(f'核心分镜图 {index}/{len(record["shots"])}：{exc}')
                        save(path, record)
                    return 'cancelled' if stopped else 'failed'
                return 'completed'

            if pending:
                image_continuity.run_with_dependencies(record, pending, generate_one, max_workers, cancelled)
            with LOCK:
                failed = sum(shot.get('image_status') == 'failed' for shot in record['shots'])
                completed = sum(shot.get('image_status') == 'completed' for shot in record['shots'])
                if scenes_only:
                    record['logs'].append('场景参考已准备完成；已有核心图保留不变，可选择关联镜头重绘以应用场景。')
                elif cancelled.is_set():
                    record['logs'].append(f'已停止核心图生成；保留已完成的 {completed} 张图片。')
                elif failed:
                    record['logs'].append(f'核心图生成结束：完成 {completed} 张，失败 {failed} 张；可重试失败项。')
                else:
                    record['logs'].append(f'全部 {completed} 张核心分镜图生成完成，请检查后进入动态视频生成。')
                record.update(status='image_review', revision=record['revision'] + 1)
                save(path, record)
        except PlanningStopped:
            with LOCK:
                record.update(status='image_review', revision=record['revision'] + 1)
                record['scene_references_status'] = 'stopped'
                record['logs'].append(str(image_control.ImageWaitStopped()))
                save(path, record)
        except Exception as exc:
            with LOCK:
                if '[CLOUD_LOGIN_REQUIRED]' in str(exc):
                    record['cloud_login_required'] = True
                record.update(status='image_review', error=str(exc), revision=record['revision'] + 1)
                if record.get('scene_references_status') != 'completed':
                    record['scene_references_status'] = 'failed'
                record['logs'].append('核心图准备失败：' + str(exc))
                save(path, record)
        finally:
            with LOCK:
                ACTIVE.discard(str(path))
                CANCEL_EVENTS.pop(str(path), None)
    threading.Thread(target=worker, daemon=True).start()

def directory(user, identity):
    if len(identity) != 32 or any(c not in '0123456789abcdef' for c in identity):
        raise HTTPException(404, '视频草案不存在')
    return ROOT / str(user) / identity

def save(path, record):
    """Atomically persist one project without sharing a Windows temp filename.

    Background planning, image redraws, queue polling and browser requests can
    all save the same project.  A fixed ``record.tmp`` lets two writers race,
    and Windows may also hold the destination briefly while security/indexing
    software inspects it.  Serialize in-process writers, use a unique sibling
    temp file, and retry only the final atomic replace on transient sharing
    violations.
    """
    with LOCK:
        path.mkdir(parents=True, exist_ok=True)
        record['updated_at'] = time.time()
        target = path / 'record.json'
        temporary = path / f'.record.{uuid.uuid4().hex}.tmp'
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
            for attempt in range(10):
                try:
                    temporary.replace(target)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.02 * (attempt + 1) ** 2)
        finally:
            temporary.unlink(missing_ok=True)

def planning_parameters(record):
    parameters = copy.deepcopy(record.get('creation_parameters', {}))
    settings = record.get('settings') or {}
    if 'dynamic_text_mode' in parameters or 'dynamic_text_mode' in settings:
        parameters['dynamic_text_mode'] = normalize_text_mode(
            parameters.get('dynamic_text_mode', settings.get('dynamic_text_mode')))
    if record.get('narration_groups'):
        parameters['_narration_groups'] = record['narration_groups']
    if record.get('final_narration'):
        parameters['_final_narration_script'] = record['final_narration']['script']
    if record.get('manual_groups'):
        parameters['_manual_shot_groups'] = record['manual_groups']
    return parameters


def remember_structure(record, label):
    entry = dict(shots=copy.deepcopy(record['shots']),
                 manual_groups=copy.deepcopy(record.get('manual_groups')), label=label,
                 status=record.get('status'))
    record['structure_history'] = (record.get('structure_history', []) + [entry])[-10:]


def lock_manual_groups(record):
    record['manual_groups'] = [{'id': row['id'], 'slide_ids': list(row['slide_ids'])}
                               for row in record['shots']]


def resumable_planning_state(record):
    state = record.get('planning_state')
    settings = record.get('settings') or {}
    expected = planning_fingerprint(record['scenes'], settings.get('style', ''),
        settings.get('characters', ''), settings.get('world', ''), record.get('references', []),
        planning_parameters(record))
    return state if isinstance(state, dict) and state.get('fingerprint') == expected else None


def discard_planning_resume(record):
    for field in ('planning_state', 'planning_resume_available', 'planning_display_from_checkpoint',
                  'planning_checkpoint', 'planning_recovery'):
        record.pop(field, None)


def recover_planning(record):
    checkpoint = record.get('planning_checkpoint') or {}
    if (not record.get('shots') or record.get('planning_display_from_checkpoint')) and checkpoint.get('shots'):
        record.update(shots=checkpoint['shots'], context=checkpoint.get('context', {}))
        record['planning_display_from_checkpoint'] = True
        record['planning_recovery'] = ('规划未完成，已保留至“' + checkpoint.get('stage', '分镜草案') +
            '”。可在下方查看草案，补齐或修改最终提示词后保存并确认；也可重新规划（会再次调用 API）。')
    elif record.get('shots'):
        record['planning_recovery'] = '本次规划未完成，原有分镜与手动修改已保留。可继续编辑，或重新规划。'
    state = resumable_planning_state(record)
    record['planning_resume_available'] = bool(state)
    if state:
        record['planning_recovery'] = ('规划未完成，已保存至“' + state.get('stage', '全文理解') +
            '”。点击“继续未完成规划”（AI 助手用 ocv_video_plan）将复用已完成步骤；也可编辑已有草案，保存修改后旧续跑进度会清除。')
    record['status'] = 'storyboard_review' if record.get('shots') else 'draft'


def _recover_replanned_image_cache(record):
    """Repair only the legacy fixed-path reuse after a successful replan."""
    if record.get('status') != 'image_review' or record.get('image_cache_recovery_checked'):
        return False
    histories = record.get('replanning_history') or []
    if not histories:
        return False
    previous = {shot['id']: shot for shot in histories[-1].get('shots', [])}
    affected = []
    for shot in record.get('shots', []):
        old = previous.get(shot['id'], {})
        if uses_vibe(shot):
            continue  # intentional reuse of the source image for local animation
        legacy_path = f'assets/storyboards/{shot["id"]}.jpg'
        if (shot.get('image_status') == 'completed' and not shot.get('image_generation_id')
                and shot.get('image_origin') == 'generated' and not shot.get('image_history')
                and shot.get('image') == old.get('image') == legacy_path
                and shot.get('image_version') and shot['image_version'] == old.get('image_version')):
            shot.update(image_status='failed', image_prompt_out_of_sync=True,
                        image_error='上次生成误用了重新规划前的旧图片，请点击“重试未完成图片”（AI 助手用 ocv_video_images_generate）生成新图。')
            affected.append(shot['id'])
    if not affected:
        return False
    record['image_cache_recovery_checked'] = True
    record['revision'] += 1
    record.setdefault('logs', []).append(f'已修正旧图复用状态：{len(affected)} 张图片尚未按新规划生成；旧文件保留，请重试未完成图片。')
    return True


def _recover_uploaded_image_status(path, record):
    changed = False
    for item in record.get('shots', []) + record.get('scene_assets', []):
        task = item.get('image_task') or {}
        if (item.get('image_origin') == 'upload' and task.get('action') == 'upload'
                and task.get('status') == 'completed' and item.get('image_status') != 'completed'):
            image = path / str(item.get('image') or '')
            if image.is_file() and image.stat().st_size and path.resolve() in image.resolve().parents:
                item.update(image_status='completed', image_error='')
                changed = True
    return changed


def read(path):
    if not (path / 'record.json').is_file():
        raise HTTPException(404, '视频草案不存在')
    record = json.loads((path / 'record.json').read_text(encoding='utf-8'))
    if str(path) not in ACTIVE and _recover_uploaded_image_status(path, record):
        save(path, record)
    if _recover_replanned_image_cache(record):
        save(path, record)
    if not project_has_image_edits(record['id']):
        interrupted = [item for item in record.get('shots', []) + record.get('scene_assets', [])
                       if (item.get('image_task') or {}).get('status') == 'running']
        if interrupted:
            for item in interrupted:
                item['image_task'] = {'status': 'failed', 'action': 'redraw', 'message': '上次重绘已中断，原图保留，请检查后重试'}
            record['revision'] += 1
            save(path, record)
    if record['status'] in {'planning', 'stopping'} and str(path) not in ACTIVE:
        recover_planning(record)
        record['error'] = '上次规划已中断。'
        save(path, record)
    elif record['status'] in {'image_generating', 'image_stopping'} and str(path) not in ACTIVE:
        message = ('上次图片等待已中断，已完成图片保留。号池任务请先用原账号和原设置重试未完成项，'
                   '有记录的会优先查原单。切换渠道或重新生成可能再次计费。')
        for item in record.get('shots', []) + record.get('scene_assets', []):
            if item.get('image_status') == 'running':
                item.update(image_status='pending', image_error=message)
        record.update(status='image_review', error=message, revision=record.get('revision', 0) + 1)
        if record.get('scene_references_status') in {'planning', 'generating'}:
            record['scene_references_status'] = 'stopped'
        save(path, record)
    elif record['status'] in {'video_generating', 'video_stopping'} and str(path) not in ACTIVE:
        from .video_generation import recover_interrupted
        recover_interrupted(path, record)
        save(path, record)
    elif record['status'] == 'exporting' and str(path) not in ACTIVE:
        message = '上次导出合成已中断；已生成素材保留，请重新点击导出合成。'
        record.update(status='export_failed', error=message, revision=record['revision'] + 1)
        record.setdefault('logs', []).append(message)
        save(path, record)
    if record['status'] == 'video_review':
        from .video_generation import recover_missing_clips
        from .cloud_video import recover_unsubmitted
        repaired = recover_unsubmitted(record)
        if recover_missing_clips(path, record) or repaired:
            save(path, record)
    return record

def editable(record, revision, *, allow_image_edits=False):
    if record['status'] in {'planning', 'stopping', 'image_generating', 'image_stopping', 'video_generating', 'video_stopping', 'exporting'} or (project_has_image_edits(record['id']) and not allow_image_edits) or record['revision'] != revision:
        raise HTTPException(409, '项目正在规划或已被其他页面修改，请重新读取')


SHOT_EDIT_STAGES = {'image_review', *VIDEO_STAGE_STATUSES} - {'exporting'}


def shot_editable(record, revision, shot_id, *, extra_stages=(), next_options_only=False):
    """Permit independent shot edits while other shots are being rendered."""
    if record['revision'] != revision:
        raise HTTPException(409, '项目刚刚发生变化，请刷新后重试')
    if record['status'] not in SHOT_EDIT_STAGES | {'storyboard_review'} | set(extra_stages):
        raise HTTPException(409, '当前阶段不能修改镜头')
    shot = _find_shot(record, shot_id)
    targets = [shot]
    if shot.get('asset_kind') == 'scene_reference':
        # Shared files must not change underneath a worker that is freezing inputs.
        targets += list(record.get('shots', []))
    from .video_generation import LOCAL_VIDEO_RUNNING
    for target in targets:
        if (target.get('video_status') == 'running' or target.get('video_queued') or
                target.get('video_waiting') or any(value == target['id'] and Path(key).name == record['id']
                                                for key, value in LOCAL_VIDEO_RUNNING.items())):
            raise HTTPException(409, '本镜或关联镜头正在生成或排队；请先取消排队再编辑')
        if ((target.get('image_task') or {}).get('status') == 'running' or
                image_edit_key(record['id'], target['id']) in IMAGE_EDITS):
            raise HTTPException(409, '本镜正在重绘或规划，请等待完成')
        if (not next_options_only and target.get('video_request') and target.get('video_status') in {'unknown', 'stopped'}
                and not target.get('video_terminal') and not target.get('video_not_submitted')):
            raise HTTPException(409, '本镜原视频任务状态尚未确认，请先查询原任务')
    return shot

@router.get('')
def listing(request: Request):
    user = require_user(request)
    with LOCK:
        rows = [read(p.parent) for p in (ROOT / str(user['id'])).glob('*/record.json')]
        from .video_export import reconcile_source_job
        for record in rows:
            if record.get('status') == 'completed':
                reconcile_source_job(record, int(user['id']))
    return {'items': sorted(rows, key=lambda r:r['updated_at'], reverse=True)}

@router.post('')
def create(data: Create, request: Request):
    user = require_user(request)
    try:
        scenes = parse_srt(data.srt)
        if data.ratio not in ('16:9','9:16'):
            raise ValueError('请选择横屏或竖屏')
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    record = dict(id=uuid.uuid4().hex, revision=1, status='draft', scenes=scenes,
                  settings=data.model_dump(exclude={'srt'}), shots=[], references=[], logs=[], error='',
                  creation_parameters={'dynamic_video': True, 'dynamic_text_mode': data.dynamic_text_mode,
                                       'scene_references_enabled': data.scene_references_enabled})
    with LOCK:
        save(directory(user['id'], record['id']), record)
    return record

class LanguageRouteEdit(Review):
    route: Literal['project', 'cloud', 'personal']


class ImageRouteEdit(Review):
    channel: Literal['apizn', 'running', 'personal']
    image_profile_id: str = Field(default='', max_length=100)
    image_resolution: Literal['1k', '2k', '4k'] = '2k'
    size: ImageSize = DEFAULT_IMAGE_SIZE
    from_default: bool = False  # applied automatically from 接口与服务 · 新项目默认出图方式


@router.post('/{identity}/image-route')
def set_image_route(identity: str, data: ImageRouteEdit, request: Request):
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        editable(record, data.revision)
        if str(path) in ACTIVE:
            raise HTTPException(409, '请先停止当前任务，再切换本项目图像渠道')
        parameters = copy.deepcopy(record.get('creation_parameters', {}))
        # Image-only switching must not silently change language billing/routing.
        if data.from_default and parameters.get('use_cloud_image_pool') and parameters.get('method') == 'ican':
            raise HTTPException(409, ICAN_RETIRED)
        if parameters.get('language_route') not in {'cloud', 'personal'}:
            parameters['language_route'] = 'cloud' if uses_cloud_language(parameters) else 'personal'
        parameters.update(use_cloud_image_pool=data.channel != 'personal', image_resolution=data.image_resolution)
        if not data.from_default:  # a manual switch pauses autopilot; the saved default does not
            parameters['dynamic_auto_advance'] = False
        try:
            if data.channel == 'personal':
                from .image_profiles import profile_snapshot
                snapshot = profile_snapshot(data.image_profile_id, data.image_resolution)
                parameters.update(image_profile_id=data.image_profile_id, image_profile_snapshot=snapshot,
                                  visual_backend='api')
            else:
                if data.channel == 'apizn':
                    _, size = apizn_canvas(record.get('settings', {}).get('ratio') or '16:9',
                        data.size if 'size' in data.model_fields_set else None,
                        data.image_resolution if 'image_resolution' in data.model_fields_set else None)
                    parameters.update(method='apizn', size=size, image_resolution='1k')
                else:
                    parameters.update(method=data.channel, size=data.size)
                parameters.pop('image_profile_snapshot', None)
            configs = _image_configs({**record, 'creation_parameters': parameters}, user_id)
        except ValueError as exc:
            raise HTTPException(401 if '登录' in str(exc) else 400, str(exc)) from exc
        record['creation_parameters'] = parameters
        record['revision'] += 1
        record.setdefault('logs', []).append(
            (f'已按默认出图方式设置本项目：{_image_route_label(configs)}。' if data.from_default else
             f'本项目出图渠道已保存：{_image_route_label(configs)}。下次生成或重试使用此配置；已有素材保留，未提交出图任务。'))
        save(path, record)
        return record



@router.get('/{identity}/image-route-status')
def image_route_status(identity: str, request: Request):
    """Read-only: has this project chosen an image route yet? No network, no model call."""
    user_id = int(require_user(request)['id'])
    with LOCK:
        record = read(directory(user_id, identity))
    parameters = record.get('creation_parameters', {})
    if parameters.get('use_cloud_image_pool') and parameters.get('method') == 'ican':
        return {'chosen': True, 'retired': True, 'message': ICAN_RETIRED}
    if parameters.get('use_cloud_image_pool') or isinstance(parameters.get('image_profile_snapshot'), dict):
        return {'chosen': True}
    import module4_video_render as visual
    try:
        visual._provider_configs()
        return {'chosen': True, 'legacy_default': True}
    except RuntimeError:
        return {'chosen': False}


def _short(value, limit=160):
    text = str(value or '').strip()
    return text if len(text) <= limit else text[:limit] + '…'


def _shot_video_backend(parameters, shot):
    saved = shot.get('video_generation_options') or {}
    if saved.get('backend'):
        return saved['backend']
    previous = shot.get('video_request') or {}
    return previous.get('backend') or parameters.get('video_generation_backend') or 'api'


def _shot_status_row(index, shot, parameters):
    adjustment = shot.get('audio_timing_adjustment') or {}
    attention = [label for flag, label in (
        (shot.get('design_needs_review'), 'design_needs_review'),
        (adjustment.get('needs_review'), 'audio_timing_needs_review'),
        (shot.get('video_design_changed'), 'video_design_changed'),
        (shot.get('image_prompt_out_of_sync'), 'image_prompt_out_of_sync'),
        (shot.get('video_prompt_out_of_sync'), 'video_prompt_out_of_sync'),
        (shot.get('video_status') in {'unknown', 'stopped'} and not shot.get('video_terminal'), 'video_result_unconfirmed'),
    ) if flag]
    row = {'id': shot.get('id'), 'index': index + 1, 'kind': shot.get('kind'),
           'start': shot.get('start'), 'end': shot.get('end'), 'duration': shot.get('duration'),
           'image_status': shot.get('image_status'), 'video_status': shot.get('video_status'),
           'video_backend': _shot_video_backend(parameters, shot) if shot.get('kind') == 'video' else None,
           'adopted': 'vibe' if (shot.get('video_request') or {}).get('backend') == 'vibe' and shot.get('kind') == 'video'
           else shot.get('kind'),
           'image_version': shot.get('image_version'), 'video_version': shot.get('video_version'),
           'attention': attention}
    for key in ('video_queued', 'video_waiting', 'vibe_reserved'):
        if shot.get(key):
            row[key] = True
    if shot.get('video_progress_message') and shot.get('video_status') == 'running':
        row['video_progress'] = _short(shot['video_progress_message'], 120)
    for key in ('image_error', 'video_error'):
        if shot.get(key):
            row[key] = _short(shot[key])
    return row


@router.get('/{identity}/shot-status')
def shot_status(identity: str, request: Request, ids: str = '', since_revision: int | None = None):
    """Lightweight per-shot status for agents and pollers (a few KB instead of the full project).

    ids: optional comma-separated shot ids. since_revision: when equal to the current revision,
    only {unchanged: true} is returned. Read-only; never starts, retries or adopts anything.
    """
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        running = str(path) in ACTIVE
    revision = record.get('revision')
    head = {'id': record.get('id'), 'revision': revision, 'status': record.get('status'),
            'updated_at': record.get('updated_at'), 'task_running': running}
    if since_revision is not None and since_revision == revision:
        return {**head, 'unchanged': True}
    parameters = record.get('creation_parameters') or {}
    wanted = [i for i in (part.strip() for part in ids.split(',')) if i] if ids else []
    shots = record.get('shots') or []
    rows = [_shot_status_row(i, s, parameters) for i, s in enumerate(shots) if not wanted or s.get('id') in wanted]
    missing = [i for i in wanted if i not in {s.get('id') for s in shots}]
    counts = {}
    for shot in shots:
        key = shot.get('kind') == 'video' and (shot.get('video_status') or 'pending') or 'static'
        counts[key] = counts.get(key, 0) + 1
    export = record.get('export') or {}
    snapshot = parameters.get('image_profile_snapshot') or {}
    routes = {'image': 'pool' if parameters.get('use_cloud_image_pool') else ('personal' if snapshot else 'unset'),
              'image_method': parameters.get('method') if parameters.get('use_cloud_image_pool') else None,
              'image_profile': snapshot.get('name') or None,
              'language': 'pool' if uses_cloud_language(parameters) else 'personal',
              'video_default': parameters.get('video_generation_backend') or 'api'}
    return {**head, 'unchanged': False, 'shot_count': len(shots), 'counts': counts,
            'export': {k: export.get(k) for k in ('status', 'message', 'updated_at') if k in export},
            'error': _short(record.get('error')) or None, 'routes': routes,
            'scene_assets': {'total': len(record.get('scene_assets') or []),
                             'pending': sum(1 for a in record.get('scene_assets') or [] if a.get('image_status') != 'completed')},
            'shots': rows, 'missing_ids': missing}

@router.post('/{identity}/language-route')
def set_language_route(identity: str, data: LanguageRouteEdit, request: Request):
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        editable(record, data.revision)
        if str(path) in ACTIVE:
            raise HTTPException(409, '项目仍有任务运行，请等待完成后切换规划渠道')
        parameters = copy.deepcopy(record.get('creation_parameters', {}))
        parameters['language_route'] = data.route
        parameters['dynamic_auto_advance'] = False
        if uses_cloud_language(parameters):
            # Validate login before saving. This does not invoke or charge the model.
            try:
                with project_language_scope(user_id, parameters):
                    pass
            except RuntimeError as exc:
                raise HTTPException(401, '请先登录云端账户，再切换本项目的规划渠道') from exc
        record['creation_parameters'] = parameters
        record['revision'] += 1
        label = '云端语言模型号池' if uses_cloud_language(parameters) else '个人 API 配置'
        record.setdefault('logs', []).append('本项目规划渠道已切换为' + label + '；已有素材保留，已暂停自动继续，请手动重试规划或生成。')
        save(path, record)
        return record


@router.get('/sources')
def sources(request: Request):
    return {'items': list_sources(require_user(request)['id'])}


def _valid_subtitle_layouts(layouts):
    """Persist sparse editor overrides only; font paths and ownership are server-side."""
    from .subtitle_fonts import is_imported
    if not isinstance(layouts, dict) or layouts.keys() - {'portrait', 'landscape'}:
        return False
    numbers = {'size', 'position', 'x_position', 'width_percent', 'max_chars', 'outline',
               'opacity', 'frame_scale', 'frame_x', 'frame_y'}
    for layout in layouts.values():
        if not isinstance(layout, dict):
            return False
        for key, value in layout.items():
            if key == 'font':
                if not isinstance(value, str) or not re.fullmatch(r'[\w .()（）·&+-]{1,100}', value):
                    return False
                if value.startswith('OCVFont-') and not is_imported(value):
                    return False
            elif key in ('color', 'outline_color'):
                if not isinstance(value, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                    return False
            elif key == 'background':
                if not isinstance(value, bool):
                    return False
            elif key not in numbers or type(value) not in (int, float) or not 0 <= value <= 100:
                return False
    return True


@router.post('/{identity}/settings')
def edit_project_settings(identity: str, data: ProjectSettingsEdit, request: Request):
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        editable(record, data.revision)
        parameters = record.setdefault('creation_parameters', {})
        settings = record['settings']
        from .presenter_mode import presenter_config
        if data.presenter_mode and not presenter_config({**parameters, 'presenter_mode': True, 'presenter_reference_id': data.presenter_reference_id}, record['references']):
            raise HTTPException(400, '请选择项目中的讲解员参考图')
        effective_reference_audio = bool(data.comfyui_reference_audio and
                                         (data.video_generation_backend == 'cloud_h3' or not data.comfyui_h3_prompt_agent))
        if data.video_generation_backend == 'comfyui':
            from .comfyui_bridge import video_profile
            try:
                profile = video_profile(user_id, data.comfyui_profile_id)
                if profile.get('runtime') == 'tela':
                    effective_reference_audio = bool(data.comfyui_reference_audio)
                if effective_reference_audio:
                    binding = (profile.get('mappings') or {}).get('audio') or {}
                    if not binding.get('node_id') or not binding.get('input_name'):
                        raise ValueError('所选工作流尚未配置参考音频节点')
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
        visual_changed = any(settings.get(key, '') != getattr(data, key)
                             for key in ('style', 'characters', 'world'))
        visual_changed |= normalize_text_mode(parameters.get('dynamic_text_mode', settings.get('dynamic_text_mode'))) != data.dynamic_text_mode
        visual_changed |= parameters.get('scene_references_enabled', True) != data.scene_references_enabled
        safe_parameter_keys = {
            'intro_video_id', 'outro_video_id',
            'visual_pacing_preset', 'visual_min_duration', 'visual_target_duration',
            'visual_max_duration', 'visual_max_slides', 'image_profile_id', 'dynamic_max_shot_duration', 'dynamic_cluster_duration_recommended',
            'image_resolution', 'visual_backend', 'video_orientation',
            'video_render_variant', 'subtitle_layouts', 'subtitle_font', 'subtitle_size', 'subtitle_color',
            'subtitle_outline_color', 'subtitle_outline_width', 'subtitle_position',
            'subtitle_margin_bottom',
        }
        safe_parameters = {key: value for key, value in data.parameters.items() if key in safe_parameter_keys}
        if 'subtitle_layouts' in safe_parameters:
            if not _valid_subtitle_layouts(safe_parameters['subtitle_layouts']):
                raise HTTPException(422, '字幕布局或字体参数无效，请检查横竖屏样式。')
            if not safe_parameters['subtitle_layouts'] and 'subtitle_layouts' not in parameters:
                # The classic editor supplies {} even for untouched pre-layout projects.
                safe_parameters.pop('subtitle_layouts')
        from pydantic import TypeAdapter, ValidationError
        from .cloud_image_channel import ImageMethod, ImageSize
        try:
            for key, kind in [('method', ImageMethod), ('size', ImageSize), ('use_cloud_image_pool', bool)]:
                if key in data.parameters:
                    safe_parameters[key] = TypeAdapter(kind).validate_python(data.parameters[key])
        except ValidationError as exc:
            raise HTTPException(422, '图片渠道或尺寸参数无效') from exc
        if 'dynamic_max_shot_duration' in safe_parameters:
            limit = safe_parameters['dynamic_max_shot_duration']
            if type(limit) is not int or limit < 4:
                raise HTTPException(422, '规划最长时长必须是至少 4 秒的整数')
        if 'dynamic_cluster_duration_recommended' in safe_parameters and type(safe_parameters['dynamic_cluster_duration_recommended']) is not bool:
            raise HTTPException(422, '集群推荐上限选项无效')
        image_generation_keys = {'image_profile_id', 'image_resolution', 'visual_backend'}
        next_image_parameters = {**parameters, **safe_parameters}
        if next_image_parameters.get('use_cloud_image_pool') and next_image_parameters.get('method') == 'apizn':
            try:
                # Switching to APIZN must not inherit a different provider's inactive options.
                source = next_image_parameters if parameters.get('method') == 'apizn' else safe_parameters
                _, size = apizn_canvas(settings.get('ratio') or '16:9',
                                        source.get('size'), source.get('image_resolution'))
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            safe_parameters.update(size=size, image_resolution='1k')
        refresh_image_profile = (
            any(parameters.get(key) != safe_parameters[key] for key in image_generation_keys if key in safe_parameters)
            or (parameters.get('use_cloud_image_pool') and safe_parameters.get('use_cloud_image_pool') is False)
        )
        # Changing where images are generated must not discard already paid work.
        # Refresh the selected profile snapshot as well, otherwise the old API
        # endpoint/model would silently win over the newly selected profile ID.
        image_snapshot_changed = False
        image_snapshot = None
        if refresh_image_profile and not next_image_parameters.get('use_cloud_image_pool'):
            image_snapshot_changed = True
            profile_id = str(next_image_parameters.get('image_profile_id') or '').strip()
            if profile_id:
                from .image_profiles import profile_snapshot
                try:
                    image_snapshot = profile_snapshot(profile_id, next_image_parameters.get('image_resolution'))
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        planning_parameter_keys = safe_parameter_keys - {
            'intro_video_id', 'outro_video_id',
            'dynamic_max_shot_duration', 'dynamic_cluster_duration_recommended',
            'video_render_variant', 'subtitle_layouts', 'subtitle_font', 'subtitle_size', 'subtitle_color',
            'subtitle_outline_color', 'subtitle_outline_width', 'subtitle_position',
            'subtitle_margin_bottom',
        } - image_generation_keys
        render_parameter_keys = safe_parameter_keys - planning_parameter_keys - image_generation_keys - {'dynamic_max_shot_duration', 'dynamic_cluster_duration_recommended'}
        visual_changed |= any(parameters.get(key) != safe_parameters[key] for key in planning_parameter_keys if key in safe_parameters)
        if visual_changed and any(uses_vibe(s) for s in record.get('shots', [])):
            raise HTTPException(409, '此设置将清空全部分镜；请先撤回已采用的 Vibe 或取消预留，再修改全局画面设定')
        render_changed = any(parameters.get(key) != safe_parameters[key] for key in render_parameter_keys if key in safe_parameters)
        record.setdefault('edit_history', []).append({
            'at': time.time(), 'settings': copy.deepcopy(settings),
            'creation_parameters': copy.deepcopy(parameters), 'status': record['status'],
            'shots': copy.deepcopy(record['shots']) if visual_changed else None,
        })
        record['edit_history'] = record['edit_history'][-10:]
        settings.update(name=data.name, style=data.style, characters=data.characters,
                        world=data.world, dynamic_text_mode=data.dynamic_text_mode)
        parameters.update(project_name=data.name, visual_style_prompt=data.style,
                          global_character_prompt=data.characters, story_environment_prompt=data.world,
                          **data.model_dump(exclude={'revision', 'name', 'style', 'characters', 'world', 'parameters'}),
                          **safe_parameters)
        if image_snapshot_changed:
            parameters.pop('image_profile_snapshot', None)
            if image_snapshot is not None:
                parameters['image_profile_snapshot'] = image_snapshot
        # Cluster H3 supports narration with prompt conversion. Retain the local
        # workflow's existing mapping requirements.
        parameters['comfyui_reference_audio'] = effective_reference_audio
        from .presenter_mode import presenter_config
        record.setdefault('context', {}).setdefault('video_direction', {})['presenter'] = presenter_config(parameters, record.get('references', []))
        if visual_changed:
            for shot in record['shots']:
                _invalidate_shot_video(record, shot, '全局画面设定已调整')
            record['shots'] = []
            for key in ('manual_groups', 'context', 'scene_assets', 'scene_reference_plan',
                        'scene_references_status', 'export', 'reedit_shot_id', 'reedit_return_status'):
                record.pop(key, None)
            discard_planning_resume(record)
            record['status'] = 'draft'
            note = '画面设定已保存，已确认配音、字幕与时间戳继续复用；请重新规划分镜。原分镜已存入编辑历史。'
        elif render_changed:
            record.pop('export', None)
            if record['status'] in {'completed', 'exporting', 'export_failed'}:
                record['status'] = 'video_review'
            note = '字幕或成片样式已保存；配音、字幕时间戳、分镜图和动态片段继续复用，请重新导出成片。'
        else:
            note = '生成配置已保存，将用于后续生成或单镜重生成；已有配音、图片和动态片段继续保留。'
        record.update(revision=record['revision'] + 1, error='')
        record['logs'].append(note)
        save(path, record)
        return record


@router.post('/from-project')
def import_project(data: ImportProject, request: Request):
    user = require_user(request)
    with LOCK:
        if data.from_audio_task:
            existing = find_audio_storyboard(user['id'], data.job_id)
            if existing:
                return existing
        return import_new_project(data, user)


def find_audio_storyboard(user_id, job_id):
    records = [read(p.parent) for p in (ROOT / str(user_id)).glob('*/record.json')]
    matches = [r for r in records if r.get('source_project', {}).get('id') == job_id
               and r.get('creation_parameters', {}).get('dynamic_video')]
    # Older versions could create several drafts. Prefer saved work over empty drafts.
    return max(matches, key=lambda r: (bool(r.get('shots')), r.get('updated_at', 0)), default=None)


@router.get('/by-audio-task/{job_id}')
def by_audio_task(job_id: str, request: Request):
    with LOCK:
        return {'project': find_audio_storyboard(require_user(request)['id'], job_id)}


@router.post('/{identity}/sync-audio')
def sync_edited_audio(identity: str, data: Review, request: Request):
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        editable(record, data.revision)
        source_job_id = record.get('source_project', {}).get('id', '')
        from .video_sources import dependencies
        store, editor, _ = dependencies()
        job = store.get(source_job_id)
        if not job or str(job.user_id) != str(user_id):
            raise HTTPException(404, '来源配音任务不存在')
        if not job.request.get('dynamic_video'):
            raise HTTPException(409, '来源任务不是动态视频的配音阶段')
        from .tts_editor import tts_editor
        if tts_editor.status(job.id).get('status') == 'running':
            raise HTTPException(409, '配音仍在修改，请等待完成')
        try:
            tts_editor.commit_step_review(job=job, user_id=user_id)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(409, f'配音与字幕尚未保存完整：{exc}') from exc
        try:
            # Do not use VisualEditor.output_dir here.  Completed dynamic-video
            # files are also registered as project outputs and may sort ahead of
            # the canonical narration workspace, silently copying the old audio
            # back into the video project.
            source = tts_editor._project_dir(job.id, user_id)
        except FileNotFoundError as exc:
            raise HTTPException(409, '来源配音任务的编辑目录不存在') from exc
        if not (source / 'other' / '最终字幕.srt').is_file() or not (source / 'input' / '配音.wav').is_file():
            raise HTTPException(409, '保存后仍缺少最终字幕或配音文件，请保留任务并联系支持')
        scenes = parse_srt((source / 'other' / '最终字幕.srt').read_text(encoding='utf-8-sig'))
        old = record['scenes']
        audio_path = path / record['audio']
        new_audio = source / 'input' / '配音.wav'
        from .final_narration import final_narration_snapshot
        snapshot = final_narration_snapshot(source, scenes)
        scenes = snapshot['scenes']
        if (audio_path.read_bytes() == new_audio.read_bytes() and old == scenes
                and record.get('final_narration', {}).get('fingerprint') == snapshot['fingerprint']):
            return record
        record.setdefault('edit_history', []).append({'at': time.time(), 'scenes': copy.deepcopy(old),
            'shots': copy.deepcopy(record['shots']), 'audio': record['audio'], 'reason': '配音编辑'})
        record['edit_history'] = record['edit_history'][-10:]
        from .video_audio_sync import sync_shot_timings
        old_token = record.get('final_narration', {}).get('structure_token', 'initial')
        new_token = snapshot.get('structure_token', 'initial')
        if old_token != new_token:
            history = record.setdefault('audio_structure_history', [])
            restore = next((item for item in reversed(history) if item['token'] == new_token), None)
            history.append(dict(token=old_token, scenes=copy.deepcopy(old), shots=copy.deepcopy(record['shots']),
                                audio=record['audio'], final_narration=copy.deepcopy(record.get('final_narration', {}))))
            record['audio_structure_history'] = history[-20:]
            if restore:
                # Audio undo restores the corresponding visual bindings/assets,
                # instead of trying to infer deleted shots from repeated text.
                record['scenes'] = copy.deepcopy(restore['scenes'])
                record['shots'] = copy.deepcopy(restore['shots'])
                record['final_narration'] = copy.deepcopy(restore['final_narration'])
                audio_path = path / restore['audio']
        try:
            detached = sync_shot_timings(record, scenes, audio_path, new_audio, new_duration=snapshot['duration'])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        record['status'] = ('storyboard_review' if any(s.get('design_needs_review') for s in record['shots'])
                            else 'video_review' if record['shots'] and all(s.get('image_status')=='completed' for s in record['shots'])
                            else 'storyboard_review' if record['shots'] else 'draft')
        record['final_narration'] = snapshot
        record.setdefault('creation_parameters', {})['script'] = snapshot['script']
        # Even unchanged cue counts can contain new words or shifted boundaries.
        # Do not let a saved understanding/checkpoint resurrect the old narration.
        record.pop('context', None)
        discard_planning_resume(record)
        if record.get('manual_groups'):
            lock_manual_groups(record)
            record['creation_parameters'].pop('_manual_shot_groups', None)
        note = ('已同步最终配音、文案与全部时间戳，保留已有画面；受影响镜头已标记待检查，'
                '试看与导出按新时长裁切或降速。不会自动重新生成素材。')
        if detached:
            note += f'字幕合并后有 {len(detached)} 镜不再占独立区间，素材与原分镜已保留在配音修改历史。'
        # Publish immutable audio last with the record, so a failed save never
        # leaves the previous timeline pointing at newly overwritten audio.
        audio_version = hashlib.sha256(new_audio.read_bytes()).hexdigest()
        relative_audio = f'assets/audio_{audio_version[:20]}.wav'
        shutil.copy2(new_audio, path / relative_audio)
        subtitle_source = source / 'other' / '最终字幕.srt'
        subtitle_version = hashlib.sha256(subtitle_source.read_bytes()).hexdigest()
        record['subtitles'] = f'assets/subtitles_{subtitle_version[:20]}.srt'
        shutil.copy2(subtitle_source, path / record['subtitles'])
        record['audio'] = relative_audio
        record['audio_version'] = audio_version
        record['scenes'] = scenes
        record['narration_groups'] = narration_groups(source, scenes)
        record.pop('export', None)
        record.update(revision=record['revision']+1, error='')
        record['logs'].append(note)
        save(path, record)
        return record


@router.post('/{identity}/shots/{shot_id}/confirm-audio-timing')
def confirm_audio_timing(identity: str, shot_id: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        shot = _find_shot(record, shot_id)
        if shot.get('audio_timing_adjustment'):
            shot['audio_timing_adjustment']['needs_review'] = False
        record['revision'] += 1
        save(path, record)
        return record


def import_new_project(data, user):
    job, source = source_project(user['id'], data.job_id, audio_task=data.from_audio_task)
    if data.from_audio_task:
        from .tts_editor import tts_editor
        if not job.request.get('dynamic_video'):
            raise HTTPException(409, '该任务不是动态视频的配音阶段')
        if tts_editor.status(job.id).get('status') == 'running':
            raise HTTPException(409, '配音仍在修改，请等待完成')
        from .pipeline import validate_step_audio_snapshot
        try:
            if job.status != 'cancelled':
                tts_editor.commit_step_review(job=job, user_id=int(user['id']))
            validate_step_audio_snapshot(job)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(409, f'配音与字幕快照尚未一致，请先完成精修：{exc}') from exc
    try:
        identity = uuid.uuid4().hex
        target = directory(user['id'], identity)
        audio = copy_assets(source, target)
        scenes = parse_srt((target / 'assets/subtitles.srt').read_text(encoding='utf-8-sig'))
        record = dict(id=identity, revision=1, status='draft', scenes=scenes, shots=[], logs=[], error='',
                      references=[], source_images=[], audio=audio, import_scope='audio_subtitles',
                      narration_groups=narration_groups(source, scenes),
                      source_project={'id': job.id, 'name': source.name},
                      settings=dict(name=data.name.strip() or (source.name[:90] + ' · 动态版'),
                                    style=data.style, characters=data.characters,
                                    world=data.world, ratio=data.ratio, dynamic_text_mode=data.dynamic_text_mode),
                      creation_parameters={'dynamic_video': True, 'dynamic_text_mode': data.dynamic_text_mode,
                                           'scene_references_enabled': data.scene_references_enabled})
        if data.from_audio_task:
            # These are this NEW video's own settings, not inherited source visuals.
            config = {k: v for k, v in job.request.items()
                      if not k.startswith('_') and 'key' not in k.lower() and 'token' not in k.lower()}
            record['creation_parameters'] = config
            record['settings'].update(
                name=config.get('project_name') or record['settings']['name'],
                style=config.get('visual_style_prompt') or '',
                characters=config.get('global_character_prompt') or '',
                world=config.get('story_environment_prompt') or '',
                dynamic_text_mode=normalize_text_mode(config.get('dynamic_text_mode')),
                ratio='9:16' if config.get('video_orientation') == 'portrait' else '16:9')
            from .reference_materials import request_reference_catalog
            from .pipeline import user_reference_image_path
            import shutil
            for index, row in enumerate(request_reference_catalog(config), start=1):
                original = user_reference_image_path(int(user['id']), row['asset_id'])
                if not original.is_file():
                    raise ValueError(f'新任务参考素材缺失：{row["label"]}')
                relative = f'assets/references/ref_{index:02d}{original.suffix.lower()}'
                copied = target / relative
                copied.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(original, copied)
                record['references'].append(dict(id=f'ref_{index:02d}', label=row['label'], source_asset_id=row['asset_id'],
                    description=row['description'], kind=row['kind'], file=relative))
        from .final_narration import final_narration_snapshot
        record['final_narration'] = final_narration_snapshot(source, scenes)
        record['scenes'] = record['final_narration']['scenes']
        record['creation_parameters']['script'] = record['final_narration']['script']
        with LOCK:
            save(target, record)
        return record
    except (OSError, ValueError) as exc:
        raise HTTPException(400, f'无法导入来源项目：{exc}') from exc


@router.get('/{identity}/audio')
def audio(identity: str, request: Request):
    from fastapi.responses import FileResponse
    path = directory(require_user(request)['id'], identity)
    record = read(path)
    file = path / record.get('audio', 'assets/audio.wav')
    if not file.is_file():
        raise HTTPException(404, '本草案没有配音')
    return FileResponse(file, media_type='audio/wav', headers={'Cache-Control': 'no-store'})


@router.get('/{identity}')
def get(identity: str, request: Request):
    with LOCK:
        user_id = int(require_user(request)['id'])
        record = read(directory(user_id, identity))
        if record.get('status') == 'completed':
            from .video_export import reconcile_source_job
            reconcile_source_job(record, user_id)
        from .video_scene_readiness import scene_readiness
        return {**record, 'scene_reference_readiness': scene_readiness(record, directory(user_id, identity)),
                'image_continuity': image_continuity.dependency_preview(record)}

@router.put('/{identity}')
def update(identity: str, data: Edit, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] == 'image_review' or record['status'] in VIDEO_STAGE_STATUSES:
            raise HTTPException(409, '核心图阶段请使用单图编辑工具，已确认的分镜结构不可修改')
        try:
            previous = {shot['id']: shot for shot in record['shots']}
            incoming = copy.deepcopy(data.shots)
            if record.get('manual_groups') and [(row.get('id'), row['slide_ids']) for row in incoming] != [(row['id'], row['slide_ids']) for row in record['shots']]:
                raise ValueError('请通过调整边界、拆分或合并修改字幕分组，以保留设计和撤回记录')
            for row in incoming:
                old = previous.get(row.get('id'), {})
                if uses_vibe(old) and old.get('kind') != row.get('kind'):
                    raise ValueError('切换 Vibe 镜头类型前请先撤回采用或取消预留')
                row['design_needs_review'] = bool(old.get('design_needs_review'))
                row['previous_designs'] = old.get('previous_designs', [])
            normalized = normalize_shots(incoming, record['scenes'], [r['id'] for r in _material_references(record)],
                                         max_duration=max_video_duration(record.get('creation_parameters')))
            _preserve_generation_options(record, normalized)
            _keep_unedited_mixed_assets(record, normalized)
            for shot in normalized:
                old = previous.get(shot['id'], {})
                if old.get('design_needs_review'):
                    shot['design_needs_review'] = True
                    shot['previous_designs'] = old.get('previous_designs', [])
                for field in ('image_prompt', 'video_prompt'):
                    if shot[field] != previous.get(shot['id'], {}).get(field, ''):
                        shot[field + '_warnings'] = []
            record['shots'] = normalized
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        record.update(revision=record['revision']+1, status='storyboard_review')
        from .video_planning_recovery import sync_planning_edits
        if not sync_planning_edits(record):
            discard_planning_resume(record)
        save(path, record)
        return record

@router.post('/{identity}/structure')
def structure(identity: str, data: Structure, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        if record['status'] in SHOT_EDIT_STAGES:
            if record['revision'] != data.revision:
                raise HTTPException(409, '项目刚刚发生变化，请刷新后重试')
        else:
            editable(record, data.revision)
        asset_stage = record['status'] == 'image_review' or record['status'] in VIDEO_STAGE_STATUSES
        try:
            changed = edit_structure(record['shots'], record['scenes'], data.action, data.index,
                                     data.boundary, [r['id'] for r in _material_references(record)],
                                     max_duration=max_video_duration(record.get('creation_parameters')))
            _preserve_generation_options(record, changed,
                record['shots'][data.index] if data.action in {'split', 'insert'} else None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if asset_stage:
            after = {row['id']: row for row in changed}
            for original in record['shots']:
                row = after.get(original['id'])
                if row is None or row['slide_ids'] != original['slide_ids']:
                    shot_editable(record, data.revision, original['id'])
        remember_structure(record, data.action)
        if asset_stage:
            originals = {shot['id']: shot for shot in record['shots']}
            for index, row in enumerate(changed):
                original = originals.get(row['id'])
                if original:
                    merged = {**copy.deepcopy(original), **row}
                    if original['slide_ids'] != row['slide_ids']:
                        merged.pop('motion_plan', None)
                        merged.pop('duration_repair', None)
                        _invalidate_shot_video(record, merged, '字幕范围调整，需重新检查本镜动态提示词并生成片段')
                    changed[index] = merged
                else:
                    row.update(image_status='pending', video_status='pending')
                    if data.action in {'split', 'insert'}:
                        source = record['shots'][data.index]
                        if source.get('image_status') == 'completed':
                            source_image = _storyboard_image_path(path, source)
                            destination = path / 'assets' / 'storyboards' / (row['id'] + '_' + uuid.uuid4().hex + source_image.suffix)
                            destination.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(source_image, destination)
                            row.update(image=destination.relative_to(path).as_posix(), image_status='completed',
                                       image_version=uuid.uuid4().hex, inherited_image_from=source['id'])
                            for key in ('video_generation_options', 'scene_reference_id', 'scene_reference_ids'):
                                if key in source:
                                    row[key] = copy.deepcopy(source[key])
            record.pop('export', None)
            record.pop('reedit_shot_id', None)
            record.pop('reedit_return_status', None)
            record['logs'].append('已调整分镜：配音和字幕原文保留；未受影响的图片与视频保留，请检查变更镜头后重新合成。')
        record['shots'] = changed
        # Recheck the current children, never the pre-split parent's duration.
        from .video_duration_limits import generation_duration
        for shot in changed:
            if shot.get('kind') != 'video':
                continue
            shot['generation_duration'] = generation_duration(shot['duration'])
        duration_blockers = _project_video_duration_blockers(record, changed)
        record['duration_check'] = dict(passed=not duration_blockers, blockers=duration_blockers)
        lock_manual_groups(record)
        record.update(revision=record['revision']+1, status=(record['status'] if record['status'] in VIDEO_STAGE_STATUSES
                      else 'image_review' if asset_stage else 'storyboard_review'))
        discard_planning_resume(record)
        save(path, record)
        return record


@router.post('/{identity}/shots/{shot_id}/auto-split')
def auto_split_shot(identity: str, shot_id: str, data: AutoSplit, request: Request):
    from .video_auto_split import split_window, plan_split, merge_split, split_limit
    user_id = require_user(request)['id']
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        try:
            first, last, _ = split_window(record, shot_id, data.include_neighbors)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        for shot in record['shots'][first:last]:
            if uses_vibe(shot):
                raise HTTPException(409, '拆分范围包含已选用 Vibe 的镜头，请改用仅处理本镜，或先取消预留/撤回采用')
            shot_editable(record, data.revision, shot['id'])
        snapshot = copy.deepcopy(record)
        keys = [image_edit_key(identity, shot['id']) for shot in record['shots'][first:last]]
        IMAGE_EDITS.update(keys)
    try:
        planning_record = copy.deepcopy(snapshot)
        parameters = planning_parameters(snapshot)
        direction = planning_record.setdefault('context', {}).setdefault('video_direction', {})
        direction['dynamic_text_mode'] = normalize_text_mode(parameters.get('dynamic_text_mode'))
        from .presenter_mode import presenter_config
        direction['presenter'] = presenter_config(parameters, snapshot.get('references', []))
        with project_language_scope(user_id, parameters):
            replacements = plan_split(planning_record, shot_id, data.include_neighbors)
        with LOCK:
            current = read(path)
            changed = merge_split(current, snapshot, shot_id, data.include_neighbors, replacements)
            remember_structure(current, 'auto_split')
            current['shots'] = changed
            current.setdefault('creation_parameters', {})['dynamic_auto_advance'] = False
            current.pop('export', None)
            discard_planning_resume(current)
            lock_manual_groups(current)
            # Do not change another worker's running stage. Missing new core
            # images are explicitly pending and cannot be submitted as video.
            if current['status'] not in {'video_generating', 'video_stopping'}:
                current['status'] = 'image_review' if any(s.get('image') for s in changed) else 'storyboard_review'
            maximum = split_limit(snapshot, shot_id, data.include_neighbors)
            current['logs'].append(f'Agent 1C 自动拆分完成：第{first+1}～{last}镜重组为{len(replacements)}镜，'
                                  f'请求均不超过{maximum}秒；新提示词已规划，旧素材可撤回，未生成图片或视频。')
            current['auto_split_result'] = dict(shot_ids=[s['id'] for s in replacements],
                original_shot_ids=[s['id'] for s in snapshot['shots'][first:last]], max_request_seconds=maximum,
                planner='1C', fallback=any(s.get('duration_repair', {}).get('method') == 'boundary_fallback' for s in replacements))
            blockers = _project_video_duration_blockers(current, changed)
            current['duration_check'] = dict(passed=not blockers, blockers=blockers)
            current.update(revision=current['revision']+1, error='')
            save(path, current)
            return current
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(502, f'自动拆分规划失败，原分镜未修改：{exc}') from exc
    finally:
        with LOCK:
            IMAGE_EDITS.difference_update(keys)


@router.post('/{identity}/structure/undo')
def undo_structure(identity: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record.get('video_waiting_queue'):
            raise HTTPException(409, '请先取消等待队列，再撤回整个分镜结构')
        asset_stage = record['status'] == 'image_review' or record['status'] in VIDEO_STAGE_STATUSES
        if any(shot.get('video_request') and shot.get('video_status') in {'running', 'unknown'}
               for shot in record['shots']):
            raise HTTPException(409, '请先核实正在运行或状态未知的视频任务，再撤回分镜结构')
        history = record.get('structure_history', [])
        if not history:
            raise HTTPException(409, '没有可撤回的结构调整')
        snapshot = history[-1]
        rows = copy.deepcopy(snapshot['shots'])
        # Undoing an unrelated grouping must not undo a later Vibe choice.
        present = {s['id']:s for s in record['shots']}
        for index, prior in enumerate(rows):
            current = present.get(prior['id'])
            if current and (uses_vibe(current) or uses_vibe(prior)) and current['slide_ids']==prior['slide_ids']:
                rows[index] = copy.deepcopy(current)
        try:
            _preserve_vibe(record,rows)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        history.pop()
        record['shots'] = rows
        if snapshot.get('manual_groups'):
            record['manual_groups'] = snapshot['manual_groups']
        else:
            record.pop('manual_groups', None)
        discard_planning_resume(record)
        record.pop('export', None)
        record.pop('reedit_shot_id', None)
        record.pop('reedit_return_status', None)
        restored_status = snapshot.get('status')
        if restored_status not in {'draft', 'storyboard_review', 'image_review', 'video_review', 'video_generation_ready'}:
            restored_status = 'image_review' if asset_stage else 'storyboard_review'
        record.update(revision=record['revision'] + 1, error='', status=restored_status)
        save(path, record)
        return record


@router.post('/{identity}/design/confirm')
def confirm_adjusted_design(identity: str, data: DesignConfirmation, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        if record['status'] in SHOT_EDIT_STAGES:
            shot_editable(record, data.revision, data.shot_id)
        else:
            editable(record, data.revision)
        if record['status'] not in {'draft', 'storyboard_review'} | SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在分镜确认前检查设计')
        shot = next((row for row in record['shots'] if row['id'] == data.shot_id), None)
        if shot is None:
            raise HTTPException(404, '镜头不存在')
        candidate = copy.deepcopy(record['shots'])
        for row in candidate:
            if row['id'] == data.shot_id:
                row['design_needs_review'] = False
                row['design_review_confirmed'] = True
        try:
            reference_ids = {r['id'] for r in _material_references(record)}
            normalized = normalize_shots(candidate, record['scenes'], reference_ids,
                                         max_duration=max_video_duration(record.get('creation_parameters')))
            _preserve_generation_options(record, normalized)
            _validate_project_video_durations(record, [row for row in normalized if row['id'] == data.shot_id])
            _audit_studio_shots([row for row in normalized if row['id'] == data.shot_id], reference_ids)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        # Normalization is a planning validator, not a runtime serializer:
        # it deliberately omits media paths/history and generation settings.
        # Confirmation changes only the selected shot's review flags.
        shot['design_needs_review'] = False
        shot['design_review_confirmed'] = True
        discard_planning_resume(record)
        record['revision'] += 1
        save(path, record)
        return record


@router.post('/{identity}/review')
def review(identity: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] == 'image_review' or record['status'] in VIDEO_STAGE_STATUSES:
            raise HTTPException(409, '分镜方案已经确认，请使用核心图检查阶段的操作')
        try:
            reference_ids = {row['id'] for row in _material_references(record)}
            normalized = normalize_shots(record['shots'], record['scenes'],
                                         reference_ids,
                                         max_duration=max_video_duration(record.get('creation_parameters')))
            _preserve_generation_options(record, normalized)
            _validate_project_video_durations(record, normalized)
            _keep_unedited_mixed_assets(record, normalized)
            record['shots'] = _audit_studio_shots(normalized, reference_ids)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        record.update(revision=record['revision']+1, status='generation_ready',
                      reviewed_at=time.time(), error='')
        discard_planning_resume(record)
        record['logs'].append('分镜、时长、参考图编号及提示词合同校验通过；等待用户逐镜生成。')
        save(path, record)
        return record


@router.post('/{identity}/images/generate')
def generate_storyboard_images(identity: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] not in {'generation_ready', 'image_review'}:
            raise HTTPException(409, '请先确认分镜方案')
        try:
            configs = _image_configs(record, require_user(request)['id'])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        unfinished = [shot for shot in record['shots'] if shot.get('image_status') != 'completed']
        if not unfinished:
            raise HTTPException(409, '核心分镜图已经全部生成')
        record.update(status='image_generating', error='', revision=record['revision'] + 1)
        record['logs'].append(f'开始生成核心分镜图；本轮共 {len(unfinished)} 张。')
        save(path, record)
        _start_storyboard_images(path, record, configs)
        # Copy under LOCK: the started worker edits record while FastAPI encodes it.
        return copy.deepcopy(record)


@router.post('/{identity}/images/stop')
def stop_storyboard_images(identity: str, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        event = CANCEL_EVENTS.get(str(path))
        if event is not None and record['status'] in {'image_generating', 'image_stopping'}:
            event.set()
            record['status'] = 'image_stopping'
            record['logs'].append('正在结束本地图片等待，其余图片不再提交；已完成图片保留。云端已接收的任务可能继续运行或计费，重试前请核对。')
            save(path, record)
        return record


@router.post('/{identity}/scene-references/generate')
def generate_scene_references(identity: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] != 'image_review':
            raise HTTPException(409, '请在核心图检查阶段补充场景参考')
        if not scene_references.enabled(record):
            raise HTTPException(409, '这个任务未启用叙事增强的场景参考')
        try:
            configs = _image_configs(record, require_user(request)['id'])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        record.update(status='image_generating', error='', revision=record['revision'] + 1)
        record['logs'].append('开始补充场景参考，仅准备共用场景资产；不自动重绘已有核心图。')
        save(path, record)
        _start_storyboard_images(path, record, configs, scenes_only=True)
        return copy.deepcopy(record)


@router.get('/{identity}/images/{shot_id}')
def storyboard_image(identity: str, shot_id: str, request: Request):
    from fastapi.responses import FileResponse
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot = _find_shot(record, shot_id)
        image = _storyboard_image_path(path, shot)
        _normalize_rgb_image(image)
        return FileResponse(image)


@router.post('/{identity}/redraw-references')
async def upload_storyboard_reference(identity: str, request: Request, file: UploadFile = File(...)):
    user = require_user(request)
    suffix = Path(file.filename or '').suffix.lower()
    if suffix not in {'.jpg', '.jpeg', '.png', '.webp'}:
        raise HTTPException(400, '参考图仅支持 JPG、JPEG、PNG 或 WebP')
    content = await file.read()
    if not content or len(content) > 30 * 1024 * 1024:
        raise HTTPException(400, '参考图大小必须在 1 字节到 30 MB 之间')
    with LOCK:
        path = directory(user['id'], identity)
        record = read(path)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段上传重绘参考图')
        if project_has_image_edits(record['id']):
            raise HTTPException(409, '请等待当前重绘完成后再上传参考图')
        identity_value = uuid.uuid4().hex
        target = path / 'assets' / 'redraw_references' / f'{identity_value}{suffix}'
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        try:
            from PIL import Image
            with Image.open(target) as image:
                image.verify()
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise HTTPException(400, '上传文件不是有效图片') from exc
        rows = list(record.get('redraw_references') or [])
        rows.append({'id': identity_value, 'name': Path(file.filename or '参考图').name,
                     'file': str(target.relative_to(path)).replace('\\', '/')})
        record['redraw_references'] = rows
        record['revision'] += 1
        save(path, record)
        return record


def _scene_redraw_references(record):
    return [{**row, 'file': row['image']} for row in record.get('scene_assets', [])
            if not row.get('disabled') and row.get('image_status') == 'completed' and row.get('image')]


def _redraw_reference_row(record, reference_id):
    for origin, rows in (('project', record.get('references', [])),
                         ('uploaded', record.get('redraw_references', [])),
                         ('scene', _scene_redraw_references(record))):
        row = next((item for item in rows if str(item.get('id')) == str(reference_id)), None)
        if row:
            return origin, row
    return None, None


@router.get('/{identity}/redraw-references/{reference_id}')
def storyboard_reference_image(identity: str, reference_id: str, request: Request):
    from fastapi.responses import FileResponse
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        _, row = _redraw_reference_row(record, reference_id)
        candidate = path / str((row or {}).get('file') or '')
        if not row or not candidate.is_file() or path.resolve() not in candidate.resolve().parents:
            raise HTTPException(404, '参考图不存在')
        return FileResponse(candidate)


@router.delete('/{identity}/redraw-references/{reference_id}')
def delete_storyboard_reference(identity: str, reference_id: str, revision: int, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, revision, allow_image_edits=True)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段管理重绘参考图')
        if project_has_image_edits(record['id']):
            raise HTTPException(409, '请等待当前重绘完成后再删除参考图')
        origin, row = _redraw_reference_row(record, reference_id)
        if origin != 'uploaded' or not row:
            raise HTTPException(400, '任务原始参考图只能取消选择，不能在这里删除')
        users = [str(item.get('id')) for item in [*record.get('shots', []), *record.get('scene_assets', [])]
                 if reference_id in item.get('reference_ids', item.get('reference_image_ids', []))]
        if users:
            raise HTTPException(409, '该素材仍被镜头或场景引用：' + '、'.join(users) + '；请先解除绑定，或使用收起功能')
        candidate = path / str(row.get('file') or '')
        if candidate.is_file() and path.resolve() in candidate.resolve().parents:
            candidate.unlink(missing_ok=True)
        record['redraw_references'] = [item for item in record.get('redraw_references', [])
                                       if str(item.get('id')) != str(reference_id)]
        for shot in record.get('shots', []):
            selection = shot.get('redraw_selection')
            if isinstance(selection, dict):
                selection['reference_ids'] = [value for value in selection.get('reference_ids', [])
                                              if str(value) != str(reference_id)]
        record['revision'] += 1
        save(path, record)
        return record


@router.delete('/{identity}/redraw-references')
def clear_storyboard_references(identity: str, revision: int, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, revision, allow_image_edits=True)
        if record['status'] != 'image_review':
            raise HTTPException(409, '请在核心分镜图检查阶段管理重绘参考图')
        if project_has_image_edits(record['id']):
            raise HTTPException(409, '请等待当前重绘完成后再清空参考图')
        uploaded_ids = {str(row.get('id')) for row in record.get('redraw_references', [])}
        if any(uploaded_ids.intersection(item.get('reference_ids', item.get('reference_image_ids', [])))
               for item in [*record.get('shots', []), *record.get('scene_assets', [])]):
            raise HTTPException(409, '新增素材仍被镜头或场景引用，不能直接清空；请先解除绑定或使用收起功能')
        for row in record.get('redraw_references', []):
            candidate = path / str(row.get('file') or '')
            if candidate.is_file() and path.resolve() in candidate.resolve().parents:
                candidate.unlink(missing_ok=True)
        record['redraw_references'] = []
        for shot in record.get('shots', []):
            selection = shot.get('redraw_selection')
            if isinstance(selection, dict):
                selection['reference_ids'] = [value for value in selection.get('reference_ids', [])
                                              if str(value) not in uploaded_ids]
        record['revision'] += 1
        save(path, record)
        return record


@router.post('/{identity}/images/{shot_id}/redraw')
def redraw_storyboard_image(identity: str, shot_id: str, data: StoryboardRedraw, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段重绘')
        shot = _find_shot(record, shot_id)
        if (shot.get('image_task') or {}).get('status') == 'running':
            raise HTTPException(409, '当前画面正在重绘，请等待完成')
        references = {str(row['id']): row for row in [*record.get('references', []),
                                                       *record.get('redraw_references', []),
                                                       *_scene_redraw_references(record)]}
        if len(set(data.reference_ids)) != len(data.reference_ids) or any(value not in references for value in data.reference_ids):
            raise HTTPException(400, '重绘参考图选择无效')
        if len(data.reference_ids) + int(data.use_current_image) > 8:
            raise HTTPException(400, '每次重绘最多使用 8 张参考图（包含当前画面），实际能力以所选接口为准')
        reference_paths = []
        if data.use_current_image:
            reference_paths.append(str(_storyboard_image_path(path, shot).resolve()))
        for reference_id in data.reference_ids:
            candidate = path / references[reference_id]['file']
            if not candidate.is_file() or path.resolve() not in candidate.resolve().parents:
                raise HTTPException(404, '重绘参考图不存在，请重新上传')
            reference_paths.append(str(candidate.resolve()))
        shot['redraw_selection'] = {
            'reference_ids': list(data.reference_ids),
            'use_current_image': bool(data.use_current_image),
            'use_scene_reference': bool(data.use_scene_reference),
        }
        try:
            prompt, reference_paths, scene = _image_inputs(
                path, record, shot, data.prompt,
                references=reference_paths,
                use_scene=data.use_scene_reference)
            configs = _image_configs(record, require_user(request)['id'])
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if data.image_resolution:
            configs = [{**config, 'resolution': data.image_resolution} for config in configs]
        for config in configs:
            if config.get('method') == 'apizn':
                if len(reference_paths) > 4:
                    raise HTTPException(400, '智纽号池最多支持 4 张参考图（含当前画面与场景图）。')
                try:
                    _, config['size'] = apizn_canvas(config['ratio'], data.size or config['size'], config['resolution'])
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from exc
        data = data.model_copy(update={'prompt': prompt})
        record['revision'] += 1
        _start_storyboard_redraw(path, record, shot, data, configs, reference_paths,
                                 scene.get('image_version', '') if scene else '')
        return copy.deepcopy(record)


@router.post('/{identity}/images/{shot_id}/upload')
async def replace_storyboard_image(identity: str, shot_id: str, request: Request,
                                   revision: int = Form(...), prompt: str = Form(''),
                                   file: UploadFile = File(...)):
    suffix = Path(file.filename or '').suffix.lower()
    if suffix not in {'.jpg', '.jpeg', '.png', '.webp'}:
        raise HTTPException(400, '替换图片仅支持 JPG、JPEG、PNG 或 WebP')
    content = await file.read()
    if not content or len(content) > 30 * 1024 * 1024:
        raise HTTPException(400, '替换图片大小必须在 1 字节到 30 MB 之间')
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot_editable(record, revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段替换图片')
        shot = _find_shot(record, shot_id)
        if (shot.get('image_task') or {}).get('status') == 'running':
            raise HTTPException(409, '该画面正在重绘')
        temporary = path / 'assets' / 'storyboard_uploads' / f'{shot_id}_{time.time_ns()}{suffix}'
        temporary.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_bytes(content)
        try:
            _normalize_rgb_image(temporary, strict=True)
            image = _archive_storyboard_image(path, shot)
            shutil.copy2(temporary, image)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(400, '上传文件不是有效图片') from exc
        finally:
            temporary.unlink(missing_ok=True)
        if prompt.strip():
            shot['image_prompt'] = prompt.strip()
            shot['image_prompt_warnings'] = []
        shot['image_task'] = {'status': 'completed', 'action': 'upload', 'message': '已替换本地图片'}
        shot.update(image_status='completed', image_error='')
        shot['image_origin'] = 'upload'
        shot['image_applied_prompt'] = prompt.strip() or shot.get('image_prompt', '')
        shot['image_prompt_out_of_sync'] = False
        shot['scene_reference_used_version'] = ''
        _image_version(path, shot)
        shot['image_reference_snapshot'] = reference_snapshots.make_snapshot(shot['image_version'], [])
        _invalidate_shot_video(record, shot, '核心分镜图已替换')
        record['revision'] += 1
        record['logs'].append(f'{shot_id} 已替换本地图片。')
        save(path, record)
        return record


@router.post('/{identity}/images/{shot_id}/undo')
def undo_storyboard_image(identity: str, shot_id: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段撤回图片')
        shot = _find_shot(record, shot_id)
        history = list(shot.get('image_history') or [])
        if not history:
            raise HTTPException(409, '当前画面没有可撤回的历史版本')
        previous = history.pop()
        archived = path / previous['image']
        if not archived.is_file() or path.resolve() not in archived.resolve().parents:
            raise HTTPException(404, '历史图片不存在')
        image = _storyboard_image_path(path, shot)
        discarded = path / 'assets' / 'storyboard_undo_discarded' / str(shot_id) / f'{time.time_ns()}{image.suffix}'
        discarded.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(image, discarded)
        shutil.copy2(archived, image)
        _normalize_rgb_image(image)
        shot.update(image_history=history, image_prompt=str(previous.get('prompt') or shot.get('image_prompt') or ''),
                    image_prompt_warnings=[],
                    image_origin=previous.get('image_origin', 'generated'),
                    image_applied_prompt=previous.get('image_applied_prompt', previous.get('prompt', '')),
                    image_prompt_out_of_sync=False,
                    scene_reference_used_version=previous.get('scene_reference_used_version', ''),
                    image_task={'status': 'completed', 'action': 'undo', 'message': '已撤回到上一版图片'})
        _image_version(path, shot)
        previous_snapshot = previous.get('image_reference_snapshot')
        if isinstance(previous_snapshot, dict) and previous_snapshot.get('image_sha256') == shot['image_version']:
            shot['image_reference_snapshot'] = copy.deepcopy(previous_snapshot)
        else:
            shot.pop('image_reference_snapshot', None)
        _invalidate_shot_video(record, shot, '核心分镜图已撤回到历史版本')
        record['revision'] += 1
        record['logs'].append(f'{shot_id} 已撤回到上一版图片。')
        save(path, record)
        return record


@router.post('/{identity}/images/{shot_id}/reset-prompt')
def reset_storyboard_prompt(identity: str, shot_id: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段恢复提示词')
        shot = _find_shot(record, shot_id)
        baseline = str(shot.get('baseline_image_prompt') or '')
        if not baseline:
            raise HTTPException(409, '当前画面还没有初始提示词记录')
        shot.update(image_prompt=baseline, image_prompt_warnings=[])
        record['revision'] += 1
        save(path, record)
        return record


@router.post('/{identity}/shots/{shot_id}/motion')
def edit_shot_motion(identity: str, shot_id: str, data: ShotMotionEdit, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES:
            raise HTTPException(409, '请在核心分镜图检查阶段调整动静态')
        shot = _find_shot(record, shot_id)
        if shot.get('asset_kind') == 'scene_reference':
            raise HTTPException(400, '场景参考不占用视频时间轴')
        changed_kind = shot['kind'] != data.kind
        if changed_kind and uses_vibe(shot):
            raise HTTPException(409, '切换镜头类型前，请先撤回 Vibe 采用或取消预留')
        # Editing is not a video submission. A long static shot must be allowed
        # to become a dynamic draft before the auto-split endpoint can repair it.
        # The generation endpoint still enforces the real provider duration cap.
        if data.intent is not None and data.intent.strip() != shot.get('intent', ''):
            shot['intent'] = data.intent.strip()
            shot['user_intent'] = data.intent.strip()
            shot['design_needs_review'] = True
            shot['design_review_confirmed'] = False
        changed_motion = (shot.get('action', '') != data.action.strip() or
                          shot.get('video_prompt', '') != data.video_prompt.strip() or
                          bool(shot.get('reference_audio_enabled', True)) != data.reference_audio_enabled or
                          bool(shot.get('reference_audio_lipsync', True)) != data.reference_audio_lipsync)
        if data.presenter_speaking is not None:
            from .presenter_mode import presenter_config
            presenter = presenter_config(record.get('creation_parameters', {}), record['references'])
            if data.presenter_speaking and not presenter:
                raise HTTPException(400, '请先在项目参考素材中开启讲解员模式并指定人物')
            design = shot.setdefault('visual_design', {})
            changed_motion |= design.get('presenter_speaking') != data.presenter_speaking
            design['presenter_speaking'] = data.presenter_speaking
            if data.presenter_speaking:
                design['presenter_visible'] = True
                if presenter.get('reference_id') and presenter['reference_id'] not in shot['reference_ids']:
                    if len(shot['reference_ids']) >= 8:
                        raise HTTPException(400, '本镜参考素材已满，请先移除一个素材')
                    shot['reference_ids'].append(presenter['reference_id'])
        if shot.get('action', '') != data.action.strip():
            shot.pop('motion_plan', None)
        if shot.get('video_prompt', '') != data.video_prompt.strip():
            shot['video_prompt_warnings'] = []
        from .video_reference_numbers import normalize_video_references
        try:
            normalized_prompt = normalize_video_references(data.video_prompt.strip(), shot, record.get('references', [])) if data.kind == 'video' else data.video_prompt.strip()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        shot.update(kind=data.kind, action=data.action.strip(), video_prompt=normalized_prompt,
                    warning='',
                    reference_audio_enabled=data.reference_audio_enabled,
                    reference_audio_lipsync=data.reference_audio_lipsync,
                    generation_duration=max(4, math.ceil(shot['duration'])) if data.kind == 'video' else None)
        blockers = _project_video_duration_blockers(record, [shot])
        shot['warning'] = blockers[0]['message'] if blockers else ''
        if changed_kind:
            shot['kind_adjustment'] = '用户手动选择动态' if data.kind == 'video' else '用户手动选择静态'
            record['logs'].append(f'{shot_id}：{shot["kind_adjustment"]}；核心图和字幕时间轴保持不变。')
        if (changed_motion or changed_kind) and not uses_vibe(shot):
            _invalidate_shot_video(record, shot, '动态表达或视频提示词已修改')
        record['revision'] += 1
        save(path, record)
        return record


@router.post('/{identity}/shots/{shot_id}/presenter')
def configure_shot_presenter(identity: str, shot_id: str, data: PresenterEdit, request: Request):
    user = require_user(request)
    with LOCK:
        path = directory(user['id'], identity)
        record = read(path)
        shot = shot_editable(record, data.revision, shot_id)
        if uses_vibe(shot):
            raise HTTPException(409, '本镜使用本机 Vibe 动效；如需模型对口型请先撤回采用或取消预留')
        if shot.get('asset_kind') == 'scene_reference' or shot.get('kind') != 'video':
            raise HTTPException(400, '请先将本镜设为动态镜头')
        snapshot = copy.deepcopy(shot)
        parameters = copy.deepcopy(planning_parameters(record))
        if not data.enabled and (shot.get('presenter_override') or {}).get('enabled') is False:
            return record
        if data.enabled:
            options = shot.get('video_generation_options') or {}
            route = options.get('backend', parameters.get('video_generation_backend', 'api'))
            if route == 'comfyui':
                from .comfyui_bridge import video_profile
                profile = video_profile(user['id'], options.get('profile_id') or parameters.get('comfyui_profile_id', ''))
                binding = (profile.get('mappings') or {}).get('audio') or {}
                if not binding.get('node_id') or not binding.get('input_name'):
                    raise HTTPException(400, '本镜工作流不支持参考音频，请先切换工作流')
            elif route != 'cloud_h3':
                raise HTTPException(400, '请选择支持参考音频的集群 H3、Tela 或外部工作流')
            from .video_generation import _asset
            if not _asset(path, record.get('audio') or 'assets/audio.wav').is_file():
                raise HTTPException(400, '请先完成配音并同步到本项目')
            if shot.get('image_status') != 'completed' or not shot.get('image'):
                raise HTTPException(400, '请先生成本镜核心图，再根据实际人物定稿对口型方案；配音和规划保留')
            image_path = _storyboard_image_path(path, shot)
            image_digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
        edit_key = image_edit_key(record['id'], shot_id)
        IMAGE_EDITS.add(edit_key)
    try:
        if data.enabled:
            if route == 'cloud_h3':
                from .cloud_video import workflow
                from .video_generation import cloud_capabilities
                if workflow(cloud_capabilities(request)).get('audio_supported') is not True:
                    raise HTTPException(409, '当前集群未开放对口型，未修改本镜')
            from .presenter_refresh import inspect_speaker, prepare_presenter
            with project_language_scope(user['id'], parameters):
                inspection = inspect_speaker(image_path, data.speaker.strip())
            updated = prepare_presenter(snapshot, inspection)
            if not (snapshot.get('presenter_override') or {}).get('enabled'):
                updated['presenter_previous_motion'] = {
                    key: copy.deepcopy(snapshot.get(key)) for key in ('action', 'video_prompt', 'motion_plan')}
            elif snapshot.get('presenter_generated_motion'):
                # Rechecking the speaker must not bury a manual edit made since the last check.
                previous = updated.setdefault('presenter_previous_motion', {})
                for key in ('action', 'video_prompt'):
                    if snapshot.get(key) != snapshot['presenter_generated_motion'].get(key):
                        previous[key] = snapshot.get(key)
                        previous['motion_plan'] = snapshot.get('motion_plan')
                if snapshot.get('motion_plan'):
                    previous['motion_plan'] = copy.deepcopy(snapshot['motion_plan'])
            updated['presenter_generated_motion'] = {key: updated.get(key) for key in ('action','video_prompt')}
        else:
            updated = copy.deepcopy(snapshot)
            updated['presenter_override'] = {'enabled': False}
            updated['presenter_plan_status'] = 'disabled'
            updated['reference_audio_enabled'] = False
            updated['reference_audio_lipsync'] = False
            updated['visual_design'] = {**updated.get('visual_design', {}), 'presenter_speaking': False}
            previous = snapshot.get('presenter_previous_motion') or {}
            generated = snapshot.get('presenter_generated_motion') or {}
            for key in ('action','video_prompt'):
                if key in previous and snapshot.get(key) == generated.get(key):
                    updated[key] = previous[key] or ''
            if previous.get('motion_plan') and not snapshot.get('motion_plan') and all(
                    snapshot.get(k) == generated.get(k) for k in ('action','video_prompt')):
                updated['motion_plan'] = previous['motion_plan']
        with LOCK:
            current = read(path)
            target = _find_shot(current, shot_id)
            if target != snapshot or planning_parameters(current) != parameters or current['status'] == 'exporting':
                raise HTTPException(409, '项目配置或本镜已变化，请刷新后重试；未提交本次修改')
            if data.enabled and hashlib.sha256(image_path.read_bytes()).hexdigest() != image_digest:
                raise HTTPException(409, '核心图已变化，请重新核对人物')
            options = snapshot.get('video_generation_options') or {}
            cloud = options.get('backend', parameters.get('video_generation_backend')) == 'cloud_h3'
            invalidate = data.enabled or not cloud or bool((snapshot.get('video_request') or {}).get('reference_audio_file')) or any(updated.get(k) != snapshot.get(k)
                for k in ('action','video_prompt','motion_plan'))
            if invalidate:
                _invalidate_shot_video(current, target, '讲解员对口型方案已修改')
            for key in ('action', 'video_prompt', 'presenter_override', 'presenter_plan_status',
                        'reference_audio_enabled', 'reference_audio_lipsync', 'visual_design'):
                if key in updated:
                    target[key] = updated[key]
            for key in ('motion_plan','presenter_previous_motion','presenter_generated_motion'):
                if key in updated and (data.enabled or key == 'motion_plan'):
                    target[key] = updated[key]
                else:
                    target.pop(key, None)
            if invalidate:
                for key in ('h3_prompt', 'h3_prompt_source', 'h3_prompt_fingerprint', 'h3_source_fingerprint'):
                    target.pop(key, None)
            target['prompt_refresh_note'] = ('对口型方案已就绪；已核对核心图人物，将注入本镜最终配音。请手动生成视频。'
                                             if data.enabled else '已关闭本镜对口型；保留本镜动态设计，不自动重新生成视频。')
            if not data.enabled and (snapshot.get('presenter_override') or {}).get('enabled') and not previous:
                target['prompt_refresh_note'] = '已关闭对口型。旧版本未备份原动作，已保留当前提示词；生成前请核对本镜是否仍有讲话动作。'
            current.setdefault('logs', []).append(f'{shot_id}：{target["prompt_refresh_note"]}')
            current['revision'] += 1
            save(path, current)
            return current
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        with LOCK:
            IMAGE_EDITS.discard(edit_key)


@router.post('/{identity}/shots/{shot_id}/refresh-prompts')
def refresh_shot_prompts(identity: str, shot_id: str, data: ShotPromptRefresh, request: Request):
    user = require_user(request)
    with LOCK:
        path = directory(user['id'], identity)
        record = read(path)
        shot_editable(record, data.revision, shot_id)
        if record['status'] not in SHOT_EDIT_STAGES | {'storyboard_review'}:
            raise HTTPException(409, '请在分镜确认或核心分镜图检查阶段更新提示词')
        shot = _find_shot(record, shot_id)
        if shot.get('asset_kind') == 'scene_reference' or shot.get('kind') != 'video':
            raise HTTPException(409, '只有动态镜头需要重新规划视频提示词')
        if data.action_only and (data.basis != 'image' or data.action.strip() or str(shot.get('action') or '').strip()):
            raise HTTPException(409, '自动补写仅用于尚无动态表达的镜头，不会覆盖已有动态表达')
        if data.basis == 'action' and not data.action.strip():
            raise HTTPException(400, '请先填写本镜动态表达')
        image_path = None
        if shot.get('image_status') == 'completed' and shot.get('image'):
            image_path = _storyboard_image_path(path, shot)
            _normalize_rgb_image(image_path)
        legacy_edit = (shot.get('image_task') or {}).get('action') in {'redraw', 'upload'}
        force_vision = data.basis == 'image' and image_path is not None
        cached_analysis = shot.get('image_analysis') if force_vision else None
        if not isinstance(cached_analysis, dict) or not image_path or cached_analysis.get('fingerprint') != hashlib.sha256(image_path.read_bytes()).hexdigest():
            cached_analysis = None
        if data.basis == 'image' and not force_vision and not data.image_prompt.strip():
            raise HTTPException(400, '请先填写核心分镜图提示词')
        snapshot = copy.deepcopy(shot)
        edit_key = image_edit_key(record['id'], shot_id)
        IMAGE_EDITS.add(edit_key)
    try:
        from .video_prompt_refresh import refresh
        context = copy.deepcopy(record.get('context') or {})
        context['final_narration_script'] = record.get('final_narration', {}).get('script') or '\n'.join(s['text'] for s in record.get('scenes', []))
        context.setdefault('video_direction', {})['dynamic_text_mode'] = normalize_text_mode(
            planning_parameters(record).get('dynamic_text_mode'))
        from .presenter_mode import presenter_config
        context['video_direction']['presenter'] = presenter_config(planning_parameters(record), record.get('references', []))
        with project_language_scope(user['id'], planning_parameters(record)):
            updated, analysis = refresh(context, record['settings'].get('style', ''),
                                        snapshot, record.get('references', []), basis=data.basis,
                                        action=data.action, image_prompt=data.image_prompt,
                                        image_path=image_path, force_vision=force_vision,
                                        image_analysis=cached_analysis, **({'scenes': record.get('scenes', [])} if data.basis == 'full' else {}),
                                        **({'action_only': True} if data.action_only else {}))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        with LOCK:
            IMAGE_EDITS.discard(edit_key)
    with LOCK:
        current = read(path)
        if _find_shot(current, shot_id) != snapshot:
            raise HTTPException(409, '项目已被其他操作修改，请重新读取后再试')
        target = _find_shot(current, shot_id)
        before_action = str(target.get('action') or '')
        before_video_prompt = str(target.get('video_prompt') or '')
        target.update(action=updated['action'], motion_plan=updated['motion_plan'])
        if not data.action_only:
            target.update(video_prompt=updated['video_prompt'],
                          video_prompt_warnings=updated.get('video_prompt_warnings', []))
            # A successful user-requested prompt refresh uses the current
            # subtitle range; do not retain the pre-edit design-review gate.
            target['design_needs_review'] = False
        if isinstance(updated.get('semantic'), dict):
            target['semantic'] = copy.deepcopy(updated['semantic'])
        target['attribution_correction'] = ''
        if data.action_only:
            note = '已依据本镜核心画面自动补写动态表达；图片、图像及视频提示词和其他镜头均未修改。'
        elif data.basis in {'action', 'full'}:
            target.update(image_prompt=updated['image_prompt'],
                          image_prompt_warnings=updated.get('image_prompt_warnings', []),
                          image_prompt_out_of_sync=bool(target.get('image_status') == 'completed'))
            note = '已按用户动态表达更新本镜核心图提示词和视频提示词；其他镜头未修改。'
            if data.basis == 'full':
                for key in ('visual_description', 'visual_design', 'reference_ids', 'intent', 'progression_plan'):
                    if key in updated:
                        target[key] = copy.deepcopy(updated[key])
                note = '已根据字幕和项目设定完整重规划本镜：动态表达、核心图提示词和视频提示词已更新；字幕、时长与其他镜头未变。现有素材未重新生成，请检查后重绘本镜。'
        else:
            target['image_prompt'] = data.image_prompt.strip()
            target['image_prompt_out_of_sync'] = bool(not analysis and target.get('image_status') == 'completed'
                and target['image_prompt'] != target.get('image_applied_prompt', snapshot.get('image_prompt', '')))
            note = ('已反推当前最终图片并更新本镜视频提示词；其他镜头未修改。' if analysis else
                    '已按当前核心图提示词更新本镜视频提示词；其他镜头未修改。')
        if analysis:
            target['image_analysis'] = analysis
        if not uses_vibe(target) and (target.get('action', '') != before_action or target.get('video_prompt', '') != before_video_prompt):
            _invalidate_shot_video(current, target, '本镜动态方案已更新')
        target['prompt_refresh_note'] = note
        from .video_planning_recovery import sync_planning_edits
        sync_planning_edits(current)
        current['logs'].append(f'{shot_id}：{note}')
        current['revision'] += 1
        save(path, current)
        return current


@router.post('/{identity}/shots/{shot_id}/reopen')
def reopen_shot_for_editing(identity: str, shot_id: str, data: Review, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] not in VIDEO_STAGE_STATUSES:
            raise HTTPException(409, '当前任务已在分镜编辑阶段')
        shot = _find_shot(record, shot_id)
        if shot.get('asset_kind') == 'scene_reference':
            raise HTTPException(400, '场景参考不属于时间轴镜头')
        record.update(status='image_review', reedit_shot_id=shot_id,
                      reedit_return_status=record['status'],
                      revision=record['revision'] + 1, error='')
        record['logs'].append(f'{shot_id}：返回完整分镜编辑，可连续调整多个镜头；未修改的核心图和动态片段保留。')
        save(path, record)
        return record


@router.post('/{identity}/images/confirm')
def confirm_storyboard_images(identity: str, data: StoryboardConfirmation, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        editable(record, data.revision)
        if record['status'] != 'image_review':
            raise HTTPException(409, '请在核心分镜图检查阶段确认图片')
        if not record['shots'] or any(shot.get('image_status') != 'completed' for shot in record['shots']):
            raise HTTPException(409, '请先完成并检查全部核心分镜图')
        if any((shot.get('image_task') or {}).get('status') == 'running' for shot in record['shots']):
            raise HTTPException(409, '请等待正在重绘的核心分镜图完成')
        from .video_scene_readiness import scene_readiness
        readiness = scene_readiness(record, path)
        if not readiness['can_confirm']:
            raise HTTPException(409, '；'.join(item['message'] for item in readiness['blockers']))
        missing = [str(i + 1) for i, shot in enumerate(record['shots'])
                   if shot['kind'] == 'video' and not has_vibe_output(shot) and not str(shot.get('video_prompt') or '').strip()]
        if missing:
            raise HTTPException(409, '请先补齐第 ' + '、'.join(missing) + ' 镜的视频提示词，可使用“按核心图更新视频提示词”')
        unchecked = [str(i + 1) for i, shot in enumerate(record['shots']) if shot.get('design_needs_review')]
        if unchecked and not data.confirm_adjusted_designs:
            raise HTTPException(409, '请先更新或确认第 ' + '、'.join(unchecked) + ' 镜的设计，再统一确认分镜')
        if unchecked:
            confirmed_candidates = [copy.deepcopy(shot) for shot in record['shots']
                                    if shot.get('design_needs_review')]
            for candidate in confirmed_candidates:
                candidate['design_needs_review'] = False
                candidate['design_review_confirmed'] = True
            try:
                _audit_studio_shots(confirmed_candidates,
                                 {ref['id'] for ref in _material_references(record)})
            except ValueError as exc:
                raise HTTPException(409, '现有设计不完整，无法沿用：' + str(exc)) from exc
            for shot in record['shots']:
                if shot.get('design_needs_review'):
                    shot['design_review_confirmed'] = True
                shot['design_needs_review'] = False
            record['logs'].append('用户统一确认沿用已检查的第 ' + '、'.join(unchecked) + ' 镜设计；未调用生成 API。')
        if data.regenerate_shot_id:
            if data.regenerate_shot_id != record.get('reedit_shot_id'):
                raise HTTPException(409, '只能重新生成当前返修的镜头')
            reroll = _find_shot(record, data.regenerate_shot_id)
            if uses_vibe(reroll):
                raise HTTPException(409, '本镜使用 Vibe，请通过本机动效面板重新预览、采用')
            if reroll.get('kind') != 'video' or reroll.get('video_status') != 'completed':
                raise HTTPException(409, '当前镜头没有可重新抽取的已完成动态片段')
            _invalidate_shot_video(record, reroll, '用户要求在素材与提示词不变的情况下重新生成本镜动态片段')
        return_status = record.pop('reedit_return_status', '')
        record.pop('reedit_shot_id', None)
        all_ready = all(not shot.get('vibe_reserved') and (shot.get('kind') != 'video' or shot.get('video_status') == 'completed')
                        for shot in record['shots'])
        if return_status == 'completed' and record.get('export') and all_ready:
            next_status = 'completed'
            note = '本次返回编辑未改变需重生成的资产；继续使用原动态片段和成片。'
        elif return_status == 'video_review' and all_ready:
            next_status = 'video_review'
            note = '核心分镜图已确认；现有动态片段仍可继续检查。'
        elif any(shot.get('vibe_reserved') for shot in record['shots']):
            next_status = 'video_generation_ready'
            note = '核心图已确认；请在预留 Vibe 的镜头上预览并采用动效，或取消预留。其他动态镜头可正常生成。'
        elif not any(shot.get('kind') == 'video' for shot in record['shots']):
            next_status = 'video_review'
            note = '全部镜头为静态画面，核心图已确认，可直接合成成片。'
        else:
            next_status = 'video_generation_ready'
            note = '核心分镜图已确认；可以开始生成动态镜头。'
        record.update(status=next_status, revision=record['revision'] + 1, error='')
        record['logs'].append(note)
        save(path, record)
        return record

@router.post('/{identity}/plan')
def plan(identity: str, request: Request, repair_only: bool = False, fresh: bool = False,
         revision: int | None = None, regroup: bool = False,
         expression_mode: Literal['text_assisted', 'visual_first', 'medical_paper'] | None = None):
    user_id = int(require_user(request)['id'])
    with LOCK:
        path = directory(user_id, identity)
        record = read(path)
        if (regroup or expression_mode is not None) and not fresh:
            raise HTTPException(400, '切换表达模式或重新划分镜头，需要使用完整重新规划')
        if fresh:
            if revision is None:
                raise HTTPException(400, '重新规划需要当前项目版本')
            editable(record, revision)
            if regroup and any(uses_vibe(s) for s in record.get('shots', [])):
                raise HTTPException(409, '重新划分全片边界前请先取消 Vibe 预留或撤回采用；保留镜头边界的重新规划不受影响')
            if repair_only:
                raise HTTPException(400, '完整重新规划不能同时选择局部修订')
        if record['status'] in VIDEO_STAGE_STATUSES and not fresh:
            raise HTTPException(409, '核心图已经确认，请在动态镜头阶段继续；此处不再重写已确认的分镜')
        if record['status'] in {'planning', 'stopping'}:
            raise HTTPException(409, '正在规划')
        if project_has_image_edits(record['id']):
            raise HTTPException(409, '请等待当前图片重绘完成后再重新规划')
        if ACTIVE:
            raise HTTPException(409, '已有视频草案正在规划，请稍后重试')
        previous_record = copy.deepcopy(record) if fresh else None
        if fresh:
            if regroup:
                record.pop('manual_groups', None)
                record.setdefault('creation_parameters', {}).pop('_manual_shot_groups', None)
            else:
                lock_manual_groups(record)
            if expression_mode is not None:
                record.setdefault('settings', {})['dynamic_text_mode'] = expression_mode
                record.setdefault('creation_parameters', {})['dynamic_text_mode'] = expression_mode
            discard_planning_resume(record)
            record.setdefault('creation_parameters', {})['dynamic_auto_advance'] = False
        # Older drafts imported SRT but discarded the confirmed narration groups.
        # Backfill only text-verified hints; never replace their audio/timeline.
        if 'narration_groups' not in record and record.get('source_project'):
            try:
                _, source = source_project(require_user(request)['id'], record['source_project']['id'],
                                           audio_task=bool(record.get('creation_parameters', {}).get('dynamic_video')))
                record['narration_groups'] = narration_groups(source, record['scenes'])
            except HTTPException:
                record['narration_groups'] = []
        if repair_only:
            affected = [row for row in record['shots'] if row.get('design_needs_review') or
                        not row.get('image_prompt') or (row['kind'] == 'video' and not row.get('video_prompt'))]
            if not affected:
                raise HTTPException(409, '没有需要更新设计的镜头')
            for row in affected:
                row['design_needs_review'] = True
            lock_manual_groups(record)
        local_choices = any(uses_vibe(s) for s in record.get('shots', []))
        fixed_shots = copy.deepcopy(record['shots']) if record.get('manual_groups') or local_choices else None
        # No H3/Seedance prompt, split, or duration gate for a local animation.
        if local_choices:
            for shot in fixed_shots:
                if uses_vibe(shot):
                    shot.update(kind='static',action='',video_prompt='',motion_plan=None)
        ACTIVE.add(str(path))
        cancelled = threading.Event()
        CANCEL_EVENTS[str(path)] = cancelled
        resume_state = None if fresh else copy.deepcopy(resumable_planning_state(record))
        if not resume_state:
            discard_planning_resume(record)
            # A fresh fixed-group redesign can reuse the existing global reading.
            if not fresh and fixed_shots and isinstance(record.get('context'), dict):
                settings = record['settings']
                resume_state = {'fingerprint': planning_fingerprint(record['scenes'], settings['style'],
                    settings['characters'], settings['world'], record['references'], planning_parameters(record)),
                    'context': copy.deepcopy(record['context'])}
        record.update(status='planning', error='',
                      logs=record.get('logs', []) if resume_state else [], revision=record['revision']+1)
        record.pop('planning_recovery', None)
        save(path, record)
    def progress(message):
        with LOCK:
            if cancelled.is_set():
                raise PlanningStopped()
            record['logs'].append(message)
            save(path, record)
    def checkpoint(context, shots, stage):
        with LOCK:
            record['planning_checkpoint'] = dict(context=context, shots=shots, stage=stage)
            save(path, record)
            if cancelled.is_set():
                raise PlanningStopped()
    def save_state(state):
        with LOCK:
            record['planning_state'] = state
            record['planning_resume_available'] = True
            if state.get('shots'):
                record['planning_checkpoint'] = dict(context=state.get('context', {}),
                    shots=state['shots'], stage=state.get('stage', '分镜草案'))
            save(path, record)
            if cancelled.is_set():
                raise PlanningStopped()
    def worker():
        try:
            settings = record['settings']
            with project_language_scope(user_id, planning_parameters(record), progress):
                context, shots = plan_storyboard(record['scenes'], settings['style'], settings['characters'],
                                                 settings['world'], record['references'], progress,
                                                 planning_parameters(record), checkpoint=checkpoint,
                                                 resume_state=resume_state, save_state=save_state,
                                                 fixed_shots=fixed_shots, repair_only=repair_only)
            with LOCK:
                if cancelled.is_set():
                    raise PlanningStopped()
                record.update(context=context, shots=_preserve_vibe(record,shots), status='storyboard_review')
                if fresh:
                    archived = {key: value for key, value in previous_record.items() if key != 'replanning_history'}
                    record.setdefault('replanning_history', []).append(archived)
                    record['replanning_history'] = record['replanning_history'][-2:]
                    record.pop('export', None)
                    record.pop('reedit_shot_id', None)
                    record.pop('reedit_return_status', None)
                    record['logs'].append('已使用当前语言模型重新规划，保留配音与字幕时间轴。' +
                        ('已按全文语义重新划分镜头。' if regroup else '已保留当前镜头边界。') +
                        '旧素材文件保留，新方案确认后再生成图片和视频。')
                discard_planning_resume(record)
        except PlanningStopped:
            with LOCK:
                recover_planning(record)
                record['error'] = ''
                record['logs'].append('规划已停止，已保存可用分镜草案。')
        except Exception as exc:
            with LOCK:
                recover_planning(record)
                message = str(exc)
                for number, shot in enumerate(record.get('shots', []), 1):
                    if f"第 {number:02d} 镜（{shot['id']}）" not in message:
                        message = message.replace(shot['id'], f"第 {number:02d} 镜（{shot['id']}）")
                record['error'] = '' if cancelled.is_set() else message
                if cancelled.is_set():
                    record['logs'].append('规划已停止。')
        finally:
            with LOCK:
                if fresh and previous_record.get('shots') and (cancelled.is_set() or record.get('error')):
                    failure = record.get('error', '')
                    logs = record.get('logs', [])
                    record.clear()
                    record.update(previous_record)
                    record['error'] = failure
                    record['logs'] = logs + ['重新规划未完成，已恢复原分镜与素材。']
                elif fresh and record.get('planning_resume_available') and (cancelled.is_set() or record.get('error')):
                    record['logs'].append('原任务没有可用分镜，已保留本次完成的规划步骤；可继续未完成规划，无需从头重跑。')
                record['revision'] += 1
                try:
                    save(path, record)
                finally:
                    ACTIVE.discard(str(path))
                    CANCEL_EVENTS.pop(str(path), None)
    threading.Thread(target=worker, daemon=True).start()
    with LOCK:
        return copy.deepcopy(record)


@router.post('/{identity}/stop')
def stop(identity: str, request: Request):
    with LOCK:
        path = directory(require_user(request)['id'], identity)
        record = read(path)
        event = CANCEL_EVENTS.get(str(path))
        if event is not None and record['status'] in {'planning', 'stopping'}:
            event.set()
            record['status'] = 'stopping'
            record['logs'].append('已请求停止；正在等待已发出的 API 请求返回，不再执行后续 Agent。')
            save(path, record)
        return record
