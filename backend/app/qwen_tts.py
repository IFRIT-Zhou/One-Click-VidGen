"""Small Qwen-TTS HTTP adapter used by Module 1.

The adapter deliberately uses the documented HTTP API instead of a DashScope SDK,
so the portable package does not gain another runtime dependency.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import requests


DEFAULT_ENDPOINT = "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation"
# Elias is an official Instruct-compatible female narration voice.  Do not make
# a Flash-only voice the default: the normal UI flow includes a voice direction.
DEFAULT_VOICE = "Elias"

# Voices available to qwen3-tts-instruct-flash according to the official
# non-realtime voice list.  The remaining UI voices use qwen3-tts-flash and
# therefore require an empty instruction string.
INSTRUCT_COMPATIBLE_VOICES = frozenset({
    "Cherry", "Serena", "Ethan", "Chelsie", "Momo", "Vivian", "Moon",
    "Maia", "Kai", "Nofish", "Bella", "Eldric Sage", "Mia", "Mochi",
    "Bellona", "Vincent", "Bunny", "Neil", "Elias", "Arthur", "Nini",
    "Seren", "Pip", "Stella",
})


def voice_supports_instructions(voice: str) -> bool:
    """Whether an official system voice can be used with a voice direction."""
    return str(voice or DEFAULT_VOICE).strip() in INSTRUCT_COMPATIBLE_VOICES


class QwenTtsError(RuntimeError):
    """A safe, user-facing error without exposing the API key."""


# DashScope error codes that mean the request was refused outright. Any other answer without audio
# (including "200"/"OK" envelopes) cannot prove that nothing was billed.
KNOWN_REFUSALS = frozenset({
    "InvalidParameter", "InvalidApiKey", "DataInspectionFailed", "Arrearage", "AccessDenied",
    "AccessDenied.Unpurchased", "ModelNotFound", "Model.AccessDenied", "BadRequest.EmptyInput",
})


class QwenTtsUnknown(QwenTtsError):
    """The request was sent but its outcome is unknown: it may have been synthesized and billed."""


class QwenTtsDownloadError(QwenTtsError):
    """Synthesis succeeded (billed) but the audio could not be fetched. ``audio`` keeps the accepted
    result so it can be fetched again later; ``expired`` means the link no longer works."""

    def __init__(self, message: str, audio: dict, *, expired: bool = False):
        super().__init__(message)
        self.audio, self.expired = audio, expired


def detect_language_type(text: str) -> str:
    """Choose one language mode for an entire Qwen synthesis job."""
    han_count = sum("\u4e00" <= char <= "\u9fff" for char in text)
    latin_count = sum(char.isascii() and char.isalpha() for char in text)
    if han_count and latin_count:
        return "Auto"
    return "Chinese" if han_count else "English"


def _error_message(response: requests.Response) -> str:
    try:
        payload: Any = response.json()
    except ValueError:
        return f"HTTP {response.status_code}: {response.text[:300].strip()}"
    if not isinstance(payload, dict):
        return f"HTTP {response.status_code}"
    code = str(payload.get("code") or "")
    message = str(payload.get("message") or payload.get("detail") or "")
    request_id = str(payload.get("request_id") or "")
    suffix = f"（request_id: {request_id}）" if request_id else ""
    return f"HTTP {response.status_code} {code} {message}{suffix}".strip()


def synthesize_to_file(
    *,
    text: str,
    destination: Path,
    instructions: str = "",
    voice: str = DEFAULT_VOICE,
    language_type: str | None = None,
    optimize_instructions: bool = False,
    retries: int = 3,
) -> None:
    """Synthesize one short chunk and save the returned audio locally.

    Qwen returns a short-lived OSS URL. We download it immediately, so later
    rendering never depends on that URL still being valid.
    """
    audio = submit_synthesis(text=text, instructions=instructions, voice=voice, language_type=language_type,
                             optimize_instructions=optimize_instructions, retries=retries)
    fetch_audio(audio, destination, retries)


def submit_synthesis(
    *,
    text: str,
    instructions: str = "",
    voice: str = DEFAULT_VOICE,
    language_type: str | None = None,
    optimize_instructions: bool = False,
    retries: int = 3,
) -> dict:
    """Send one synthesis request; returns the accepted audio reference ({url} or {data}).

    The returned URL is a signed, short-lived link: keep it private (no logs, no diagnostics).
    """

    api_key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    if not api_key:
        raise QwenTtsError("未配置 DASHSCOPE_API_KEY；请切换到 Qwen-TTS 后先保存 API Key")
    clean_text = str(text or "").strip()
    if not clean_text:
        raise QwenTtsError("Qwen-TTS 收到空文本")

    clean_instructions = str(instructions or "").strip()
    selected_voice = str(voice or DEFAULT_VOICE).strip() or DEFAULT_VOICE
    if clean_instructions and not voice_supports_instructions(selected_voice):
        raise QwenTtsError("所选系统音色仅支持基础合成；请清空配音描述，或改选支持配音描述的音色")
    model = "qwen3-tts-instruct-flash" if clean_instructions else "qwen3-tts-flash"
    input_payload: dict[str, Any] = {
        "text": clean_text,
        "voice": selected_voice,
        "language_type": str(language_type or detect_language_type(clean_text)).strip() or "Auto",
    }
    if clean_instructions:
        input_payload["instructions"] = clean_instructions
        # Rewriting a carefully authored narrator brief can make it less strict.
        # Keep this opt-in rather than silently changing the user's direction.
        if optimize_instructions:
            input_payload["optimize_instructions"] = True

    payload = {"model": model, "input": input_payload}
    endpoint = os.getenv("DASHSCOPE_TTS_ENDPOINT", DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    audio = _request_synthesis(endpoint, headers, payload, retries)
    return {key: audio[key] for key in ("url", "data") if audio.get(key)}


def fetch_audio(audio: dict, destination: Path, retries: int = 3) -> None:
    """Save an accepted synthesis result. Never synthesizes again.

    Bytes go to a temporary file next to the destination and replace it only once complete, so a
    process exit mid-download can never leave a truncated file under the final name."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    partial.unlink(missing_ok=True)
    audio_url = str(audio.get("url") or "").strip()
    try:
        if audio_url:
            _download_audio(audio_url, partial, retries, audio)
        else:
            try:
                partial.write_bytes(base64.b64decode(str(audio.get("data") or ""), validate=True))
            except ValueError as exc:
                raise QwenTtsDownloadError("Qwen-TTS 返回的内联音频无法解码", audio) from exc
        problem = _incomplete_audio(partial)
        if problem:
            raise QwenTtsDownloadError(f"Qwen-TTS 已合成，但取回的音频不完整（{problem}；未重新合成）", audio)
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)


def _incomplete_audio(path: Path) -> str:
    """'' when the file looks complete; otherwise a short reason. Only definite truncation counts:
    an unusual but whole WAV header is left for FFmpeg, as before."""
    if not path.is_file() or path.stat().st_size < 128:
        return "文件为空"
    data = path.read_bytes()
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        declared = int.from_bytes(data[4:8], "little") + 8
        if 44 < declared < 0xFFFFFFFF and len(data) < declared:
            return f"只收到 {len(data)}/{declared} 字节"
    return ""


def _not_sent(exc: requests.RequestException) -> bool:
    """True only when the request provably never reached the server (no possible charge)."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    text = repr(exc)
    return isinstance(exc, requests.ConnectionError) and any(
        marker in text for marker in ("NewConnectionError", "NameResolutionError", "Failed to establish",
                                      "getaddrinfo failed", "Name or service not known"))


def _request_synthesis(endpoint: str, headers: dict, payload: dict, retries: int) -> dict:
    """POST once per attempt. Retry only when the server answered "not done" (408/429/5xx) or the
    connection was never made; a timeout after sending may have been billed, so it is never resent."""
    last_error = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            response = requests.post(endpoint, headers=headers, json=payload, timeout=(20, 180))
        except requests.RequestException as exc:
            if _not_sent(exc) and attempt < retries:
                last_error = str(exc)
                continue
            if _not_sent(exc):
                raise QwenTtsError(f"Qwen-TTS 无法连接（已重试 {retries} 次）：{str(exc)[:300]}") from exc
            raise QwenTtsUnknown("Qwen-TTS 提交后未收到结果，服务端可能已经合成并计费；为避免重复计费没有自动重发（"
                                 + type(exc).__name__ + "）") from exc
        if response.status_code >= 400:
            last_error = _error_message(response)
            if response.status_code in {408, 429}:  # not accepted: throttled or request never complete
                if attempt < retries:
                    continue
                raise QwenTtsError(last_error)
            if response.status_code >= 500:
                raise QwenTtsUnknown(f"Qwen-TTS 服务端出错（{last_error[:200]}），无法确认是否已经合成计费；"
                                     "为避免重复计费没有自动重发")
            raise QwenTtsError(last_error)
        try:
            result = response.json()
        except ValueError as exc:
            raise QwenTtsUnknown("Qwen-TTS 响应格式错误，无法确认是否已经合成计费；为避免重复计费没有自动重发") from exc
        output = result.get("output") if isinstance(result, dict) else None
        audio = output.get("audio") if isinstance(output, dict) else None
        code = str(result.get("code") or "") if isinstance(result, dict) else ""
        has_audio = isinstance(audio, dict) and bool(str(audio.get("url") or "").strip() or str(audio.get("data") or "").strip())
        if code in KNOWN_REFUSALS and not has_audio:
            # A known, explicit business refusal: nothing was produced.
            raise QwenTtsError(str(result.get("message") or code))
        if not isinstance(audio, dict) or not (str(audio.get("url") or "").strip() or str(audio.get("data") or "").strip()):
            # A "successful" answer without audio and without a refusal: it may still have been billed.
            raise QwenTtsUnknown("Qwen-TTS 返回成功但没有音频，无法确认是否已经计费；为避免重复计费没有自动重发")
        return audio
    raise QwenTtsError(f"Qwen-TTS 请求失败（已重试 {retries} 次）：{last_error[:500]}")


def _download_audio(url: str, destination: Path, retries: int, audio: dict) -> None:
    # Error texts name only the error type / status code: the signed URL must not reach logs.
    last_error, expired = "", False
    for _attempt in range(max(1, retries)):
        try:
            download = requests.get(url, stream=True, timeout=(20, 180))
            try:
                download.raise_for_status()
            except requests.HTTPError:
                code = getattr(download, "status_code", 0)
                last_error = f"HTTP {code}"
                if code in {401, 403, 404, 410}:
                    expired = True
                    break
                continue
            headers = getattr(download, "headers", None) or {}
            encoding = str(headers.get("Content-Encoding") or "identity").strip().lower()
            # requests decodes gzip/deflate transparently, so a compressed Content-Length says nothing
            # about the decoded size: compare byte counts only for unencoded responses.
            expected = str(headers.get("Content-Length") or "") if encoding in {"", "identity"} else ""
            written = 0
            with destination.open("wb") as handle:
                for block in download.iter_content(chunk_size=1024 * 256):
                    if block:
                        handle.write(block)
                        written += len(block)
            if expected.isdigit() and written != int(expected):
                last_error = f"只收到 {written}/{expected} 字节"
                continue
            problem = _incomplete_audio(destination)
            if problem:  # e.g. the connection dropped mid-file: fetch the same audio again
                last_error = problem
                continue
            return
        except (requests.RequestException, OSError) as exc:
            last_error = type(exc).__name__
    destination.unlink(missing_ok=True)
    note = "音频链接已失效" if expired else f"已重试 {retries} 次"
    raise QwenTtsDownloadError(f"Qwen-TTS 已合成，但音频下载失败（{note}，{last_error}；未重新合成）", audio,
                               expired=expired)
