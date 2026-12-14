"""OCV local H3: two fixed, offline Tela recipes. No server or workflow graph."""
from __future__ import annotations

import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT = "ocv-h3-tela-42"
QUALITY = "ocv-h3-tela-63"
LEGACY = {"ocv-h3-managed-v1": DEFAULT, "ocv-h3-aiwood-v1": QUALITY}
RECIPES = {DEFAULT: "4+2", QUALITY: "6+3"}
CHECKPOINT = "diffusion_models/minimaxH3/minimax_h3_ref2va_pruned_int8_convrot.safetensors"
ENCODER = "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors"
LORA = "loras/minimax-h3/minimax_h3_fl2v_lightx2v_turbo_4step_v0.1_comfy.safetensors"
UPSCALER = "latent_upscale_models/minimax_h3_latent_upscaler_3d_bf16.safetensors"
WEIGHTS = {
    CHECKPOINT: 20970379616, ENCODER: 27141342152, LORA: 1956171984, UPSCALER: 690592992,
    "vae/minimax_h3_audio_vae_fp32.safetensors": 605254808,
    "vae/minimax_h3_video_vae_fp16.safetensors": 5207808496,
    "vae/minimax_h3_video_vae_int8_convrot.safetensors": 2811065184,
}
RUNTIME = ("bin/tela.exe", "bin/tela.dll", "bin/cublasLt64_13.dll", "bin/cudart64_13.dll",
           "assets/qwen2-tokenizer/merges.txt", "assets/qwen2-tokenizer/vocab.json",
           "assets/qwen2-tokenizer/tokenizer_config.json", "assets/qwen2-tokenizer/MANIFEST.json",
           "assets/h3-act-scales.safetensors", "assets/qwen3vl-act-scales.safetensors")


def canonical(profile_id):
    return LEGACY.get(profile_id, profile_id)


def profiles():
    return [dict(id=key, name="Tela · " + ("均衡 4+2（默认）" if key == DEFAULT else "高品质 6+3"),
                 kind="video", engine="managed", runtime="tela", managed_builtin=True,
                 default_width=1664, default_height=936, resolution_preset="",
                 required_models=list(WEIGHTS), max_duration=14,
                 mappings={"fps": 24, "frame_divisor": 17, "frame_remainder": 5,
                           "image": {"node_id": "tela", "input_name": "image"},
                           "audio": {"node_id": "tela", "input_name": "audio"}})
            for key in RECIPES]


def inventory():
    missing = []
    for name in RUNTIME:
        path = ROOT / "runtime/tela" / name
        if not path.is_file() or not path.stat().st_size:
            missing.append("runtime/tela/" + name)
    items = []
    for name, expected in WEIGHTS.items():
        path = ROOT / "models/tela" / name
        size = path.stat().st_size if path.is_file() else 0
        items.append(dict(name=path.name, path=name, bytes=expected, actual_bytes=size,
                          install_path=str(path), found_path=str(path) if size else "", ready=size == expected))
    return missing, items


def require_ready():
    missing, items = inventory()
    missing.extend(x["name"] for x in items if not x["ready"])
    if missing:
        raise ValueError("本机 Tela 组件缺失或不完整：" + "、".join(missing) + "。请按模型安装指引补齐。")


def layout(width, height, seconds):
    if not 0 < seconds <= 14:
        raise ValueError("本地 Tela 单镜最长 14 秒，请先拆分镜头")
    if (min(width, height) < 256 or max(width, height) > 1920 or width * height > 1920 * 1080
            or width % 2 or height % 2):
        raise ValueError("Tela 需要偶数宽高，短边至少 256，长边不超过 1920，最多 1920×1080 像素")
    w, h = (math.ceil(n / 32) * 32 for n in (width, height))
    scale = min(672 / max(w, h), math.sqrt(672 * 384 / (w * h)))
    low = tuple(max(128, round(n * scale / 32) * 32) for n in (w, h))
    frames = 5 + 17 * math.ceil((math.ceil(seconds * 24) - 5) / 17)
    return (w, h), low, frames


def command(profile_id, width, height, seconds, seed, audio):
    (w, h), (low_w, low_h), frames = layout(width, height, seconds)
    models = ROOT / "models/tela"
    recipe = RECIPES[canonical(profile_id)]
    if recipe == "4+2":
        knots = "1.00000000,0.98060413,0.95238095,0.90056285,0.80000000,0.47368421,0.00000000"
    else:
        levels = [12*t/(1+11*t) for t in (1-i/8 for i in range(8))]
        knots = ",".join(f"{v:.8f}" for v in [*levels, levels[-1]/2, 0])
    return [
        str(ROOT / "runtime/tela/bin/tela.exe"), "render",
        "--checkpoint", str(models / CHECKPOINT), "--text-encoder", str(models / ENCODER),
        "--quant", "dit=int8", "--quant", "text=int8", "--quant", "vae-video-enc=fp16",
        "--lora", f"{models / LORA}:0.65:fold", "--sampler", "euler", "--knots", knots,
        "--shift", "12/3", "--cfg", "1", "--spark", "on", "--spark-topk", "0.2",
        "--spark-warmup", "0.12", "--ref", f"ref.png:{w}x{h}",
        *(["--ref", "voice.wav"] if audio else []), "--audio", "generate",
        "--size", f"{low_w}x{low_h}", "--frames", str(frames), "--seed", str(seed % 2**32),
        "--latent-upscaler", f"{Path(UPSCALER).name}:{recipe}:size={w}x{h}",
        "--crf", "19", "--preview", "off", "--prompt", "@prompt.txt", "-o", "raw.mp4",
    ]
