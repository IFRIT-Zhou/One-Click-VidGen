"""CPU-only preparation and delivery for standalone cloud H3. No network or model access."""
from __future__ import annotations

import hashlib
import io
import json
import math
import shutil
import subprocess
import tempfile
import wave
from fractions import Fraction
from pathlib import Path

from PIL import Image, ImageOps

from .pipeline import ffmpeg_binary, ffprobe_binary


_RATE = 48000
_FPS = 24
_MAX_INPUT = 30 * 1024 * 1024
MAX_RAW_BYTES = 250 * 1024 * 1024  # Same cap as the cluster node, including resumed downloads.
_MAX_MUXED_BYTES = 300 * 1024 * 1024  # Only the local re-encode with original audio.
_AUDIO_FORMATS = 'wav,mp3,flac,ogg,aac,mov'
_MOV = ['-protocol_whitelist', 'file', '-f', 'mov', '-i']


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _run(command: list[str], error: str, timeout: int = 60) -> bytes:
    # Do not propagate stderr: diagnostics may contain paths and private metadata.
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), timeout=timeout)
    except FileNotFoundError:
        raise ValueError('请先检查 OCV 便携环境中的 FFmpeg 和 FFprobe。') from None
    except (OSError, subprocess.SubprocessError):
        raise ValueError(error) from None
    if done.returncode or done.stderr.strip():
        raise ValueError(error)
    return done.stdout


def _picture(data: bytes, target: Path) -> tuple[int, int]:
    if not data or len(data) > _MAX_INPUT:
        raise ValueError('参考图为空或超过 30 MiB。')
    try:
        with Image.open(io.BytesIO(data), formats=['JPEG', 'PNG', 'WEBP']) as src:
            if src.width * src.height > 16_000_000:
                raise ValueError('参考图超过 1600 万像素，请先缩小。')
            if getattr(src, 'is_animated', False):
                raise ValueError('请提供单张静态参考图。')
            pixels = ImageOps.exif_transpose(src).convert('RGB')
            pixels.info.clear()  # No GPS, EXIF, embedded thumbnails, text or color profiles.
            pixels.save(target, format='PNG')
    except (OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError('参考图需为完整的 JPEG、PNG 或 WebP，最多 1600 万像素。') from None
    if target.stat().st_size > 20 * 1024 * 1024:
        raise ValueError('参考图转成 PNG 后超过集群 20 MiB 上限，请先缩小。')
    return pixels.size


def _wav_frames(path: Path, *, mono=False) -> int:
    try:
        with wave.open(str(path), 'rb') as f:
            n = f.getnframes()
            ch = f.getnchannels()
            if (ch not in (1, 2) or (mono and ch != 1) or f.getframerate() != _RATE
                    or f.getsampwidth() != 2 or not 0 < n <= 14 * _RATE
                    or len(f.readframes(n)) != 2 * n * ch):
                raise ValueError
            return n
    except (ValueError, OSError, EOFError, wave.Error):
        raise ValueError('需要完整的单声道或立体声原音，最长 14 秒；超长请先分段。') from None


def _audio(data: bytes, folder: Path) -> int:
    if not data or len(data) > _MAX_INPUT:
        raise ValueError('参考音频为空或超过 30 MiB。')
    source, original, mono = (folder / name for name in ('source.bin', 'original.wav', 'audio.wav'))
    source.write_bytes(data)
    # Decode past the maximum to detect overruns. No silence, speed change or loudness processing.
    out = ['-map', '0:a:0', '-t', '14.1', '-map_metadata', '-1', '-ar', str(_RATE), '-c:a', 'pcm_s16le']
    _run([ffmpeg_binary(), '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file',
          '-format_whitelist', _AUDIO_FORMATS, '-i', str(source),
          *out, str(original), *out, '-ac', '1', str(mono)],
         '参考音频无法完整解码，请使用 WAV、MP3、M4A、AAC、FLAC 或 OGG。', 30)
    n = _wav_frames(original)
    if _wav_frames(mono, mono=True) != n or mono.stat().st_size > 2 * 1024 * 1024:
        raise ValueError('集群参考音频副本超过 2 MiB 或与原声采样数不一致。')
    return n


def prepare(folder: Path, image: bytes, audio: bytes | None, mode: str) -> dict:
    """Only image.png and (if present) audio.wav are for upload. Retain the master locally."""
    if mode not in ('image', 'rhythm', 'lip') or (audio is None) != (mode == 'image'):
        raise ValueError('普通图生视频不传音频；节奏参考和原声口型须明确选择并提供音频。')
    try:
        folder.mkdir(exist_ok=True, parents=True)
        with tempfile.TemporaryDirectory(dir=folder) as work:
            temp = Path(work)
            width, height = _picture(image, temp / 'image.png')
            samples = _audio(audio, temp) if audio is not None else 0
            result = dict(width=width, height=height, audio_samples=samples,
                          image_sha256=_hash(temp / 'image.png'))
            if samples:
                result.update(audio_sha256=_hash(temp / 'audio.wav'),
                              original_sha256=_hash(temp / 'original.wav'))
            for item in temp.iterdir():
                item.replace(folder / item.name)
            return result
    except OSError:
        raise ValueError('无法保存集群视频素材，请检查本机磁盘空间和目录权限。') from None


def _verify(path: Path, spec: dict, expected: int, *, original_samples: int = 0) -> dict:
    """Reject mismatched MP4s before publication; a header's frame count is not enough."""
    error = 'MP4 文件损坏、不可解码或媒体规格不匹配，未交付。'
    limit = _MAX_MUXED_BYTES if original_samples else MAX_RAW_BYTES
    try:
        if (not path.is_file() or path.is_symlink() or path.stat().st_size > limit
                or spec.get('fps') != _FPS or type(expected) is not int or not 0 < expected <= 345):
            raise ValueError
        probe = _run([ffprobe_binary(), '-v', 'error', '-of', 'json', '-show_streams', '-show_format',
                      *_MOV, str(path)], error)
        info = json.loads(probe)
        fmt, streams = info['format'], info['streams']
        brand = fmt['tags']['major_brand'].lower().strip()
        videos = [s for s in streams if s['codec_type'] == 'video']
        audio = [s for s in streams if s['codec_type'] == 'audio']
        if (brand not in ('isom', 'iso2', 'iso4', 'iso5', 'iso6', 'mp41', 'mp42', 'avc1', 'dash', 'msnv')
                or len(videos) != 1 or len(audio) > 1 or len(streams) != 1 + len(audio)):
            raise ValueError
        video = videos[0]
        if (video['width'] != spec['width'] or video['height'] != spec['height']
                or video.get('disposition', {}).get('attached_pic')
                or any(track.get('rotation') for track in video.get('side_data_list', []))
                or Fraction(video['avg_frame_rate']) != _FPS or Fraction(video['r_frame_rate']) != _FPS
                or int(video.get('nb_frames', expected)) != expected
                or not abs(float(video['duration']) - expected / _FPS) < .001
                or not abs(float(video.get('start_time', 0))) < .001):
            raise ValueError
        duration = float(fmt['duration'])
        if not 0 < duration <= 15 or (audio and not 0 < float(audio[0]['duration']) <= 15):
            raise ValueError
        voice = original_samples / _RATE
        if original_samples and (not audio or int(audio[0]['sample_rate']) != _RATE
                or not abs(float(audio[0]['duration']) - voice) <= .025
                or not abs(float(audio[0]['start_time'])) <= .001
                or not abs(float(video['duration']) - voice) <= 1 / _FPS + .001):
            raise ValueError
        progress = _run([ffmpeg_binary(), '-nostdin', '-v', 'error', '-xerror', '-progress', 'pipe:1',
                         *_MOV, str(path), '-map', '0:v:0', '-map', '0:a:0?', '-fps_mode', 'passthrough',
                         '-f', 'null', '-'], error, 180)
        frames = [int(x[6:]) for x in progress.splitlines() if x.startswith(b'frame=')]
        if not frames or frames[-1] != expected:
            raise ValueError
        return dict(duration=duration, width=video['width'], height=video['height'], fps=_FPS,
                    frames=expected, frame_count=expected, has_audio=bool(audio), brand=brand,
                    container='mp4', bytes=path.stat().st_size, sha256=_hash(path))
    except (ValueError, TypeError, KeyError, ArithmeticError, OSError, AttributeError):
        raise ValueError(error) from None


def validate_raw(path: Path, spec: dict) -> dict:
    """Can be used on a staged download before it becomes the resumable raw.mp4."""
    return _verify(path, spec, spec.get('num_frames'))


def finish(folder: Path, spec: dict, mode: str, audio_samples: int) -> dict:
    """Create clip.mp4 atomically. A retry always starts with raw.mp4, never an old mix."""
    if (mode not in ('image', 'rhythm', 'lip') or type(audio_samples) is not int
            or not 0 <= audio_samples <= 14 * _RATE or (mode == 'image') != (audio_samples == 0)):
        raise ValueError('音频采样数与镜头模式不匹配。')
    try:
        requested = float(spec.get('duration_seconds'))
        if not 0 < requested <= 14 or audio_samples > round(requested * _RATE):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ValueError('请求时长无效或比原声短，不会裁声。') from None
    raw, target = folder / 'raw.mp4', folder / 'clip.mp4'
    raw_info = validate_raw(raw, spec)
    lip = mode == 'lip'
    try:
        with tempfile.TemporaryDirectory(dir=folder) as work:
            staged = Path(work) / 'delivery.mp4'
            if lip:
                original = folder / 'original.wav'
                if original.is_symlink() or _wav_frames(original) != audio_samples:
                    raise ValueError('本机保留的原声与对应镜头不一致，未交付。')
                frames = math.ceil(audio_samples * _FPS / _RATE)
                if frames > spec['num_frames']:
                    raise ValueError('视频画面不足以覆盖原声，未交付。')
                _run([ffmpeg_binary(), '-nostdin', '-v', 'error', '-xerror', *_MOV, str(raw),
                      '-protocol_whitelist', 'file', '-f', 'wav', '-i', str(original),
                      '-map', '0:v:0', '-map', '1:a:0', '-map_metadata', '-1', '-map_chapters', '-1',
                      '-vf', f'trim=end_frame={frames},setpts=PTS-STARTPTS',
                      # Preserve the last frame's duration in the MP4 time table after trim.
                      '-r:v', str(_FPS), '-fps_mode:v', 'cfr',
                      '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '12', '-preset', 'veryfast',
                      '-threads', '4', '-c:a', 'aac', '-b:a', '192k', '-movflags', '+faststart',
                      str(staged)], '原声封装失败，可在本机重封，不会重新生成。', 300)
                result = _verify(staged, spec, frames, original_samples=audio_samples)
            else:
                shutil.copyfile(raw, staged)
                if _hash(staged) != raw_info['sha256']:
                    raise ValueError('视频副本校验失败，请重取结果。')
                result = raw_info
            voice_seconds = audio_samples / _RATE if lip else None
            end = min(result['frame_count'] / _FPS, voice_seconds or requested)
            result.update(file=str(target), mode=mode, lipsync=lip, requested_duration=requested,
                          voice_duration=voice_seconds,
                          audio_source='original' if lip else 'generated' if result['has_audio'] else 'none',
                          recommended_trim={'start': 0, 'end': round(end, 6)})
            staged.replace(target)
            return result
    except OSError:
        raise ValueError('保存结果失败，请检查本机磁盘空间和目录权限；不会重新生成。') from None
