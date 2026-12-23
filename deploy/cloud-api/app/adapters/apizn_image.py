"""APIZN GPT Image 2.5 only. Synchronous upstream, never retry a POST implicitly."""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import socket
import time
from urllib.parse import urlparse

import httpx

from ..apizn_contract import MODEL, SIZES
from ..config import settings
from ..exceptions import ServiceError

BASE_URL = "https://ai.apizn.com"


def image_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ServiceError("APIZN_IMAGE_INVALID", "只支持 PNG、JPEG、WebP 图片", 415)


def verified_image_type(data: bytes) -> str:
    """Never commit or charge for an empty, truncated or animated response."""
    from io import BytesIO
    from PIL import Image

    try:
        content_type = image_type(data)
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as im:
            if im.width * im.height > 16_777_216 or getattr(im, "is_animated", False):
                raise ValueError
            im.verify()
        with Image.open(BytesIO(data)) as im:
            im.load()
        return content_type
    except (ServiceError, OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ServiceError("APIZN_RESULT_INVALID", "智纽返回的图片无法完整解码", 502) from None


class ApiznImageAdapter:
    def configured(self):
        return bool(settings.apizn_image_api_keys) and settings.apizn_image_price_cny > 0

    def _key(self, slot):
        if not self.configured() or not 0 <= slot < len(settings.apizn_image_api_keys):
            raise ServiceError("APIZN_NOT_CONFIGURED", "APIZN 尚未配置", 503)
        return settings.apizn_image_api_keys[slot]

    def _request(self, method, path, *, slot, **kwargs):
        limit = settings.apizn_image_max_bytes * 2 + 1024 * 1024
        started = time.monotonic()
        try:
            with httpx.Client(timeout=httpx.Timeout(settings.apizn_image_timeout_seconds, connect=15),
                              follow_redirects=False, trust_env=False) as client:
                with client.stream(method, BASE_URL + path,
                                   headers={"Authorization": "Bearer " + self._key(slot)}, **kwargs) as response:
                    if response.status_code != 200:
                        code = response.status_code
                        category = "APIZN_OUTCOME_UNKNOWN" if code >= 500 else "APIZN_UPSTREAM_REJECTED"
                        # Never include upstream bodies/headers: they can contain keys or image URLs.
                        raise ServiceError(category, "APIZN 请求未完成", 502, {"upstream_status": code})
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit or time.monotonic() - started > settings.apizn_image_timeout_seconds:
                            raise ServiceError("APIZN_OUTCOME_UNKNOWN", "APIZN 响应超时或超过大小限制", 502)
                        chunks.append(chunk)
            payload = json.loads(b"".join(chunks))
            if not isinstance(payload, dict):
                raise ValueError
            return payload
        except httpx.HTTPError:
            raise ServiceError("APIZN_OUTCOME_UNKNOWN", "APIZN 连接中断，未自动重新提交", 502) from None
        except (ValueError, UnicodeError):
            raise ServiceError("APIZN_OUTCOME_UNKNOWN", "APIZN 返回格式无效，未自动重新提交", 502) from None

    def models(self, *, slot=0):
        data = self._request("GET", "/v1/models", slot=slot).get("data", [])
        if not isinstance(data, list):
            raise ServiceError("APIZN_MODELS_INVALID", "APIZN 模型列表无效", 502)
        return sorted({row["id"] for row in data if isinstance(row, dict)
                       and isinstance(row.get("id"), str)
                       and row["id"] == MODEL})

    def _download(self, url):
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (parsed.scheme != "https" or parsed.username or parsed.password
                or parsed.port not in (None, 443)
                or host not in settings.apizn_image_download_hosts):
            raise ServiceError("APIZN_RESULT_HOST_DENIED", "APIZN 图片下载域名未配置", 502)
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
                raise ServiceError("APIZN_RESULT_HOST_DENIED", "图片下载地址无效", 502)
            # Signed output URLs receive NO APIZN authorization, and redirects are not followed.
            started = time.monotonic()
            with httpx.stream("GET", url, timeout=60, follow_redirects=False, trust_env=False) as response:
                if response.status_code != 200:
                    raise ServiceError("APIZN_RESULT_DOWNLOAD_FAILED", "图片转存失败", 502)
                parts, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > settings.apizn_image_max_bytes or time.monotonic() - started > 60:
                        raise ServiceError("APIZN_RESULT_TOO_LARGE", "图片超过大小限制", 502)
                    parts.append(chunk)
                return b"".join(parts)
        except (httpx.HTTPError, OSError, ValueError):
            raise ServiceError("APIZN_RESULT_DOWNLOAD_FAILED", "图片转存失败", 502) from None

    def generate(self, *, slot, payload, references):
        if payload.get("provider") != "apizn" or payload.get("model") != MODEL or payload.get("size") not in SIZES.values():
            raise ServiceError("APIZN_REQUEST_INVALID", "智纽任务的渠道、模型或尺寸不匹配", 422)
        if len(references) > 4:
            raise ServiceError("APIZN_REQUEST_INVALID", "最多支持 4 张参考图", 422)
        body = {key: payload[key] for key in ("model", "prompt", "size")}
        body.update(response_format="b64_json", n=1)
        if references:
            # Multipart field names follow the OpenAI Images edit protocol.
            files = []
            for i, data in enumerate(references):
                mime = image_type(data)
                name = f"reference-{i}.{mime.split('/')[1]}"
                files.append(("image" if len(references) == 1 else "image[]", (name, data, mime)))
            result = self._request("POST", "/v1/images/edits", slot=slot, data=body, files=files)
        else:
            result = self._request("POST", "/v1/images/generations", slot=slot, json=body)
        items = result.get("data")
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise ServiceError("APIZN_RESULT_INVALID", "APIZN 未返回单张图片", 502)
        item = items[0]
        encoded = item.get("b64_json")
        if isinstance(encoded, str) and encoded:
            if len(encoded) > (settings.apizn_image_max_bytes + 2) // 3 * 4:
                raise ServiceError("APIZN_RESULT_TOO_LARGE", "图片超过大小限制", 502)
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise ServiceError("APIZN_RESULT_INVALID", "APIZN 图片编码无效", 502) from None
        elif isinstance(item.get("url"), str):
            data = self._download(item["url"])
        else:
            raise ServiceError("APIZN_RESULT_INVALID", "APIZN 未返回图片内容", 502)
        if not data or len(data) > settings.apizn_image_max_bytes:
            raise ServiceError("APIZN_RESULT_INVALID", "APIZN 图片大小无效", 502)
        return data, verified_image_type(data)


apizn_image = ApiznImageAdapter()
