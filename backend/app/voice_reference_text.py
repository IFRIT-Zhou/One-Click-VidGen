"""What is said in a reference voice clip, for engines that need it (Drama 3).

Runs OCV's own local speech recognition (Faster-Whisper, same as project subtitles) once per audio
content and remembers the result, so an AI or user can pick any voice without typing its transcript.
Local only: nothing is uploaded and nothing is billed.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MAX_BYTES = 1500
_SCRIPT = r'''
import json, sys
from pathlib import Path
import module2_scene_director as asr
result = asr.transcribe_audio(Path(sys.argv[1]))
segments = result[0]
print("OCV_TEXT=" + json.dumps("".join(getattr(s, "text", "") for s in segments).strip(), ensure_ascii=False))
'''


def reference_text_for(voice: Path, cache_dir: Path, *, timeout: int = 600) -> str:
    digest = hashlib.sha256(voice.read_bytes()).hexdigest()
    cached = cache_dir / f'{digest}.txt'
    if cached.is_file():
        text = cached.read_text(encoding='utf-8').strip()
        if text:
            return text
    from .pipeline import resolve_asr_python
    try:
        python = resolve_asr_python()
    except Exception as exc:  # noqa: BLE001 - ASR not installed
        raise RuntimeError(f'本机语音识别不可用（{str(exc)[:200]}）；请直接填写 drama3_reference_text') from exc
    done = subprocess.run([python, '-c', _SCRIPT, str(voice)], cwd=str(PROJECT_ROOT), env={**os.environ, 'ASR_LANGUAGE': ''},  # detect the clip's language
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=timeout,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    line = next((row for row in reversed(done.stdout.splitlines()) if row.startswith('OCV_TEXT=')), '')
    if done.returncode != 0 or not line:
        raise RuntimeError('本机语音识别没有完成；请直接填写 drama3_reference_text')
    text = str(json.loads(line.removeprefix('OCV_TEXT='))).strip()
    if not text:
        raise RuntimeError('参考音频里没有识别到说话内容；请换一段清晰的人声，或直接填写 drama3_reference_text')
    if len(text.encode('utf-8')) > MAX_BYTES:
        raise RuntimeError('参考音频太长（识别出的原话超过 1500 字节）；请换 3–30 秒的短参考音频')
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = cached.with_suffix('.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(cached)
    return text


# ---------------------------------------------------------------- routes for the voice picker

router = APIRouter(prefix='/api/tts')


class ReferenceTextRequest(BaseModel):
    voice_id: str = Field(min_length=1, max_length=180)


@router.get('/voice-presets/{voice_id}/audio')
def preset_audio(voice_id: str, request: Request):
    """Listen to an OCV recommended voice before choosing it."""
    from .auth import require_user
    from .indextts25_local import load_indextts25_config, resolve_voice_reference
    require_user(request)
    if not voice_id.startswith('ocv:'):
        raise HTTPException(404, '推荐音色不存在')
    try:
        path = resolve_voice_reference(load_indextts25_config(), voice_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(404, '推荐音色不存在') from exc
    return FileResponse(path, media_type='audio/wav')


@router.post('/reference-text')
def reference_text(data: ReferenceTextRequest, request: Request):
    """Transcribe the chosen reference voice for Drama 3 (local, free, cached per audio)."""
    from .auth import require_user
    from .indextts25_local import load_indextts25_config, resolve_voice_reference
    user = int(require_user(request)['id'])
    try:
        voice = resolve_voice_reference(load_indextts25_config(), data.voice_id, user_id=user)
        text = reference_text_for(voice, PROJECT_ROOT / 'workspace' / 'agent_work' / str(user) / 'tools' / 'voice_texts')
    except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(422, str(exc)[:300]) from exc
    return {'text': text, 'note': '本机语音识别结果，请核对后再用；同一段音频只识别一次'}
