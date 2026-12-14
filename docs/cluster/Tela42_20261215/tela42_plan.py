"""OCV / Tela 0.5.20. Offline reference only. No network, subprocess or GPU.
Use build() inside a scheduler-owned, unique job cwd. See README.md.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

CHECKPOINT = "diffusion_models/minimaxH3/minimax_h3_ref2va_pruned_int8_convrot.safetensors"
ENCODER = "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors"
LORA = "loras/minimax-h3/minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors"
UPSCALER = "latent_upscale_models/minimax_h3_latent_upscaler_3d_bf16.safetensors"

SIZES = ((1664, 936), (936, 1664), (1536, 864), (864, 1536), (1280, 720),
         (720, 1280), (512, 512), (640, 384), (384, 640))


def build(spec, *, has_voice, lipsync, models="/models", tela="/opt/ocv-h3/tela/bin/tela"):
    """Use normalized queue spec; paths are trusted node settings, not client options."""
    width, height = spec["width"], spec["height"]
    frames, seed = spec["num_frames"], spec["seed"]
    if any(type(v) is not int for v in (width, height, frames, seed, spec["fps"])):
        raise ValueError("invalid spec types")
    if (width, height) not in SIZES or spec["fps"] != 24 or not 0 <= seed < 2**32:
        raise ValueError("invalid resolution, fps or seed")
    seconds = spec["duration_seconds"]
    if type(seconds) not in (int, float) or not 0 < seconds <= 14:
        raise ValueError("invalid duration")
    if frames != 5 + 17 * math.ceil((math.ceil(seconds * 24) - 5) / 17):
        raise ValueError("invalid frame count")
    if type(has_voice) is not bool or type(lipsync) is not bool or (lipsync and not has_voice):
        raise ValueError("invalid narration mode")
    if bool(spec.get("reference_audio_asset_id")) != has_voice:
        raise ValueError("audio does not match spec")
    if not isinstance(spec["prompt"], str) or not spec["prompt"].strip():
        raise ValueError("missing converted prompt")
    w, h = (math.ceil(n / 32) * 32 for n in (width, height))
    scale = min(672 / max(w, h), math.sqrt(672 * 384 / (w * h)))
    low = tuple(max(128, round(n * scale / 32) * 32) for n in (w, h))
    low_w, low_h = low
    models = Path(models)
    recipe = "4+2"
    knots = "1.00000000,0.98060413,0.95238095,0.90056285,0.80000000,0.47368421,0.00000000"
    ff = ["ffmpeg", "-nostdin", "-v", "error", "-n"]
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=0x141923,setsar=1")
    steps = [[*ff, "-i", "input.png", "-vf", vf, "-frames:v", "1", "ref.png"]]
    if lipsync:
        steps.append([*ff, "-i", "input.wav", "-vn", "-af",
                      f"aresample=48000,apad=whole_len={frames * 2000}",
                      "-c:a", "pcm_s16le", "voice.wav"])
    voice = "voice.wav" if lipsync else "input.wav"
    steps.append([
        str(tela), "render",
        "--checkpoint", str(models / CHECKPOINT), "--text-encoder", str(models / ENCODER),
        "--quant", "dit=int8", "--quant", "text=int8", "--quant", "vae-video-enc=fp16",
        "--lora", f"{models / LORA}:0.65:fold", "--sampler", "euler", "--knots", knots,
        "--shift", "12/3", "--cfg", "1", "--spark", "on", "--spark-topk", "0.2",
        "--spark-warmup", "0.12", "--ref", f"ref.png:{w}x{h}",
        *(["--ref", voice] if has_voice else []), "--audio", "generate",
        "--size", f"{low_w}x{low_h}", "--frames", str(frames), "--seed", str(seed % 2**32),
        "--latent-upscaler", f"{Path(UPSCALER).name}:{recipe}:size={w}x{h}",
        "--crf", "19", "--preview", "off", "--prompt", "@prompt.txt", "-o", "raw.mp4",
    ])
    steps.append([*ff, "-xerror", "-i", "raw.mp4", "-map", "0:v:0", "-map", "0:a?",
                  "-map_metadata", "-1", "-c:a", "copy", "-vf", f"crop={width}:{height},setsar=1",
                  "-c:v", "libx264", "-crf", "12", "-preset", "veryfast", "-threads", "5", "result.mp4"])
    return {"env": {"TELA_MODELS": str(models), "COMFYUI_MODELS": "off", "TELA_CACHE": "./cache"},
            "steps": steps}


if __name__ == "__main__":
    example = dict(width=1664, height=936, fps=24, num_frames=243, duration_seconds=10,
                   seed=42, prompt="offline example", reference_audio_asset_id="example")
    print(json.dumps(build(example, has_voice=True, lipsync=True), indent=2))
