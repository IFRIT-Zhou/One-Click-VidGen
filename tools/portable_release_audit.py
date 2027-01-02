#!/usr/bin/env python3
"""Audit a prepared OCV portable directory before the user compresses it."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

if __package__:
    from .portable_preflight import validate_ca_payload
    from .release_integrity import fingerprint
else:
    from portable_preflight import validate_ca_payload
    from release_integrity import fingerprint


REQUIRED_FILES = (
    "backend/app/h3_terms.py",
    "backend/app/drama3_local.py",
    "backend/app/drama3_component.py",
    "frontend/src/components/Drama3Install.vue",
    "docs/DRAMA3_LOCAL.md",
    "docs/h3/TERMS.txt",
    "docs/MiniMax-H3-LICENSE.txt",
    "backend/app/realita_c.py",
    "backend/app/realita_lab.py",
    "backend/app/realita_media.py",
    "backend/app/realita_node.py",
    "backend/app/realita_studio.py",
    "backend/app/realita_inputs.py",
    "backend/app/realita_outputs.py",
    "backend/app/realita_diagnostics.py",
    "backend/app/realita_engine_diagnostics.py",
    "backend/app/realita_system_info.py",
    "backend/app/realita_weights.json",
    "frontend/src/components/RealitaStudio.vue",
    "backend/app/local_tela.py",
    "backend/app/tela_migration.py",
    "backend/app/tela_delta.py",
    "backend/app/tela_sources.json",
    "backend/app/model_sources.json",
    "frontend/src/components/TelaMigration.vue",
    "frontend/src/components/GuidedPromptReview.vue",
    "frontend/src/components/PosterRescue.vue",
    "backend/app/poster_review.py",
    "backend/app/poster_rescue.py",
    "backend/app/agent_tools.py",
    "backend/app/agent_voice_design.py",
    "backend/app/qwen_voice_design.py",
    "backend/app/agent_video_tool.py",
    "backend/app/agent_cloud_h3.py",
    "backend/app/agent_h3_batch.py",
    "backend/app/agent_h3_examples.py",
    "backend/app/agent_h3_protocol.py",
    "backend/app/agent_h3_media.py",
    "backend/app/music_analysis.py",
    "backend/app/seam_review.py",
    "backend/app/seam_project.py",
    "backend/app/voice_presets/manifest.json",
    "plugins/codex_bridge/ocv_mcp/server.py",
    "tools/setup_ocv_mcp.ps1",
    "tools/ffmpeg/bin/ffmpeg.exe",
    "tools/ffmpeg/bin/ffprobe.exe",
    "runtime/python/Lib/site-packages/certifi/cacert.pem",
    "OCV_Launcher.exe",
    "start_windows.bat",
    ".env.example",
    "runtime/python/python.exe",
    "runtime/node/node.exe",
    "launcher/update-channel.json",
    "launcher/update-sources.json",
    "launcher/safe_update_helper.ps1",
    "frontend/package.json",
    "frontend/node_modules/vite/bin/vite.js",
    "node_modules/hyperframes/package.json",
    "runtime/hyperframes/.cache/hyperframes/chrome/chrome-headless-shell/win64-131.0.6778.85/chrome-headless-shell-win64/chrome-headless-shell.exe",
)

LOCAL_TTS_MODEL_FILES = (
    "models/tts/indextts25/gpt.pth",
    "models/tts/indextts25/codec.pth",
    "models/tts/indextts25/s2mel.pth",
)

FORBIDDEN_PATHS = (
    "runtime/drama3-eval",
    "models/vibe_ocr",
    "runtime/realita",
    "models/realita",
    "runtime/agent-mailbox",
    "runtime/ocv_mcp",
    "runtime/temp",
    "runtime/dev",
    "optional_packages",
    ".env",
    ".git",
    ".agents",
    ".codex_doc_review",
    "Archives",
    "output",
    "workspace",
    "TTS_Output",
    "runtime_logs",
    "tts_voices",
    "saved_parameters",
    "Sound Material",
    "测试文案",
)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-tela", action="store_true")
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--without-local-tts",
        action="store_true",
        help="Audit a lightweight package that intentionally omits IndexTTS-2.5 weights.",
    )
    args = parser.parse_args()
    root = args.root.resolve()
    errors: list[str] = []
    notes: list[str] = []

    if not (root / "start_windows.bat").is_file():
        print(f"Not an OCV project root: {root}")
        return 2

    for relative in REQUIRED_FILES:
        if not (root / Path(relative)).is_file():
            errors.append(f"缺少必需文件：{relative}")
    try:
        validate_ca_payload(root)
    except (OSError, ValueError) as exc:
        errors.append(f"离线证书修复资源不完整：{exc}")
    if args.with_tela:
        if __package__:
            from .create_portable_archive import tela_payload, h3_notices
        else:
            from create_portable_archive import tela_payload, h3_notices
        try:
            list(h3_notices(root))
            list(tela_payload(root))
        except (ValueError, OSError) as exc:
            errors.append(f"Tela 完整性检查失败：{exc}")
    for path in root.glob('puppeteer_dev_chrome_profile-*'):
        errors.append(f"不能发布浏览器用户数据：{path.name}")

    if args.without_local_tts:
        installed_model_files = [relative for relative in (*LOCAL_TTS_MODEL_FILES, *(p.replace("models/tts/indextts25", "tools/IndexTTS25/checkpoints") for p in LOCAL_TTS_MODEL_FILES)) if (root / Path(relative)).is_file()]
        if installed_model_files:
            errors.append("轻便包仍含本地 TTS 大型权重：" + ", ".join(installed_model_files))
        else:
            notes.append("local_tts_model=optional/not bundled")
    else:
        for relative in ("tts/python/python.exe", "tts/IndexTTS25/indextts/infer_v2_5.py",
                         "tts/IndexTTS25/python_packages/tiktoken/__init__.py",
                         "tts/IndexTTS25/examples/voice_05.wav"):
            if not (root / relative).is_file():
                errors.append(f"完整包缺少 TTS 运行组件：{relative}")
        for relative in LOCAL_TTS_MODEL_FILES:
            if not (root / Path(relative)).is_file() and not (root / relative.replace("models/tts/indextts25", "tools/IndexTTS25/checkpoints")).is_file():
                errors.append(f"完整包缺少本地 TTS 权重：{relative}")

    for relative in FORBIDDEN_PATHS:
        if (root / Path(relative)).exists():
            errors.append(f"发布目录仍含用户或开发数据：{relative}")
    for path in (root / 'runtime').glob('*'):
        if path.is_file():
            errors.append(f"发布目录含未审核的本机运行数据：runtime/{path.name}")

    nested_git = [path for path in root.rglob(".git") if path.exists()]
    for path in nested_git:
        errors.append(f"发布目录仍含 Git 元数据：{path.relative_to(root)}")

    pycache = []
    for path in root.rglob("__pycache__"):
        if not path.is_dir():
            continue
        relative = path.relative_to(root).as_posix()
        if relative.startswith("runtime/python/"):
            continue
        if relative.startswith("tools/IndexTTS25/python_packages/"):
            continue
        pycache.append(path)
    if pycache:
        errors.append(f"发布目录仍含 {len(pycache)} 个 __pycache__ 目录")

    diagnostics = list(root.glob(".tmp_diagnostic_*"))
    if diagnostics:
        errors.append(f"发布目录仍含 {len(diagnostics)} 个诊断包解压目录")

    personal_presets = root / "saved_agent_prompts" / "1"
    if personal_presets.exists():
        errors.append("发布目录仍含个人 Agent 提示词：saved_agent_prompts/1")

    channel_path = root / "launcher" / "update-channel.json"
    if channel_path.is_file():
        try:
            channel = json.loads(channel_path.read_text(encoding="utf-8-sig"))
            expected = str(channel.get("content_fingerprint") or "")
            actual, missing = fingerprint(root)
            if missing:
                errors.append("关键文件缺失：" + ", ".join(missing))
            elif not expected:
                errors.append("更新通道缺少 content_fingerprint")
            elif actual.lower() != expected.lower():
                errors.append(f"关键文件指纹不匹配：expected={expected}, actual={actual}")
            notes.append(f"release_id={channel.get('release_id', '')}")
            notes.append(f"content_fingerprint={actual}")
        except Exception as exc:  # noqa: BLE001 - audit must report malformed metadata
            errors.append(f"无法读取更新通道：{exc}")

    print(f"OCV portable release audit: {root}")
    for note in notes:
        print(f"[INFO] {note}")
    if errors:
        for error in errors:
            print(f"[FAIL] {error}")
        print(f"RESULT: FAILED ({len(errors)} problems)")
        return 1
    print("RESULT: PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
