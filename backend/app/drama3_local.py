"""Optional, separately installed audio.cpp Drama 3 adapter (local evaluation)."""
from pathlib import Path
import json
import os
import subprocess
import wave
import math
import shutil
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[2]


def paths():
    home = Path(os.environ.get('OCV_DRAMA3_HOME') or ROOT / 'runtime/drama3-eval')
    return home / 'engine/audiocpp_cli.exe', home / 'models/drama-3-backbone-8bit-experts-Q3_K_S.gguf'


def ready():
    exe, model = paths()
    return exe.is_file() and model.is_file() and model.stat().st_size == 20325204480


def engine_env():
    """Use the portable CUDA 12 libraries for audio.cpp only."""
    env = os.environ.copy()
    torch_lib = ROOT / 'runtime/python/Lib/site-packages/torch/lib'
    if os.name == 'nt' and torch_lib.is_dir() and not env.get('OCV_DRAMA3_HOME'):
        env['PATH'] = os.pathsep.join((str(torch_lib), env.get('PATH', '')))
    return env


def validate_reference_audio(voice: Path) -> float:
    """Validate the selected asset before planning or loading the model."""
    voice = Path(voice)
    if not voice.is_file():
        raise ValueError(f'Drama 3 所选参考音频不存在：{voice.name}；请重新上传并选择。')
    try:
        if voice.suffix.lower() == '.wav':
            with wave.open(str(voice), 'rb') as audio:
                duration = audio.getnframes() / audio.getframerate()
        else:
            local = ROOT / 'tools/ffmpeg/bin/ffprobe.exe'
            probe = str(local) if local.is_file() else (shutil.which('ffprobe') or 'ffprobe')
            result = subprocess.run([probe, '-v', 'error', '-show_entries', 'format=duration',
                                     '-of', 'json', str(voice)], capture_output=True,
                                    encoding='utf-8', errors='replace', timeout=20,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if result.returncode:
                raise ValueError('无法解析音频')
            duration = float(json.loads(result.stdout)['format']['duration'])
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError('无有效时长')
    except (OSError, ValueError, KeyError, wave.Error, EOFError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f'Drama 3 无法读取所选参考音频「{voice.name}」的时长；请检查文件是否损坏，重新上传有效的 WAV、MP3 或 FLAC。') from exc
    if not 3 <= duration <= 30:
        raise ValueError(f'Drama 3 当前选中的参考音频「{voice.name}」实际为 {duration:.3f} 秒；'
                         '本地试验模式允许 3–30 秒。请确认选中的是短版音频，而非旧音色；'
                         '重新上传并选择后，填写与该音频对应的文字稿。')
    return duration


@contextmanager
def generation_lock():
    """Do not allow separate OCV processes to load duplicate GPU models."""
    lock_path = ROOT / 'runtime/drama3-eval/generation.lock'
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as handle:
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('Drama 3 正在生成其他配音，请稍后重试。') from exc
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def synthesize(text: str, destination: Path, voice: Path, reference_text: str):
    from .drama3_segmentation import DRAMA3_MAX_TEXT_BYTES
    if not text.strip() or len(text.encode('utf-8')) > DRAMA3_MAX_TEXT_BYTES:
        raise ValueError('Drama 3 单次文本必须先安全分段（最多 300 UTF-8 字节）')
    if not ready():
        raise RuntimeError('Drama 3 本地组件未安装完整，请先完成独立部署；不会切换其他引擎。')
    if not voice.is_file():
        raise FileNotFoundError('Drama 3 参考音频不存在')
    if not reference_text.strip():
        raise ValueError('Drama 3 需要参考音频对应的文字稿')
    if len(reference_text.encode('utf-8')) > 1500:
        raise ValueError('参考音频文字稿过长，请使用 3–30 秒的短参考音频')
    validate_reference_audio(voice)
    exe, model = paths()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    command = [str(exe), '--task', 'tts', '--family', 'fish_drama3', '--backend', 'cuda',
               '--mode', 'streaming', '--model', str(model), '--text', text,
               '--voice-ref', str(voice), '--request-option', 'reference_text=' + reference_text,
               '--seed', '123', '--max-tokens', '800', '--threads', '6',
               '--session-option', 'moe_cpu_expert_layers=12',
               '--session-option', 'fish_drama3.context_length=2048',
               '--session-option', 'fish_drama3.codec_encoder_chunk_samples=65536',
               '--out', str(destination)]
    try:
        with generation_lock():
            result = subprocess.run(command, capture_output=True, encoding='utf-8', errors='replace', env=engine_env(),
                                    timeout=600, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode:
            raise RuntimeError('Drama 3 合成失败：' + result.stderr[-1200:])
        reports = [line.split('=', 1)[1] for line in result.stdout.splitlines()
                   if line.startswith('custom_schema_output=')]
        if not reports or json.loads(reports[-1]).get('data', {}).get('reached_limit', True):
            raise RuntimeError('Drama 3 输出达到长度上限或未返回完成报告，请缩短配音分段。')
        with wave.open(str(destination), 'rb') as audio:
            if audio.getnframes() <= 0:
                raise RuntimeError('Drama 3 返回空音频')
    except Exception:
        destination.unlink(missing_ok=True)
        raise
