"""Local, per-account evidence for human-readable AI production receipts.

Store references, not assertions of success: recheck outputs on every read.
The bridge does not have permission to author the verified side of a receipt.
"""
from __future__ import annotations

from functools import lru_cache
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_ASSET_ID = r'^(?:(?:tts|vid)_[0-9a-f]{16}|[0-9a-f]{32})$'
_PLAN_ID = r'^[0-9a-f]{32}$'
_JOB_ID = r'^[0-9a-f]{12}$'
_ASSETS = {
    'ocv_agent_tts_create': 'tts', 'ocv_agent_tts_resume': 'tts',
    'ocv_agent_video_create': 'video', 'ocv_agent_video_resume': 'video',
    'ocv_image_studio_create': 'image', 'ocv_image_studio_resume': 'image',
}
_MEDIA = {'tts': '配音', 'image': '图片', 'video': '视频'}
_EXPORTS = {'ocv_video_export': '动态成片导出', 'ocv_editor_create': '素材合成',
            'ocv_job_create': '项目成片', 'ocv_visual_render': '图文成片导出',
            'ocv_job_advance': '项目分步制作', 'ocv_job_resume': '项目续作'}
# These project steps can be submitted without producing a new file. Never infer
# their success (or the source of all inputs) from the finished movie alone.
_PROJECT = {
    'ocv_job_retry_tts': '项目配音', 'ocv_job_subtitle_render': '字幕合成',
    'ocv_tts_regenerate': '局部重配', 'ocv_tts_resegment': '重新分句配音',
    'ocv_visual_redraw': '图文重绘', 'ocv_video_review': '分镜审核',
    'ocv_video_images_generate': '分镜出图', 'ocv_video_scene_generate': '场景参考图',
    'ocv_video_redraw': '分镜重绘', 'ocv_video_plan': '动态规划',
    'ocv_video_presenter': '对口型方案', 'ocv_video_generate': '动态视频',
    'ocv_video_queue_resume': '动态视频续作', 'ocv_video_storyboard_preview': '分镜预览',
    'ocv_video_vibe_cloud_create': 'Vibe 动效', 'ocv_video_vibe_design': '动效设计',
    'ocv_video_vibe_anchored_create': '锚定动效', 'ocv_video_vibe_preview_create': '动效预览',
    'ocv_bridge_image_apply': '项目出图', 'ocv_bridge_batch_apply': '批量出图',
    'ocv_image_studio_layer_matte': '图层抠图', 'ocv_image_studio_layer_plate_refine': '底板修补',
}
_EXTERNAL = {
    'script': '写稿', 'storyboard': '分镜设计', 'voice': '配音', 'image': '图片',
    'video': '视频', 'lipsync': '对口型', 'animation': '动画特效', 'music': '选配音乐',
    'sound': '音效混音', 'subtitles': '字幕', 'editing': '剪辑', 'export': '成片导出',
}


class ProductionSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    plan_ids: list[Annotated[str, Field(pattern=_PLAN_ID)]] = Field(
        default_factory=list, max_length=50, description='本次制作的 ocv_prepare 计划号，非任务号')
    task_ids: list[Annotated[str, Field(pattern=_ASSET_ID)]] = Field(
        default_factory=list, max_length=50, description='复用的独立配音、图片或视频任务号')
    external: list[Literal['script', 'storyboard', 'voice', 'image', 'video', 'lipsync', 'animation',
                           'music', 'sound', 'subtitles', 'editing', 'export']] = Field(
        default_factory=list, max_length=len(_EXTERNAL), description='仅填你的 AI 在 OCV 外实际完成的环节，不含用户原稿和素材')

    @model_validator(mode='after')
    def check_scope(self):
        if not (self.plan_ids or self.task_ids or self.external):
            raise ValueError('请提供本次制作的计划号、复用任务号或外部分工')
        if len(self.plan_ids) + len(self.task_ids) > 50:
            raise ValueError('每份回执最多 50 个编号，请分批记录')
        return self


class SavedReceipt(ProductionSelection):
    id: str = Field(pattern=_JOB_ID)
    time: float


def _media(ref):
    if not isinstance(ref, str) or not re.fullmatch(_ASSET_ID, ref):
        return None
    return 'tts' if ref.startswith('tts_') else 'video' if ref.startswith('vid_') else 'image'


def _route(media, source):
    local = '本机处理，不扣 OCV 积分'
    api = '费用查个人服务商账单'
    pool = '实扣查 OCV 积分明细'
    if media == 'tts':
        return {'indextts25': ('本机 IndexTTS 2.5', local), 'drama3': ('本机 Drama 3', local),
                'qwen': ('个人 Qwen API', api), 'cluster': ('OCV 集群', pool)}.get(source.get('engine'), ('', ''))
    if media == 'image':
        if source.get('provider') == 'pool':
            return ('OCV 号池 · ICAN' if source.get('method') == 'ican' else 'OCV 号池', pool)
        if source.get('provider') == 'custom':
            return '个人图像 API', api
    if media == 'video':
        if source.get('backend') == 'api':
            return '个人视频 API', api
        if source.get('runtime') == 'tela':
            preset = {'ocv-h3-tela-42': ' · 4+2', 'ocv-h3-tela-63': ' · 6+3'}.get(source.get('profile_id'), '')
            return '本机 Tela' + preset, local
        if source.get('runtime') == 'external':
            return '外部工作流', '费用查工作流服务方'
    return '', ''


def _asset_item(asset):
    media, source = asset['kind'], asset['input']
    channel, cost = _route(media, source)
    stage = '人物对口型' if media == 'video' and source.get('lipsync') is True else _MEDIA[media]
    state = asset.get('status')
    if state == 'completed' and asset.get('result'):
        status, detail = 'completed', '已核对任务和结果文件'
    elif state in ('running', 'queued', 'cancelling'):
        status, detail = 'pending', '任务尚未结束'
    elif state in ('failed', 'cancelled'):
        status, detail = 'failed', '任务已取消' if state == 'cancelled' else '生成失败'
    else:
        status, detail = 'unverified', '未找到有效结果文件' if state == 'completed' else '状态待确认，请查原任务'
    return dict(stage=stage, ref=asset['task_id'], status=status, detail=detail, channel=channel, cost=cost)


def render(request, user, entries, saved, *, include_recent=True):
    """Resolve only the referenced actions, not every manual task in the workspace."""
    from .agent_video_tool import assets
    from .agent_project_evidence import completed_export

    actions = [r for r in entries if r['operation'] in _ASSETS or r['operation'] in _PROJECT
               or r['operation'] in _EXPORTS]
    plans = {r['plan_id']: r for r in actions if r.get('plan_id')}
    selections = []
    if include_recent:
        recent = actions[-50:][::-1]
        selections.append(('recent', recent[0]['time'] if recent else 0, recent, [], []))
    for s in saved:
        selections.append((s.id, s.time, [plans.get(p) for p in dict.fromkeys(s.plan_ids)],
                           list(dict.fromkeys(s.task_ids)), [_EXTERNAL[e] for e in dict.fromkeys(s.external)]))

    def linked_task(row):
        if row and row.get('status') == 'submitted' and row['operation'] in _ASSETS:
            ref = row.get('result_ref')
            if _media(ref) == _ASSETS[row['operation']]:
                return ref
        return None

    wanted = set()
    for _, _, rows, reused, _ in selections:
        wanted.update(reused)
        wanted.update(ref for row in rows if (ref := linked_task(row)))
    ids = sorted(wanted)
    found = {}
    # An empty ids query would enumerate unrelated manual tasks. Never issue it.
    for start in range(0, len(ids), 50):
        batch = assets(request, ids=','.join(ids[start:start + 50]), limit=50)
        found.update((a['task_id'], _asset_item(a)) for a in batch['items'])

    @lru_cache(maxsize=None)
    def verified_export(op, ref, revision, submitted_at):
        return completed_export(request, user, op, ref, revision, submitted_at)

    def resolve(row):
        op, state = row['operation'], row.get('status')
        stage = _MEDIA[_ASSETS[op]] if op in _ASSETS else (_EXPORTS.get(op) or _PROJECT[op])
        item = dict(stage=stage, ref='', status='unverified', detail='未能确认结果，请查原任务', channel='', cost='')
        if state == 'failed':
            item.update(status='failed', detail='请求未成功')
        elif state == 'submitted':
            if op in _ASSETS:
                ref = linked_task(row)
                if ref in found:
                    return found[ref]
                item.update(ref=ref or '', detail='已提交，未找到可核对的素材记录')
            else:
                ref = row.get('result_ref') or row.get('project', '')
                if isinstance(ref, str) and (re.fullmatch(_JOB_ID, ref) or re.fullmatch(_PLAN_ID, ref)):
                    item.update(ref=ref)
                item.update(detail='已提交，请在项目内核对结果')
                if (op in _EXPORTS and item['ref'] and
                        verified_export(op, ref, row.get('result_revision'), row['time'])):
                    item.update(status='completed', detail='已核对成片文件，不代表全部素材来自 OCV')
        return item

    views = []
    for key, timestamp, rows, reused, outside in selections:
        items, seen, missing = [], set(), 0
        for row in rows:
            if row is None:
                missing += 1
                continue
            ref = linked_task(row)
            if ref:
                if ref in seen:
                    continue
                seen.add(ref)
            items.append({**resolve(row), 'time': row['time']})
        for ref in reused:
            if ref in seen:
                continue
            if ref in found:
                items.append({**found[ref], 'detail': '引用已有任务 · ' + found[ref]['detail']})
            else:
                missing += 1
        views.append(dict(id=key, time=timestamp, items=items, external=outside, missing=missing))
    return views
