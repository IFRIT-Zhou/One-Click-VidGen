"""Independent single-image workspace. One submission, no automatic retries."""
import base64
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Literal
from urllib.parse import urlsplit

import requests
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from .auth import require_user
from .editor import upload_path
from .cloud_image_channel import (APIZN_SIZES, DEFAULT_IMAGE_SIZE, ICAN_RETIRED,
                                  ImageMethod, ImageSize, apizn_canvas)
from . import image_request_control as image_control
from . import layer_image_studio

router = APIRouter(prefix='/api/image-studio')
ROOT = Path(__file__).resolve().parents[2] / 'workspace' / 'image_studio'
LOCK = threading.RLock()
ACTIVE: set[tuple[int, str]] = set()
QUEUED = []
RUNNING_LANES = {}
RH_STUDIO_MODELS = {
    'sunburst_2_5': 'rhart-image-g-2.5-official-token/sunburst',
    'flare_2_6': 'rhart-image-g-2.6-official-token/flare',
}
# Smallest exact-ratio canvas on RH's 16px grid above its 655,360-pixel minimum.
FLARE_SIZES = {
    '2:1': '1152x576', '16:9': '1280x720', '3:2': '1008x672', '1:1': '816x816',
    '3:4': '720x960', '2:3': '672x1008', '9:16': '720x1280', '21:9': '1344x576',
}


def _rh_usage(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    usage = {}
    for key in ('thirdPartyConsumeMoney', 'consumeMoney', 'consumeCoins'):
        raw = value.get(key)
        if type(raw) not in (str, int, float):
            continue
        amount = str(raw).strip()
        if len(amount) <= 32 and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', amount):
            usage[key] = amount
    return usage


def enqueue(user, path, record, config, client=None):
    import module4_video_render as visual
    candidates = config.get('_studio_configs') or [config]
    def lane_for(item):
        endpoint = item.get('_studio_lane_endpoint') or item.get('endpoint')
        return hashlib.sha256((str(user)+'|'+str(endpoint)+'|'+str(item.get('api_key'))).encode()).hexdigest()
    with LOCK:
        config = dict(min(candidates, key=lambda item: RUNNING_LANES.get(lane_for(item), 0)
                          + sum(entry[5] == lane_for(item) for entry in QUEUED)))
        config['_studio_lanes'] = list({lane_for(item) for item in candidates})
        config['_studio_limit'] = min(32, visual._poster_worker_count(candidates, 32))
        lane = lane_for(config)
        limit = min(32, visual._poster_worker_count([config], 32))
        key = (user, record['id'])
        if key in ACTIVE:
            raise RuntimeError('该图片已经在队列中')
        if sum(u == user for u, _ in ACTIVE) >= 100:
            raise RuntimeError('图片队列已满，请等待部分任务完成')
        if config.get('cloud_pool') != '1':
            record['credential_fingerprint'] = hashlib.sha256(config['api_key'].encode()).hexdigest()
        record.update(status='queued', message='已加入队列，等待出图名额')
        save(path, record)
        ACTIVE.add(key)
        QUEUED.append((user, path, record, config, client, lane, limit))
        dispatch()


def dispatch():
    # All callers hold LOCK; each worker owns an immutable submission snapshot.
    for entry in list(QUEUED):
        user, path, record, config, client, lane, limit = entry
        if RUNNING_LANES.get(lane, 0) >= limit:
            continue
        if sum(RUNNING_LANES.get(key, 0) for key in config['_studio_lanes']) >= config['_studio_limit']:
            continue
        QUEUED.remove(entry)
        RUNNING_LANES[lane] = RUNNING_LANES.get(lane, 0) + 1
        record.update(status='running', message='正在提交')
        save(path, record)
        def work(entry=entry):
            user, path, record, config, client, lane, _ = entry
            try:
                execute(user, path, record, config, client)
            finally:
                with LOCK:
                    ACTIVE.discard((user, record['id']))
                    RUNNING_LANES[lane] -= 1
                    dispatch()
        try:
            threading.Thread(target=work, daemon=True).start()
        except Exception as exc:
            ACTIVE.discard((user, record['id']))
            RUNNING_LANES[lane] -= 1
            record.update(status='failed', message='启动出图任务失败：'+str(exc))
            save(path, record)


ImageRatio = Literal['2:1', '16:9', '3:2', '1:1', '3:4', '2:3', '9:16', '21:9']
ImagePreset = Literal['profile', 'sunburst_2_5', 'flare_2_6']


class ImageRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)
    provider: Literal['custom', 'pool'] = 'custom'
    method: ImageMethod = 'running'
    rh_model: ImagePreset = 'profile'
    transparent_background: bool = False
    size: ImageSize = Field(default=DEFAULT_IMAGE_SIZE, description='智纽只支持 1K，省略时按 ratio 选择尺寸；不指定画幅默认 16:9。')
    profile_id: str | None = Field(default=None, max_length=80)
    ratio: ImageRatio = '2:1'
    resolution: Literal['', '1k', '2k', '4k'] = ''
    references: list[str] = Field(default_factory=list, max_length=4)


def folder(user: int, identity: str) -> Path:
    if not identity or any(c not in '0123456789abcdef' for c in identity):
        raise HTTPException(404, '图片记录不存在')
    return ROOT / str(user) / identity


def save(path: Path, record: dict) -> None:
    with LOCK:
        temp = path / 'record.tmp'
        temp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        temp.replace(path / 'record.json')


def _official_rh_origin(url: str) -> str:
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or parsed.hostname not in {
            'runninghub.ai', 'www.runninghub.ai', 'runninghub.cn', 'www.runninghub.cn'}
            or parsed.username is not None or parsed.password is not None or parsed.port not in (None, 443)):
        raise ValueError('RH 图片模型只能使用指向 RunningHub 官方 HTTPS 地址的个人图像 API 配置；不会转发其他服务的密钥')
    return 'https://' + parsed.hostname


def _rh_preset_config(item: dict, preset: str) -> dict:
    import module4_video_render as visual
    if item.get('cloud_pool') == '1' or item.get('protocol', 'async_task') != 'async_task':
        raise ValueError('RH 图片模型需要个人 RunningHub 异步 API 配置，不支持号池或 OpenAI 兼容配置')
    original = visual._runninghub_generate_url(item)
    origin = _official_rh_origin(original)
    if item.get('base_url') and _official_rh_origin(item['base_url']) != origin:
        raise ValueError('RH 图片模型配置的 API 地址与密钥所属地址不一致')
    # The legacy env configuration has no base_url in its resolved dictionary.
    # An explicitly overridden submit URL must not repurpose a third-party key.
    if not item.get('base_url'):
        _official_rh_origin(visual._runninghub_url('/'))
    model = RH_STUDIO_MODELS[preset]
    route = origin + '/openapi/v2/' + model + '/'
    return {**item, 'model': model, 'endpoint': route+'text-to-image', 'reference_endpoint': route+'edit',
            'query_url': origin+'/openapi/v2/query', '_studio_lane_endpoint': original,
            '_rh_origin': origin}


def _preview_default_configs():
    """Mirror the implicit route without reloading .env into the running application."""
    import module4_video_render as visual
    env = dict(os.environ)
    if env.get('USE_CLOUD_IMAGE_POOL', '').strip().lower() in {'1', 'true', 'yes', 'on'}:
        raise ValueError('默认渠道指向号池。请明确选择 provider=pool 或个人配置 profile_id')
    path = visual.PROJECT_ROOT / '.env'
    if path.is_file() and env.get('OCV_IMAGE_PROFILE_ACTIVE', '').strip() != '1':
        visual._apply_image_env(env, path)
    try:
        configs = visual._personal_provider_configs(env, portrait=False)
    except (RuntimeError, ValueError) as exc:
        raise ValueError('未配置可用的默认个人图像接口，请从 ocv_image_studio_options 选择 profile_id') from exc
    base = visual._runninghub_base(env)
    for config in configs:
        if config.get('protocol') != 'openai_sync':
            if not config['endpoint'].startswith(('http://', 'https://')):
                config['endpoint'] = base + 'openapi/v2/' + config['endpoint'].lstrip('/')
            config['query_url'] = config.get('query_url') or base + 'openapi/v2/query'
    return configs


def config_for(user: int, data: ImageRequest, *, preview=False):
    import module4_video_render as visual
    client = None
    if data.method == 'apizn':
        if data.provider != 'pool':
            raise ValueError('method=apizn 仅限 provider=pool；个人配置请省略 method')
        if data.profile_id:
            raise ValueError('智纽号池不使用个人 profile_id')
        ratio, size = apizn_canvas(data.ratio if 'ratio' in data.model_fields_set else None,
                                   data.size if 'size' in data.model_fields_set else None, data.resolution)
    rh_preset = data.rh_model in RH_STUDIO_MODELS
    if data.transparent_background and not rh_preset:
        raise ValueError('原生透明背景需要选择 RH 2.5 Sunburst 或 2.6 Flare')
    if rh_preset:
        if data.provider != 'custom' or data.method != 'running':
            raise ValueError('该模型只使用个人 RunningHub API，不使用号池')
        if not data.profile_id:
            raise ValueError('请选择已保存的 RunningHub 官方图像配置 profile_id；不会自动借用默认渠道的密钥')
        if len(data.prompt.strip()) < 2:
            raise ValueError('RH 图片模型的提示词至少需要 2 个字符')
    if data.provider == 'pool':
        from .cloud_client import cloud_client_for
        client = cloud_client_for(user)
        if preview:
            # No token refresh, quota request or provider access during a read.
            session = client.session_snapshot()
            if not session.get('configured') or not session.get('authenticated'):
                raise ValueError('使用号池需要先在 OCV 登录云端账户并配置云端地址')
            account = session.get('user') or {}
            runtime = dict(base_url=session['base_url'], access_token='', refresh_token='',
                           cloud_user_id=account.get('id') or account.get('email') or '')
        else:
            runtime = client.image_pool_runtime()
        base = runtime['base_url'].rstrip('/')
        config = dict(endpoint=base+'/image-pool/generate', query_url=base+'/image-pool/query',
                      upload_url=base+'/image-pool/media/upload',
                      api_key=runtime['access_token'], refresh_token=runtime['refresh_token'],
                      cloud_base_url=base, cloud_pool='1')
        config.update({key: runtime[key] for key in ('cloud_user_id', 'cloud_session_store_path') if key in runtime})
        from .cloud_image_channel import configure_channel
        if data.method == 'apizn':
            config.update(ratio=ratio, resolution='1k')
            return configure_channel(config, data.method, size), client
        config = configure_channel(config, data.method, data.size)
    else:
        if data.profile_id:
            from .image_profiles import profile_provider_configs, profile_snapshot
            snapshot = profile_snapshot(data.profile_id, None if data.rh_model == 'flare_2_6' else data.resolution)
            configs = profile_provider_configs(snapshot)
            config = dict(configs[0])
            config['profile_name'] = snapshot.get('name') or ''
        else:
            configs = _preview_default_configs() if preview else visual._provider_configs()
            if not configs:
                raise ValueError('请先在接口与服务中保存图像 API 配置')
            config = dict(configs[0])
        if rh_preset:
            configs = [_rh_preset_config(item, data.rh_model) for item in configs]
            config.update(configs[0])
            if any(item['_rh_origin'] != config['_rh_origin'] for item in configs):
                raise ValueError('请使用只包含同一 RunningHub 官方地址的配置')
    config['ratio'] = data.ratio
    from .config import _parse_env_lines
    saved = _parse_env_lines(Path(__file__).resolve().parents[2] / '.env')
    config['resolution'] = data.resolution or config.get('resolution') or saved.get('IMAGE_RESOLUTION') or saved.get('RUNNINGHUB_RESOLUTION') or '1k'
    if config.get('protocol') != 'openai_sync':
        config['endpoint'] = visual._runninghub_generate_url(config)
        config['query_url'] = config.get('query_url') or visual._runninghub_url('/openapi/v2/query')
    if data.provider != 'pool':
        candidates = []
        for item in configs:
            candidate = dict(config)
            candidate['api_key'] = item['api_key']
            if not any(c['api_key'] == candidate['api_key'] for c in candidates):
                candidates.append(candidate)
        config['_studio_configs'] = candidates
    return config, client


def _route_summary(user: int, data: ImageRequest) -> dict:
    """Only an allowlisted public summary participates in MCP prepare/commit."""
    from .vibe_image_route import fingerprint
    if not data.prompt.strip():
        raise ValueError('请填写提示词')
    if data.provider == 'pool' and data.profile_id:
        raise ValueError('号池不使用个人 profile_id；自定义图像配置请用 provider=custom')
    if data.provider == 'custom' and data.method != 'running':
        raise ValueError('method=apizn 仅限 provider=pool；个人配置请省略 method')
    if data.profile_id is not None and not data.profile_id.strip():
        raise ValueError('profile_id 不能为空；请传入完整配置编号，或省略此字段使用默认图像接口')
    config, _ = config_for(user, data, preview=True)
    if data.references and config.get('reference_images') is False:
        raise ValueError('所选图像配置未启用参考图能力')
    pool = data.provider == 'pool'
    apizn = pool and data.method == 'apizn'
    flare = data.rh_model == 'flare_2_6'
    key = fingerprint(config)
    if pool:
        key = hashlib.sha256(f"{key}:{config.get('cloud_user_id', '')}".encode()).hexdigest()
    return dict(available=True, route_key=key, provider=data.provider, method=data.method,
                profile_id=data.profile_id, rh_model=data.rh_model,
                model=config.get('model') or '',
                supports_references=config.get('reference_images') is not False,
                supports_transparency=data.rh_model in RH_STUDIO_MODELS,
                resolution=None if flare else config['resolution'],
                size=config['size'] if apizn else FLARE_SIZES[data.ratio] if flare else None,
                billing='号池积分' if pool else '个人图像 API，按服务商计费')


def _recommend_route(routes, *, provider, method, profile_id, rh_model, transparent, reference_count, ratio):
    """Advisory only. No fallbacks to another provider or a different explicit selection."""
    specified = any(v is not None for v in (provider, method, profile_id, rh_model))
    if provider is None:
        provider = 'custom' if transparent or profile_id is not None or rh_model is not None else 'pool'
    method = method or 'running'
    if rh_model is None and (not transparent or profile_id is not None):
        rh_model = 'profile'  # A named profile is not consent to switch to an RH preset.
    filters = dict(provider=provider, method=method, profile_id=profile_id, rh_model=rh_model)
    for route in routes:
        if any(v is not None and route[k] != v for k, v in filters.items()):
            continue
        if rh_model == 'profile' and profile_id is None and route['profile_id'] is not None:
            continue  # A broken personal default must not silently select another saved account.
        if not route['available'] or (reference_count and not route['supports_references']):
            continue
        if transparent and not route['supports_transparency']:
            continue
        example = dict(route['example'])
        if transparent:
            example['transparent_background'] = True
            reason = '需要原生透明背景；生成后检查实际 alpha 与边缘，仅 PNG 格式不等于透明。'
        elif specified:
            reason = '按指定渠道筛选，未更改用户选择。'
        else:
            reason = '非透明原画优先稳定版号池 GPT Image 2.0，实际模型由服务端分配，以回执为准。'
        if route['method'] == 'apizn':
            reason += '智纽号池仅支持原生 1K；需要高清时请先确认其他渠道。'
        if reference_count:
            reason += f'预检时请按顺序补充 {reference_count} 张已授权参考图。'
        return {**route, 'example': example, 'required_fields': list(example), 'requires_authorization': True}, reason
    if specified:
        return None, '指定渠道不可用或不满足要求；请核对配置和能力，未经同意不换渠道。'
    if transparent:
        return None, '未找到可用的原生透明渠道；请确认支持透明的配置，不用普通底图代替。'
    return None, '稳定版号池不可用或不满足要求；请核对登录及渠道，未经同意不改用个人 API 或智纽。'


@router.get('/options')
def image_options(request: Request, offset: int = Query(0, ge=0), limit: int = Query(16, ge=1, le=16),
                  transparent_background: bool = False, reference_count: int = Query(0, ge=0, le=4),
                  ratio: ImageRatio | None = None, provider: Literal['custom', 'pool'] | None = None,
                  method: ImageMethod | None = None,
                  profile_id: str | None = Query(None, min_length=1, max_length=80),
                  rh_model: ImagePreset | None = None):
    from . import agent_budget
    from .image_profiles import list_profiles
    user = int(require_user(request)['id'])
    routes = []

    def add(label: str, **selection):
        example = dict(prompt='蓝色图标', **selection)
        if ratio:
            example['ratio'] = ratio
        if selection.get('method') == 'apizn':
            example['resolution'] = '1k'
            example['ratio'] = ratio or '16:9'
            if (ratio or '16:9') in APIZN_SIZES:
                example['size'] = APIZN_SIZES[ratio or '16:9']
        data = ImageRequest(**example)
        try:
            route = _route_summary(user, data)
        except (ValueError, RuntimeError, OSError, KeyError, IndexError) as exc:
            if data.rh_model != 'profile':
                return  # Don't suggest RH presets for incompatible/foreign profiles.
            route = dict(provider=data.provider, method=data.method, profile_id=data.profile_id,
                         rh_model=data.rh_model, available=False,
                         reason=str(exc) if isinstance(exc, ValueError) else '请检查图像接口配置')
        routes.append(dict(**route, label=label, required_fields=['prompt', *selection], example=example))

    add('默认个人图像接口')
    for profile in list_profiles():
        if not profile.get('id'):
            continue
        label = profile.get('name') or '个人图像接口'
        add(label, profile_id=profile['id'])
        if profile.get('configured') and profile.get('protocol') == 'async_task':
            for preset in RH_STUDIO_MODELS:
                add(f'{label} · {preset}', profile_id=profile['id'], rh_model=preset)
    add('稳定版号池', provider='pool')
    add('智纽号池 · GPT Image 2.5 · 1K', provider='pool', method='apizn')
    candidate, reason = _recommend_route(
        routes, provider=provider, method=method, profile_id=profile_id, rh_model=rh_model,
        transparent=transparent_background, reference_count=reference_count, ratio=ratio)
    # Only read an existing budget. Discovery must not create an activity directory,
    # refresh credentials or reserve anything. Commit still enforces the live budget.
    if candidate and (agent_budget.ROOT / str(user) / 'budget.json').is_file():
        remaining = agent_budget.get_budget(request)['remaining']
        if any(period['image_requests'] == 0 for period in remaining.values()):
            candidate, reason = None, 'AI 出图预算已用尽，请用户核对预算；不换渠道。'
    end = offset + limit
    return {'recommended_route': candidate, 'recommendation_reason': reason,
            'routes': routes[offset:end], 'total': len(routes),
            'next_offset': end if end < len(routes) else None,
            'note': '用户指定优先；推荐仅为候选，登录不等于授权。确认渠道、素材外发、费用及预算，按实际正文预检；'
                    '不自动换渠道或重投。仅核对本机配置，未验证上游可用性、Key 权限或余额；未提交出图。'}


@router.post('/preflight')
def preflight(data: ImageRequest, request: Request):
    user = int(require_user(request)['id'])
    try:
        route = _route_summary(user, data)
        sources = _reference_sources(user, data, preview=True)
        return {**route, 'reference_count': len(sources)}
    except (ValueError, RuntimeError, OSError, KeyError, IndexError) as exc:
        detail = str(exc) if isinstance(exc, ValueError) else '请检查图像接口配置'
        raise HTTPException(422, f'{detail}。请用 ocv_image_studio_options 查看可用渠道与示例，未提交出图。') from exc


def upload_pool_reference(session: requests.Session, source: Path, config: dict) -> str:
    """Upload a reference into the signed-in pool account before generation."""
    import module4_video_render as visual

    mime_type = mimetypes.guess_type(source.name)[0] or 'application/octet-stream'
    response = visual._request_with_cloud_refresh(
        session,
        'POST',
        config['upload_url'],
        config=config,
        files={'file': (source.name, source.read_bytes(), mime_type)},
        timeout=120,
    )
    response.raise_for_status()
    payload = response.json()
    url = str(visual._find_image_url(payload, base_url=config.get('cloud_base_url')) or '').strip()
    if not url:
        raise RuntimeError('号池参考图上传成功，但服务端未返回可用图片地址')
    return url


def execute(user: int, path: Path, record: dict, config: dict, cloud_pool_client=None) -> None:
    with image_control.scope(label='图片工作室任务'):
        _execute(user, path, record, config, cloud_pool_client)


def _execute(user: int, path: Path, record: dict, config: dict, cloud_pool_client=None) -> None:
    import module4_video_render as visual
    generation_attempted = False
    try:
        image_control.check()
        if record.get('method') == 'ican' and not record.get('remote_task_id'):
            raise ValueError(ICAN_RETIRED)
        flare = record.get('rh_model') == 'flare_2_6'
        payload = ({'prompt': record['prompt'], 'size': record['rh_size'], 'complexity': 'low'} if flare else
                   dict(prompt=record['prompt'], aspectRatio=record['ratio'], resolution=record['resolution']))
        rh_preset = record.get('rh_model') in RH_STUDIO_MODELS
        if rh_preset:
            if not config.get('_rh_origin') or config['_rh_origin'] != record.get('rh_origin'):
                raise ValueError('RH 图片原任务的接口地址已改变，不能换渠道提交或续查')
            payload.update(background='transparent' if record.get('transparent_background') else 'auto',
                           outputFormat='png', quality='low' if flare else 'medium')
        elif config.get('model'):
            payload['model'] = config['model']
        endpoint = config['endpoint']
        if config.get('cloud_pool') == '1':
            payload['clientJobId'] = 'image-studio-' + record['id']
        with requests.Session() as session:
            if config.get('protocol') == 'openai_sync':
                from .openai_image_adapter import render
                from PIL import Image
                generation_attempted = True
                result = render({'image_prompt':record['prompt'],
                    'reference_image_paths':[path/name for name in record['references']]},
                    config, session, path/'sync-result.jpg')
                with Image.open(result) as picture:
                    picture.load()
                    image_control.check()
                    output = (layer_image_studio.process_proposal(path, record, picture)
                              if 'layer_matte' in record or 'layer_plate' in record else picture)
                    record['width'], record['height'] = output.size
                    output.save(path/'result.png', format='PNG')
                record.update(status='completed', message='生成完成')
                return
            if record['references'] and not record.get('remote_task_id'):
                if config.get('reference_images') is False:
                    raise ValueError('所选图像模型配置未启用参考图能力')
                if config.get('cloud_pool') == '1':
                    record['message'] = f"正在上传 {len(record['references'])} 张参考图"
                    save(path, record)
                    payload['imageUrls'] = [
                        upload_pool_reference(session, path / name, config)
                        for name in record['references']
                    ]
                else:
                    payload['imageUrls'] = [
                        'data:'+ (mimetypes.guess_type(name)[0] or 'image/png') + ';base64,' +
                        base64.b64encode((path/name).read_bytes()).decode('ascii')
                        for name in record['references']
                    ]
                endpoint = config.get('reference_endpoint') or endpoint.replace('/text-to-image', '/image-to-image')
            endpoint = visual._runninghub_generate_url(config, endpoint)
            from .cloud_image_channel import generation_payload
            if not record.get('remote_task_id'):
                payload = generation_payload(payload, config)
            headers = {'Authorization': 'Bearer '+config['api_key']}
            # Keep the same clientJobId while renewing a short-lived cloud token.
            # A 401 therefore resumes polling the original task instead of creating
            # another billed image job.
            generation_attempted = True
            task_id = record.get('remote_task_id')
            if not task_id:
                response = visual._request_with_cloud_refresh(
                    session, 'POST', endpoint, json=payload, headers=headers, config=config, timeout=60,
                    **({'allow_redirects': False} if rh_preset else {})
                )
                response.raise_for_status()
                result = response.json()
                task_id = result.get('taskId') if rh_preset else visual._find_first_key(result, {'taskId', 'taskID', 'id'})
                if rh_preset and not task_id:
                    code = visual._runninghub_error_code(result)
                    if code in (1014, 40310):
                        raise RuntimeError(f'RunningHub 拒绝此 Key 使用此图片模型（{code}）；请核对标准模型 API 的共享 Key 权限。未自动重试')
            else:
                result = {}
            if not task_id:
                raise RuntimeError(visual._runninghub_error_message(result) or '服务未返回任务 ID，提交结果尚未确认')
            record['remote_task_id'] = str(task_id)
            record['message'] = '已提交，等待图片生成'
            save(path, record)
            deadline = time.monotonic() + 1200
            while time.monotonic() < deadline:
                image_control.check()
                response = visual._request_with_cloud_refresh(
                    session, 'POST', config.get('query_url') or visual._runninghub_url('/openapi/v2/query'),
                    json={'taskId': task_id}, headers=headers, config=config, timeout=60,
                    **({'allow_redirects': False} if rh_preset else {})
                )
                response.raise_for_status()
                result = response.json()
                status = str(visual._find_first_key(result, {'status', 'state', 'taskStatus'}) or '').upper()
                if rh_preset and not status:
                    detail = visual._runninghub_error_message(result) or '接口未返回任务状态'
                    raise RuntimeError('RH 图片模型 无法查询原任务：' + detail + '；未重新提交出图')
                record.update(remote_status=status, remote_checked_at=time.time())
                if flare and status == 'SUCCESS':
                    usage = _rh_usage(result.get('usage'))
                    if usage:
                        record['rh_usage'] = usage
                record['message'] = ('云端排队中，尚未返回图片' if status == 'QUEUED' else '云端正在生成，等待原任务结果')
                save(path, record)
                url = visual._find_image_url(result, base_url=config.get('cloud_base_url')) if not rh_preset else None
                if status in {'FAILED','FAILURE','ERROR','CANCELLED','CANCELED','REJECTED','BLOCKED','ABORTED','TERMINATED','TIMEOUT','TIMED_OUT','EXPIRED'}:
                    code = visual._runninghub_result_error_code(result)
                    if code is None:
                        raw = str(visual._find_first_key(result, {'errorCode', 'error_code'}) or '')
                        code = raw if re.fullmatch(r'[A-Z][A-Z0-9_]{1,63}', raw) else None
                    prefix = f'{status} / {code}' if code is not None else status
                    raise RuntimeError(prefix + ': ' + (visual._runninghub_error_message(result) or '服务端未提供详细原因'))
                if rh_preset and status == 'SUCCESS':
                    url = next((row.get('url') for row in (result.get('results') or [])
                                if isinstance(row, dict) and isinstance(row.get('url'), str) and row['url']), '')
                    if not url:
                        raise RuntimeError('RH 图片模型 已完成，但没有返回图片下载地址；未重新提交任务')
                if url:
                    downloaded = visual._request_with_cloud_refresh(
                        session, 'GET', url, config=config, timeout=120
                    )
                    downloaded.raise_for_status()
                    from PIL import Image
                    import io
                    with Image.open(io.BytesIO(downloaded.content)) as picture:
                        if ('layer_matte' in record or 'layer_plate' in record) and (
                                picture.width != picture.height or not 256 <= picture.width <= 4096):
                            raise ValueError('模型输出画幅与蒙版参考不符，未使用结果')
                        picture.load()
                        image_control.check()
                        if rh_preset and record.get('transparent_background'):
                            if picture.format != 'PNG':
                                raise ValueError('RH 图片模型 未返回所请求的透明 PNG（结果不是 PNG）；未自动重试')
                            rgba = picture.convert('RGBA')
                            low, high = rgba.getchannel('A').getextrema()
                            if low == 255 or high == 0:
                                raise ValueError('RH 图片模型 结果没有可用的透明素材（全不透明或全透明）；未自动重试')
                            output = rgba
                        else:
                            output = (layer_image_studio.process_proposal(path, record, picture)
                                      if 'layer_matte' in record or 'layer_plate' in record else picture)
                        record['width'], record['height'] = output.size
                        output.save(path/'result.png', format='PNG')
                    record.update(status='completed', message='生成完成')
                    break
                image_control.wait(3)
            else:
                raise TimeoutError('等待超时，远端结果尚未确认，请核对服务端记录后再生成')
    except Exception as exc:
        message = str(exc)
        if record.get('references') and not generation_attempted:
            detail = message
            if isinstance(exc, requests.RequestException) and exc.response is not None:
                try:
                    detail = visual._runninghub_error_message(exc.response.json()) or detail
                except ValueError:
                    pass
            message = f'参考图上传失败：{detail}。出图任务尚未提交，不会产生图片费用。'
        elif isinstance(exc, requests.RequestException):
            response = exc.response
            detail = ''
            if response is not None:
                try:
                    detail = visual._runninghub_error_message(response.json())
                except ValueError:
                    pass
            message = f'网络或接口错误：{type(exc).__name__}；{detail or message}。结果尚未确认，请核对扣费后再生成。'
        awaiting = bool(record.get('remote_task_id')) and isinstance(exc, (image_control.ImageWaitTimeout, requests.RequestException, TimeoutError))
        if awaiting:
            message += ' 可点击“继续查询原任务”（AI 助手用 ocv_image_studio_resume），只获取原结果，不重新提交出图。'
        record.update(status='paused' if isinstance(exc, visual.CloudImageLoginRequired) else 'awaiting_result' if awaiting else 'failed', message=message)
    finally:
        try:
            save(path, record)
        finally:
            if cloud_pool_client is not None and config.get('cloud_pool') == '1' and not config.get('cloud_user_id'):
                cloud_pool_client.adopt_image_pool_runtime({
                    'access_token': config.get('api_key'),
                    'refresh_token': config.get('refresh_token'),
                    'expires_in': 900,
                })


def _reference_sources(user: int, data: ImageRequest, *, preview=False) -> list[Path]:
    sources = []
    for index, reference in enumerate(data.references, 1):
        try:
            if reference.startswith('history:'):
                parts = reference.split(':')
                name = parts[2] if len(parts) == 3 else 'result.png'
                if len(parts) > 3 or (name != 'result.png' and not (
                        name.startswith('ref_') and '/' not in name and '\\' not in name)):
                    raise ValueError('参考图无效')
                source = folder(user, parts[1]) / name
            else:
                source = upload_path(user, reference, create=not preview)
            if source.suffix.lower() not in {'.jpg','.jpeg','.png','.webp'} or not source.is_file():
                raise ValueError('参考图片不存在或格式不支持')
        except (OSError, ValueError, HTTPException) as exc:
            raise ValueError(f'第 {index} 张参考图不存在或格式不支持，请使用本人上传的图片 ID 或 history:图片任务编号') from exc
        if data.rh_model in RH_STUDIO_MODELS and source.stat().st_size >= 50 * 1024 * 1024:
            raise ValueError('RH 图片模型 每张参考图须小于 50 MB；未提交出图任务')
        sources.append(source)
    return sources


@router.post('')
def create(data: ImageRequest, request: Request):
    user = int(require_user(request)['id'])
    if not data.prompt.strip():
        raise HTTPException(400, '请填写提示词')
    path = None
    try:
        config, cloud_pool_client = config_for(user, data)
        if data.rh_model in RH_STUDIO_MODELS and data.references and config.get('reference_images') is False:
            raise ValueError('所选个人 API 配置未启用参考图能力')
        sources = _reference_sources(user, data)
        identity = uuid.uuid4().hex
        path = folder(user, identity)
        path.mkdir(parents=True)
        names = []
        for i, source in enumerate(sources, 1):
            name = f'ref_{i}{source.suffix.lower()}'
            shutil.copy2(source, path/name)
            names.append(name)
        apizn = data.provider == 'pool' and data.method == 'apizn'
        record = dict(id=identity, created_at=time.time(), status='running', message='正在提交',
                      prompt=data.prompt, provider=data.provider, method=data.method,
                      size=config['size'] if apizn else data.size, ratio=config['ratio'] if apizn else data.ratio,
                      profile_id=data.profile_id, profile_name=config.get('profile_name') or '',
                      resolution=config['size'] if apizn else config['resolution'], references=names)
        if data.rh_model in RH_STUDIO_MODELS:
            record.update(rh_model=data.rh_model, transparent_background=data.transparent_background,
                          rh_origin=config['_rh_origin'])
            if data.rh_model == 'flare_2_6':
                # Neither the legacy resolution nor the pool-only size describes this job.
                record.update(rh_size=FLARE_SIZES[data.ratio], resolution='')
        save(path, record)
        enqueue(user, path, record, config, cloud_pool_client)
        return record
    except Exception as exc:
        if path is not None and (path/'record.json').is_file():
            record.update(status='failed', message=str(exc))
            save(path, record)
        if getattr(exc, 'code', '') == 'CLOUD_LOGIN_REQUIRED':
            raise HTTPException(401, '[CLOUD_LOGIN_REQUIRED] 登录已过期，请重新登录') from exc
        raise HTTPException(400, str(exc)) from exc


@router.post('/layer-matte')
def layer_matte(data: layer_image_studio.MatteInput, request: Request):
    """付费：通过 OCV 智纽 Image 2.5 建议蒙版，只上传此裁片；原像素合成，需审图。"""
    return layer_image_studio.submit(data, request)


@router.post('/layer-plate-refine')
def layer_plate_refine(data: layer_image_studio.PlateInput, request: Request):
    """付费：向 OCV 智纽上传整张已清理底板，修补结果只采用选区内像素。"""
    return layer_image_studio.submit(data, request)


@router.post('/{identity}/resume')
def resume_image(identity: str, request: Request):
    user = int(require_user(request)['id'])
    return resume_existing(user, identity)


def resume_existing(user: int, identity: str, *, query_only=False):
    """Resume an owned job. Query-only recovery can never create an image."""
    path = folder(user, identity)
    with LOCK:
        if not (path / 'record.json').is_file():
            raise HTTPException(404, '图片记录不存在')
        record = json.loads((path / 'record.json').read_text(encoding='utf-8'))
        if query_only and not record.get('remote_task_id'):
            raise HTTPException(409, '原任务没有云端编号，不能确认是否已提交；不会重新出图')
        if record.get('status') == 'completed':
            return record
        if (user, identity) in ACTIVE:
            return record
        if record.get('status') != 'paused' and not record.get('remote_task_id'):
            raise HTTPException(409, '原任务没有云端编号，无法继续查询；请先核对提交结果')
        legacy = record.get('method') == 'ican'
        if legacy and (record.get('provider') != 'pool' or not record.get('remote_task_id')):
            raise HTTPException(409, ICAN_RETIRED)
        try:
            options = {key: record[key] for key in ('prompt', 'provider', 'method', 'profile_id', 'ratio',
                       'references', 'rh_model', 'transparent_background') if key in record}
            # Old orders only poll the shared OCV query endpoint. No new upload or generation.
            if legacy:
                options.pop('method')
            elif record.get('method') == 'apizn':
                options['size'] = record['size']
            config, client = config_for(user, ImageRequest(**options,
                resolution=record['resolution'] if record['resolution'] in ('1k', '2k', '4k') else ''))
            if legacy:
                config.update(method='ican', size=record.get('size'))
        except Exception as exc:
            if getattr(exc, 'code', '') == 'CLOUD_LOGIN_REQUIRED':
                raise HTTPException(401, '[CLOUD_LOGIN_REQUIRED] 登录已过期，请重新登录') from exc
            if record.get('rh_model') in RH_STUDIO_MODELS and isinstance(exc, ValueError):
                raise HTTPException(409, str(exc)) from exc
            raise
        if record.get('rh_model') in RH_STUDIO_MODELS and record.get('rh_origin') != config.get('_rh_origin'):
            raise HTTPException(409, '原 RH 图片任务的接口地址已改变；请恢复原配置后继续查询，不会重新出图')
        if record.get('remote_task_id') and config.get('cloud_pool') != '1':
            candidates = config.get('_studio_configs') or [config]
            digest = record.get('credential_fingerprint')
            matching = [item for item in candidates if hashlib.sha256(item['api_key'].encode()).hexdigest() == digest] if digest else candidates[:1]
            if not matching:
                raise HTTPException(409, '原任务使用的 API Key 已移除，请恢复原 Key 后查询；不会重新提交或换 Key 查询')
            config = dict(matching[0])
        if record.get('image_route'):
            from .vibe_image_route import fingerprint
            candidates = config.get('_studio_configs') or [config]
            matching = [item for item in candidates if fingerprint(item) == record['image_route'].get('key')]
            if not matching:
                raise HTTPException(409,'原图片任务的接口配置已变更，不能换渠道查询原任务；请恢复原配置后继续，不会重新出图')
            config = dict(matching[0])
        record.update(status='running', message='继续获取原任务结果')
        save(path, record)
        enqueue(user, path, record, config, client)
    return record


@router.get('')
def history(request: Request):
    user = int(require_user(request)['id'])
    records = []
    with LOCK:
        for file in (ROOT/str(user)).glob('*/record.json'):
            record = json.loads(file.read_text(encoding='utf-8'))
            if record['status'] in ('running', 'queued') and (user,record['id']) not in ACTIVE:
                record.update(status='failed', message='后端已重启，排队任务未自动提交；如任务此前已运行，请核对远端结果后再生成')
            records.append(record)
    return {'items': sorted(records, key=lambda item:item['created_at'], reverse=True)}


@router.post('/{identity}/cancel-queue')
def cancel_queued(identity: str, request: Request):
    user = int(require_user(request)['id'])
    with LOCK:
        entry = next((e for e in QUEUED if e[0] == user and e[2]['id'] == identity), None)
        if entry is None:
            raise HTTPException(409, '任务已经开始或不在队列中，不能取消排队')
        QUEUED.remove(entry)
        ACTIVE.discard((user, identity))
        record = entry[2]
        record.update(status='cancelled', message='已取消排队，未提交出图')
        save(entry[1], record)
        return record


@router.get('/{identity}/files/{name}')
def image_file(identity: str, name: str, request: Request):
    path = folder(int(require_user(request)['id']), identity)
    record = json.loads((path/'record.json').read_text(encoding='utf-8')) if (path/'record.json').is_file() else {}
    allowed = list(record.get('references', []))
    derivative = 'layer_matte' in record or 'layer_plate' in record
    if not derivative or record.get('status') == 'completed':
        allowed.append('result.png')
        if 'layer_matte' in record:
            allowed.append('mask.png')
    if name not in allowed or not (path/name).is_file():
        raise HTTPException(404, '图片不存在')
    return FileResponse(path/name)


@router.delete('')
def remove(request: Request, identity: str = ''):
    user = int(require_user(request)['id'])
    with LOCK:
        if any(u == user and (not identity or i == identity) for u, i in ACTIVE):
            raise HTTPException(409, '请等待当前生成完成后删除历史')
        paths = [folder(user,identity)] if identity else list((ROOT/str(user)).glob('*'))
        for path in paths:
            if path.is_dir():
                shutil.rmtree(path)
    return {'ok': True}
