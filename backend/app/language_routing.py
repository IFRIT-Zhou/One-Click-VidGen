"""Explicit task-local language-model route shared by video and image planning."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from .cloud_client import cloud_client_for
from .gemini_client import language_environment, language_model

_POOL_PLANNER_MODEL = ContextVar('ocv_pool_planner_model', default=None)


def pool_planner_model():
    """Planning hint only. The model sent to the pool must stay 'auto'."""
    resolve = _POOL_PLANNER_MODEL.get()
    return resolve() if resolve else ''


def uses_cloud_language(parameters):
    """Explicit project choice; older projects retain their saved pool preference."""
    route = parameters.get("language_route", "project")
    return route == "cloud" or (route != "personal" and bool(parameters.get("use_cloud_image_pool")))


@contextmanager
def project_language_scope(user_id, parameters, progress=None):
    if not uses_cloud_language(parameters):
        if progress:
            progress(f'语言模型路由：用户 API 配置 · {language_model()}')
        yield
        return
    if user_id is None:
        raise RuntimeError('使用云端语言模型号池需要先登录账户；未改用个人 API。')
    try:
        client = cloud_client_for(int(user_id))
        runtime = client.image_pool_runtime()
        base = str(runtime.get('base_url') or '').strip().rstrip('/')
        token = str(runtime.get('access_token') or '').strip()
        if not base or not token:
            raise ValueError('missing runtime')
    except Exception as exc:
        # Do not echo credentials or upstream URLs into project diagnostics.
        raise RuntimeError('云端语言模型号池登录状态不可用，请检查云端连接并重新登录；未改用个人 API。') from exc
    # Only dynamic Agents 3/5 need family-specific guidance. Resolve it at
    # most once per planning scope, never per shot, poster or H3 conversion.
    @cache
    def resolve_pool_model():
        try:
            status = client.model_pool_status(timeout=(3, 5))
        except Exception:
            # A missing/older status endpoint must not reroute or block a job.
            return ''
        data = status.get('data') if isinstance(status, dict) else None
        if (isinstance(data, dict) and status.get('code', 0) == 0
                and data.get('provider') == 'deepseek' and data.get('resolved_model') == 'deepseek-flash'):
            return 'deepseek-flash'
        return ''

    with language_environment({
        'LANGUAGE_PROVIDER': 'gemini',
        'GEMINI_API_KEY': token,
        'GEMINI_API_BASE': base + '/model-pool/v1',
        'GEMINI_MODEL': 'auto',
        'GEMINI_FALLBACK_MODELS': '',
    }):
        slot = _POOL_PLANNER_MODEL.set(resolve_pool_model)
        try:
            if progress:
                progress('语言模型路由：云端号池 · 模型由服务端分配，费用按号池结算；不使用个人 API。')
            yield
        finally:
            _POOL_PLANNER_MODEL.reset(slot)
