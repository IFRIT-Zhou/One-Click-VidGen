# SPDX-License-Identifier: AGPL-3.0-only
"""Inspect rendered cuts, independent of model, provider and project editing.

Use presentation timestamps rather than nominal fps. A text-only client can read
all measurements; the optional blend is a diagnostic, never a frame of the film.
"""
from __future__ import annotations

from bisect import bisect_left
from pathlib import Path
import re
import subprocess
import threading
from typing import Annotated
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import require_user
from .pipeline import WORKSPACE_DIR, ffmpeg_binary

router = APIRouter(prefix='/api/agent/tools/seams')
_ROOT = WORKSPACE_DIR / 'agent_work'
_SLOT = threading.BoundedSemaphore(1)
_MAX_FRAMES = 400
_STAMP = re.compile(rb'^\[Parsed_showinfo_\d+ @ [^\]]+\]\s+n:\s*(\d+)\s+pts:\s*(-?\d+)\s+.*?\bs:(\d+)x(\d+)\b', re.M)


class SeamRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    video_id: str | None = Field(default=None, max_length=150, pattern=r'^[a-zA-Z0-9_][a-zA-Z0-9._-]*\.[a-zA-Z0-9]+$',
                                 description='本人上传的视频 id，与 project_id 二选一，不接收路径。')
    project_id: str | None = Field(default=None, pattern='^[0-9a-f]{32}$',
                                   description='本人已导出的动态项目，检查正文，不含片头片尾。')
    cuts_s: list[Annotated[float, Field(gt=0, le=86400)]] | None = Field(
        default=None, min_length=1, max_length=8, description='视频内切点秒数，按升序填写。项目省略时取前 8 个导出切点。')
    transition_s: float = Field(default=0, ge=0, le=5, description='从各切点起的转场秒数；默认 0 表示硬切。')
    sheet: bool = Field(default=False, description='另存对照拼图；仅看文字结果可不传。')

    @model_validator(mode='after')
    def check_source(self):
        if bool(self.video_id) == bool(self.project_id):
            raise ValueError('video_id 和 project_id 请选择一个。')
        if self.video_id and not self.cuts_s:
            raise ValueError('请用 cuts_s 指定视频内的切点，例如 [2.5, 5]。')
        if self.cuts_s and self.cuts_s != sorted(set(self.cuts_s)):
            raise ValueError('切点请按时间升序排列，不能重复。')
        return self


def _upload(user: int, name: str) -> Path:
    from .editor import EDITOR_DIR, media_kind, upload_path
    if media_kind(Path(name)) != 'video':
        raise HTTPException(422, '请选择已上传的视频文件。')
    try:
        root = EDITOR_DIR.resolve() / f'user_{user}' / 'uploads'
        path = upload_path(user, name, create=False)
        if path != root / name or not path.is_file() or path.stat().st_nlink != 1:
            raise FileNotFoundError
        return path
    except (OSError, RuntimeError):
        raise HTTPException(404, '当前账号下找不到该视频。') from None


def _decode(source, at, length):
    import numpy as np

    # Lock demuxers/protocols, seek close to the cut, and bound decoded work.
    # Small thumbnails are sufficient for flash / hold hints, not text QA.
    args = [
        ffmpeg_binary(), '-nostdin', '-hide_banner', '-nostats', '-v', 'info', '-xerror',
        '-protocol_whitelist', 'file', '-format_whitelist', 'mov,avi,matroska',
        '-ss', f'{max(0., at - .5):.6f}', '-t', f'{length + 1.:.6f}',
        '-copyts', '-start_at_zero', '-threads', '2', '-i', str(source),
        '-map', '0:V:0', '-an', '-sn', '-dn', '-filter_threads', '1',
        '-vf', 'scale=256:256:force_original_aspect_ratio=decrease,format=rgb24,settb=AVTB,showinfo=checksum=0',
        '-fps_mode', 'passthrough', '-frames:v', str(_MAX_FRAMES), '-threads:v', '1',
        '-f', 'rawvideo', 'pipe:1',
    ]
    try:
        out = subprocess.run(args, capture_output=True, check=True, timeout=18)
    except (OSError, subprocess.SubprocessError):
        raise ValueError('视频解码失败或超时，请提供切点附近的 MP4 短片。') from None
    rows = _STAMP.findall(out.stderr)
    if not rows:
        raise ValueError('此处没有视频帧，请检查切点时间。')
    w, h = int(rows[0][2]), int(rows[0][3])
    pts = [int(row[1]) for row in rows]
    if (len(out.stdout) != w * h * 3 * len(rows) or not w or not h
            or any(int(row[0]) != i or row[2:] != rows[0][2:] for i, row in enumerate(rows))
            or any(a >= b for a, b in zip(pts, pts[1:]))):
        raise ValueError('无法逐帧核对时间戳，请将这一段转成普通 MP4 后重试。')
    return pts, np.frombuffer(out.stdout, dtype=np.uint8).reshape(len(rows), h, w, 3)


def _sheet_row(images, times, start, end):
    from PIL import Image, ImageDraw

    def tile(index, tag):
        return Image.fromarray(images[index]), f'{tag}  {times[index]/1e6:.4f}s'

    before = tile(start - 1, 'OUT')
    after = tile(start, 'IN')
    if end == start:
        cells = [before, (Image.blend(before[0], after[0], .5), 'OVERLAY  50%'), after]
    else:
        mid = bisect_left(times, (times[start] + times[end]) // 2)
        cells = [before, after, tile(mid, 'MID'), tile(end, 'END')]
    sheet = Image.new('RGB', (264 * len(cells), 284), (16, 23, 29))
    draw = ImageDraw.Draw(sheet)
    for j, (image, label) in enumerate(cells):
        x = j * 264
        sheet.paste(image, (x + (264 - image.width) // 2, (256 - image.height) // 2))
        draw.text((x + 12, 261), label, fill=(220, 235, 243))
    return sheet


def _edge_bands(times, images, start, end):
    """Local thumbnail measurements only. A steady letterbox is not a cut defect."""
    import numpy as np

    _, h, w, _ = images.shape
    if min(h, w) < 32:
        return []
    peak = images.max(axis=-1)
    # A dark field or fade is not a matte. Require both a lit interior and
    # a near-full-length black edge with an abrupt brighter boundary.
    interior = peak[:, h//4:3*h//4, w//4:3*w//4].mean(axis=(1, 2))
    bands = []
    for edge, pixels in (('top', peak), ('bottom', peak[:, ::-1]),
                         ('left', peak.transpose(0, 2, 1)), ('right', peak[:, :, ::-1].transpose(0, 2, 1))):
        size = pixels.shape[1]
        strip = pixels[:, :size//4 + 4]
        rows = (strip <= 18).mean(axis=2) >= .985
        depths = (~rows).argmax(axis=1)
        depths[(interior < 43) | (depths < 2) | (depths > size//4)] = 0
        for i in np.flatnonzero(depths):
            d = depths[i]
            if (strip[i, d+1:d+4] >= 38).mean() < .55:
                depths[i] = 0
        i = 0
        while i < len(depths):
            first = i
            i += 1
            if not depths[first]:
                continue
            while (i < len(depths) and abs(depths[i] - depths[first]) <= 1
                   and times[i] - times[i-1] <= 150000):
                i += 1
            last = i - 1
            if (last - first < 2 or times[last] - times[first] < 80000
                    or last < start - 2 or first > end + 1):
                continue
            phase = ('steady' if first < start and last >= end else 'out' if last < start
                     else 'in' if first >= end else 'transition')
            bands.append(dict(edge=edge, phase=phase, first_s=times[first]/1e6, last_s=times[last]/1e6,
                              frames=i-first, depth_pct=round(float(np.median(depths[first:i]))*100/size, 1)))
    return bands


def _measure(source, at, length, sheet):
    import numpy as np

    times, images = _decode(source, at, length)
    start = bisect_left(times, round(at * 1e6))
    end = bisect_left(times, round((at + length) * 1e6))
    if not start or start == len(times):
        raise ValueError('切点前后缺帧，请检查时间是否在视频内部。')
    if end == len(times):
        raise ValueError('未取到转场结束帧，请缩短转场范围或检查时长。')
    if length and end == start:
        raise ValueError('这个转场不足一帧，请按硬切检查。')
    # Include one adjacent frame on each side, and an extra neighbour for
    # distinguishing a one-frame black interruption from a fade.
    lo, hi = max(0, start - 2), min(len(times), end + 2)
    sample = images[lo:hi]
    brightness = sample.mean(axis=(1, 2, 3))
    dark = (sample.max(axis=-1) <= 20).mean(axis=(1, 2)) >= .96
    diffs = np.array([np.abs(a.astype(np.int16) - b).mean()
                      for a, b in zip(sample, sample[1:])])
    i = start - lo
    flags = []
    for j in range(i - 1, end - lo + 1):
        if dark[j]:
            isolated = j > 0 and j + 1 < len(sample) and min(brightness[j-1], brightness[j+1]) > 30
            flags.append((j, '疑似单帧闪黑' if isolated else '近黑帧'))
    if diffs[i-1] < .65:
        flags.append((i, '切点两帧近似相同'))
    warnings = [{'time_s': times[lo+j]/1e6, 'message': name} for j, name in flags]
    bands = _edge_bands(times, images, start, end)
    labels = {'top': '上沿', 'bottom': '下沿', 'left': '左侧', 'right': '右侧'}
    for band in bands:
        if band['phase'] != 'steady':
            warnings.append({'time_s': band['last_s'] if band['phase'] == 'out' else band['first_s'],
                             'message': f"疑似{labels[band['edge']]}连续黑边（约 {band['depth_pct']}%），请复看原片"})
    note = '；'.join(f"{item['time_s']:.4f}s {item['message']}" for item in warnings[:3])
    if len(warnings) > 3:
        note += f'（共 {len(warnings)} 处提示）'
    report = dict(cut_s=at, before_s=times[start-1]/1e6, after_s=times[start]/1e6,
                  delta=round(float(diffs[i-1]), 2), note=note or '未发现近黑帧或切点近重复',
                  warnings=warnings, edge_bands=bands)
    if length:
        report.update(end_s=times[end]/1e6, frames=end-start)
    return report, _sheet_row(images, times, start, end) if sheet else None


def _folder(user: int) -> Path:
    base = _ROOT.resolve() / str(user) / 'tools' / 'seams'
    if base.resolve() != base:
        raise HTTPException(404, '找不到此账号的接缝检查目录。')
    return base


def _save(user, rows):
    from PIL import Image
    folder = _folder(user)
    folder.mkdir(parents=True, exist_ok=True)
    board = Image.new('RGB', (max(r.width for r in rows), sum(r.height for r in rows)))
    for i, row in enumerate(rows):
        board.paste(row, (0, row.height * i))
    name = uuid.uuid4().hex + '.jpg'
    with (folder / name).open('xb') as stream:
        board.save(stream, format='JPEG', quality=92)
    return name


@router.post('/check')
def inspect_seams(data: SeamRequest, request: Request):
    user = int(require_user(request)['id'])
    if not _SLOT.acquire(blocking=False):
        raise HTTPException(429, '另一项接缝检查正在进行，请稍后再试。')
    try:
        cuts, more = data.cuts_s, False
        if data.video_id:
            source = _upload(user, data.video_id)
        else:
            from .seam_project import project_source
            source, automatic, more = project_source(request, data.project_id, cuts is None)
            cuts = cuts or automatic
        if not cuts:
            raise HTTPException(422, '没有可检查的跨镜切点。可指定正文中的 cuts_s。')
        snapshot = source.stat()
        seams, rows = [], []
        for cut in cuts:
            try:
                result, row = _measure(source, cut, data.transition_s, data.sheet)
            except ValueError as exc:
                result, row = dict(cut_s=cut, error=str(exc)), None
            if row is not None:
                rows.append(row)
                result['sheet_row'] = len(rows)
            seams.append(result)
        current = source.stat()
        if (snapshot.st_mtime_ns, snapshot.st_size, snapshot.st_ino) != (
                current.st_mtime_ns, current.st_size, current.st_ino):
            raise HTTPException(409, '检查期间视频已改变，请等导出完成后再查。')
        if all('error' in s for s in seams):
            raise HTTPException(422, '；'.join(f"{s['cut_s']}s：{s['error']}" for s in seams))
        report = dict(scope='upload' if data.video_id else 'project_body', more_cuts=more, seams=seams,
                      limits='delta 为切点前后缩略帧的平均通道差（0–255）。edge_bands 仅估计切点附近连续暗边占画幅百分比，'
                             'steady 表示跨切点持续，可能是有意留边。暗场或细边可能漏检，请复看原片，不要自动裁剪。'
                             '仅局部测量，不能判断内容、动作连贯或转场好坏。')
        if rows:
            report['sheet'] = _save(user, rows)
        return report
    except OSError as exc:
        raise HTTPException(422, '无法读取视频或保存检查拼图，请确认文件和磁盘权限。') from exc
    finally:
        _SLOT.release()


@router.get('/sheets/{name}')
def seam_sheet(name: str, request: Request):
    folder = _folder(int(require_user(request)['id']))
    path = folder / name
    if (not re.fullmatch('[0-9a-f]{32}[.]jpg', name) or path.resolve() != path
            or not path.is_file() or path.stat().st_nlink != 1):
        raise HTTPException(404, '拼图不存在，请重新检查。')
    return FileResponse(path, media_type='image/jpeg')
