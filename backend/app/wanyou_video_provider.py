"""WanYou API (lxmone.xyz) async video protocol using OCV's durable paid-task lifecycle."""
from __future__ import annotations

import base64
import mimetypes
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from module6_dynamic_video import (
    DynamicVideoTaskFailed,
    DynamicVideoTaskUnknown,
    RunningHubVideoProvider,
    _stop_if_requested,
    validate_request,
    validate_video_file,
)


DEFAULT_WANYOU_BASE_URL = "https://lxmone.xyz"
DEFAULT_WANYOU_SUBMIT_PATH = "/v1/videos"
DEFAULT_WANYOU_QUERY_PATH = "/v1/videos"
DEFAULT_WANYOU_MODEL = "seedance2.5-720s"
FALLBACK_WANYOU_VIDEO_MODELS = (
    "seedance2.5-720s",
    "seedance2.5-480s",
    "seedance-2.0-fast",
    "wan3.0-video",
    "minimax-h3-8s",
    "minimax-h3-15s",
    "kling-4.5",
)

_NATIVE_ASSETS_MODELS = frozenset({
    "seedance2.5-480",
    "seedance2.5-480s",
    "seedance2.5-720",
    "seedance2.5-720s",
    "seedance2.5-720c",
})

_PROTOCOL_B_MODELS = frozenset({
    "seedance-2-0-hc",
    "seedance-2-0-fast-hc",
    "seedance-2-0-mini-hc",
    "seedance-2-5-hc",
    "minimax-h3-b",
    "minimax-h3-c",
    "grok-imagine-video-1.5-fast",
    "grok-imagine-video-1.5-lite",
    "grok-imagine-video-1.5（按次）",
})


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(str(url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_v1_suffix(base_url: str) -> str:
    cleaned = str(base_url or DEFAULT_WANYOU_BASE_URL).strip().rstrip("/")
    if cleaned.lower().endswith("/v1"):
        cleaned = cleaned[:-3].rstrip("/")
    return cleaned or DEFAULT_WANYOU_BASE_URL


def fetch_wanyou_video_models(
    base_url: str = DEFAULT_WANYOU_BASE_URL,
    *,
    timeout: float = 6.0,
    session: requests.Session | None = None,
) -> list[str]:
    """Fetch currently available video models from lxmone.xyz zero-auth catalog."""
    parsed = urlsplit(_strip_v1_suffix(base_url))
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return list(FALLBACK_WANYOU_VIDEO_MODELS)
    catalog_url = f"{parsed.scheme}://{parsed.netloc}/api/v1/docs/model-catalog"
    client = session or requests
    try:
        resp = client.get(catalog_url, headers={"Accept": "application/json"}, timeout=timeout)
        try:
            if not resp.ok:
                return list(FALLBACK_WANYOU_VIDEO_MODELS)
            body = resp.json()
        finally:
            resp.close()
    except (requests.RequestException, ValueError, TypeError):
        return list(FALLBACK_WANYOU_VIDEO_MODELS)

    data = body.get("data") if isinstance(body, dict) and isinstance(body.get("data"), dict) else body
    raw_models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(raw_models, list):
        return list(FALLBACK_WANYOU_VIDEO_MODELS)

    names: list[str] = []
    for row in raw_models:
        if not isinstance(row, dict):
            continue
        if row.get("available") is not True or row.get("purpose") != "video":
            continue
        model_name = str(row.get("name") or row.get("id") or "").strip()
        if model_name and model_name not in names:
            names.append(model_name)
    return names or list(FALLBACK_WANYOU_VIDEO_MODELS)


def _ensure_seedance_image_tags(prompt: str, image_count: int) -> str:
    text = (prompt or "").strip()
    missing = [
        f"@image{idx}"
        for idx in range(1, image_count + 1)
        if not re.search(rf"@(?:image|图)\s*{idx}(?!\d)", text, re.IGNORECASE)
    ]
    if not missing:
        return text
    prefix = f"以 {'、'.join(missing)} 为参考，"
    return f"{prefix}{text}" if text else prefix


def _extract_task_id(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    for key in ("id", "task_id", "video_id"):
        value = str(body.get(key) or "").strip()
        if value:
            return value
    nested = body.get("data")
    if isinstance(nested, dict):
        for key in ("id", "task_id", "video_id"):
            value = str(nested.get(key) or "").strip()
            if value:
                return value
    return ""


def _extract_video_url(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    for key in ("url", "video_url", "content_url"):
        value = body.get(key)
        if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
            return value.strip()
    for container_key in ("content", "output", "metadata", "data", "result"):
        container = body.get(container_key)
        if isinstance(container, dict):
            for key in ("video_url", "url", "content_url"):
                value = container.get(key)
                if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
                    return value.strip()
    return None


def _extract_error_message(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or "").strip()
        if msg:
            return msg
    elif isinstance(err, str) and err.strip():
        return err.strip()
    return str(body.get("message") or body.get("detail") or "").strip()


class WanYouVideoProvider(RunningHubVideoProvider):
    """Unified async video provider for WanYou API (lxmone.xyz)."""

    def __init__(self, *args, model: str = DEFAULT_WANYOU_MODEL, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.model = (str(model or DEFAULT_WANYOU_MODEL).strip() or DEFAULT_WANYOU_MODEL)

    @property
    def identity(self) -> dict[str, str]:
        return {**super().identity, "protocol": "wanyou", "model": self.model}

    def _join_root(self, path: str) -> str:
        root = _strip_v1_suffix(self.base_url)
        cleaned = "/" + path.lstrip("/")
        return f"{root}{cleaned}"

    def _effective_submit_path(self) -> str:
        cleaned = "/" + self.submit_path.lstrip("/")
        if cleaned.rstrip("/") == DEFAULT_WANYOU_SUBMIT_PATH and self.model.lower() in _PROTOCOL_B_MODELS:
            return "/v1/videos/generations"
        return cleaned

    def _query_root_path(self) -> str:
        cleaned = "/" + self.query_path.lstrip("/")
        return cleaned.rstrip("/") or DEFAULT_WANYOU_QUERY_PATH

    def submit(self, request, *, should_stop=None, before_submit=None):
        validate_request(request)
        _stop_if_requested(should_stop)

        lower_model = self.model.lower()
        if lower_model in _NATIVE_ASSETS_MODELS:
            assets: list[dict[str, str]] = []
            for path in request.image_paths:
                _stop_if_requested(should_stop)
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                assets.append({"category": "image", "data_base64": encoded})
            if not assets:
                raise DynamicVideoTaskFailed(
                    f"模型 {self.model} 需要至少 1 张参考图，或改用 wan3.0-video / minimax-h3-8s 进行纯文生视频",
                    status="REJECTED",
                )
            payload: dict[str, Any] = {
                "model": self.model,
                "prompt": _ensure_seedance_image_tags(request.prompt.strip(), len(assets)),
                "duration": request.duration,
                "size": request.ratio,
                "assets": assets,
            }
        else:
            data_urls: list[str] = []
            for path in request.image_paths:
                _stop_if_requested(should_stop)
                mime = mimetypes.guess_type(path.name)[0] or "image/png"
                encoded = base64.b64encode(path.read_bytes()).decode("ascii")
                data_urls.append(f"data:{mime};base64,{encoded}")
            payload = {
                "model": self.model,
                "prompt": request.prompt.strip(),
                "duration": request.duration,
                "seconds": str(request.duration),
                "aspect_ratio": request.ratio,
                "resolution": request.resolution,
                "generate_audio": bool(request.generate_audio),
            }
            if data_urls:
                payload["reference_images"] = data_urls
            if request.seed is not None and request.seed >= 0:
                payload["seed"] = request.seed

        _stop_if_requested(should_stop)
        if before_submit:
            before_submit()

        response = self.session.post(
            self._join_root(self._effective_submit_path()),
            headers=self.headers,
            json=payload,
            timeout=120,
        )
        try:
            try:
                body = response.json()
            except ValueError as exc:
                raise DynamicVideoTaskUnknown(
                    f"万有引力 API 提交响应不是 JSON（HTTP {response.status_code}）"
                ) from exc
            task_id = _extract_task_id(body)
            if task_id:
                return {"task_id": task_id, "status": "SUBMITTED", "submitted_at": time.time()}
            message = (_extract_error_message(body) or "未返回任务编号").replace(self.api_key, "[redacted]")[:1000]
            if 400 <= response.status_code < 500 and response.status_code not in {408, 425, 429}:
                raise DynamicVideoTaskFailed(
                    f"万有引力 API 拒绝提交（HTTP {response.status_code}）：{message}",
                    status="REJECTED",
                )
            raise DynamicVideoTaskUnknown(
                f"万有引力 API 提交结果无法确认（HTTP {response.status_code}）：{message}"
            )
        finally:
            response.close()

    def query(self, task_id: str) -> dict[str, Any]:
        poll_url = self._join_root(self._query_root_path() + "/" + quote(task_id, safe=""))
        response = self.session.get(poll_url, headers=self.headers, timeout=60)
        try:
            try:
                body = response.json()
            except ValueError as exc:
                raise DynamicVideoTaskUnknown(
                    f"万有引力 API 任务查询响应不是 JSON（HTTP {response.status_code}）"
                ) from exc
            if not response.ok or not isinstance(body, dict):
                raise DynamicVideoTaskUnknown(f"万有引力 API 任务查询失败（HTTP {response.status_code}）")
            status = str(body.get("status") or "").strip().lower()
            mapped = {
                "completed": "SUCCESS",
                "succeeded": "SUCCESS",
                "success": "SUCCESS",
                "done": "SUCCESS",
                "failed": "FAILED",
                "error": "FAILED",
                "cancelled": "FAILED",
                "canceled": "FAILED",
                "expired": "FAILED",
                "queued": "QUEUED",
                "pending": "QUEUED",
                "submitted": "QUEUED",
                "running": "RUNNING",
                "in_progress": "RUNNING",
                "processing": "RUNNING",
            }.get(status, "UNKNOWN")
            result_url = _extract_video_url(body)
            if mapped == "SUCCESS" and not result_url:
                result_url = self._join_root(self._query_root_path() + "/" + quote(task_id, safe="") + "/content")
            error_message = _extract_error_message(body)
            raw = {**body, "errorMessage": error_message or None}
            return {"status": mapped, "result_url": result_url, "raw": raw}
        finally:
            response.close()

    def _needs_same_origin_auth(self, url: str) -> bool:
        parsed = urlsplit(str(url or "").strip())
        if not parsed.path.rstrip("/").endswith("/content"):
            return False
        return _origin_tuple(url) == _origin_tuple(self.base_url)

    def _download_with_auth(self, url: str, output: Path, *, should_stop=None) -> Path:
        _stop_if_requested(should_stop)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".part")
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with self.session.get(url, headers=headers, stream=True, timeout=300) as response:
            response.raise_for_status()
            with temporary.open("wb") as handle:
                for chunk in response.iter_content(1024 * 1024):
                    _stop_if_requested(should_stop)
                    if chunk:
                        handle.write(chunk)
        validate_video_file(temporary)
        _stop_if_requested(should_stop)
        temporary.replace(output)
        return output

    def download(self, url: str, output: Path, *, should_stop=None) -> Path:
        same_origin_content = self._needs_same_origin_auth(url)
        try:
            if same_origin_content:
                return self._download_with_auth(url, output, should_stop=should_stop)
            return super().download(url, output, should_stop=should_stop)
        except requests.exceptions.ProxyError:
            _stop_if_requested(should_stop)
            original = self.session
            with requests.Session() as direct:
                direct.trust_env = False
                self.session = direct
                try:
                    if same_origin_content:
                        return self._download_with_auth(url, output, should_stop=should_stop)
                    return super().download(url, output, should_stop=should_stop)
                finally:
                    self.session = original
