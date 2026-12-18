"""Repair small, machine-specific runtime state before the portable app starts."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = PROJECT_ROOT / "models" / "tts" / "indextts25"
TTS_ROOT = PROJECT_ROOT / "tts" / "IndexTTS25"
if not TTS_ROOT.is_dir():
    TTS_ROOT = PROJECT_ROOT / "tools" / "IndexTTS25"
if not MODEL_DIR.is_dir():
    MODEL_DIR = TTS_ROOT / "checkpoints"
WHISPER_MODEL_DIR = PROJECT_ROOT / "tools" / "whisper_models" / "faster-whisper-base"
HYPERFRAMES_BROWSER_DIR = PROJECT_ROOT / "runtime" / "hyperframes" / ".cache" / "hyperframes" / "chrome"
PORTABLE_ENV_KEYS = ("INDEXTTS25_ROOT", "INDEXTTS25_MODEL_DIR", "INDEXTTS25_PACKAGES_DIR")
CA_TARGET = "runtime/python/Lib/site-packages/certifi/cacert.pem"
CA_BACKUP = "backend/vendor/ocv_ca/certifi.bundle"
CA_LICENSE = "backend/vendor/ocv_ca/LICENSE.certifi"
# The same certifi 2025.8.3 bundle as the portable Python and offline repair kit.
CA_SHA256 = "9102e6a3644a071ba6cdbd4a53698f291c4a64b18450a08bc046548b6db5cc8b"


def _local_path(root: Path, relative: str) -> Path:
    """Do not read/write through symlinks or Windows junctions in an installation."""
    path = root
    for part in Path(relative).parts:
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("证书路径包含链接，未自动修改。请检查安装目录。")
    return root / relative


def verified_ca_backup(root: Path) -> bytes:
    data = _local_path(root, CA_BACKUP).read_bytes()
    if hashlib.sha256(data).hexdigest() != CA_SHA256:
        raise ValueError("备用证书校验失败，请重新获取官方程序更新。")
    return data


def validate_ca_payload(root: Path) -> None:
    """Packaging gate, independent of the installed Python and Launcher file list."""
    verified_ca_backup(root)
    if not _local_path(root, CA_LICENSE).read_bytes().strip():
        raise ValueError("缺少 certifi 备用证书许可文件")


def _valid_ca(path: Path) -> bool:
    import ssl
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cafile=str(path))
    except (FileNotFoundError, ssl.SSLError):
        return False
    return context.cert_store_stats()["x509_ca"] > 0


def repair_portable_ca(root: Path) -> None:
    """Repair only the bundled Python's missing/unparseable CA file, before any requests."""
    target = _local_path(root, CA_TARGET)
    if _valid_ca(target):
        return  # Preserve custom and newer working bundles, even if the backup is absent.
    if not all((target.parent / name).is_file() for name in ("__init__.py", "core.py")):
        raise ValueError("便携 Python 的 certifi 组件不完整，请从原整合包恢复该组件。")
    data = verified_ca_backup(root)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".ocv-ca-") as work:
        staged = Path(work) / "cacert.pem"
        staged.write_bytes(data)
        if not _valid_ca(staged):
            raise ValueError("备用证书无法解析，请检查便携 Python 环境。")
        # A concurrent environment check may already have finished the repair.
        target = _local_path(root, CA_TARGET)
        if _valid_ca(target):
            return
        if target.exists():
            backups = _local_path(root, "Archives/tls_repair")
            backups.mkdir(parents=True, exist_ok=True)
            backup = Path(tempfile.mkdtemp(dir=backups)) / "cacert.pem"
            backup.write_bytes(target.read_bytes())
            print("[portable] 已备份损坏的 HTTPS 证书到 Archives/tls_repair。")
        os.replace(staged, target)
    if not _valid_ca(target):
        raise ValueError("恢复后证书仍不可用，请检查安全软件是否拦截。")
    print("[portable] 已离线修复并验证 HTTPS 证书 certifi/cacert.pem。")


def check_portable_ca(root: Path) -> str:
    if not (root / "runtime/python/python.exe").is_file():
        return ""
    try:
        repair_portable_ca(root)
    except (ImportError, OSError, ValueError) as exc:
        if isinstance(exc, ValueError):
            message = str(exc)
        elif isinstance(exc, PermissionError):
            message = "无法读写证书，请检查安装目录权限及安全软件。"
        elif isinstance(exc, FileNotFoundError):
            message = "缺少备用证书，请重新获取官方程序更新。"
        else:
            message = "请检查便携 Python 环境、磁盘空间和文件权限。"
        return f"HTTPS 证书自动修复失败，云端登录或注册可能不可用。{message}"
    return ""


def is_inside_project(path: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(PROJECT_ROOT)
        return True
    except ValueError:
        return False


def find_hyperframes_browser() -> Path | None:
    """Return the bundled Chrome Headless Shell, if this package contains it."""
    if not HYPERFRAMES_BROWSER_DIR.is_dir():
        return None
    candidates = sorted(HYPERFRAMES_BROWSER_DIR.rglob("chrome-headless-shell.exe"))
    return candidates[-1] if candidates else None


def validate_portable_env() -> list[str]:
    dotenv: dict[str, str] = {}
    dotenv_path = PROJECT_ROOT / ".env"
    if dotenv_path.is_file():
        for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            dotenv[key.strip()] = value.strip().strip('"').strip("'")
    problems: list[str] = []
    for key in PORTABLE_ENV_KEYS:
        value = (os.getenv(key) or dotenv.get(key) or "").strip()
        if not value:
            continue
        path = Path(value)
        if path.is_absolute() and not is_inside_project(path):
            problems.append(f"{key} points outside this package: {value}")
    return problems


def main(*, startup: bool = False) -> int:
    problems = validate_portable_env()
    ca_warning = check_portable_ca(PROJECT_ROOT)
    if ca_warning:
        # A failed repair must be visible in the diagnostic UI but not block local work.
        if startup:
            print(f"[portable] {ca_warning}", file=sys.stderr)
        else:
            problems.append(ca_warning)
    required_25_runtime = (
        TTS_ROOT / "indextts" / "infer_v2_5.py",
        TTS_ROOT / "python_packages" / "whisper",
        TTS_ROOT / "python_packages" / "tiktoken",
        TTS_ROOT / "examples" / "voice_05.wav",
    )
    missing_25_runtime = [
        str(path.relative_to(PROJECT_ROOT)) for path in required_25_runtime if not path.exists()
    ]
    if missing_25_runtime and TTS_ROOT.is_dir():
        problems.append("IndexTTS-2.5 base runtime is incomplete: " + ", ".join(missing_25_runtime))

    optional_25_model = (
        MODEL_DIR / "config.yaml",
        MODEL_DIR / "gpt.pth",
        MODEL_DIR / "codec.pth",
        MODEL_DIR / "s2mel.pth",
        MODEL_DIR / "multilingual_zh_ja_yue_char_del.tiktoken",
    )
    missing_25_model = [
        str(path.relative_to(PROJECT_ROOT)) for path in optional_25_model if not path.exists()
    ]
    if missing_25_model:
        print(
            "[portable] Optional IndexTTS-2.5 model is not installed; "
            "cluster/API TTS and all other features remain available."
        )
    else:
        print(f"[portable] IndexTTS-2.5 model: {MODEL_DIR}")
    required_whisper = (
        WHISPER_MODEL_DIR / "config.json",
        WHISPER_MODEL_DIR / "model.bin",
        WHISPER_MODEL_DIR / "tokenizer.json",
        WHISPER_MODEL_DIR / "vocabulary.txt",
    )
    missing_whisper = [
        str(path.relative_to(PROJECT_ROOT)) for path in required_whisper if not path.is_file()
    ]
    if missing_whisper:
        problems.append("Faster-Whisper Base runtime is incomplete: " + ", ".join(missing_whisper))
    else:
        print(f"[portable] Faster-Whisper model: {WHISPER_MODEL_DIR}")
    browser = find_hyperframes_browser()
    if browser is None:
        problems.append(
            "Bundled Hyperframes Chrome Headless Shell is missing. "
            "Re-download the complete portable package."
        )
    else:
        print(f"[portable] Hyperframes browser: {browser}")
    if problems:
        print("[portable] Configuration warning:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # The Launcher captures UTF-8 even on systems using another console encoding.
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main(startup="--startup" in sys.argv[1:]))
