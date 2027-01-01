"""Portable project-local configuration for the official IndexTTS-2.5 engine."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .config import load_project_env


PROJECT_ROOT = Path(__file__).resolve().parents[2]
VOICE_IDS = tuple(f"voice_{index:02d}.wav" for index in (*range(1, 10), 11, 12))
EMOTIONS = (
    "happy",
    "angry",
    "sad",
    "afraid",
    "disgusted",
    "melancholic",
    "surprised",
    "calm",
)
EMOTION_VECTORS = {
    emotion: tuple(0.8 if position == index else 0.0 for position in range(8))
    for index, emotion in enumerate(EMOTIONS)
}
REQUIRED_MODEL_FILES = (
    "config.yaml",
    "codec.pth",
    "gpt.pth",
    "s2mel.pth",
    "wav2vec2bert_stats.pt",
    "feat1.pt",
    "feat2.pt",
    "multilingual_zh_ja_yue_char_del.tiktoken",
    "hf_cache/semantic_codec_model.safetensors",
    "hf_cache/campplus_cn_common.bin",
    "hf_cache/bigvgan/config.json",
    "hf_cache/bigvgan/bigvgan_generator.pt",
    "hf_cache/w2v-bert-2.0/model.safetensors",
    "hf_cache/w2v-bert-2.0/conformer_shaw.pt",
    "qwen0.6bemo4-merge/config.json",
    "qwen0.6bemo4-merge/model.safetensors",
    "qwen0.6bemo4-merge/tokenizer.json",
)
REQUIRED_MODEL_DIRS = (
    "qwen0.6bemo4-merge",
    "hf_cache/w2v-bert-2.0",
)


_gpu_lock = threading.Lock()
_gpu_cache = (0.0, "unknown")


def _probe_nvidia() -> str:
    """Detect a visible driver/device, not PyTorch compatibility or free memory."""
    if sys.platform == "win32":
        from .realita_system_info import _system_dir

        system = _system_dir()
        smi = system / "nvidia-smi.exe"
        if not smi.is_file():
            # A missing command alone isn't proof that CUDA is unavailable.
            return "unknown" if (system / "nvcuda.dll").is_file() else "unavailable"
    else:
        executable = shutil.which("nvidia-smi")
        if not executable or not Path(executable).is_absolute():
            return "unknown"
        smi = Path(executable)
    result = subprocess.run(
        [str(smi), "--query-gpu=index", "--format=csv,noheader,nounits"],
        cwd=smi.parent, stdin=subprocess.DEVNULL, capture_output=True, timeout=0.5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode == 0 and any(row.strip().isdigit() for row in result.stdout.splitlines()):
        return "detected"
    error = (result.stdout + result.stderr).lower()
    if any(reason in error for reason in (
        b"no devices were found", b"driver not loaded", b"couldn't communicate with the nvidia driver",
    )):
        return "unavailable"
    return "unknown"


def tts25_gpu_status() -> str:
    """Advisory only. Avoid loading torch or spawning nvidia-smi on every health poll."""
    global _gpu_cache
    if os.getenv("CUDA_VISIBLE_DEVICES", "0").strip() in {"", "-1"}:
        return "unavailable"
    with _gpu_lock:
        expires, status = _gpu_cache
        if time.monotonic() >= expires:
            try:
                status = _probe_nvidia()
            except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
                status = "unknown"
            _gpu_cache = (time.monotonic() + (30 if status == "unknown" else 120), status)
        return status


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _project_path(value: str, default: Path) -> Path:
    path = Path(value.strip()) if value.strip() else default
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path.resolve(strict=False)


@dataclass(frozen=True)
class IndexTTS25Config:
    root: Path
    model_dir: Path
    python: Path
    examples_dir: Path
    packages_dir: Path
    runtime_dir: Path
    default_voice: str
    device: str
    language: str
    use_bf16: bool
    use_accel: bool
    use_torch_compile: bool
    emotion_weight: float

    def available_voices(self) -> tuple[str, ...]:
        return tuple(voice for voice in VOICE_IDS if (self.examples_dir / voice).is_file())

    def missing_runtime_resources(self) -> list[str]:
        missing: list[str] = []
        for label, path in (
            ("官方 IndexTTS-2.5 源码", self.root / "indextts" / "infer_v2_5.py"),
            ("OCV 便携 Python", self.python),
            ("IndexTTS-2.5 隔离依赖", self.packages_dir / "whisper"),
            ("IndexTTS-2.5 tokenizer 依赖", self.packages_dir / "tiktoken"),
        ):
            if not path.exists():
                missing.append(label)
        if not self.available_voices():
            missing.append("IndexTTS-2.5 参考音频")
        return missing

    def missing_model_resources(self) -> list[str]:
        missing: list[str] = []
        for relative in REQUIRED_MODEL_FILES:
            if not (self.model_dir / relative).is_file() or (self.model_dir / relative).stat().st_size == 0:
                missing.append(f"2.5 模型文件 {relative}")
        for relative in REQUIRED_MODEL_DIRS:
            if not (self.model_dir / relative).is_dir():
                missing.append(f"2.5 模型目录 {relative}")
        return missing

    def missing_resources(self) -> list[str]:
        return self.missing_runtime_resources() + self.missing_model_resources()

    @property
    def model_installed(self) -> bool:
        return not self.missing_model_resources()

    @property
    def ready(self) -> bool:
        return not self.missing_resources()

    def runtime_environment(self) -> dict[str, str]:
        cache_dir = self.runtime_dir / "cache"
        temp_dir = self.runtime_dir / "temp"
        appdata_dir = self.runtime_dir / "appdata"
        localappdata_dir = self.runtime_dir / "localappdata"
        for path in (self.runtime_dir, cache_dir, temp_dir, appdata_dir, localappdata_dir):
            path.mkdir(parents=True, exist_ok=True)
        torch_lib = self.python.parent / "Lib" / "site-packages" / "torch" / "lib"
        ffmpeg_bin = PROJECT_ROOT / "tools" / "ffmpeg" / "bin"
        return {
            "APPDATA": str(appdata_dir),
            "LOCALAPPDATA": str(localappdata_dir),
            "HF_HOME": str(self.model_dir / "hf_cache"),
            "HF_HUB_CACHE": str(self.model_dir / "hf_cache"),
            "TORCH_HOME": str(self.model_dir / "hf_cache"),
            "XDG_CACHE_HOME": str(cache_dir),
            # Numba's cache key does not reliably distinguish SVML-enabled code.
            # Keep no-SVML JIT output away from caches made by older releases.
            "NUMBA_CACHE_DIR": str(cache_dir / "numba-no-svml-v1"),
            # Bundled Numba may detect an incomplete Intel SVML runtime and
            # emit unresolved __svml_* calls during IndexTTS inference.
            "NUMBA_DISABLE_INTEL_SVML": "1",
            "MPLCONFIGDIR": str(cache_dir / "matplotlib"),
            "CUDA_CACHE_PATH": str(cache_dir / "cuda"),
            "TEMP": str(temp_dir),
            "TMP": str(temp_dir),
            "PATH": os.pathsep.join((str(torch_lib), str(ffmpeg_bin), os.environ.get("PATH", ""))),
            "INDEXTTS25_ROOT": str(self.root),
            "INDEXTTS25_MODEL_DIR": str(self.model_dir),
            "INDEXTTS25_PACKAGES_DIR": str(self.packages_dir),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONNOUSERSITE": "1",
        }


def load_indextts25_config() -> IndexTTS25Config:
    load_project_env()
    standard_root = PROJECT_ROOT / "tts" / "IndexTTS25"
    legacy_root = PROJECT_ROOT / "tools" / "IndexTTS25"
    default_root = standard_root if standard_root.is_dir() or not legacy_root.is_dir() else legacy_root
    root = _project_path(os.getenv("INDEXTTS25_ROOT", ""), default_root)
    if root == legacy_root.resolve() and not legacy_root.is_dir() and standard_root.is_dir():
        root = standard_root.resolve()
    # Explicit configuration wins; older portable packages keep working until moved.
    standard = PROJECT_ROOT / "models" / "tts" / "indextts25"
    legacy = root / "checkpoints"
    default_models = standard if (standard / "config.yaml").is_file() or not (legacy / "config.yaml").is_file() else legacy
    model_dir = _project_path(os.getenv("INDEXTTS25_MODEL_DIR", ""), default_models)
    # Previous portable .env templates explicitly wrote the old default. Once
    # its models are moved, follow the new location instead of trapping users.
    if model_dir in {legacy.resolve(), (legacy_root / "checkpoints").resolve()} and not (model_dir / "config.yaml").is_file() and (standard / "config.yaml").is_file():
        model_dir = standard.resolve()
    examples_dir = _project_path(os.getenv("INDEXTTS25_EXAMPLES_DIR", ""), root / "examples")
    packages_dir = _project_path(os.getenv("INDEXTTS25_PACKAGES_DIR", ""), root / "python_packages")
    for name, old, new in (("examples", legacy_root / "examples", root / "examples"),
                           ("packages", legacy_root / "python_packages", root / "python_packages")):
        if name == "examples" and examples_dir == old.resolve() and not old.is_dir():
            examples_dir = new.resolve()
        if name == "packages" and packages_dir == old.resolve() and not old.is_dir():
            packages_dir = new.resolve()
    default_voice = default_voice_id()
    language = os.getenv("INDEXTTS25_LANGUAGE", "ZH").strip().upper() or "ZH"
    if language not in {"ZH", "EN", "JA", "ES", "AR"}:
        language = "ZH"
    try:
        emotion_weight = min(1.0, max(0.0, float(os.getenv("INDEXTTS25_EMOTION_WEIGHT", "0.65"))))
    except ValueError:
        emotion_weight = 0.65
    return IndexTTS25Config(
        root=root,
        model_dir=model_dir,
        python=(PROJECT_ROOT / "tts" / "python" / "python.exe") if standard_root.is_dir() or (PROJECT_ROOT / "tts" / "python" / "python.exe").is_file() else PROJECT_ROOT / "runtime" / "python" / "python.exe",
        examples_dir=examples_dir,
        packages_dir=packages_dir,
        runtime_dir=PROJECT_ROOT / "runtime" / "data" / "indextts25",
        default_voice=default_voice,
        device=os.getenv("INDEXTTS25_DEVICE", "cuda:0").strip() or "cuda:0",
        language=language,
        use_bf16=_env_bool("INDEXTTS25_BF16", True),
        use_accel=_env_bool("INDEXTTS25_ACCEL", False),
        use_torch_compile=_env_bool("INDEXTTS25_TORCH_COMPILE", False),
        emotion_weight=emotion_weight,
    )


VOICE_PRESETS_DIR = Path(__file__).resolve().parent / "voice_presets"


def voice_presets() -> dict:
    """OCV recommended reference voices shipped with the app (backend/app/voice_presets/manifest.json)."""
    import json
    try:
        data = json.loads((VOICE_PRESETS_DIR / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"default": "", "voices": []}
    voices = [v for v in data.get("voices") or []
              if isinstance(v, dict) and str(v.get("id", "")).startswith("ocv:")
              and (VOICE_PRESETS_DIR / Path(str(v.get("file", ""))).name).is_file()]
    return {"default": str(data.get("default") or ""), "voices": voices}


def default_voice_id() -> str:
    """Voice for new work when none is chosen: OCV's recommended default (the old voice_05 sample was
    weak). An explicit INDEXTTS25_DEFAULT_VOICE other than the old factory value still wins."""
    configured = os.getenv("INDEXTTS25_DEFAULT_VOICE", "").strip()
    presets = voice_presets()
    known = {voice["id"] for voice in presets["voices"]}
    if configured and configured != "voice_05.wav" and (configured in VOICE_IDS or configured in known):
        return configured
    return presets["default"] if presets["default"] in known else "voice_05.wav"


def resolve_voice_reference(
    config: IndexTTS25Config,
    voice_id: str | None,
    *,
    user_id: int | None = None,
) -> Path:
    candidate = (voice_id or config.default_voice).strip()
    if candidate.startswith("ocv:"):
        preset = next((v for v in voice_presets()["voices"] if v["id"] == candidate), None)
        if preset is None:
            raise ValueError(f"OCV 推荐音色不存在: {candidate}")
        return (VOICE_PRESETS_DIR / Path(str(preset["file"])).name).resolve()
    if candidate.startswith("upload:"):
        if user_id is None:
            raise ValueError("使用上传参考音频时缺少用户信息")
        filename = candidate.removeprefix("upload:").strip()
        if not filename or Path(filename).name != filename:
            raise ValueError("上传参考音频 ID 无效")
        root = (PROJECT_ROOT / "workspace" / "editor" / f"user_{user_id}" / "uploads").resolve()
        path = (root / filename).resolve()
        if root not in path.parents or path.suffix.lower() not in {".wav", ".mp3", ".flac"}:
            raise ValueError("上传参考音频只支持 WAV、MP3 或 FLAC")
        if not path.is_file():
            raise FileNotFoundError(f"找不到上传参考音频: {path}")
        return path
    if candidate not in VOICE_IDS:
        raise ValueError(f"不支持的 IndexTTS-2.5 参考音频: {candidate}")
    path = config.examples_dir / candidate
    if not path.is_file():
        raise FileNotFoundError(f"找不到 IndexTTS-2.5 参考音频: {path}")
    return path


def emotion_vector_text(emotion: str | None) -> str | None:
    if not emotion:
        return None
    vector = EMOTION_VECTORS.get(emotion.strip().lower())
    if vector is None:
        raise ValueError(f"不支持的 IndexTTS-2.5 情绪: {emotion}")
    return ",".join(f"{value:g}" for value in vector)
