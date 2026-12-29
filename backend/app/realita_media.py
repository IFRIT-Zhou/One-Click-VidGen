"""Offline RefA2V media preparation and original-audio delivery. No model imports."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import wave
from dataclasses import asdict, dataclass
from fractions import Fraction
from pathlib import Path

from PIL import Image, ImageOps


_RATE = 48000
_FPS = 24
_C_MAX_SECONDS = 60
_LOCAL = ['-protocol_whitelist', 'file']
_MOV = [*_LOCAL, '-f', 'mov']
_AUDIO = [*_LOCAL, '-format_whitelist', 'wav,mp3,flac,ogg,aac,mov']


@dataclass(frozen=True)
class Canvas:
    id: str
    tier: str
    width: int
    height: int
    base_width: int
    base_height: int
    native_width: int = 0
    native_height: int = 0

    def __post_init__(self):
        if not self.native_width and not self.native_height:
            object.__setattr__(self, 'native_width', self.width)
            object.__setattr__(self, 'native_height', self.height)

    @property
    def content(self):
        """Even-sized visible rectangle inside the aligned latent canvas."""
        scale = min(self.native_width / self.width, self.native_height / self.height)
        return round(self.width * scale / 2) * 2, round(self.height * scale / 2) * 2

    @property
    def aspect(self) -> Fraction:
        return Fraction(self.width, self.height)

    @property
    def single_pass(self) -> bool:
        return self.id in SINGLE_CANVASES

    def public(self) -> dict:
        return dict(asdict(self), ratio=f'{self.aspect.numerator}:{self.aspect.denominator}')


# The C build needs *both* passes aligned to 32 px. Use exact ratios so the
# latent handoff never changes facial proportions. Never take raw engine sizes.
DEFAULT_CANVAS = Canvas('portrait_hd', '高清', 1056, 1408, 576, 768)
CANVASES = {size.id: size for size in (
    DEFAULT_CANVAS,
    Canvas('portrait_lite', '轻量', 768, 1024, 384, 512),
    Canvas('landscape_hd', '高清', 1536, 864, 1024, 576),
    Canvas('landscape_lite', '轻量', 1024, 576, 512, 288),
    Canvas('vertical_hd', '高清', 864, 1536, 576, 1024),
    Canvas('vertical_lite', '轻量', 576, 1024, 288, 512),
)}

# Explicit opt-in by preset ID, never infer the sampler from custom delivery dimensions.
SINGLE_CANVASES = {
    key: Canvas(key, '标准', w, h, w, h)
    for key, w, h in (
        ('portrait_single', 576, 768), ('landscape_single', 1024, 576),
        ('vertical_single', 576, 1024), ('square_single', 768, 768),
    )
}


def canvas(size_id: str) -> Canvas:
    if isinstance(size_id, str) and size_id in CANVASES:
        return CANVASES[size_id]
    if isinstance(size_id, str) and size_id in SINGLE_CANVASES:
        return SINGLE_CANVASES[size_id]
    match = isinstance(size_id, str) and re.fullmatch(r'custom_([1-9][0-9]{2,3})x([1-9][0-9]{2,3})', size_id)
    if not match:
        raise ValueError('数字人画幅或清晰度无效，请刷新后重新选择。')
    w, h = map(int, match.groups())
    if (not 256 <= min(w, h) or max(w, h) > 1920 or w % 2 or h % 2
            or w * h > 1920 * 1080 or max(w, h) > min(w, h) * 2):
        raise ValueError('数字人宽高需为 256–1920 的偶数，比例 1:2 到 2:1，总像素不超过 1920×1080。')
    for preset in CANVASES.values():
        if (w, h) == (preset.width, preset.height):
            return Canvas(size_id, '自定义', w, h, preset.base_width, preset.base_height)
    if (w, h) in ((1920, 1080), (1080, 1920)):
        # Use the tested widescreen recipe rather than rounding to a different aspect.
        preset = CANVASES['landscape_hd' if w > h else 'vertical_hd']
        return Canvas(size_id, '自定义', w, h, preset.base_width, preset.base_height,
                      preset.width, preset.height)
    # Preserve the tested C workload envelope. Both passes must have the same
    # aspect ratio and multiples of 32; the delivery crop removes alignment margins.
    scale = max(512 / min(w, h), min(1, 1536 / max(w, h), math.sqrt(1056 * 1408 / (w * h))))
    nw, nh = (max(512, round(d * scale / 64) * 64) for d in (w, h))
    if nw * nh > 1056 * 1408:
        if nw >= nh:
            nw -= 64
        else:
            nh -= 64
    return Canvas(size_id, '自定义', w, h, nw // 2, nh // 2, nw, nh)


def _run(args, error: str) -> bytes:
    # Do not log source names, embedded tags or FFmpeg diagnostics.
    try:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, timeout=300,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except FileNotFoundError:
        raise ValueError('请检查 FFmpeg 和 FFprobe 是否已安装。') from None
    except (OSError, subprocess.SubprocessError):
        raise ValueError(error) from None
    if result.returncode or result.stderr.strip():
        raise ValueError(error)
    return result.stdout


def _plan(samples: int) -> tuple[int, int]:
    # Exactly 2000 samples per frame. Pad the model's frame budget, never the original audio.
    target = (samples * _FPS + _RATE - 1) // _RATE
    return target, 5 + 17 * max(1, (target - 5 + 16) // 17)


def _plan_c(samples: int) -> tuple[int, int]:
    if not 0 < samples <= _C_MAX_SECONDS * _RATE:
        raise ValueError('原声不能为空或超过 60 秒，请先分段。')
    target, requested = _plan(samples)
    # One complete 32-latent window even for a short line of dialogue.
    return target, max(107, requested)


def _publish(staged: Path, target: Path) -> None:
    # Both operations fail atomically if another job just published this name.
    if os.name == 'nt':
        staged.rename(target)
    else:
        os.link(staged, target)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(data)
    return digest.hexdigest()


def prepare(image: Path, audio: Path, folder: Path, *, ffmpeg: Path, ffprobe: Path,
            max_seconds: int = 60) -> dict:
    """Prepare a fresh pair in a caller-owned job directory; never write to the originals."""
    return _prepare(image, audio, folder, ffmpeg, ffprobe, max_seconds)


def prepare_c(image: Path, audio: Path, work: Path, *, ffmpeg: Path, ffprobe: Path,
              size: Canvas = DEFAULT_CANVAS) -> dict:
    """Prepare a Tela C reference and a separate, padded conditioning copy."""
    return _prepare(image, audio, work, ffmpeg, ffprobe, _C_MAX_SECONDS, size=size)


def _portrait_c(src: Image.Image, png: Path, ffmpeg: Path, size: Canvas) -> None:
    # Opaque white prevents hidden RGB values leaking out of a transparent illustration.
    w, h = src.size
    a, b = size.aspect.numerator, size.aspect.denominator
    unit = min(w // a, h // b)
    if size.id.startswith('custom_') or not unit or (w != a * unit and h != b * unit):
        # Crop to the final field of view only once. Extend edge pixels into the
        # alignment margins, which will be removed before the delivery resize.
        src = src.convert('RGBA')
        flat = Image.new('RGB', (w, h), 'white')
        flat.paste(src, mask=src.getchannel('A'))
        cw, ch = size.content
        cropped = ImageOps.fit(flat, (cw, ch), method=Image.Resampling.LANCZOS)
        nw, nh = size.native_width, size.native_height
        x, y = (nw - cw) // 2, (nh - ch) // 2
        ref = Image.new('RGB', (nw, nh))
        ref.paste(cropped, (x, y))
        if x:
            ref.paste(cropped.crop((0, 0, 1, ch)).resize((x, ch)), (0, y))
            ref.paste(cropped.crop((cw - 1, 0, cw, ch)).resize((x, ch)), (nw - x, y))
        if y:
            ref.paste(ref.crop((0, y, nw, y + 1)).resize((nw, y)), (0, 0))
            ref.paste(ref.crop((0, nh - y - 1, nw, nh - y)).resize((nw, y)), (0, nh - y))
        ref.save(png)
        return
    x, y = (w - a * unit) // 2, (h - b * unit) // 2
    crop = src.crop((x, y, x + a * unit, y + b * unit)).convert('RGBA')
    rgb = Image.new('RGB', crop.size, 'white')
    rgb.paste(crop, mask=crop.getchannel('A'))
    clean = png.with_name('portrait.png')
    rgb.save(clean)
    # Keep the C benchmark's Lanczos scaler for all aspect ratios.
    _run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-n', *_LOCAL, '-i', clean,
          '-vf', f'scale={size.width}:{size.height}:flags=lanczos,setsar=1',
          '-map_metadata', '-1', '-frames:v', '1', png], '角色图缩放失败，请检查图片和 FFmpeg。')


def _condition(wav: Path, voice: Path, samples: int, frames: int) -> None:
    """Pad only voice.wav; master.wav is the sole delivery source."""
    with wave.open(str(wav), 'rb') as src, wave.open(str(voice), 'wb') as dst:
        dst.setparams((2, 2, _RATE, 0, 'NONE', ''))
        for i in range(0, samples, _RATE):
            count = min(samples - i, _RATE)
            data = src.readframes(count)
            if len(data) != count * 4:
                raise ValueError('原声母带不完整，请重新导入音频。')
            dst.writeframesraw(data)
        dst.writeframesraw(bytes(4 * (frames * (_RATE // _FPS) - samples)))


def _prepare(image: Path, audio: Path, folder: Path, ffmpeg: Path, ffprobe: Path,
             max_seconds: int, *, size: Canvas | None = None) -> dict:
    c_profile = size is not None
    if type(max_seconds) is not int or max_seconds < 1:
        raise ValueError('时长上限须为正整数秒。')
    folder = folder.absolute()
    names = ('ref.png', 'master.wav', 'voice.wav') if c_profile else ('image.png', 'audio.wav')
    picture, master = folder / names[0], folder / names[1]
    try:
        for source, mb in ((image, 30), (audio, 100)):
            if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= mb * 1024**2:
                raise ValueError('请提供本地单张图片（≤30 MiB）和原声音频（≤100 MiB）。')
        if any((folder / name).exists() or (folder / name).is_symlink() for name in names):
            raise ValueError('素材目录已有同名文件，请选用新目录。')
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            png, wav = Path(tmp) / picture.name, Path(tmp) / master.name
            with Image.open(image, formats=['PNG', 'JPEG', 'WEBP']) as src:
                if src.width * src.height > 16_000_000 or getattr(src, 'is_animated', False):
                    raise ValueError('角色参考图须为不超过 1600 万像素的单张静态图片。')
                upright = ImageOps.exif_transpose(src)
                if size is not None:
                    _portrait_c(upright, png, ffmpeg, size)
                    width, height = size.width, size.height
                else:
                    rgb = upright.convert('RGB')
                    rgb.info.clear()
                    rgb.save(png)
                    width, height = rgb.size
            error = '原声解码失败，请提供完整的 WAV、MP3、M4A、AAC、FLAC 或 OGG 音频。'
            channels = _run([ffprobe, '-v', 'error', *_AUDIO, '-select_streams', 'a',
                             '-show_entries', 'stream=channels', '-of', 'csv=p=0', audio.absolute()], error)
            if channels.strip() not in (b'1', b'2'):
                raise ValueError('请提供一条单声道或立体声音轨。')
            # Stop after one excess output sample rather than trusting a container's
            # advertised duration or time stamps. A longer input must fail, never trim.
            limit = (['-fflags', '+bitexact', '-af',
                      f'aresample={_RATE},atrim=end_sample={max_seconds * _RATE + 1},asetpts=N/SR/TB']
                     if c_profile else ['-t', f'{max_seconds}.1'])
            _run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', *_AUDIO, '-i', audio.absolute(),
                  '-map', '0:a:0', '-map_metadata', '-1', *limit,
                  '-ar', str(_RATE), '-ac', '2', '-c:a', 'pcm_s16le', wav], error)
            with wave.open(str(wav), 'rb') as f:
                samples = f.getnframes()
                if not 0 < samples <= max_seconds * _RATE:
                    raise ValueError(f'原声不能为空或超过 {max_seconds} 秒，请先分段。')
                if (f.getframerate(), f.getnchannels(), f.getsampwidth()) != (_RATE, 2, 2):
                    raise ValueError(error)
                f.setpos(samples - 1)
                if len(f.readframes(1)) != 4:
                    raise ValueError(error)
            target, requested = _plan_c(samples) if c_profile else _plan(samples)
            info = dict(image=str(picture), audio=str(master), width=width, height=height,
                        samples=samples, duration=samples / _RATE, audio_sha256=_digest(wav),
                        frame_count=requested, target_frames=target)
            if size is not None:
                voice = Path(tmp) / 'voice.wav'
                _condition(wav, voice, samples, requested)
                info.update(profile='c', size_id=size.id, voice=str(folder / voice.name),
                            native_width=size.native_width, native_height=size.native_height,
                            voice_sha256=_digest(voice), image_sha256=_digest(png))
            published = []
            try:
                for name in names:
                    _publish(Path(tmp) / name, folder / name)
                    published.append(folder / name)
            except OSError:
                for path in published:
                    path.unlink(missing_ok=True)
                raise
            return info
    except (OSError, wave.Error, EOFError, SyntaxError, Image.DecompressionBombError):
        raise ValueError('请检查角色图、音频是否完整及工作目录是否可写。') from None


def _verify(path: Path, ffprobe: Path, width: int, height: int, minimum: int, maximum: int,
            samples: int = 0, *, c_profile: bool = False) -> int:
    """Verify decoded PTS and frame counts, not just nominal fps or a container duration."""
    error = '视频损坏、尺寸不匹配或并非恒定 24 帧/秒，未交付。'
    try:
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 1024**3:
            raise ValueError
        entries = ('stream=codec_type,width,height,r_frame_rate,avg_frame_rate,time_base,duration,duration_ts,start_pts,'
                   'start_time,nb_frames,sample_rate,channels:stream_side_data=rotation:'
                   'frame=media_type,width,height,pts:frame_side_data=')
        # One H.264 video and at most one AAC track (~2 packets / video frame).
        # Put a hard bound on the frame report even for a malformed output.
        limit = ['-read_intervals', f'%+#{4 * maximum + 128}'] if c_profile else []
        probe = json.loads(_run([ffprobe, '-v', 'error', *_MOV, *limit, '-show_entries', entries,
                                 '-of', 'json', path.absolute()], error))
        video, = [s for s in probe['streams'] if s['codec_type'] == 'video']
        frames = [f for f in probe['frames'] if f['media_type'] == 'video']
        count = len(frames)
        tick = Fraction(video['time_base'])
        if (not minimum <= count <= maximum or int(video.get('nb_frames', count)) != count
                or (video['width'], video['height']) != (width, height)
                or any(d.get('rotation') for d in video.get('side_data_list', []))
                or Fraction(video['avg_frame_rate']) != _FPS or Fraction(video['r_frame_rate']) != _FPS
                or not abs(float(video['duration']) - count / _FPS) < .001
                or any((f['width'], f['height']) != (width, height) or f['pts'] * tick * _FPS != i
                       for i, f in enumerate(frames))):
            raise ValueError
        if samples:
            audio, = [s for s in probe['streams'] if s['codec_type'] == 'audio']
            if (len(probe['streams']) != 2 or audio['channels'] != 2 or int(audio['sample_rate']) != _RATE
                    or not abs(float(audio['start_time'])) < .001
                    or not abs(float(audio['duration']) - samples / _RATE) < .001
                    or (c_profile and (audio['start_pts'] != 0
                        or audio['duration_ts'] * Fraction(audio['time_base']) * _RATE != samples))
                    or not any(f['media_type'] == 'audio' for f in probe['frames'])):
                raise ValueError
        return count
    except (ValueError, KeyError, ArithmeticError, TypeError, OSError):
        raise ValueError(error) from None


def finish(source: Path, info: dict, target: Path, *, width: int, height: int,
           ffmpeg: Path, ffprobe: Path, native_rgb: bool = False) -> dict:
    """Keep only the requested real frames, with the prepared master as the sole audio track."""
    if target.exists() or target.is_symlink():
        raise ValueError('目标文件已存在，请换一个文件名，原文件不会被覆盖。')
    samples = info.get('samples')
    c_profile = info.get('profile') == 'c'
    native = (width, height)
    plan = _plan_c if c_profile else _plan
    if type(samples) is not int or samples < 1 or plan(samples) != (info.get('target_frames'), info.get('frame_count')):
        raise ValueError('原声采样数与帧数计划不一致。')
    frames = info['target_frames']
    filters = [f'trim=end_frame={frames}']
    if c_profile:
        size = canvas(info.get('size_id', DEFAULT_CANVAS.id))
        if (native_rgb or (width, height) != (size.width, size.height)
                or (info.get('width'), info.get('height')) != (width, height)):
            raise ValueError(f'数字人成片须为所选的 {size.width}×{size.height} MP4。')
        native = (size.native_width, size.native_height)
        if native != (info.get('native_width', width), info.get('native_height', height)):
            raise ValueError('数字人引擎画面尺寸与预检记录不匹配。')
        if native != (width, height):
            cw, ch = size.content
            filters += [f'crop={cw}:{ch}:{(native[0]-cw)//2}:{(native[1]-ch)//2}:exact=1',
                        f'scale={width}:{height}:flags=lanczos', 'setsar=1']
    try:
        master = Path(info['audio'])
        if master.is_symlink() or not master.is_file() or _digest(master) != info.get('audio_sha256'):
            raise ValueError('原声母带缺失或已更改，未交付。')
        if native_rgb:
            # Native RefA2V returns fixed-size tightly packed RGB24 frames, not an MP4.
            actual = info['frame_count']
            if (source.is_symlink() or not source.is_file()
                    or source.stat().st_size != width * height * 3 * actual):
                raise ValueError('数字人画面数据不完整，未交付。')
            video_input = [*_LOCAL, '-f', 'rawvideo', '-pixel_format', 'rgb24',
                           '-video_size', f'{width}x{height}', '-framerate', str(_FPS)]
        else:
            minimum = info['frame_count'] if c_profile else frames
            actual = _verify(source, ffprobe, *native, minimum, info['frame_count'], c_profile=c_profile)
            video_input = _MOV
        target = target.absolute()
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            staged = Path(tmp) / 'clip.mp4'
            _run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', *video_input, '-i', source.absolute(),
                  *_LOCAL, '-f', 'wav', '-i', master, '-map', '0:v:0', '-map', '1:a:0',
                  '-map_metadata', '-1', '-map_chapters', '-1', '-vf', ','.join(filters),
                  '-fps_mode:v', 'passthrough', '-c:v', 'libx264', '-crf', '12', '-preset', 'veryfast',
                  '-threads', '4', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '192k',
                  '-movie_timescale', str(_RATE), '-movflags', '+faststart', staged],
                 '原声封装失败，可保留原片重试。')
            _verify(staged, ffprobe, width, height, frames, frames, samples, c_profile=c_profile)
            _publish(staged, target)
        return dict(path=str(target), width=width, height=height, fps=_FPS, frame_count=frames,
                    source_frames=actual, duration=frames / _FPS, audio_duration=samples / _RATE,
                    audio_source='original')
    except (KeyError, OSError):
        raise ValueError('无法读取原声或保存结果，请检查目录权限和文件名。') from None
