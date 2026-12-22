"""Small Qwen-TTS HTTP adapter used by Module 1.

The adapter deliberately uses the documented HTTP API instead of a DashScope SDK,
so the portable package does not gain another runtime dependency.
"""

from __future__ import annotations

import base64
import os
import struct
from pathlib import Path
from typing import Any

import requests

LEGACY_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
AUDIO_PATH = "/api/v1/services/audio/tts/SpeechSynthesizer"
DEFAULT_ENDPOINT = "https://dashscope.aliyuncs.com" + LEGACY_PATH
LEGACY_MODEL = "qwen3-tts-flash"
AUDIO_MODEL = "qwen-audio-3.1-tts-flash"
# Keep the existing voice and billing by default. The retired Instruct model
# has no drop-in replacement; new voices use a separate API even without direction.
DEFAULT_VOICE = "Elias"
AUDIO_VOICES = {
    'longanhuan_v3.1': '龙安欢 · 女声', 'xunanchuan_v3.1': '许南川 · 男声',
    'anmingyuan_v3.1': '安明远 · 清亮自然男声', 'xieshurou_v3.1': '谢舒柔 · 柔和知性女声',
    'baianran_v3.1': '白安然 · 低沉气声女声', 'longshu_v3.1': '龙书 · 沉稳磁性男声',
    'longze_v3.1': '龙泽 · 温暖男声', 'longhao_v3.1': '龙浩 · 忧郁男声',
}
INSTRUCT_COMPATIBLE_VOICES = frozenset(AUDIO_VOICES)
UNSUPPORTED_DIRECTION = ("旧版 Qwen 语气模型已下线，所选音色仅支持基础合成。请自行清空配音描述保留原音色，"
                         "或确认后改选支持语气的 Qwen Audio 3.1 Flash 新音色（按输入和输出 Token 计费）。")

# Same names and descriptions as the OCV voice picker (frontend/src/qwenVoices.js).
QWEN_VOICES = {
    'Elias': '墨讲师 · 女性讲述感（默认）', 'Eldric Sage': '沧明子 · 沉稳睿智老者', 'Vincent': '田叔 · 沙哑烟嗓男声',
    'Neil': '阿闻 · 新闻主持男声', 'Arthur': '徐大爷 · 沧桑老者', 'Seren': '小婉 · 舒缓女声',
    'Maia': '四月 · 知性温柔女声', 'Serena': '苏瑶 · 温柔自然女声', 'Cherry': '芊悦 · 阳光亲切女声',
    'Ethan': '晨煦 · 温暖活力男声', 'Chelsie': '千雪 · 二次元女友', 'Momo': '茉兔 · 撒娇搞怪女声',
    'Vivian': '十三 · 可爱小暴躁女声', 'Moon': '月白 · 率性帅气男声', 'Kai': '凯 · 温柔耳语男声',
    'Nofish': '不吃鱼 · 设计师男声', 'Bella': '萌宝 · 萝莉女声', 'Mia': '乖小妹 · 温顺女声',
    'Mochi': '沙小弥 · 小大人男声', 'Bellona': '燕铮莺 · 洪亮鲜活女声', 'Bunny': '萌小姬 · 小萝莉女声',
    'Nini': '邻家妹妹 · 亲切女声', 'Pip': '顽屁小孩 · 男童声', 'Stella': '少女阿月 · 少女声',
    'Jennifer': '詹妮弗 · 电影感美语女声', 'Ryan': '甜茶 · 戏感美语男声', 'Katerina': '卡捷琳娜 · 成熟御姐',
    'Aiden': '艾登 · 美语大男孩', 'Bodega': '博德加 · 西班牙语男声', 'Sonrisa': '索尼莎 · 拉美女声',
    'Alek': '阿列克 · 俄语男声', 'Dolce': '多尔切 · 意大利语男声', 'Sohee': '素熙 · 韩语女声',
    'Ono Anna': '小野杏 · 日语女声', 'Lenn': '莱恩 · 德语男声', 'Emilien': '埃米尔安 · 法语男声',
    'Andre': '安德雷 · 磁性沉稳男声', 'Radio Gol': '拉迪奥·戈尔 · 男声', 'Jada': '上海-阿珍 · 上海女声',
    'Dylan': '北京-晓东 · 北京男声', 'Li': '南京-老李 · 南京男声', 'Marcus': '陕西-秦川 · 陕西男声',
    'Roy': '闽南-阿杰 · 闽南男声', 'Peter': '天津-李彼得 · 天津男声', 'Sunny': '四川-晴儿 · 四川女声',
    'Eric': '四川-程川 · 四川男声', 'Rocky': '粤语-阿强 · 粤语男声', 'Kiki': '粤语-阿清 · 粤语女声',
    **AUDIO_VOICES,
}


def voice_supports_instructions(voice: str) -> bool:
    """Whether an official system voice can be used with a voice direction."""
    return str(voice or DEFAULT_VOICE).strip() in INSTRUCT_COMPATIBLE_VOICES


def model_for_voice(voice: str) -> str:
    return AUDIO_MODEL if voice_supports_instructions(voice) else LEGACY_MODEL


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
    if selected_voice not in QWEN_VOICES:
        raise QwenTtsError("未识别的 Qwen 系统音色，请重新选择。")
    model = model_for_voice(selected_voice)
    endpoint = os.getenv("DASHSCOPE_TTS_ENDPOINT", DEFAULT_ENDPOINT).strip() or DEFAULT_ENDPOINT
    return _submit_voice(api_key, endpoint, model, selected_voice, clean_text, clean_instructions,
                         language_type, retries)


def _submit_designed_synthesis(binding: tuple, *, text: str, instructions: str) -> dict:
    """Only the standalone tool passes its freshly resolved, owner-checked server-side binding."""
    connection, provider_voice, model = binding
    if model != AUDIO_MODEL or not provider_voice or not text.strip():
        raise QwenTtsError("设计音色绑定或配音文字无效，未提交合成。")
    return _submit_voice(connection.api_key, connection.tts_endpoint, model, provider_voice,
                         text.strip(), instructions.strip(), None, 1, private=True)


def _submit_voice(api_key: str, endpoint: str, model: str, selected_voice: str, clean_text: str,
                  clean_instructions: str, language_type: str | None, retries: int, *, private=False) -> dict:
    input_payload: dict[str, Any] = {"text": clean_text, "voice": selected_voice}
    if model == AUDIO_MODEL:
        # Keep the configured region/workspace. Never redirect a custom key
        # to a different host, nor send a v3.1 voice to the legacy model.
        endpoint = endpoint.rstrip("/")
        if endpoint.endswith(LEGACY_PATH):
            endpoint = endpoint.removesuffix(LEGACY_PATH) + AUDIO_PATH
        elif not endpoint.endswith(AUDIO_PATH):
            raise QwenTtsError("自定义 Qwen 接口无法确认支持 3.1 Flash，请核对 SpeechSynthesizer 地址。")
        input_payload.update(format="wav", sample_rate=24000)
        if clean_instructions:
            input_payload["instruction"] = clean_instructions
    else:
        if clean_instructions:
            raise QwenTtsError(UNSUPPORTED_DIRECTION)
        if endpoint.rstrip("/").endswith(AUDIO_PATH):
            endpoint = endpoint.rstrip("/").removesuffix(AUDIO_PATH) + LEGACY_PATH
        input_payload["language_type"] = str(language_type or detect_language_type(clean_text)).strip() or "Auto"
    payload = {"model": model, "input": input_payload}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    audio = _request_synthesis(endpoint, headers, payload, retries, private=private)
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
        problem = _incomplete_audio(partial, complete_body=not audio_url)
        if problem:
            raise QwenTtsDownloadError(f"Qwen-TTS 已合成，但取回的音频不完整（{problem}；未重新合成）", audio)
        os.replace(partial, destination)
    finally:
        partial.unlink(missing_ok=True)


def _incomplete_audio(path: Path, *, complete_body: bool = False) -> str:
    """'' when the file looks complete; otherwise a short reason. Only definite truncation counts:
    an unusual but whole WAV header is left for FFmpeg, as before. Only repair a fresh temporary
    file after verifying its transport length (or decoding a complete inline response)."""
    if not path.is_file() or path.stat().st_size < 128:
        return "文件为空"
    size = path.stat().st_size
    with path.open("rb") as handle:
        data = handle.read(44)
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        declared = int.from_bytes(data[4:8], "little") + 8
        # DashScope sometimes sends its 24 kHz mono PCM stream writer's pair
        # of sentinel sizes, even in a complete, non-streaming OSS object.
        # Don't treat arbitrary large values or partial frames as placeholders.
        if (complete_body and declared == 0x7FFFFFBF + 8
                and data[12:40] == struct.pack("<4sIHHIIHH4s", b"fmt ", 16, 1, 1, 24000, 48000, 2, 16, b"data")
                and data[40:44] == struct.pack("<I", 0x7FFFFF9B)
                and size % 2 == 0 and size < declared):
            with path.open("r+b") as handle:
                handle.seek(4)
                handle.write(struct.pack("<I", size - 8))
                handle.seek(40)
                handle.write(struct.pack("<I", size - 44))
            return ""
        if 44 < declared < 0xFFFFFFFF and size < declared:
            return f"只收到 {size}/{declared} 字节"
    return ""


def _not_sent(exc: requests.RequestException) -> bool:
    """True only when the request provably never reached the server (no possible charge)."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    text = repr(exc)
    return isinstance(exc, requests.ConnectionError) and any(
        marker in text for marker in ("NewConnectionError", "NameResolutionError", "Failed to establish",
                                      "getaddrinfo failed", "Name or service not known"))


def _request_synthesis(endpoint: str, headers: dict, payload: dict, retries: int, *, private=False) -> dict:
    """POST once per attempt. Retry only when the server answered "not done" (408/429) or the
    connection was never made; a timeout after sending may have been billed, so it is never resent."""
    last_error = ""
    for attempt in range(1, max(1, retries) + 1):
        try:
            response = requests.post(endpoint, headers=headers, json=payload, timeout=(20, 180),
                                     allow_redirects=not private)
        except requests.RequestException as exc:
            if _not_sent(exc) and attempt < retries:
                last_error = str(exc)
                continue
            if _not_sent(exc):
                if private:
                    raise QwenTtsError("Qwen 设计音色服务连接失败，未提交合成。") from None
                raise QwenTtsError(f"Qwen-TTS 无法连接（已重试 {retries} 次）：{str(exc)[:300]}") from exc
            raise QwenTtsUnknown("Qwen-TTS 提交后未收到结果，服务端可能已经合成并计费；为避免重复计费没有自动重发（"
                                 + type(exc).__name__ + "）") from exc
        if private and (300 <= response.status_code < 400 or response.status_code in {408, 409}):
            raise QwenTtsUnknown(f"设计音色合成返回 HTTP {response.status_code}，无法确认是否计费，不自动重发。")
        if response.status_code >= 400:
            # Provider error text may echo private IDs, signed URLs or the original script.
            last_error = f"HTTP {response.status_code}" if private else _error_message(response)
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
            raise QwenTtsError(code if private else str(result.get("message") or code))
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
            if getattr(download, "status_code", None) == 206 or isinstance(headers.get("Content-Range"), str):
                last_error = "服务端仅返回部分音频"
                continue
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
            problem = _incomplete_audio(destination, complete_body=expected.isdigit())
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
