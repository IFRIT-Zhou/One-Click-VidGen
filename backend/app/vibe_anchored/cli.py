"""Command-line use of the anchored renderer on an OCV agent kit folder (for AI assistants working locally).

Run from the OCV root with OCV's own Python:
    runtime/python/python.exe -m backend.app.vibe_anchored.cli analyze <kit>
    runtime/python/python.exe -m backend.app.vibe_anchored.cli cutout <kit> [--box name:x0,y0,x1,y1 ...]
    runtime/python/python.exe -m backend.app.vibe_anchored.cli plan <kit>
    runtime/python/python.exe -m backend.app.vibe_anchored.cli render <kit> [--camera-only] [--camera still|push|follow]

<kit> is the folder created by ocv_video_agent_kit (it contains kit.json and inputs/).
analyze  — local OCR / matting / shape detection, writes work/elements.json (no model calls).
cutout   — local RMBG (BiRefNet) matting, no fees: whole picture, or --box name:x0,y0,x1,y1 per element.
plan     — writes an editable work/plan.json: which element appears with which subtitle cue
           ("mentioned" = the narration talks about it; static_ids = elements that stay still).
render   — renders output/anchored.mp4 (silent, project resolution). Uses inputs/clean_background.png (or
           --background) when present; without one, elements on busy backgrounds stay static instead of leaving
           smears; --camera-only keeps the picture still and only moves the camera.
Nothing here calls a paid model or touches the OCV project.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import shutil
import sys


def _case(kit: Path) -> Path:
    spec = json.loads((kit / 'kit.json').read_text(encoding='utf-8'))
    core = Path(spec['files']['core_image'])
    if not core.is_file():
        core = kit / 'inputs' / core.name
    (kit / 'work').mkdir(exist_ok=True)
    cues = [{'cue': f'c{i + 1}', 'start': c['start'], 'end': c['end'], 'text': c.get('text', '')}
            for i, c in enumerate(spec.get('subtitles') or [])]
    if not cues:
        cues = [{'cue': 'c1', 'start': 0.0, 'end': spec['target']['duration'], 'text': ''}]
    shot = {'tag': spec['shot']['id'], 'duration': spec['target']['duration'], 'cues': cues,
            'source': str(core.relative_to(kit)) if core.is_relative_to(kit) else str(core),
            'audio': spec['files']['narration'], 'audio_start': 0.0}
    (kit / 'shot.json').write_text(json.dumps(shot, ensure_ascii=False, indent=1), encoding='utf-8')
    return kit


def cmd_analyze(kit: Path):
    from . import analyze
    rep = analyze.analyze(_case(kit))
    print(json.dumps({'elements': len(rep['elements']), 'file': str(kit / 'work' / 'elements.json')}, ensure_ascii=False))


def cmd_cutout(kit: Path, boxes=None):
    """Local RMBG (BiRefNet) matting, no model fees. Without --box: the whole picture -> inputs/subject_cutout.png.
    With --box name:x0,y0,x1,y1 (0-1, repeatable): each region is matted on its own crop (more precise) and written
    full-size as inputs/cutout_<name>.png (original RGB, transparent elsewhere) plus a tight crop cutout_<name>_crop.png."""
    from PIL import Image
    _case(kit)
    shot = json.loads((kit / 'shot.json').read_text(encoding='utf-8'))
    source = kit / shot['source']
    if not boxes:
        from .analyze import subject_mask
        alpha, _ = subject_mask(source, kit / 'work')
        with Image.open(source) as im:
            rgba = im.convert('RGBA')
        rgba.putalpha(Image.fromarray(alpha).convert('L'))
        out = kit / 'inputs' / 'subject_cutout.png'
        rgba.save(out)
        print(json.dumps({'cutout': str(out), 'hint': '整张图的主体（人物/物件）按轮廓抠出、背景透明；要单独抠某个元素请用 --box'},
                         ensure_ascii=False))
        return
    from ..vibe_rmbg import run_cutouts
    work = kit / 'work' / 'cutouts'
    work.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as im:
        full = im.convert('RGB')
    W, H = full.size
    crops, places = {}, {}
    for spec in boxes:
        name, _, coords = spec.partition(':')
        x0, y0, x1, y1 = [float(v) for v in coords.split(',')]
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', name) or not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            raise SystemExit(f'--box 格式应为 名字:左,上,右,下（0–1），收到 {spec}')
        pad = 0.03
        bx = (max(0, int((x0 - pad) * W)), max(0, int((y0 - pad) * H)), min(W, int((x1 + pad) * W)), min(H, int((y1 + pad) * H)))
        path = work / f'{name}_src.png'
        full.crop(bx).save(path)
        crops[name], places[name] = path, bx
    shutil.rmtree(work / 'out', ignore_errors=True)  # RMBG never overwrites; start each run clean
    result = run_cutouts(crops, work / 'out', trim_padding=None)
    written = {}
    for name, bx in places.items():
        with Image.open(result[name]) as cut:
            cut = cut.convert('RGBA')
            canvas = Image.new('RGBA', (W, H), (0, 0, 0, 0))
            canvas.paste(cut, (bx[0], bx[1]))
        out = kit / 'inputs' / f'cutout_{name}.png'
        canvas.save(out)
        tight = canvas.crop(canvas.getbbox() or (0, 0, 1, 1))
        tight.save(kit / 'inputs' / f'cutout_{name}_crop.png')
        written[name] = {'full_size': str(out), 'crop': str(kit / 'inputs' / f'cutout_{name}_crop.png'),
                         'bbox_px': list(canvas.getbbox() or [])}
    print(json.dumps({'cutouts': written, 'hint': '颜色取自原图，只有透明度来自抠图模型；可直接叠回原位置做动画'}, ensure_ascii=False))


def cmd_plan(kit: Path):
    from . import plan as planner
    _case(kit)
    elements = kit / 'work' / 'elements.json'
    if not elements.is_file():
        cmd_analyze(kit)
    rep = json.loads(elements.read_text(encoding='utf-8'))
    shot = json.loads((kit / 'shot.json').read_text(encoding='utf-8'))
    plan = dict(planner.default_plan(rep['elements'], shot['cues'], shot['duration']), source='cli', static_ids=[])
    (kit / 'work' / 'plan.json').write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps({'rows': len(plan['rows']), 'file': str(kit / 'work' / 'plan.json'),
                      'hint': '可编辑每行 cue / mentioned，或把不该动的元素 id 写进 static_ids，再 render'}, ensure_ascii=False))


def cmd_render(kit: Path, camera_only: bool, camera=None, background=None):
    from . import render as renderer
    _case(kit)
    plan_path = kit / 'work' / 'plan.json'
    if not plan_path.is_file():
        cmd_plan(kit)
    plan = json.loads(plan_path.read_text(encoding='utf-8'))
    plan = dict(plan, camera_only=camera_only, camera=camera or ('push' if camera_only else plan.get('camera', 'still')))
    plan_path = kit / 'work' / 'plan_render.json'
    plan_path.write_text(json.dumps(plan, ensure_ascii=False), encoding='utf-8')
    # Clean background: --background, else the kit's inputs/clean_background.png (from the image model), else none.
    target = kit / 'clean_bg.png'
    target.unlink(missing_ok=True)
    source = Path(background) if background else kit / 'inputs' / 'clean_background.png'
    if background and not source.is_file():
        raise SystemExit(f'找不到背景图：{source}')
    if source.is_file() and not camera_only:
        shutil.copyfile(source, target)
    labels = kit / 'work' / 'charts.json'
    report = renderer.render(kit, plan_path, labels if labels.is_file() else None, 'anchored')
    out = kit / 'output'
    out.mkdir(exist_ok=True)
    shutil.copyfile(kit / 'work' / 'anchored_silent.mp4', out / 'anchored.mp4')
    print(json.dumps({'output': str(out / 'anchored.mp4'), 'preview_with_narration': str(kit / 'work' / 'anchored_preview.mp4'),
                      'frames': report.get('frames'), 'layers': report.get('layers'),
                      'last_frame_matches_original': report.get('last_frame_max_diff') == 0,
                      'clean_background': target.is_file(), 'kept_static': report.get('dropped') or [],
                      'note': ('没有干净背景时，背景复杂处的元素保持静止（不做会留下抹痕的移除）；需要它们动起来，'
                               '请先用 ocv_video_agent_clean_background 提取干净背景' if not target.is_file() and report.get('dropped') else '')},
                     ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(prog='vibe_anchored.cli', description='OCV anchored animation on an agent kit folder')
    parser.add_argument('command', choices=['analyze', 'cutout', 'plan', 'render'])
    parser.add_argument('kit', type=Path)
    parser.add_argument('--camera-only', action='store_true')
    parser.add_argument('--box', action='append', default=[], help='cutout 用：名字:左,上,右,下（0–1），可重复')
    parser.add_argument('--background', default=None, help='干净背景图路径（默认使用制作包 inputs/clean_background.png）')
    parser.add_argument('--camera', choices=['still', 'push', 'follow'], default=None,
                        help='镜头：still 固定（默认，适合扁平海报）/ push 缓慢推近 / follow 跟随旁白看向讲到的内容')
    args = parser.parse_args(argv)
    kit = args.kit.resolve()
    if not (kit / 'kit.json').is_file():
        parser.error('找不到 kit.json：请先用 ocv_video_agent_kit 生成制作包')
    {'analyze': lambda: cmd_analyze(kit), 'cutout': lambda: cmd_cutout(kit, args.box), 'plan': lambda: cmd_plan(kit),
     'render': lambda: cmd_render(kit, args.camera_only, args.camera, args.background)}[args.command]()


if __name__ == '__main__':
    sys.exit(main())
