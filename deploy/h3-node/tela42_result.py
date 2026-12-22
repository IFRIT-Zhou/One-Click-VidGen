"""CPU-only validation for a finished Tela 4+2 attempt, before publication.

The caller owns the task directory and must wait for all writers to exit.
Check the *node* frame count, not the shorter narration used by the client.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
from fractions import Fraction
from pathlib import Path


MAX_BYTES = 250 * 1024 * 1024
_BRANDS = {'isom', 'iso2', 'iso4', 'iso5', 'iso6', 'mp41', 'mp42', 'avc1', 'dash', 'msnv'}
_MOV = ('-protocol_whitelist', 'file', '-f', 'mov', '-enable_drefs', '0', '-use_absolute_path', '0', '-i')
_FIELDS = ('format=duration,start_time:format_tags=major_brand:'
           'stream=codec_type,width,height,start_time,duration,avg_frame_rate,r_frame_rate,nb_frames:'
           'stream_disposition=attached_pic:stream_side_data=rotation:stream_tags=rotate')


def _binary(tool: str) -> Path:
    # Never look up programs in the job directory. Windows runs offline fixture tests.
    if os.name == 'nt':
        return Path(__file__).resolve().parents[2] / 'tools' / 'ffmpeg' / 'bin' / (tool + '.exe')
    return Path('/usr/bin') / tool


def _run(tool: str, *args: str, timeout: int) -> bytes:
    result = subprocess.run([str(_binary(tool)), '-v', 'error', *args],
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    # Some damaged files give decoder errors without a nonzero exit status.
    if result.returncode or result.stderr.strip():
        raise ValueError
    return result.stdout


def _identity(path: Path) -> tuple:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
        raise ValueError
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _metadata(info: dict, width: int, height: int, expected: int) -> bool:
    fmt, streams = info['format'], info['streams']
    video = [s for s in streams if s['codec_type'] == 'video']
    audio = [s for s in streams if s['codec_type'] == 'audio']
    if (fmt['tags']['major_brand'].lower().strip() not in _BRANDS
            or len(video) != 1 or len(audio) > 1 or len(streams) != 1 + len(audio)):
        raise ValueError
    v = video[0]
    if (v['width'] != width or v['height'] != height or v.get('disposition', {}).get('attached_pic')
            or float(v.get('tags', {}).get('rotate', 0)) != 0
            or any(float(side.get('rotation', 0)) != 0 for side in v.get('side_data_list', []))
            or Fraction(v['avg_frame_rate']) != 24 or Fraction(v['r_frame_rate']) != 24
            or int(v.get('nb_frames', expected)) != expected
            or not abs(float(v['duration']) - expected / 24) < .001):
        raise ValueError
    # The MP4 timescale rounds to milliseconds; AAC can end slightly between frames.
    for track in (fmt, *streams):
        if (float(track['start_time']) != 0
                or not abs(float(track['duration']) - expected / 24) <= 1 / 24 + .001):
            raise ValueError
    return bool(audio)


def validate_result(path: Path, spec: dict) -> dict:
    """Return safe result metadata only after full media decode; fail closed on any mismatch."""
    try:
        path = Path(path).absolute()
        if any(p.is_symlink() for p in path.parents):
            raise ValueError
        identity = _identity(path)
        width, height, fps, frames = (spec[k] for k in ('width', 'height', 'fps', 'num_frames'))
        if (any(type(n) is not int or n <= 0 for n in (width, height, fps, frames))
                or max(width, height) > 1664 or min(width, height) > 936 or fps != 24 or frames > 345):
            raise ValueError
        probe = _run('ffprobe', '-of', 'json', '-show_entries', _FIELDS, *_MOV, str(path), timeout=30)
        has_audio = _metadata(json.loads(probe), width, height, frames)
        progress = _run('ffmpeg', '-nostdin', '-xerror', '-progress', 'pipe:1',
                        '-hwaccel', 'none', '-threads', '4', *_MOV, str(path),
                        '-map', '0:v:0', '-map', '0:a:0?', '-fps_mode', 'passthrough',
                        '-f', 'null', '-', timeout=180)
        decoded = [int(line[6:]) for line in progress.splitlines() if line.startswith(b'frame=')]
        if not decoded or decoded[-1] != frames or not progress.rstrip().endswith(b'progress=end'):
            raise ValueError
        digest = hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda: f.read(1024 * 1024), b''):
                digest.update(block)
        if _identity(path) != identity:
            raise ValueError
        return dict(width=width, height=height, fps=fps, num_frames=frames, duration=frames / fps,
                    has_audio=has_audio, bytes=identity[-1], sha256=digest.hexdigest())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, subprocess.SubprocessError):
        raise ValueError('RESULT_VALIDATION_FAILED') from None
