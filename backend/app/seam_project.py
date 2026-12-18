"""Read actual edit points from an owned dynamic project's exported body."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess

from fastapi import HTTPException, Request

from . import video_studio as studio
from .image_layer_packs import owned_project
from .pipeline import ffprobe_binary


def _file(path: Path):
    # Reject links below the trusted workspace, including directory junctions.
    if path.resolve() != path or not path.is_file():
        raise FileNotFoundError
    info = path.stat()
    if info.st_nlink != 1 or not info.st_size:
        raise FileNotFoundError
    return info


def _probe(path: Path, *args):
    result = subprocess.run(
        [ffprobe_binary(), '-v', 'error', '-protocol_whitelist', 'file',
         '-format_whitelist', 'mov', '-select_streams', 'v:0', *args,
         '-of', 'json', str(path)],
        check=True, timeout=10, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return json.loads(result.stdout)


def _auto_cuts(body: Path, count: int, assembled_ns: int) -> list[float]:
    # video_export stream-copies independent H.264 clips. The first packet
    # after each complete clip is an IDR even when B-frames reorder its PTS.
    # Using clip durations or sentence starts would accumulate rounding drift.
    indices = []
    total = 0
    for i in range(1, min(count, 9)):
        clip = body.with_name(f'{i:04d}.mp4')
        if _file(clip).st_mtime_ns > assembled_ns:
            raise ValueError
        frames = int(_probe(clip, '-show_entries', 'stream=nb_frames')['streams'][0]['nb_frames'])
        total += frames
        if frames < 1 or total > 72000:
            raise ValueError
        indices.append(total)
    probe = _probe(body, '-read_intervals', f'%+#{total + 1}',
                   '-show_entries', 'packet=pts_time,flags:format=start_time')
    origin = float(probe['format']['start_time'])
    cuts = []
    for i in indices:
        packet = probe['packets'][i]
        t = round(float(packet['pts_time']) - origin, 6)
        if 'K' not in packet['flags'] or not math.isfinite(t) or t <= (cuts[-1] if cuts else 0):
            raise ValueError
        cuts.append(t)
    return cuts


def project_source(request: Request, project_id: str, auto: bool) -> tuple[Path, list[float], bool]:
    """Return the private body before bookends and subtitles, not a shared output by title."""
    try:
        with studio.LOCK:
            project = owned_project(request, project_id)
            metadata = project / 'record.json'
            saved = _file(metadata)
            # studio.read can recover and write jobs. This check is strictly read-only.
            record = json.loads(metadata.read_text(encoding='utf-8'))
            if (str(project) in studio.ACTIVE or record.get('id') != project_id
                    or record.get('status') != 'completed' or not record.get('export', {}).get('raw')):
                raise HTTPException(409, '项目未完成导出或导出已失效，请先完成导出。')
            body = project / 'export_work' / 'assembled.mp4'
            exported = _file(body)
            if exported.st_mtime_ns > saved.st_mtime_ns:
                raise HTTPException(409, '项目合成文件已变更，请确认导出已完成。')
            if not auto:
                return body, [], False
            shots = record.get('shots')
            if not isinstance(shots, list) or len(shots) < 2:
                raise HTTPException(422, '没有镜间切点。如要检查镜头内部，请用 cuts_s 指定正文秒数。')
    except (OSError, RuntimeError, ValueError, AttributeError):
        raise HTTPException(404, '找不到当前项目的合成正文，可上传已导出的视频片段检查。') from None
    try:
        cuts = _auto_cuts(body, len(shots), exported.st_mtime_ns)
        for path, before in ((metadata, saved), (body, exported)):
            after = _file(path)
            if before.st_ino != after.st_ino or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size:
                raise HTTPException(409, '检查期间项目有变动，请稍后重试。')
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        raise HTTPException(422, '无法确认实际切点，请用 cuts_s 指定正文中的切点秒数。') from None
    return body, cuts, len(shots) > 9
