"""DashScope voice-enrollment: one creation attempt, read-only status checks."""

from __future__ import annotations

import base64
import hmac
import os
import re
import struct
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

from .qwen_tts import AUDIO_MODEL as TARGET_MODEL, AUDIO_PATH, DEFAULT_ENDPOINT, LEGACY_PATH


_CUSTOM_PATH = "/api/v1/services/audio/tts/customization"
_WORKSPACE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cn-beijing\.maas\.aliyuncs\.com")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
_SAMPLE_RATE = 24000
_UNKNOWN = "百炼音色创建结果无法确认，请在原业务空间核实；不会自动重新创建。"
_QUERY_ERROR = "暂时无法确认百炼音色的归属、模型或审核状态，请稍后查询原音色。"
_ENDPOINT_ERROR = "音色设计只支持百炼北京地域的官方配音地址或北京业务空间专属地址。"


class VoiceDesignError(RuntimeError):
    """Safe to report; never include the response body, submitted text or token."""


class VoiceDesignUnknown(VoiceDesignError):
    """A creation may have succeeded. Never retry it automatically."""


@dataclass(frozen=True)
class Connection:
    api_key: str = field(repr=False)
    host: str
    region: str = "北京"

    def __post_init__(self) -> None:
        if ((self.host != "dashscope.aliyuncs.com" and not _WORKSPACE.fullmatch(self.host))
                or self.host.split(".")[0] in {"trial", "token-plan"}):
            raise VoiceDesignError(_ENDPOINT_ERROR)

    @property
    def tts_endpoint(self) -> str:
        return f"https://{self.host}{AUDIO_PATH}"

    @property
    def scope(self) -> str:
        # No trusted account ID from the endpoint. Fail closed on key rotation.
        return hmac.digest(self.api_key.encode(), b"ocv:voice-design:v1:" + self.host.encode(), "sha256").hex()


def connection() -> Connection:
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise VoiceDesignError("请在 OCV 一键生成页选择 Qwen-TTS，在语音参数里保存百炼 API Key。无需把 Key 发给 AI。")
    endpoint = os.environ.get("DASHSCOPE_TTS_ENDPOINT", "").strip() or DEFAULT_ENDPOINT
    try:
        url = urlsplit(endpoint)
    except ValueError:
        raise VoiceDesignError(_ENDPOINT_ERROR) from None
    # Match the full authority, not a hostname suffix. Always rebuild the actual URL.
    host = url.netloc.lower().removesuffix(":443")
    if (url.scheme != "https" or not endpoint.isascii() or not endpoint.isprintable()
            or "?" in endpoint or "#" in endpoint
            or url.path.removesuffix("/") not in {"", "/api/v1", LEGACY_PATH, AUDIO_PATH, _CUSTOM_PATH}):
        raise VoiceDesignError(_ENDPOINT_ERROR)
    return Connection(key, host)


def validate_text(voice_prompt: str, preview_text: str) -> None:
    for value, minimum, maximum, label in (
        (voice_prompt, 1, 500, "声音描述"), (preview_text, 15, 200, "试听词"),
    ):
        if not isinstance(value, str) or len(value.strip()) < minimum or len(value) > maximum:
            raise VoiceDesignError(f"{label}须为 {minimum}–{maximum} 个字符。")
        # Allow punctuation and figures in Chinese / English speech, not arbitrary scripts.
        letters = r"[A-Za-z\u3400-\u4dbf\u4e00-\u9fff]"
        if not re.search(letters, value) or any(
            not (re.fullmatch(letters, c) or c in "\n\r\t" or unicodedata.category(c) in {"Nd", "Zs"}
                 or unicodedata.category(c).startswith("P") or c in "+=￥$℃°")
            for c in value
        ):
            raise VoiceDesignError(f"{label}仅支持中文和英文。")


def _post(conn: Connection, body: dict, *, creating: bool) -> dict:
    ambiguous = VoiceDesignUnknown(_UNKNOWN) if creating else VoiceDesignError(_QUERY_ERROR)
    try:
        response = requests.post(
            f"https://{conn.host}{_CUSTOM_PATH}", json=body, timeout=(15, 180),
            headers={"Authorization": f"Bearer {conn.api_key}", "Content-Type": "application/json"},
            allow_redirects=False,
        )
        status = response.status_code
        if status in {400, 401, 402, 403, 404, 422, 429}:
            raise VoiceDesignError(f"百炼拒绝了音色{'创建' if creating else '查询'}请求（HTTP {status}），"
                                   "请核对业务空间、权限、参数和音色名额。")
        if status != 200:
            raise ambiguous
        result = response.json()
    except (requests.RequestException, ValueError, OSError):
        raise ambiguous from None
    if not isinstance(result, dict) or not isinstance(result.get("output"), dict):
        raise ambiguous
    return result


def _identifier(value: object) -> str:
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def create(conn: Connection, voice_prompt: str, preview_text: str, prefix: str, language: str) -> dict:
    validate_text(voice_prompt, preview_text)
    if not isinstance(prefix, str) or not re.fullmatch("[A-Za-z0-9]{1,10}", prefix):
        raise VoiceDesignError("音色前缀须为 1–10 位英文字母或数字。")
    if language not in ("zh", "en"):
        raise VoiceDesignError("音色设计语言须为 zh 或 en。")
    result = _post(conn, {
        "model": "voice-enrollment",
        "input": {
            "action": "create_voice", "target_model": TARGET_MODEL, "prefix": prefix,
            "voice_prompt": voice_prompt, "preview_text": preview_text, "language_hints": [language],
        },
        "parameters": {"sample_rate": _SAMPLE_RATE, "response_format": "wav"},
    }, creating=True)
    output = result["output"]
    voice_id = _identifier(output.get("voice_id"))
    if not voice_id:
        raise VoiceDesignUnknown(_UNKNOWN)
    # Return the ID before validation / persistence of the optional preview. A broken
    # preview or unexpected model must not turn a created voice into a new submission.
    preview = output.get("preview_audio")
    data = ""
    if (isinstance(preview, dict) and isinstance(preview.get("data"), str)
            and preview.get("sample_rate", _SAMPLE_RATE) == _SAMPLE_RATE
            and preview.get("response_format", "wav") == "wav"):
        data = preview["data"]
    return {
        "voice_id": voice_id, "request_id": _identifier(result.get("request_id")),
        "target_model": _identifier(output.get("target_model", TARGET_MODEL)) or "unknown",
        "preview_data": data,
    }


def query(conn: Connection, voice_id: str) -> str:
    if not _identifier(voice_id):
        raise VoiceDesignError("缺少有效的百炼音色标识。")
    result = _post(conn, {
        "model": "voice-enrollment", "input": {"action": "query_voice", "voice_id": voice_id},
    }, creating=False)
    output = result["output"]
    if (output.get("voice_id") != voice_id or output.get("target_model") != TARGET_MODEL
            or output.get("status") not in ("DEPLOYING", "OK", "UNDEPLOYED")):
        raise VoiceDesignError(_QUERY_ERROR)
    return output["status"]


def validate_preview(data: str) -> tuple[bytes, float]:
    """Check RIFF chunk lengths and PCM framing without re-encoding or trimming."""
    error = "百炼试听缺失或不是完整的 24 kHz WAV；已保留音色，不会自动重建或补配。"
    if not isinstance(data, str) or not data or len(data) > 16 * 1024 * 1024:
        raise VoiceDesignError(error)
    try:
        raw = base64.b64decode(data, validate=True)
    except ValueError:
        raise VoiceDesignError(error) from None
    if (raw[:4] != b"RIFF" or raw[8:12] != b"WAVE"
            or int.from_bytes(raw[4:8], "little") != len(raw) - 8):
        raise VoiceDesignError(error)
    pos, byte_rate, payload_size = 12, 0, 0
    while pos + 8 <= len(raw):
        tag, size = struct.unpack_from("<4sI", raw, pos)
        pos += 8
        if pos + size > len(raw):
            raise VoiceDesignError(error)
        if tag == b"fmt ":
            if byte_rate or size < 16:
                raise VoiceDesignError(error)
            fmt = struct.unpack_from("<HHIIHH", raw, pos)
            if fmt != (1, 1, _SAMPLE_RATE, _SAMPLE_RATE * 2, 2, 16):
                raise VoiceDesignError(error)
            byte_rate = fmt[3]
        elif tag == b"data":
            if not byte_rate or payload_size or not size or size % 2:
                raise VoiceDesignError(error)
            payload_size = size
        pos += size + size % 2
    if pos != len(raw) or not payload_size:
        raise VoiceDesignError(error)
    return raw, payload_size / byte_rate
