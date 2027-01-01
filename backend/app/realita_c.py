"""Isolated local Realita C-profile runner. No user-selected executables or cloud fallback."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from . import local_tela as tela, realita_lab as lab, realita_media as media
from . import realita_engine_diagnostics as diagnostics
from .realita_system_info import ResourceSamples

ROOT = lab.ROOT
BIN = ROOT / 'tools/ffmpeg/bin'
TOKENIZER = 'assets/qwen2-tokenizer'
# The portable engine's streaming grid is finite and its decoder retains
# RGB frames for an entire invocation. Bound a single pass, not the user's job.
PART_FRAMES = 60 * 24
CONTINUOUS_MAX_MS = media.C_MAX_RENDER_FRAMES * 1000 // 24
LONG_MAX_MS = media.C_LONG_SECONDS * 1000
PART_IDLE_SECONDS = 1800
MAX_RENDER_SECONDS = 24 * 3600  # also the maximum accepted by realita_node.lease
MODEL = 'diffusion_models/minimax_h3_sensenova_realita_v1_pruned_int8_convrot.safetensors'
CHECKPOINT = (20970387212, '98abf2489c2b8ec98592bf93378e885cdb255dfdb3d2b7dea45e70bdcb5bb8f7')
# Each entry pins a complete pair. Never mix builds or reuse the ordinary Tela bin.
BUILD = {
    'tela.exe': (45538304, '35c7edff433968dd8dc2c9944a353e5fd6709468f62bb4e180ecf0318e8b2de9'),
    'tela.dll': (44467200, 'bc5ac8e8be32f2c762fe9267b8c45f04a864e6b3ec870c3ed1ffc1455ef3d632'),
}
DUAL_BUILD = {
    'tela.exe': (90281984, 'c95c9dc2d86bfccb52c66f99f3fc9a9fee51a89891d2d28abf9214d2211750db'),
    'tela.dll': (89208320, 'e0eb77b41923fe5a0de75b07beece32dc07061b2a05460dac90f7fbb68b42117'),
}
LONG_BUILD = {
    'tela.exe': (90282496, '3310fd2f140ac421d603f59289fcd965006b75bc0cfdcc5dc802807646c48042'),
    'tela.dll': (89208832, '6c224c0a35ad327909f2a8991832db457d6d335adb506a76fea6c14be23c74da'),
}
ENGINE_PAIRS = {diagnostics.ENGINE_BUILD: BUILD, diagnostics.DUAL_ENGINE_BUILD: DUAL_BUILD,
                diagnostics.LONG_ENGINE_BUILD: LONG_BUILD}
DEFAULT_SEED = 42
MAX_SEED = 4294967295
_PERFORMANCE = (
    'Fixed camera and constant subject scale throughout. No zoom in or out, no camera movement, '
    'no cuts, no transitions or reframing. The same person faces the camera, with precise, '
    'natural lip movements matching the original audio, expressive eyes, soft blinks and subtle '
    'head movements. Preserve the identity, hairstyle, clothing and background. '
    'Keep the mouth unobstructed. No subtitles or text.'
)
PROMPT_PRESETS = {
    'follow': ('A single continuous shot. Match the reference image framing and camera distance exactly. '
               'Keep the same parts of the person visible from start to finish. ' + _PERFORMANCE),
    'close': 'A single continuous close-up. Keep the face and shoulders in frame. ' + _PERFORMANCE,
    'half': 'A single continuous medium shot. Keep the person visible from head to waist. ' + _PERFORMANCE,
    'wide': ('A single continuous full-body shot. Keep the entire person visible from head to toe '
             'with space above the head and below the feet. ' + _PERFORMANCE),
}
DEFAULT_PROMPT = '<Picture 1> ' + PROMPT_PRESETS['follow']


def compose_prompt(system_prompt: str, prompt: str) -> str:
    """The single uploaded reference owns the H3 marker, even for pasted H3 prompts."""
    parts = []
    for text in (system_prompt, prompt):
        if not isinstance(text, str) or '\x00' in text:
            raise ValueError('请检查数字人提示词。')
        cleaned = re.sub(r'<\s*Picture\s+1\s*>', ' ', text, flags=re.IGNORECASE).strip()
        if cleaned:
            parts.append(cleaned)
    if not parts:
        raise ValueError('请填写系统提示词或动作描述。')
    return '<Picture 1> ' + ' '.join(parts)


def _checked_seed(seed: int) -> int:
    # Tela interprets zero as random. The studio resolves randomness once per job.
    if type(seed) is not int or not 1 <= seed <= MAX_SEED:
        raise ValueError(f'数字人 Seed 必须是 1 到 {MAX_SEED} 之间的整数。')
    return seed


def components() -> tuple[Path, Path]:
    # Keep the installed package self-contained. This development checkout also
    # has the verified build and a 20 GiB checkpoint; reuse, never overwrite.
    engine_dir = ROOT / 'runtime/realita/bin'
    weight = ROOT / 'models/realita' / MODEL
    if not engine_dir.exists():
        engine_dir = ROOT / 'runtime/dev/tela-long-20261224/lab/longstream/bin'
    if not weight.exists():
        weight = ROOT / 'runtime/dev/realita-comfy-20261224/weights' / MODEL
    return engine_dir / 'tela.exe', weight


def _match(path, spec, verify, cancelled):
    if not path.is_file() or path.is_symlink() or path.stat().st_size != spec[0]:
        return False
    if not verify:
        return True
    with path.open('rb') as f:
        digest = hashlib.sha256()
        while block := f.read(8 * 1024**2):
            lab._check_cancelled(cancelled)
            digest.update(block)
        return digest.hexdigest() == spec[1]


def _engine_build(engine, verify, cancelled=None):
    if (engine.name != 'tela.exe' or engine.parent.resolve() != engine.parent
            or {p.name.lower() for p in engine.parent.glob('*.dll')} != {'tela.dll'}):
        return ''
    for label, pair in ENGINE_PAIRS.items():
        if (label == diagnostics.LONG_ENGINE_BUILD) != (engine == long_engine()):
            continue
        if all(_match(engine.with_name(name), spec, verify, cancelled) for name, spec in pair.items()):
            return label
    return ''


def long_engine() -> Path:
    # Side by side: no change to short jobs, auto-split, single pass or regular Tela.
    return ROOT / 'runtime/realita/long-1231/bin/tela.exe'


@lru_cache(maxsize=2)
def _verified_addon(engine, fingerprint):
    # Cache for status polling only. Rendering always rehashes the selected pair.
    return _engine_build(engine, True) == diagnostics.LONG_ENGINE_BUILD


def continuous_limit_ms(*, single_pass=False):
    # Four-step single pass doesn't enter the high-resolution StreamPlan.
    if single_pass:
        return LONG_MAX_MS
    engine = long_engine()
    try:
        stats = [p.stat() for p in (engine.parent, engine, engine.with_suffix('.dll'))]
        fingerprint = tuple((s.st_ino, s.st_size, s.st_mtime_ns) for s in stats)
        if _verified_addon(engine, fingerprint):
            return LONG_MAX_MS
    except OSError:
        pass
    return CONTINUOUS_MAX_MS


def readiness(*, verify=False, cancelled=None):
    engine, weight = components()
    if not engine.is_file():
        return '未安装数字人专用 Tela C 引擎。请检查 runtime/realita/bin，不能用普通对口型引擎替代。'
    if not _engine_build(engine, verify, cancelled):
        return '数字人专用引擎与已验证的 C 组版本不符，请检查程序和动态库。'
    if not all((BIN / name).is_file() for name in ('ffmpeg.exe', 'ffprobe.exe')):
        return '请检查 FFmpeg 和 FFprobe 是否已安装。'
    if not _match(weight, CHECKPOINT, verify, cancelled):
        return '未找到匹配的 Realita INT8 主模型，请检查 models/realita/diffusion_models。'
    stock = json.loads(Path(__file__).with_name('tela_sources.json').read_text(encoding='utf8'))['runtime']
    for rel, spec in stock.items():
        if rel.startswith('assets/') or rel in ('bin/cudart64_13.dll', 'bin/cublasLt64_13.dll'):
            if not _match(ROOT / 'runtime/tela' / rel, spec, verify, cancelled):
                if rel.startswith(TOKENIZER + '/'):
                    return diagnostics.error_label('tokenizer') + '。'
                return '本地 Tela 运行库或资源不完整，请先检查本地 Tela 组件。'
    shared = json.loads(Path(__file__).with_name('model_sources.json').read_text(encoding='utf8'))
    for rel, size in tela.WEIGHTS.items():
        if rel == tela.CHECKPOINT:  # Realita replaces only the DiT.
            continue
        path = ROOT / 'models/tela' / rel
        if not _match(path, (size, shared[path.name]['sha256']), verify, cancelled):
            return '本地 Tela 模型缺失或校验不符：' + path.name
    return ''


def command(engine: Path, weight: Path, frames: int, *, size: media.Canvas = media.DEFAULT_CANVAS,
            low_vram: bool = False, seed: int = DEFAULT_SEED):
    """Dedicated long-form recipe; do not change the short-shot limits or profiles."""
    limit = media.C_LONG_RENDER_FRAMES if size.single_pass or engine == long_engine() else media.C_MAX_RENDER_FRAMES
    if type(frames) is not int or not 107 <= frames <= limit or (frames - 5) % 17:
        raise ValueError('数字人帧数计划不正确。')
    models = ROOT / 'models/tela'
    target = f'{size.native_width}x{size.native_height}'
    # The 1226 C binary supports regular windowed sampling, not the later
    # experimental native_full renderer. Both paths condition on the original audio.
    single = size.single_pass
    knots = ('1,0.9375,0.83333333,0.625,0' if single else
             '1.00000000,0.98060413,0.95238095,0.90056285,0.80000000,0.47368421,0.00000000')
    budget = '10gb' if single else ('12gb' if low_vram else '16gb')
    return [
        str(engine), 'render', '--checkpoint', str(weight), '--text-encoder', str(models / tela.ENCODER),
        # The portable Realita executable cannot discover its sibling Tela assets.
        '--tokenizer', str(ROOT / 'runtime/tela' / TOKENIZER),
        '--quant', 'dit=int8', '--quant', 'text=int8', '--quant', 'vae-video-enc=fp16',
        '--lora', f'{models / tela.LORA}:0.65:fold', '--sampler', 'euler',
        '--knots', knots, '--shift', '5/3' if single else '12/3',
        '--cfg', '1', '--spark', 'on', '--spark-topk', '0.2', '--spark-warmup', '0.12',
        '--ref', f'ref.png:{target}', '--audio', 'voice.wav', '--size', f'{size.base_width}x{size.base_height}',
        '--frames', str(frames), '--seed', str(_checked_seed(seed)),
        *([] if single else ['--latent-upscaler', f'{Path(tela.UPSCALER).name}:4+2:size={target}']),
        '--crf', '19', '--preview', 'off',
        '--prompt', '@prompt.txt', '-o', 'raw.mp4', '--window-frames', '107', '--window-overlap', '22',
        '--window-blend', 'average', '--vram-budget', budget,
    ]


def _env(engine: Path, work: Path, *, single_pass=False):
    env = lab._engine_env(work)
    system = Path(os.environ['SystemRoot'])
    env.update(PATH=os.pathsep.join(map(str, (engine.parent, ROOT / 'runtime/tela/bin', BIN,
                                              system / 'System32', system))),
               TELA_MODELS=str(ROOT / 'models/tela'), TELA_CACHE=str(work / 'cache'), COMFYUI_MODELS='off',
               HF_HUB_OFFLINE='1', TRANSFORMERS_OFFLINE='1')
    if not single_pass:
        env.update(OCV_H3_LAB_STREAM='fp8', OCV_H3_LAB_PREFETCH='1')
    return env


def _audit(log: str, frames: int, *, size: media.Canvas = media.DEFAULT_CANVAS):
    """Verify the actual handoff and ledger, not just a successful process exit."""
    chunks = (frames - 5) // 17 + 1
    latents = (chunks - 1) * 5 + 2
    ticks = round(frames * 40 / 24)
    windows = 1 + (latents - 32 + 24) // 25
    steps = re.findall(r'^window_step phase=joint step=(\d+)/4 windows=(\d+)\b', log, re.M)
    expected_steps = [(str(i), str(windows)) for i in range(1, 5)] if windows > 1 else []
    if size.single_pass:
        if not (
            'schedule source=explicit --knots steps=4 shift=5/3 ' in log
            and not re.search(r'\b(?:action=(?:skip|forecast)|phase=seq)\b', log)
            and not any(k in log for k in ('latent_upscaler src=', 'native_handoff ', 'native_chunk ',
                                          'native_stream ', 'native_full ', 'native_stage2 '))
            and steps == expected_steps and log.count('window_step phase=') == len(expected_steps)
            and log.count('audio_refs count=1 mode=forced ') == 1
            and 'out=raw.mp4 hit=0' in log
        ):
            raise ValueError('数字人四步单采记录不完整，未交付。')
        return
    ledger = re.findall(r'^native_chunk (\d+)/(\d+)\b', log, re.M)
    if not (
        'schedule source=explicit --knots steps=6 shift=12/3 ' in log
        and not re.search(r'\b(?:action=(?:skip|forecast)|phase=seq)\b', log)
        and steps == expected_steps
        and (f'latent_upscaler src={size.base_width}x{size.base_height} '
             f'dst={size.native_width}x{size.native_height} t={latents} ') in log
        and f'native_handoff low_windows={windows} high_t={latents} audio_t={ticks} history=continuous' in log
        and log.count('audio_refs count=1 mode=forced ') == 2
        and f'stream_source locked_ticks={ticks} ' in log
        and re.search(r'^stream_buffers .*prefetch=[1-9]\d*', log, re.M)
        and ledger == [(str(i), str(chunks)) for i in range(1, chunks + 1)]
        and f'native_stream mode=fp8 chunks={chunks} denoise={2*chunks} commits={chunks-1} ' in log
        and 'out=raw.mp4 hit=0' in log
    ):
        raise ValueError('数字人流式生成记录不完整，未交付。')


def _progress(log, *, size: media.Canvas = media.DEFAULT_CANVAS):
    """Display text, percent and an ordered milestone independent of percentage rounding."""
    if 'native_stream mode=' in log or (size.single_pass and 'decode video_vae:' in log):
        return '正在解码画面', 87, (5, 0)
    chunks = re.findall(r'^native_chunk ([1-9][0-9]{0,2})/([1-9][0-9]{0,2})\b', log, re.M)
    if chunks:
        i, n = map(int, chunks[-1])
        if 1 <= i <= n:
            return f'高清细化 · 第 {i}/{n} 块', 30 + i * 55 // n, (4, i)
    if 'latent_upscaler src=' in log:
        return f'正在放大至 {size.native_width} × {size.native_height}', 29, (3, 0)
    steps = re.findall(r'^window_step phase=joint step=([1-4])/4 ', log, re.M)
    if steps:
        step = int(steps[-1])
        return f'分窗采样 · 已完成 {step}/4 步', 8 + step * (18 if size.single_pass else 5), (2, step)
    if 'dit_stream resident=' in log:
        return '正在分窗采样', 8, (1, 0)
    return '正在加载数字人模型与原声', 7, (0, 0)


def _log(path):
    if path.stat().st_size > 2 * 1024**2:
        raise ValueError('数字人运行日志异常，已停止。')
    return path.read_text('utf8', errors='replace')


def _part_ranges(info, *, auto_split=True, continuous_ms=CONTINUOUS_MAX_MS):
    """Balance parts on 24 fps frame boundaries; only the last may be a partial frame."""
    if type(auto_split) is not bool:
        raise ValueError('请选择是否自动分段。')
    total = info['target_frames']
    if not auto_split:
        max_target, max_padded = media._plan_c(continuous_ms * 48)  # 48 kHz
        if total > max_target or info['frame_count'] > max_padded:
            raise ValueError(f'原声选段超过不分段上限 {continuous_ms / 1000:g} 秒，请缩短选段或开启自动分段。')
        return [(0, info)]
    count = (total + PART_FRAMES - 1) // PART_FRAMES
    if count == 1:
        return [(0, info)]
    parts = []
    start = 0
    for i in range(1, count + 1):
        end = info['samples'] if i == count else (total * i // count) * 2000
        target, padded = media._plan_c(end - start)
        parts.append((start, dict(samples=end - start, target_frames=target, frame_count=padded)))
        start = end
    return parts


class RenderTimeout(TimeoutError):
    """Only raised by the render watchdog; distinct from GPU acquisition timeouts."""


def _idle_timeout(frames):
    # A slow model load, single step or decode still gets the *entire* old budget.
    padded_minute = media._plan_c(PART_FRAMES * 2000)[1]
    return max(PART_IDLE_SECONDS, (frames * PART_IDLE_SECONDS + padded_minute - 1) // padded_minute)


def _part_timeout(frames):
    return 4 * _idle_timeout(frames)


def _render_budget(ranges):
    total = sum(_part_timeout(part['frame_count']) for _, part in ranges) + 60 * (len(ranges) - 1)
    return min(MAX_RENDER_SECONDS, total)


def _render(engine, weight, work, frames, node, cancelled, on_stage, check_desktop,
            *, size: media.Canvas = media.DEFAULT_CANVAS, seed: int = DEFAULT_SEED, on_diagnostic=None,
            job_deadline=None):
    # Repeat admission under both locks. Never trust a UI flag or a stale preflight.
    usage = None
    if node is None:
        gpu = lab._gpu_preflight(c_trial=True)
        if not gpu['available']:
            diagnostics.emit(on_diagnostic, engine_started=False, engine_error='desktop_preflight')
            raise ValueError(gpu['reason'])
        trial16 = gpu.get('trial16') is True
        low_vram = gpu.get('low_vram', trial16) is True
        free = gpu.get('free_mib')
        usage = gpu.get('gpu_utilization_pct')
    else:
        free = lab._gpu_check(node)
        trial16 = low_vram = False
    command_line = command(engine, weight, frames, size=size, low_vram=low_vram, seed=seed)
    samples = ResourceSamples()
    diagnostics.emit(on_diagnostic, trial16=trial16, low_vram=low_vram, gpu_free_mib=free, frames=frames,
                     gpu_utilization_pct=usage,
                     vram_budget=command_line[command_line.index('--vram-budget') + 1])
    # The raw log is private and temporary. Keep only structured facts after process exit.
    log = work / 'run.log'
    with log.open('xb') as output:
        lab._check_cancelled(cancelled)
        started = time.monotonic()
        try:
            proc = subprocess.Popen(command_line, env=_env(engine, work, single_pass=size.single_pass),
                                    cwd=work, stdin=subprocess.DEVNULL,
                                    stdout=output, stderr=subprocess.STDOUT,
                                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError as exc:
            diagnostics.emit(on_diagnostic, engine_started=False, engine_error='launch',
                             winerror=getattr(exc, 'winerror', None))
            raise
        try:
            diagnostics.emit(on_diagnostic, engine_started=True)
            on_stage('正在加载数字人模型与原声', 7)
            deadline = started + _part_timeout(frames)
            if job_deadline is not None:
                deadline = min(deadline, job_deadline)
            idle_seconds = _idle_timeout(frames)
            last_advance = started
            milestone = (0, 0)
            next_check = next_log = 0
            observe = on_diagnostic is not None
            while proc.poll() is None:
                lab._check_cancelled(cancelled)
                now = time.monotonic()
                if observe and now - started >= 1:
                    samples.start()
                    observe = False
                if node is not None:
                    node.check_live()
                if now >= deadline:
                    raise RenderTimeout('render_limit')
                if now >= next_check:
                    check_desktop()
                    lab._check_node(node, timeout=3)
                    next_check = now + lab.WSL_INTERVAL
                if now >= next_log or now - last_advance >= idle_seconds:
                    text, percent, current = _progress(_log(log), size=size)
                    # Only new work counts. Heartbeats, repeats, regressions and
                    # arbitrary new log bytes must not revive a stuck process.
                    if current > milestone:
                        milestone = current
                        last_advance = now
                        on_stage(text, percent)
                    next_log = now + 1
                if now - last_advance >= idle_seconds:
                    raise RenderTimeout('render_stalled')
                try:
                    proc.wait(timeout=.25)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            resources = samples.finish()
            killed = proc.poll() is None
            if killed:
                proc.kill()
            proc.wait()
            # Capture the final ledger before any cancellation, node or audit error
            # unwinds the temporary directory. Never mask the original exception.
            try:
                trace = _log(log)
            except (OSError, ValueError):
                trace = None
            facts = diagnostics.summarize(trace or '', proc.returncode, killed=killed)
            diagnostics.emit(on_diagnostic, **facts, **resources, log_readable=trace is not None,
                             engine_elapsed_ms=round((time.monotonic() - started) * 1000))
    lab._check_cancelled(cancelled)
    lab._check_node(node, timeout=3)
    if trace is None:
        trace = _log(log)  # Preserve the normal read/size check if no trace was available.
    if proc.returncode:
        error = facts.get('engine_error', 'unknown_exit')
        prefix = '数字人 16GB 试用' if trial16 else '本地数字人引擎'
        if error in ('cuda_oom', 'oom'):
            hint = ('请释放显存、缩短原声，并导出诊断包。' if size.single_pass
                    else '请释放显存后先试省显存单采和 4 秒原声。')
        elif error in ('win_virtual_alloc', 'host_oom'):
            hint = '请检查 Windows 可用内存和虚拟内存设置，并导出诊断包。'
        else:
            hint = '请在数字人工作室导出诊断包。'
        raise ValueError(f'{prefix}：{diagnostics.error_label(error)}，未自动重试。{hint}')
    try:
        _audit(trace, frames, size=size)
    except ValueError:
        diagnostics.emit(on_diagnostic, ledger_verified=False, engine_error='ledger_mismatch')
        raise
    diagnostics.emit(on_diagnostic, ledger_verified=True)


def run_checked(args, *, cancelled=None, on_stage=None, gpu_lease=None,
                check_desktop=None, node_lease=None, on_diagnostic=None):
    """The web host supplies paths, user permissions and locks; none are request flags."""
    run = args.action == 'run'
    if (not args.confirm_rights or args.action not in ('prepare', 'run')
            or run and not (args.exclusive_gpu and gpu_lease and node_lease and check_desktop and on_stage)):
        raise ValueError('请先确认素材授权和显卡使用条件。')
    size = media.canvas(getattr(args, 'size_id', media.DEFAULT_CANVAS.id))
    if run:
        seed = _checked_seed(getattr(args, 'seed', DEFAULT_SEED))
        prompt = compose_prompt(getattr(args, 'system_prompt', PROMPT_PRESETS['follow']), args.prompt)
    tools = dict(ffmpeg=BIN / 'ffmpeg.exe', ffprobe=BIN / 'ffprobe.exe')
    base = ROOT / 'runtime/temp'
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base, prefix='realita_c_') as temp:
        folder = Path(temp)
        start_ms = getattr(args, 'start_ms', 0)
        info = media.prepare_c(args.image, args.audio, folder, size=size, start_ms=start_ms,
                               duration_ms=getattr(args, 'duration_ms', None), **tools)
        auto_split = getattr(args, 'auto_split', True)
        extended = not auto_split and info['frame_count'] > media.C_MAX_RENDER_FRAMES
        limit = continuous_limit_ms(single_pass=size.single_pass) if extended else CONTINUOUS_MAX_MS
        ranges = _part_ranges(info, auto_split=auto_split, continuous_ms=limit)
        count = len(ranges)
        info['part_count'] = count
        if not run:
            return info
        diagnostics.emit(on_diagnostic, start_ms=start_ms, duration_ms=round(info['duration'] * 1000),
                         target_frames=info['target_frames'], part_count=count)
        lab._check_cancelled(cancelled)
        on_stage('校验本机数字人组件与权重', 3)
        reason = readiness(verify=True, cancelled=cancelled)
        diagnostics.emit(on_diagnostic, components_verified=not reason)
        if reason:
            raise ValueError(reason)
        engine, weight = components()
        use_addon = extended and not size.single_pass
        if use_addon:
            engine = long_engine()
        required_gib = 3 + (info['target_frames'] + PART_FRAMES - 1) // PART_FRAMES
        if shutil.disk_usage(folder).free < required_gib * 1024**3:
            raise ValueError(f'数字人暂存空间不足，请至少保留 {required_gib} GiB 可用空间。')
        lab._check_cancelled(cancelled)
        on_stage('等待本机显卡', 5)
        parts = []
        with gpu_lease(), lab._trial_lock(base):
            check_desktop()
            build = _engine_build(engine, True, cancelled)
            diagnostics.emit(on_diagnostic, engine_verified=bool(build), engine_build=build)
            if not build or (use_addon and build != diagnostics.LONG_ENGINE_BUILD):
                raise ValueError('数字人引擎校验失败，请检查本机组件。')
            on_stage('确认显卡独占与节点状态', 6)
            budget = _render_budget(ranges)
            with node_lease(render_seconds=budget) as node:
                job_deadline = time.monotonic() + budget
                for index, (offset, part) in enumerate(ranges, 1):
                    lab._check_cancelled(cancelled)
                    check_desktop()
                    if node is not None:
                        node.check_live()
                    if time.monotonic() >= job_deadline:
                        raise RenderTimeout('render_limit')
                    diagnostics.emit(on_diagnostic, part_index=index)
                    work = folder
                    if count > 1:
                        work = folder / f'part-{index}'
                        work.mkdir()
                        shutil.copyfile(folder / 'ref.png', work / 'ref.png')
                        media._condition(folder / 'master.wav', work / 'voice.wav', part['samples'],
                                         part['frame_count'], start_sample=offset)
                    (work / 'prompt.txt').write_text(prompt, encoding='utf8')
                    (work / 'cache').mkdir()

                    def report(text, progress, number=index):
                        if count == 1:
                            on_stage(text, progress)
                        else:
                            overall = 7 + (86 * (number - 1) + progress - 7) // count
                            on_stage(f'第 {number}/{count} 段 · {text}', overall)

                    report('复核本机显卡状态', 7)
                    _render(engine, weight, work, part['frame_count'], node, cancelled, report, check_desktop,
                            size=size, seed=seed, on_diagnostic=on_diagnostic, job_deadline=job_deadline)
                    parts.append((work / 'raw.mp4', part))
        lab._check_cancelled(cancelled)
        on_stage('合成原声并校验成片', 94)
        finish = media.finish if count == 1 else media.finish_parts
        result = finish(parts[0][0] if count == 1 else parts, info, args.output,
                        width=size.width, height=size.height, **tools)
        return dict(generated=True, **result)
