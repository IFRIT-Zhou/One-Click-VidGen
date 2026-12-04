"""给 AI 用的「自检报告」：把画面变成 AI 看得到的东西，再做纯机械的测量。

OCV 只测量、不判断，不给修改建议：怎么修由 AI 自己决定。全程本地，不调用任何模型、不花钱、不改项目。
声音不做识别比对（本地高准确率识别硬件要求高，用户在配音界面人工试听更可靠）。

- POST /api/video-studio/{id}/self-check          开始自检（后台运行）；body 见 ReviewRequest。
- GET  /api/video-studio/{id}/self-check          查看状态与报告。
- GET  /api/video-studio/{id}/self-check/sheets/{name}  下载某镜的抽帧拼图（JPEG）。
输出：workspace/agent_work/<用户>/<项目>/_review/（每次覆盖上一次）。
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import threading
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from . import video_studio as studio
from .agent_shot_kit import WORK_ROOT, _check_frames, _probe, _run, _target_size
from .image_layer_packs import owned_project
from .pipeline import ffmpeg_binary, probe_media_duration

router = APIRouter(prefix='/api/video-studio')
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.Lock()
_SHEET = re.compile(r'^[0-9]{3}_[A-Za-z0-9_-]{1,120}\.jpg$')
_SPOKEN = re.compile(r'[\w一-鿿]')
HOLDING_SOURCES = {'vibe', 'agent'}  # motion graphics that end on a held still


class ReviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    shot_ids: list[str] | None = Field(default=None, max_length=500,
                                       description='只查这些镜头；不填则检查整个项目（含字幕与成片）')
    frames: int = Field(default=3, ge=1, le=12, description='每个动态镜头抽几帧拼图，默认 3（开头、中间、结尾）')
    check_export: bool = Field(default=True, description='整片检查时是否检查已导出的成片（黑屏）')


def _folder(user: int, identity: str) -> Path:
    return WORK_ROOT / str(int(user)) / identity / '_review'


def _state(folder: Path) -> dict:
    try:
        return json.loads((folder / 'state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'status': 'none'}


def _write(folder: Path, **state):
    tmp = folder / 'state.json.tmp'
    tmp.write_text(json.dumps({**state, 'updated_at': time.time()}, ensure_ascii=False), encoding='utf-8')
    tmp.replace(folder / 'state.json')


def _issue(level, code, message, at=None):
    row = {'level': level, 'code': code, 'message': message}
    if at is not None:
        row['at'] = round(float(at), 2)
    return row


def frame_times(duration: float, count: int) -> list[float]:
    """Evenly spaced, always including (near) the first and last frame when count >= 2."""
    if duration <= 0:
        return [0.0]
    head, tail = min(0.05, duration / 4), max(0.0, duration - 0.1)
    if count == 1 or tail <= head:
        return [round(duration / 2, 3)]
    return [round(head + (tail - head) * i / (count - 1), 3) for i in range(count)]


def contact_sheet(clip: Path, times: list[float], dest: Path, portrait: bool) -> bool:
    from PIL import Image, ImageDraw
    height = 400 if portrait else 270
    tiles = []
    work = dest.with_suffix('')
    work.mkdir(parents=True, exist_ok=True)
    try:
        for i, t in enumerate(times):
            frame = work / f'{i:02d}.png'
            done = _run([ffmpeg_binary(), '-v', 'error', '-y', '-ss', f'{t:.3f}', '-i', str(clip), '-frames:v', '1',
                         '-vf', f'scale=-2:{height}', str(frame)], 60)
            if done.returncode == 0 and frame.is_file():
                tiles.append((t, Image.open(frame).convert('RGB')))
        if not tiles:
            return False
        gap, label = 6, 22
        width = sum(img.width for _, img in tiles) + gap * (len(tiles) - 1)
        sheet = Image.new('RGB', (width, height + label), (20, 20, 20))
        draw = ImageDraw.Draw(sheet)
        x = 0
        for t, img in tiles:
            sheet.paste(img, (x, label))
            draw.text((x + 6, 4), f'{t:.2f}s', fill=(235, 235, 235))
            x += img.width + gap
        sheet.save(dest, 'JPEG', quality=82)
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _shot_report(project: Path, record: dict, index: int, narration: float, frames: int, sheets: Path) -> dict:
    from .final_narration import visual_playback_range
    shot = record['shots'][index]
    playback = visual_playback_range(record['shots'], index, narration)['duration']
    row = {'index': index + 1, 'id': shot.get('id'), 'kind': shot.get('kind'),
           'start': round(float(shot.get('start') or 0), 2), 'end': round(float(shot.get('end') or 0), 2),
           'playback_duration': round(playback, 2), 'sheet': None, 'issues': []}
    issues = row['issues']
    if shot.get('kind') != 'video':
        try:
            image = Path(studio._storyboard_image_path(project, shot))
        except Exception:  # noqa: BLE001
            image = None
        if not image or not image.is_file():
            issues.append(_issue('error', 'image_missing', '静态镜头还没有画面'))
        return row
    clip = project / str(shot.get('video') or '')
    if shot.get('video_status') != 'completed' or not shot.get('video') or not clip.is_file():
        issues.append(_issue('error', 'video_missing', '动态片段还没有完成'))
        return row
    try:
        info = _probe(clip)
    except HTTPException:
        issues.append(_issue('error', 'video_unreadable', '动态片段无法读取'))
        return row
    video = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), {})
    width, height = int(video.get('width') or 0), int(video.get('height') or 0)
    duration = float(info.get('format', {}).get('duration') or video.get('duration') or 0)
    source = str((shot.get('video_request') or {}).get('backend') or shot.get('video_backend') or '')
    row.update(width=width, height=height, clip_duration=round(duration, 2), source=source or 'unknown')
    want_w, want_h = _target_size(record)
    if width and height and abs(width / height - want_w / want_h) > 0.02:
        issues.append(_issue('error', 'ratio', f'画面 {width}×{height} 与项目 {want_w}×{want_h} 比例不一致'))
    elif height and height < want_h * 0.66:
        issues.append(_issue('warning', 'low_resolution', f'分辨率 {width}×{height} 偏低'))
    if duration > 0 and playback > duration * 1.15:
        issues.append(_issue('warning', 'slowed', f'片段 {duration:.2f} 秒，本镜要播 {playback:.2f} 秒，导出时会放慢到 {duration / playback:.0%} 速度'))
    if duration > 0:
        problems, warnings = _check_frames(clip, duration)
        if source in HOLDING_SOURCES:
            # Vibe / self-made motion graphics animate in, then hold the finished poster: a long still
            # tail is by design. Keep the measurement for the AI, but do not call it a fault.
            still = [t for t in problems + warnings if '静止' in t]
            problems = [t for t in problems if t not in still]
            warnings = [t for t in warnings if t not in still]
            issues += [_issue('info', 'still_hold', t + '（动效片段动画结束后停在完整画面，属正常；若整段都没有动画再处理）')
                       for t in still]
        issues += [_issue('error', 'picture', text) for text in problems]
        issues += [_issue('warning', 'picture', text) for text in warnings]
        name = f'{index + 1:03d}_{shot.get("id")}.jpg'
        if contact_sheet(clip, frame_times(duration, frames), sheets / name, want_h > want_w):
            row['sheet'] = name
    return row


def subtitle_issues(scenes: list[dict]) -> list[dict]:
    """Loose readability checks on the final subtitle timeline."""
    rows = []
    for i, scene in enumerate(scenes, 1):
        text = str(scene.get('text') or '')
        span = float(scene.get('end') or 0) - float(scene.get('start') or 0)
        spoken = len(_SPOKEN.findall(text))
        problems = []
        if span <= 0:
            problems.append('起止时间无效')
        elif spoken and span < 0.6:
            problems.append(f'只显示 {span:.2f} 秒，可能来不及看')
        elif spoken / max(span, 0.001) > 9:
            problems.append(f'每秒约 {spoken / span:.0f} 字，读起来偏快')
        if spoken > 40:
            problems.append(f'{spoken} 字，较长，可能折成多行')
        if problems:
            rows.append({'index': i, 'start': round(float(scene.get('start') or 0), 2), 'text': text[:60],
                         'level': 'warning', 'message': '；'.join(problems)})
    return rows


def _shot_at(record: dict, t: float):
    for i, shot in enumerate(record['shots']):
        if float(shot.get('start') or 0) <= t < (float(record['shots'][i + 1]['start']) if i + 1 < len(record['shots']) else 1e9):
            return i + 1
    return None


def _export_report(record: dict, narration: float) -> dict:
    export = record.get('export') or {}
    raw = Path(str(export.get('raw') or ''))
    if not export.get('raw') or not raw.is_file():
        return {'status': 'not_exported', 'issues': []}
    issues = []
    duration = probe_media_duration(raw)
    if abs(duration - narration) > max(1.0, narration * 0.01):
        issues.append(_issue('error', 'duration', f'成片 {duration:.2f} 秒，配音 {narration:.2f} 秒，不一致'))
    out = _run([ffmpeg_binary(), '-v', 'info', '-hide_banner', '-i', str(raw), '-vf', 'blackdetect=d=0.4:pix_th=0.08',
                '-an', '-f', 'null', '-'], 900)
    for a, b in re.findall(r'black_start:([\d.]+) black_end:([\d.]+)', out.stderr or ''):
        shot = _shot_at(record, float(a))
        issues.append({**_issue('warning', 'black', f'成片 {float(a):.2f}–{float(b):.2f} 秒黑屏', a),
                       'shot_index': shot})
    return {'status': 'checked', 'file': raw.name, 'duration': round(duration, 2),
            'subtitled_ready': Path(str(export.get('subtitles') or '')).is_file(), 'issues': issues}


def _worker(project: Path, folder: Path, data: ReviewRequest, key: str):
    started = time.time()
    try:
        with studio.LOCK:
            record = studio.read(project)
        shots = record.get('shots') or []
        wanted = set(data.shot_ids or [])
        unknown = sorted(wanted - {s.get('id') for s in shots})
        if unknown:
            raise ValueError('找不到这些镜头：' + '、'.join(unknown[:10]))
        indexes = [i for i, s in enumerate(shots) if not wanted or s.get('id') in wanted]
        audio = project / str(record.get('audio') or '')
        narration = probe_media_duration(audio) if record.get('audio') and audio.is_file() else float(shots[-1]['end'] if shots else 0)
        sheets = folder / 'sheets'
        shutil.rmtree(sheets, ignore_errors=True)
        sheets.mkdir(parents=True)
        rows = []
        for n, i in enumerate(indexes, 1):
            _write(folder, status='running', started_at=started, progress=f'检查第 {i + 1} 镜（{n}/{len(indexes)}）')
            rows.append(_shot_report(project, record, i, narration, data.frames, sheets))
        whole = not wanted
        if whole and data.check_export:
            _write(folder, status='running', started_at=started, progress='检查成片')
        report = {
            'scope': 'project' if whole else 'shots', 'frames': data.frames, 'revision': record.get('revision'),
            'ratio': (record.get('settings') or {}).get('ratio') or '16:9', 'narration_duration': round(narration, 2),
            'shots': rows,
            'subtitles': subtitle_issues(record.get('scenes') or []) if whole else [],
            'export': (_export_report(record, narration) if whole and data.check_export else {'status': 'skipped', 'issues': []}),
            'not_checked': '配音是否读错、语感是否别扭不在本报告内，请用户在配音界面试听。',
        }
        levels = [x['level'] for r in rows for x in r['issues']] + [x['level'] for x in report['export']['issues']]
        report['summary'] = {'shots_checked': len(rows), 'errors': levels.count('error'),
                             'warnings': levels.count('warning') + len(report['subtitles']),
                             'sheets': sum(1 for r in rows if r['sheet']), 'seconds': round(time.time() - started, 1)}
        (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
        _write(folder, status='completed', started_at=started)
    except Exception as exc:  # noqa: BLE001 - reported to the caller
        _write(folder, status='failed', started_at=started, error=str(exc)[:500])
    finally:
        with _ACTIVE_LOCK:
            _ACTIVE.discard(key)


@router.post('/{identity}/self-check')
def start_review(identity: str, data: ReviewRequest, request: Request):
    project = owned_project(request, identity)
    user = int(studio.require_user(request)['id'])
    folder = _folder(user, identity)
    key = str(folder)
    with _ACTIVE_LOCK:
        if key in _ACTIVE:
            return {**_state(folder), 'message': '上一次自检还在进行，请稍后查询结果'}
        _ACTIVE.add(key)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'report.json').unlink(missing_ok=True)
    _write(folder, status='running', started_at=time.time(), progress='准备中')
    threading.Thread(target=_worker, args=(project, folder, data, key), daemon=True).start()
    return {'status': 'running', 'message': '已开始自检（本地运行，不花钱）；用 ocv_video_self_check_status 查询结果'}


@router.get('/{identity}/self-check')
def review_status(identity: str, request: Request):
    owned_project(request, identity)
    folder = _folder(int(studio.require_user(request)['id']), identity)
    state = _state(folder)
    if state.get('status') == 'completed':
        try:
            state['report'] = json.loads((folder / 'report.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            state = {'status': 'failed', 'error': '报告文件丢失，请重新自检'}
    return state


@router.get('/{identity}/self-check/sheets/{name}')
def review_sheet(identity: str, name: str, request: Request):
    owned_project(request, identity)
    if not _SHEET.fullmatch(name):
        raise HTTPException(400, '拼图名称无效')
    file = _folder(int(studio.require_user(request)['id']), identity) / 'sheets' / name
    if not file.is_file():
        raise HTTPException(404, '拼图不存在，请重新自检')
    return FileResponse(file, media_type='image/jpeg')
