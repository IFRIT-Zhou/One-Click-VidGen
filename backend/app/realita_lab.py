"""Developer-only, local SenseNova Realita RefA2V adapter. Never registered as an OCV provider."""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

from PIL import Image

from . import realita_media as media


ROOT = Path(__file__).resolve().parents[2]
TORCH_DLLS = ROOT / 'runtime/python/Lib/site-packages/torch/lib'
PROMPT = ("<Picture 1> A continuous close-up of this speaker talking directly to camera, "
          "natural lip articulation following the supplied voice, subtle expression, "
          "small head movements, consistent identity, steady camera, clean text-free image.")
NATIVE_MODELS = ('dit', 'text_encoder', 'condition_vae', 'video_vae', 'audio_vae')
ENGINE_TIMEOUT = 900
WSL_INTERVAL = 2.0


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise InterruptedError('本地数字人任务已取消。')


def _stage(message, cancelled, on_stage):
    _check_cancelled(cancelled)
    if on_stage is not None:
        on_stage(message)
        _check_cancelled(cancelled)


def _portrait(info: dict, folder: Path, tokenizer: Path) -> dict:
    """One Qwen picture block; each merged 2x2 group of 16px patches occupies one token."""
    from tokenizers import Tokenizer

    tok = Tokenizer.from_file(str(tokenizer))
    with Image.open(info['image']) as img:
        scale = min(1.0, math.sqrt(262144 / (img.width * img.height)))
        w, h = (max(1, round(side * scale / 32)) * 32 for side in img.size)
        rgb = folder / 'condition_0.rgb'
        with rgb.open('xb') as f:
            f.write(img.resize((w, h), Image.Resampling.LANCZOS).tobytes())
    start, pad, end = (tok.token_to_id(f'<|{name}|>') for name in ('vision_start', 'image_pad', 'vision_end'))
    if None in (start, pad, end):
        raise ValueError('分词器缺少图像标记。')
    prefix = tok.encode('<Picture 1>: ', add_special_tokens=False).ids
    suffix = tok.encode(PROMPT, add_special_tokens=False).ids
    cols, rows = w // 32, h // 32
    count = cols * rows
    if len(prefix) + count + 2 + len(suffix) > 4096:
        raise ValueError('参考图宽高比异常，请裁成常规人像。')
    offset = len(prefix) + 1
    positions = [[i] * 3 for i in range(offset)]
    positions.extend([offset, offset + y, offset + x] for y in range(rows) for x in range(cols))
    cursor = offset + max(rows, cols)
    positions.extend([cursor + i] * 3 for i in range(len(suffix) + 1))
    return dict(prompt=PROMPT, effective_prompt=PROMPT,
                visual_conditions=[dict(anchor='reference', kind='image', rgb=str(rgb), width=w, height=h)],
                tokens=prefix + [start] + [pad] * count + [end] + suffix,
                text_tags=[1] * len(prefix) + [0] * (count + 2) + [1] * len(suffix),
                qwen_positions=positions,
                vision_spans=[dict(condition_index=0, start=offset, grid_h=h // 16, grid_w=w // 16, rows=count)])


def _driving_pcm(info: dict, folder: Path, ffmpeg: Path) -> Path:
    """The native audio VAE consumes planar stereo at 32 kHz in blocks of 800 samples."""
    import numpy as np

    raw = media._run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file',
                      '-f', 'wav', '-i', info['audio'], '-t', str(info['frame_count'] / 24.0),
                      '-map', '0:a:0', '-ar', '32000', '-ac', '2',
                      '-f', 'f32le', 'pipe:1'], '无法生成数字人驱动音频。')
    size = ((info['frame_count'] * 40 + 23) // 24) * 800
    if not raw or len(raw) % 8 or len(raw) > size * 8:
        raise ValueError('驱动音频与帧数不一致。')
    pcm = np.zeros((2, size), dtype='<f4')
    pcm[:, :len(raw) // 8] = np.frombuffer(raw, dtype='<f4').reshape(-1, 2).T
    path = folder / 'source_audio.pcm.f32'
    with path.open('xb') as f:
        f.write(pcm.tobytes())
    return path


def build_request(info: dict, folder: Path, models: dict[str, Path], *, ffmpeg: Path, seed: int = 42) -> dict:
    """Build the h3_stream_daemon request without staging, linking or editing large shared weights."""
    folder = folder.resolve()
    w, h = info['width'], info['height']
    shapes = ((288, 512), (288, 384), (352, 352), (384, 288), (512, 288))
    width, height = min(shapes, key=lambda pair: abs(math.log(w * pair[1] / (h * pair[0]))))
    return dict(**_portrait(info, folder, models['tokenizer']),
                driving_audio=True, source_audio_pcm=str(_driving_pcm(info, folder, ffmpeg)),
                width=width, height=height, frames=info['frame_count'], fps=24,
                steps=4, seed=seed, schedule='euler', sampler='renoise', video_shift=5.0, audio_shift=3.0,
                math_mode='nvfp4', attention_backend='sage-int8', qwen_weight_loading='mmap',
                # 24 GiB SM89 budget. Avoid overlapping VAE and DiT peaks on a desktop.
                force_vae=True, video_vae_tile_size=16, async_vae=False, dit_weight_cache_mib=10240,
                dit_weight_cache_reserve_mib=6144, output_dir=str(folder),
                models={key: str(models[key].resolve()) for key in NATIVE_MODELS})


def inventory(root: Path, tela: Path, *, verify: bool, cancelled=None) -> tuple[dict, dict[str, Path]]:
    """Never pass a substituted weight to the runner, even when its file size matches."""
    manifest = json.loads(Path(__file__).with_name('realita_weights.json').read_text(encoding='utf8'))
    files, paths = {}, {}
    missing = 0
    for key, spec in manifest['components'].items():
        _check_cancelled(cancelled)
        rel = spec['path']
        path = root / rel
        if key in ('audio_vae', 'condition_vae') and not path.exists() and (tela / rel).is_file():
            path = tela / rel
        paths[key] = path.absolute()
        status = 'missing'
        if path.is_file():
            if path.stat().st_size != spec['bytes']:
                status = 'invalid_size'
            elif verify or key in ('tokenizer', 'config'):
                status = 'verified' if media._digest(path) == spec['sha256'] else 'invalid_hash'
            else:
                status = 'unverified'
        if status not in ('verified', 'unverified'):
            missing += spec['bytes']
        files[key] = dict(path=rel, source='tela' if path != root / rel else 'realita', status=status)
    return dict(repo=manifest['repo'], revision=manifest['revision'], components=files,
                weights_verified=all(f['status'] == 'verified' for f in files.values()),
                missing_bytes=missing), paths


def _native_metrics(metrics: dict) -> dict:
    # The engine report can contain paths, request data and arbitrary nested fields.
    # vram_mib.peak is a set of phase samples, not a continuous peak measurement.
    result = {}
    backend = metrics.get('nvfp4_backend')
    if backend in ('sm89_nvfp4_int8_tc', 'sm89_nvfp4_unpack_fp8_tc', 'sm80_nvfp4_unpack_bf16_tc',
                   'sm120_hw_nvfp4_tc'):
        result['nvfp4_backend'] = backend
    vram = metrics.get('vram_mib')
    values = {key: metrics.get(key) for key in (
        'wall_s', 'ttff_s', 'condition_encode_s', 'text_encode_s', 'prefill_s',
        'vae_decode_s', 'steady_chunk_fps', 'e2e_stream_fps', 'dit_resident_gib')}
    if isinstance(vram, dict):
        values['vram_peak_mib'] = vram.get('peak')
    for key, value in values.items():
        if type(value) in (int, float) and 0 <= value <= 1_000_000:
            result[key] = value
    return result


def _deliver(folder: Path, request: dict, info: dict, target: Path, *, ffmpeg: Path, ffprobe: Path) -> dict:
    report = folder / 'streaming_metrics.json'
    error = '没有收到完整的原声驱动结果，未交付。'
    if report.is_symlink() or not report.is_file() or report.stat().st_size > 4 * 1024**2:
        raise ValueError(error)
    metrics = json.loads(report.read_text(encoding='utf8'))
    if (not isinstance(metrics, dict) or metrics.get('status') != 'streaming_complete'
            or metrics.get('driving_audio') is not True or metrics.get('streaming_vae') is not True
            or any(metrics.get(k) != request[k] for k in ('width', 'height', 'frames'))):
        raise ValueError(error)
    result = media.finish(folder / 'video.rgb', info, target, width=request['width'], height=request['height'],
                          ffmpeg=ffmpeg, ffprobe=ffprobe, native_rgb=True)
    return dict(result, native=_native_metrics(metrics))


@contextmanager
def _trial_lock(work: Path):
    # Lock byte 0 across CLI processes. OS releases the lock on close, including crashes.
    with (work / 'realita_gpu.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError('已有本地数字人试验占用显卡，或无法取得试验锁。') from exc
        yield


def _wsl_running(*, timeout=10) -> bool:
    command = Path(os.environ['SystemRoot']) / 'System32' / 'wsl.exe'
    if not command.exists():
        return False
    running = subprocess.check_output([command, '--list', '--running', '--quiet'], timeout=timeout,
                                      stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    return bool(running.replace(b'\0', b'').strip())


def _check_node(node_lease=None, *, timeout=10):
    # The standalone CLI has no lease. On an explicitly coordinated desktop
    # the scheduler's phase lock must remain live for the entire GPU run.
    if node_lease is not None:
        node_lease.check(timeout=timeout)
    elif _wsl_running(timeout=timeout):
        raise ValueError('检测到 WSL 正在运行，无法保证与集群互斥。未启动生成，也不会停用现有服务。')


_STANDARD_FREE_MIB = 20000
_DESKTOP_RECOMMENDED_MIB = 14 * 1024


def _gpu_free(node_lease=None) -> int:
    # The desktop GPU lease does not coordinate with RayWorker. Never stop it for a lab job.
    if sys.platform != 'win32':
        raise ValueError('本轮只开放 Windows 独占显卡试验，不在集群节点直接启动。')
    system = Path(os.environ['SystemRoot']) / 'System32'
    _check_node(node_lease)
    free = subprocess.check_output([system / 'nvidia-smi.exe', '--query-gpu=memory.free',
                                    '--format=csv,noheader,nounits'], timeout=10).strip()
    if not free.isdigit():
        raise ValueError('无法确认单卡显存状态，未启动生成。')
    return int(free)


def _gpu_check(node_lease=None) -> int:
    free = _gpu_free(node_lease)
    if free < _STANDARD_FREE_MIB:
        raise ValueError('无法确认单卡显存空闲至少 20000 MiB，未启动生成。')
    return free


def _trial16_preflight() -> dict:
    """Desktop C fallback after the WSL check. Budget follows capacity, not current free memory."""
    try:
        raw = subprocess.check_output(
            [Path(os.environ['SystemRoot']) / 'System32/nvidia-smi.exe',
             '--query-gpu=memory.total,memory.free,utilization.gpu,compute_cap',
             '--format=csv,noheader,nounits'], stderr=subprocess.DEVNULL, timeout=5,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        row, = raw.strip().splitlines()
        total, free, usage, arch = (value.strip() for value in row.split(b','))
        major, minor = arch.split(b'.')
        if not all(value.isdigit() for value in (total, free, major, minor)):
            raise ValueError()
        total, free, major, minor = map(int, (total, free, major, minor))
        if not total or free > total:
            raise ValueError()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError('数字人：无法核实单卡显存或计算能力，请检查 NVIDIA 驱动。') from None
    if (major, minor) < (8, 9):
        raise ValueError('数字人需要支持 FP8 的显卡（计算能力至少 8.9）。')
    # A busy compute engine says nothing about how much memory can be allocated.
    # Keep this sample for diagnostics only, even if the driver reports N/A.
    report = dict(available=True, free_mib=free, exclusive=False,
                  low_vram=total < _STANDARD_FREE_MIB, trial16=15360 <= total <= 16384)
    if usage.isdigit() and len(usage) <= 3 and int(usage) <= 100:
        report['gpu_utilization_pct'] = int(usage)
    if free < _DESKTOP_RECOMMENDED_MIB:
        report['warning'] = (f'当前空闲 {free} MiB，建议至少预留 14 GiB（{_DESKTOP_RECOMMENDED_MIB} MiB）显存。'
                             '低于建议值可能生成失败，请先试轻量档 4 秒短片。')
    return report


def _gpu_preflight(*, c_trial=False) -> dict:
    """A read-only observation, never a lease or permission to start the engine."""
    try:
        free = _gpu_free() if c_trial else _gpu_check()
        if c_trial:
            if free < _STANDARD_FREE_MIB:
                return _trial16_preflight()
            return dict(available=True, free_mib=free, exclusive=False, low_vram=False, trial16=False)
        return dict(available=True, free_mib=free, exclusive=False)
    except ValueError as error:
        return dict(available=False, reason=str(error), exclusive=False)
    except (KeyError, OSError, subprocess.SubprocessError):
        return dict(available=False, reason='无法核实 WSL 或显存状态，暂不运行。', exclusive=False)

def _engine_env(folder: Path) -> dict[str, str]:
    # Scope the CUDA 12 + cuDNN 9 dependencies to this process only. No API tokens, proxies or
    # inherited engine overrides (e.g. an arbitrary external weights directory).
    system = Path(os.environ['SystemRoot'])
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'LOCALAPPDATA', 'USERPROFILE')
           if k in os.environ}
    env.update(TEMP=str(folder), TMP=str(folder), CUDA_VISIBLE_DEVICES='0', H3_INT8_WEIGHT_CACHE='0',
               PATH=os.pathsep.join(map(str, (TORCH_DLLS, system / 'System32', system))))
    return env


def _run_engine(engine: Path, req: Path, *, cancelled=None, node_lease=None) -> None:
    """Own one process until reaped. Never check free VRAM against our own active allocation."""
    folder = req.parent
    _check_cancelled(cancelled)
    # A pipe can fill while polling. Keep diagnostics in a private temporary file,
    # and expose only known categories, never the raw text.
    with tempfile.TemporaryFile(dir=folder) as errors:
        process = subprocess.Popen([engine.resolve(), req], cwd=folder, env=_engine_env(folder),
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
                                   creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        try:
            start = time.monotonic()
            deadline = start + ENGINE_TIMEOUT
            next_wsl = start + WSL_INTERVAL
            while True:
                _check_cancelled(cancelled)
                now = time.monotonic()
                if now >= deadline:
                    raise ValueError('本地数字人引擎运行超时，已停止。')
                if now >= next_wsl:
                    try:
                        _check_node(node_lease, timeout=min(3, deadline - now))
                    except (OSError, ValueError, subprocess.SubprocessError):
                        raise ValueError('无法保证 WSL 与本机显卡互斥，已停止本地数字人引擎。') from None
                    next_wsl = time.monotonic() + WSL_INTERVAL
                    continue
                try:
                    code = process.wait(timeout=min(.25, deadline - now, next_wsl - now))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            try:
                if process.poll() is None:
                    process.kill()
            finally:
                process.wait()
        _check_cancelled(cancelled)
        if code:
            errors.seek(max(0, errors.seek(0, os.SEEK_END) - 8192))
            tail = errors.read(8192).lower()
            if b'out of memory' in tail or b'cudaerrormemoryallocation' in tail:
                raise ValueError('本地数字人引擎内存或显存不足，未自动重试。')
            if code & 0xffffffff == 0xc0000135:
                raise ValueError('本地数字人引擎缺少运行库，请检查 CUDA 和 cuDNN。')
            raise ValueError('本地数字人引擎运行失败，未自动重试。')


def _trial(args, models: dict[str, Path], *, ffmpeg: Path, ffprobe: Path,
           cancelled=None, on_stage=None, gpu_lease=None, node_lease=None) -> dict:
    run = args.action == 'run'
    work = ROOT / 'runtime' / 'temp'
    work.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=work, prefix='realita_') as job:
        folder = Path(job)
        _stage('准备参考图与原声音频', cancelled, on_stage)
        info = media.prepare(args.image, args.audio, folder, ffmpeg=ffmpeg, ffprobe=ffprobe,
                             max_seconds=5 if run else 60)
        _stage('准备数字人驱动数据', cancelled, on_stage)
        request = build_request(info, folder, models, ffmpeg=ffmpeg)
        _check_cancelled(cancelled)
        if not run:
            return dict(stage='prepared_only', generated=False, duration=info['duration'],
                        target_frames=info['target_frames'], model_frames=info['frame_count'],
                        width=request['width'], height=request['height'], mode='RefA2V')
        req = folder / 'request.json'
        req.write_text(json.dumps(request), encoding='utf8')
        if not all(str(p).isascii() for p in (folder, *models.values())):
            raise ValueError('原生引擎尚未验证中文路径，测试目录和权重路径请使用 ASCII。')
        if shutil.disk_usage(folder).free < 2 * 1024**3:
            raise ValueError('数字人试验暂存空间不足 2 GiB。')
        _stage('等待本地显卡', cancelled, on_stage)
        with (gpu_lease() if gpu_lease is not None else nullcontext()), _trial_lock(work):
            _check_cancelled(cancelled)
            _gpu_check(node_lease)
            _stage('正在生成数字人画面', cancelled, on_stage)
            _run_engine(args.engine, req, cancelled=cancelled, node_lease=node_lease)
        _stage('合成原声并校验成片', cancelled, on_stage)
        result = _deliver(folder, request, info, args.output, ffmpeg=ffmpeg, ffprobe=ffprobe)
        return dict(stage='generated', generated=True, mode='RefA2V', **result)


class _UsageError(ValueError):
    """Keep CLI argument errors separate from resource and generation errors."""


def run_checked(args, *, cancelled=None, on_stage=None, gpu_lease=None, node_lease=None) -> dict:
    """Shared validation for CLI and trusted local callers. Paths are supplied by the host."""
    if args.action not in ('doctor', 'prepare', 'run'):
        raise _UsageError('不支持的数字人操作。')
    run = args.action == 'run'
    check_gpu = getattr(args, 'check_gpu', False)
    if check_gpu and args.action != 'doctor':
        raise _UsageError('--check-gpu 仅用于 doctor；run 会在处理前及启动时自动检查。')
    if args.action != 'doctor' and not (args.image and args.audio and args.confirm_rights is True):
        raise _UsageError('需要 --image、--audio 和授权确认 --confirm-rights。')
    if run and not (args.output and args.output.suffix.lower() == '.mp4' and args.exclusive_gpu is True):
        raise _UsageError('须指定新 MP4 文件 --output，并预先确认显卡独占 --exclusive-gpu。')
    _check_cancelled(cancelled)
    ffmpeg, ffprobe = (args.bin / (name + ('.exe' if os.name == 'nt' else ''))
                       for name in ('ffmpeg', 'ffprobe'))
    engine = bool(args.engine and args.engine.name == 'h3_stream_daemon.exe' and args.engine.is_file())
    if run and (not engine or args.output.exists() or args.output.is_symlink()):
        raise ValueError('请指定可信的 h3_stream_daemon.exe 和未使用的输出文件名。')
    if run:
        # Fail before reading private media or hashing weights. Recheck while holding the lease.
        _stage('检查本地显卡与集群互斥状态', cancelled, on_stage)
        _gpu_check(node_lease)
    _stage('校验数字人模型文件', cancelled, on_stage)
    report, models = inventory(args.models, args.tela, verify=run or getattr(args, 'verify', False),
                               cancelled=cancelled)
    _check_cancelled(cancelled)
    if args.action == 'doctor':
        result = dict(**report, engine_present=engine, media_tools=ffmpeg.is_file() and ffprobe.is_file(),
                      generated=False)
        if check_gpu:
            result['gpu'] = _gpu_preflight()
        return result
    if report['components']['tokenizer']['status'] != 'verified':
        raise ValueError('缺少匹配的分词器，请先执行 doctor。')
    if run and not report['weights_verified']:
        raise ValueError('Realita 权重不全或校验不符，请先执行 doctor --verify。')
    return _trial(args, models, ffmpeg=ffmpeg, ffprobe=ffprobe, cancelled=cancelled,
                  on_stage=on_stage, gpu_lease=gpu_lease, node_lease=node_lease)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Realita 本机原声数字人试验，不下载权重，不连接云端。')
    parser.add_argument('action', choices=('doctor', 'prepare', 'run'))
    parser.add_argument('--models', type=Path, default=ROOT / 'models/realita')
    parser.add_argument('--tela', type=Path, default=ROOT / 'models/tela')
    parser.add_argument('--bin', type=Path, default=ROOT / 'tools/ffmpeg/bin')
    parser.add_argument('--engine', type=Path)
    parser.add_argument('--verify', action='store_true')
    parser.add_argument('--check-gpu', action='store_true', help='doctor 同时只读检查 WSL 与显存；不启动引擎')
    parser.add_argument('--image', type=Path)
    parser.add_argument('--audio', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--confirm-rights', action='store_true')
    parser.add_argument('--exclusive-gpu', action='store_true')
    args = parser.parse_args(argv)
    try:
        result = run_checked(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except _UsageError as error:
        parser.error(str(error))
    except (OSError, ValueError, ImportError, subprocess.SubprocessError) as error:
        reason = str(error) if type(error) is ValueError else f'本地试验失败：{type(error).__name__}'
        print(json.dumps(dict(error=reason, generated=False), ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
