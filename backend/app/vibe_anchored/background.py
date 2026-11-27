"""Clean background through the project's own image route (OCV stable background recipe).

One paid image request per shot. Removal lists come from the local analysis and the
model director; retained subjects (organs, devices, illustrations) stay in the picture.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

NOTES = '保留原背景的底色、渐变、纹理、光效、粒子、网格与非文字装饰；保持原构图和色调，不重新设计背景。'


def build(case: Path):
    shot = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
    rep = json.loads((case / 'work' / 'elements.json').read_text(encoding='utf-8'))
    W, H = rep['canvas']
    charts = json.loads((case / 'work' / 'charts_lang.json').read_text(encoding='utf-8'))['labels']
    norm = lambda b: [round(b[0] / W, 4), round(b[1] / H, 4), round(b[2] / W, 4), round(b[3] / H, 4)]

    def inside(box, cb):
        area = max(1, (box[2] - box[0]) * (box[3] - box[1]))
        inter = max(0, min(box[2], cb[2]) - max(box[0], cb[0])) * max(0, min(box[3], cb[3]) - max(box[1], cb[1]))
        return inter / area > 0.7

    panels = [c['box'] for c in charts if c['kind'] == 'line']  # evidence panels stay untouched
    plan = json.loads((case / 'work' / 'plan_lang.json').read_text(encoding='utf-8'))
    static = set(plan.get('static_ids') or [])  # text that belongs to the picture stays in the picture
    labels = [SimpleNamespace(text=(e.get('text') or '').replace('\n', ''), box=norm(e['box']))
              for e in rep['elements'] if e['type'] in ('title', 'text', 'number') and len((e.get('text') or '').strip()) > 1
              and e['id'] not in static and not any(inside(e['box'], p) for p in panels)]
    retained = [{'name': '画面主体（非证据插画）', 'source_box': norm(e['box']), 'content_kind': 'illustration'}
                for e in rep['elements'] if e['type'] == 'subject' and not e.get('person')
                and not any(inside(e['box'], p) for p in panels)]
    removals = []
    for c in charts:
        if c['kind'] in ('radial', 'icons'):
            removals.append({'description': {'radial': '雷达图/饼图/环形图本体（网格、扇区、填充、顶点）',
                                             'icons': '一排表示比例的人形或图标'}[c['kind']], 'region': norm(c['box'])})
    for e in rep['elements']:
        if e['type'] == 'bar':
            removals.append({'description': '数据条/进度条（底槽与填充）', 'region': norm(e['box'])})
    subjects = []
    # people are layered separately: the stable recipe removes only registered independent subjects
    persons = [e for e in rep['elements'] if e['type'] == 'subject' and e.get('person')]
    # Only a complete figure can enter on its own. If any person of the group split badly
    # (e.g. only a face), the whole group stays in the background picture.
    def solid(e):
        x0, y0, x1, y1 = e['box']
        return e.get('area', 0) >= 0.025 * W * H and (y1 - y0) >= 0.3 * H
    if not all(solid(e) for e in persons):
        retained += [{'name': '人物（保留在底图）', 'source_box': norm(e['box']), 'content_kind': 'illustration'} for e in persons]
        persons = []
    for e in persons:
        subjects.append(SimpleNamespace(source='core', crop=norm(e['box']), treatment='cutout', embedded_text=[]))
    edit = None
    if removals:
        edit = {'prompt': '同时移除下列将由动画重建的图形，按周围原背景补全。', 'remove_regions': removals[:24],
                'preserve_details': []}
    design = SimpleNamespace(subjects=subjects, labels=labels, background_retained=retained, background_notes=NOTES)
    from ..vibe_layered import _background_recipe
    notes = {'subjects': [{'id': f'subject_{i}', 'role': 'person', 'name': '人物'} for i in range(len(subjects))], 'decorations': []}
    recipe = _background_recipe(design, notes, advanced_subject_separation=False, edit_request=edit)
    return shot, recipe


def extract(case: Path, user_id: int, image_config, image_route, cancel_check=None, on_submitted=None):
    shot, recipe = build(case)
    (case / 'bg_recipe.json').write_text(json.dumps(recipe, ensure_ascii=False, indent=1), encoding='utf-8')
    from ..vibe_materials import generate_asset
    ref = case / 'reference.png'
    if not ref.exists():
        Image.open(case / shot['source']).convert('RGB').save(ref)
    with Image.open(ref) as im:
        canvas = list(im.size)
    out = case / 'materials'
    out.mkdir(exist_ok=True)
    result = generate_asset(user_id, recipe['prompt'], [ref], out, 'clean_background', cancel_check,
                            background_canvas=canvas, image_config=image_config, image_route=image_route,
                            timeout=900, on_submitted=on_submitted)
    shutil.copyfile(result['path'], case / 'clean_bg.png')
    return {'image_task': result.get('studio_task_id'), 'route': image_route.get('label')}
