"""Build a ZIP64 portable package while excluding private runtime artifacts."""

from __future__ import annotations

import argparse
import sys
import zipfile
from pathlib import Path

if __package__:
    from .release_integrity import unmanaged_rmbg_file, restricted_optional_file
else:
    from release_integrity import unmanaged_rmbg_file, restricted_optional_file


ROOT_EXCLUDES = {
    ".agents",
    ".git",
    "Archives",
    "Sound Material",
    "indexTTS2_独立整合包",
    "output",
    "runtime_logs",
    "tts_voices",
    "workspace",
    "测试文案",
    ".release_staging",
    "dev",
    "saved_parameters",
    "saved_agent_prompts",
    "TTS_Output",
    "support_patches",
    "tmp",
    ".codex",
}


def is_excluded(relative: Path, *, without_local_tts: bool = False, without_local_video: bool = False, without_models: bool = False) -> bool:
    parts = relative.parts
    if restricted_optional_file(relative.as_posix()):
        return True
    # Include the independent RMBG worker/vendor/setup sources in *every*
    # edition. Its optional weights and locally provisioned interpreter are
    # never application files; in particular they are not an ordinary upgrade.
    lower = tuple(p.lower() for p in parts)
    # Runtime root files are local state (including the user database and
    # diagnostics). Only the explicitly staged component subdirectories ship.
    if len(lower) == 2 and lower[0] == 'runtime':
        return True
    if lower[:2] in {('models', 'vibe_ocr'), ('runtime', 'drama3-eval')}:
        return True
    if lower and (lower[0].startswith(('puppeteer_dev_chrome_profile-', '.tmp_diagnostic_', 'tmp'))
                  or lower[0] == 'runtime' and len(lower) > 1 and lower[1] in {
                      'release_packages', 'dev', 'ui-handoff', 'patches', 'ocv_mcp', 'agent-mailbox'}):
        return True
    if relative.name.lower().startswith('.env') and relative.name != '.env.example':
        return True
    if unmanaged_rmbg_file(relative.as_posix()) or lower[:2] in {
        ("runtime", "rmbg"), ("runtime", "vibe_ocr"),
    }:
        return True
    if parts[:3] in {
        ("tools", "vibe_remotion", ".cache"),
        ("tools", "vibe_shotcraft_library", ".downloads"),
    }:
        return True
    if parts and (parts[0].startswith('local_integration_bundle_') or parts[0] == 'optional_packages'):
        return True
    # Neither the archived local service nor unaudited native binaries are app updates.
    if lower[:1] == ('comfyui',):
        return relative.as_posix() != 'comfyui/README.md'
    if lower[:2] in {('runtime', 'comfyui'), ('models', 'comfyui'), ('components', 'comfyui'),
                      ('runtime', 'tela'), ('models', 'tela'),
                      ('runtime', 'realita'), ('models', 'realita')}:
        return True
    if without_local_tts and parts[:1] == ('tts',):
        return relative.as_posix() != 'tts/README.md'
    if parts[:1] == ('comfyui_plugins',):
        return relative.as_posix() not in {'comfyui_plugins/.gitignore', 'comfyui_plugins/README.md'}
    if parts[:2] == ('plugins', 'codex_bridge'):
        public = {'plugin.json', 'ocv_bridge.py', 'README.md', 'README_MCP.md', 'README_HTTP.md', 'AI_GUIDE.md',
                  'mcp_server.py', 'mcp-requirements.txt',
                  'ocv_mcp/__init__.py', 'ocv_mcp/adapter.py', 'ocv_mcp/catalog.py',
                  'ocv_mcp/contracts.py', 'ocv_mcp/guidance.py', 'ocv_mcp/server.py', 'ocv_mcp/state.py',
                  'skills/ocv-production-bridge/SKILL.md',
                  'skills/ocv-production-bridge/agents/openai.yaml'}
        return Path(*parts[2:]).as_posix() not in public
    if without_models and (parts[:1] == ("models",) or parts[:3] in {("tools", "IndexTTS25", "checkpoints"), ("runtime", "comfyui", "models")}):
        return True
    if without_local_tts and parts[:2] == ("models", "tts"):
        return True
    if len(parts) >= 2 and parts[0] == 'plugins' and parts[1].startswith('private_'):
        return True
    if without_local_tts and parts[:2] == ("tools", "IndexTTS25"):
        return True
    if not parts or parts[0] in ROOT_EXCLUDES or ".git" in parts or "__pycache__" in parts:
        return True
    if relative.name == ".env" or relative.suffix.lower() in {".pyc", ".pyo", ".log"}:
        return True
    if len(parts) == 1 and relative.suffix.lower() == ".txt":
        return True
    if parts[:2] in {
        ("frontend", "dist"),
        ("launcher", "bin"),
        ("runtime", "cache"),
        ("runtime", "data"),
        ("runtime", "npm-cache"),
        ("runtime", "temp"),
        ("runtime", "agent-mailbox"),
        ("runtime", "ocv_mcp"),
    }:
        return True
    if parts[:2] == ("launcher", "ui-preview.png"):
        return True
    if parts[:2] == ('tts', 'IndexTTS25') and len(parts) > 2 and parts[2] in {'checkpoints', 'outputs', 'archive'}:
        return True
    return parts[:3] in {
        ("tools", "IndexTTS25", "outputs"),
        ("tools", "IndexTTS25", "archive"),
    }


def h3_notices(root):
    """Keep the original upstream texts, even on autocrlf checkouts."""
    import hashlib
    pins = {
        'MiniMax-H3-LICENSE.txt': '59b99642b95ea21630e311198ddbfffbfe05aadba0c2f5d884cbdf4efcc90f44',
        'h3/Apache-2.0.txt': 'cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30',
    }
    for rel in (*pins, 'h3/NOTICE', 'h3/CHANGES.txt', 'h3/TERMS.txt'):
        path = root / 'docs' / rel
        raw = path.read_bytes()
        if not raw.strip() or (rel in pins and hashlib.sha256(raw).hexdigest() != pins[rel]):
            raise ValueError(f'许可文件不完整：{rel}')
        if rel == 'h3/NOTICE' and raw.strip() not in (root / 'docs/MiniMax-H3-LICENSE.txt').read_bytes():
            raise ValueError('MiniMax H3 NOTICE 与协议不一致')
        yield path


def tela_payload(root):
    """Explicitly opt into exactly the pinned runtime, notices and seven models."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backend.app.tela_migration import catalog, check, safe_target
    for name, entry in catalog().items():
        file = safe_target(root, name)
        check(file, entry)
        yield file


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--prefix", required=True, help="Top-level folder name inside the ZIP")
    parser.add_argument(
        "--without-local-tts",
        action="store_true",
        help="Omit IndexTTS-2.5 checkpoints while retaining PyTorch and all other runtimes.",
    )
    parser.add_argument("--without-local-video", action="store_true", help="Compatibility flag; native Tela and weights are separate components.")
    parser.add_argument("--with-tela", action="store_true", help="Include the hash-verified Tela environment and weights.")
    parser.add_argument("--without-models", action="store_true", help="Omit optional TTS weights; local video components are always separate.")
    args = parser.parse_args()

    source = args.source.resolve()
    archive = args.archive.resolve()
    if not source.is_dir():
        raise SystemExit(f"Source directory does not exist: {source}")
    if archive.exists():
        raise SystemExit(f"Archive already exists: {archive}")
    if archive.is_relative_to(source) or (source / '.git').exists():
        parser.error('请使用无 .git 的干净发布目录，ZIP 放在目录外。')
    if args.with_tela and (args.without_models or args.without_local_video):
        parser.error('--with-tela 与排除模型或视频组件的选项不兼容')

    files = [
        path
        for path in source.rglob("*")
        if path.is_file() and not is_excluded(
            path.relative_to(source), without_local_tts=args.without_local_tts, without_local_video=args.without_local_video, without_models=args.without_models
        )
    ]
    if args.with_tela:
        list(h3_notices(source))
        files.extend(tela_payload(source))
    print(f"[zip] Preparing {len(files)} files", flush=True)
    with zipfile.ZipFile(
        archive,
        "x",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=1,
        allowZip64=True,
    ) as package:
        for index, file_path in enumerate(files, start=1):
            relative = file_path.relative_to(source)
            method = zipfile.ZIP_STORED if file_path.suffix == '.safetensors' else zipfile.ZIP_DEFLATED
            package.write(file_path, Path(args.prefix) / relative, compress_type=method)
            if index % 500 == 0 or index == len(files):
                print(f"[zip] {index}/{len(files)}", flush=True)
    print(f"[zip] Complete: {archive}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
