"""OCV H3: one fixed Tela profile, with ComfyUI used only as the node queue."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


ROOT = Path('/opt/ocv-h3')
MODELS = Path('/models')
TELA = ROOT / 'tela/bin/tela'
CHECKPOINT = MODELS / 'diffusion_models/minimaxH3/minimax_h3_ref2va_pruned_int8_convrot.safetensors'
ENCODER = MODELS / 'text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors'
PIKA = MODELS / 'loras/pika_h3_flex_ref2va_comfy_bf16.safetensors'
UPSCALER = 'minimax_h3_latent_upscaler_3d_bf16.safetensors'
KNOTS = '1.0,0.972973,0.923077,0.8,0.571429,0.333333,0.0'


def canvas(width, height):
    """Round up, never stretch. Both dimensions of the half-size pass must be 32-aligned."""
    if (min(width, height) < 256 or min(width, height) > 936 or max(width, height) > 1664
            or width % 2 or height % 2):
        raise ValueError('H3_UNSUPPORTED_SIZE')
    return ((width + 63) // 64 * 64, (height + 63) // 64 * 64)


def render_command(work, width, height, frames, seed, voice):
    w, h = canvas(width, height)
    size = f'{w}x{h}'
    return [
        str(TELA), 'render', '--checkpoint', str(CHECKPOINT), '--text-encoder', str(ENCODER),
        '--quant', 'dit=int8', '--quant', 'text=int8', '--quant', 'vae-video-enc=fp16',
        '--lora', f'{PIKA}:1.0:fold', '--sampler', 'lcm', '--knots', KNOTS,
        '--shift', '12/3', '--cfg', '1', '--spark', 'on', '--spark-topk', '0.2',
        '--spark-warmup', '0.12', '--ref', f'{work / "ref.png"}:{size}',
        *(['--ref', str(voice)] if voice else []), '--audio', 'generate',
        '--size', f'{w//2}x{h//2}', '--frames', str(frames), '--seed', str(seed),
        '--latent-upscaler', f'{UPSCALER}:4+2:size={size}', '--crf', '19', '--preview', 'off',
        '--prompt', '@' + str(work / 'prompt.txt'), '-o', str(work / 'raw.mp4'),
    ]


def run_checked(argv, env, interrupt, timeout):
    interrupt()
    deadline = time.monotonic() + timeout
    with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL) as process:
        try:
            while process.poll() is None:
                interrupt()
                if time.monotonic() >= deadline:
                    raise TimeoutError('H3_STEP_TIMEOUT')
                try:
                    process.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    pass
            if process.returncode:
                raise RuntimeError(f'H3_STEP_FAILED: {Path(argv[0]).name} ({process.returncode})')
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def render(job_id, text, width, height, frames, seed, narration, interrupt):
    if not re.fullmatch(r'h3job_[0-9a-f]{32}', job_id):
        raise ValueError('INVALID_JOB')
    if not 5 <= frames <= 345 or (frames - 5) % 17 or not 0 <= seed <= 0xffffffff:
        raise ValueError('H3_INVALID_RENDER_PARAMETERS')
    w, h = canvas(width, height)
    source = ROOT / 'input' / (job_id + '.png')
    voice = source.with_suffix('.wav') if narration else None
    if not source.is_file() or (voice and not voice.is_file()):
        raise FileNotFoundError('H3_INPUT_MISSING')
    dest = ROOT / 'output/jobs' / (job_id + '_tela832.mp4')
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError('H3_RESULT_ALREADY_EXISTS')
    ffmpeg = ['ffmpeg', '-nostdin', '-v', 'error', '-n']
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=job_id + '_') as tmp:
        work = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('TELA_')}
        env.update(TELA_CACHE=str(work / 'cache'), COMFYUI_MODELS=str(MODELS),
                   TELA_MODELS=str(ROOT / 'tela/models'))
        # Never interpret user text starting with @ as a path on the node.
        (work / 'prompt.txt').write_text(text, encoding='utf-8')
        vf = (f'scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,'
              f'setsar=1,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x141923')
        run_checked([*ffmpeg, '-i', str(source), '-vf', vf, '-frames:v', '1',
                     str(work / 'ref.png')], env, interrupt, 60)
        run_checked(render_command(work, width, height, frames, seed, voice), env, interrupt, 3600)
        output = work / 'result.mp4'
        video = ['-c:v', 'copy'] if (w, h) == (width, height) else [
            '-vf', f'crop={width}:{height}:(iw-ow)/2:(ih-oh)/2,setsar=1',
            '-c:v', 'libx264', '-crf', '12', '-preset', 'veryfast', '-threads', '5']
        run_checked([*ffmpeg, '-i', str(work / 'raw.mp4'), '-map', '0:v:0', '-map', '0:a?',
                     '-map_metadata', '-1', '-c:a', 'copy', *video, str(output)], env, interrupt, 120)
        interrupt()
        output.replace(dest)
    return dest


class OcvTela832:
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = 'generate'
    CATEGORY = 'OCV'

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {
            'job_id': ('STRING',), 'text': ('STRING', {'multiline': True}),
            'width': ('INT',), 'height': ('INT',), 'frames': ('INT',),
            'seed': ('INT', {'min': 0, 'max': 0xffffffff}), 'narration': ('BOOLEAN',),
        }}

    def generate(self, **inputs):
        import comfy.model_management as mm
        mm.unload_all_models()
        mm.soft_empty_cache()
        path = render(**inputs, interrupt=mm.throw_exception_if_processing_interrupted)
        return {'ui': {'videos': [{'filename': path.name, 'subfolder': 'jobs', 'type': 'output'}]}}


NODE_CLASS_MAPPINGS = {'OcvTela832': OcvTela832}
