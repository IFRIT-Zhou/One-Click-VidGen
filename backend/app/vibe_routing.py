"""Non-mutating editorial suggestions. The configured renderer is always the user's choice."""
from __future__ import annotations

import re

from fastapi import APIRouter, Request

from . import video_studio as studio
from .image_layer_packs import owned_project
from .vibe_preview import _read_json
from .visual_intent import compares_metrics, visual_intent

router = APIRouter(prefix='/api/video-studio')


def recommend_shot(shot, subtitles=()):
    def result(route, reason):
        return {'shot_id': shot.get('id', ''), 'route': route, 'reason': reason}
    design = shot.get('visual_design') if isinstance(shot.get('visual_design'), dict) else {}
    intent = str(shot.get('intent') or '')[:1500].strip()
    action = str(shot.get('action') or '')[:1500].strip()
    details = ' '.join((str(design.get('visible_evidence') or '')[:500],
                        str(shot.get('image_prompt') or '')[:4000])).strip()
    if (design.get('presenter_speaking') is True or shot.get('presenter_speaking') is True
            or re.search(r'对口型|lip[ -]?sync', intent, re.I)):
        return result('video', '本镜需要人物开口，对口型应交给视频模型。')
    choice = visual_intent(intent, action, details)
    if choice == 'evidence':
        return result('static', '本镜用原始切片或显微照片作证据，建议保持原图，让观众看清细节。')
    if choice == 'still' or (shot.get('manual_locked') and shot.get('kind') == 'static'):
        return result('static', '保留指定的静态画面，不为增加动态时长改变选镜。')
    if not (intent or action or details):
        narration = ' '.join(str(c.get('text', '') if isinstance(c, dict) else c)[:500] for c in subtitles)[:4000]
        if shot.get('kind') == 'video':
            return result('video', '保留已有动态方案，先补充具体画面。')
        if compares_metrics(narration):
            return result('vibe', '旁白涉及多项指标，可用 Vibe 对照图解；请先核实画面需求。')
        return result('static', '尚无画面信息，暂不建议改动，请先明确要看见什么。')

    if choice == 'mixed':
        return result('video', '优先用 OCV 动态视频拍动作底片，精确文字、数值或图解用 Vibe 叠层对齐。')
    if choice == 'diagram':
        return result('vibe', '原理、关系和精确数值优先用 Vibe 分步图解，核对数值、位置和出现顺序。')
    return result('video', '一般场景优先用 OCV 动态视频表现人物、环境或过程变化；有合适的实拍可复用。')

@router.get('/{identity}/vibe-recommendations')
def recommendations(identity: str, request: Request):
    project = owned_project(request, identity)
    with studio.LOCK:
        record = _read_json(project/'record.json', 32*1024**2)
    by_id = {s.get('slide_id'):s for s in record.get('scenes',[]) if isinstance(s,dict)}
    items = []
    for shot in record.get('shots',[]):
        cues = [by_id[s] for s in (shot.get('slide_ids') or []) if s in by_id] or shot.get('source_subtitles') or []
        items.append(recommend_shot(shot, cues))
    return {'items':items, 'source':'local_rules', 'may_charge':False}
