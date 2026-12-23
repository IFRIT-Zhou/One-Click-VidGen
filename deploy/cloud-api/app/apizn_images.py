"""Business contract and private artifact storage for the APIZN image channel."""
from __future__ import annotations

import os
import re
import tempfile
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .adapters.apizn_image import apizn_image, image_type
from .apizn_contract import MODEL, SIZES
from .config import settings
from .exceptions import ServiceError
from .models import ImagePoolJob, ImagePoolMedia, new_id
from .services import json_hash, reserve_image_pool_credits, wallet_for_update


def require_configured():
    if not apizn_image.configured():
        raise ServiceError("APIZN_NOT_CONFIGURED", "智纽号池或报价尚未启用，请手动选择稳定版", 503)


def price_quote(model, size):
    require_configured()
    if model != MODEL or size not in SIZES.values():
        raise ServiceError("APIZN_MODEL_SIZE_NOT_CONFIGURED", "智纽当前仅支持指定的 1K 画幅", 422)
    return {"credits": str(settings.apizn_image_price_cny), "currency": "CNY",
            "billing_mode": "fixed_per_image", "markup_percent": 0}


def catalog():
    configured = apizn_image.configured()
    remote = apizn_image.models() if configured else []
    return {"provider": "apizn", "configured": configured, "remote_models": remote,
            "models": [{"id": MODEL, "available": MODEL in remote,
                        "sizes": [{"size": size, **price_quote(MODEL, size)} for size in SIZES.values()]
                        if configured else []}],
            "billing_mode": "fixed_per_image", "max_images": 1,
            "reference_upload_provider": "apizn", "max_references": 4}


def storage_path(key):
    if not re.fullmatch(r"(?:reference|result)/[a-z]+_[0-9a-f]{32}\.bin", key):
        raise ServiceError("APIZN_ASSET_INVALID", "图片存储标识无效", 404)
    root = Path(settings.apizn_image_storage_dir).resolve()
    target = (root / key).resolve()
    if not target.is_relative_to(root):
        raise ServiceError("APIZN_ASSET_INVALID", "图片存储标识无效", 404)
    return target


def save_image(key, data):
    image_type(data)
    target = storage_path(key)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, temporary = tempfile.mkstemp(dir=target.parent, prefix=".image-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return key


def read_image(key):
    try:
        with storage_path(key).open("rb") as stream:
            data = stream.read(settings.apizn_image_max_bytes + 1)
    except OSError:
        raise ServiceError("APIZN_ASSET_MISSING", "图片文件不可用", 404) from None
    if len(data) > settings.apizn_image_max_bytes:
        raise ServiceError("APIZN_ASSET_INVALID", "图片超过大小限制", 413)
    return data


def resolve_references(db, user_id, urls):
    if len(urls) > 4:
        raise ServiceError("APIZN_REQUEST_INVALID", "智纽最多接受 4 张参考图", 422)
    keys = []
    for value in urls:
        path = urlparse(value).path
        match = re.fullmatch(r"/api/v1/image-pool/media/(imgasset_[0-9a-f]{32})", path)
        if not match:
            raise ServiceError("IMAGE_REFERENCE_NOT_ALLOWED", "参考图须先通过智纽渠道上传", 400)
        asset = db.scalar(select(ImagePoolMedia).where(
            ImagePoolMedia.id == match[1], ImagePoolMedia.user_id == user_id,
            ImagePoolMedia.provider == "apizn"))
        if not asset:
            raise ServiceError("IMAGE_ASSET_NOT_FOUND", "找不到该渠道的参考图", 404)
        keys.append(asset.upstream_url)
    return keys


def enqueue(db, user, payload, idempotency_key):
    if {"aspect_ratio", "resolution"} & payload.model_fields_set:
        raise ServiceError("APIZN_SIZE_REQUIRED", "APIZN 使用 size 指定尺寸，请勿传 aspectRatio/resolution", 422)
    model = payload.model or MODEL
    size = (payload.size or SIZES["16:9"]).lower().replace("×", "x")
    if not payload.prompt.strip():
        raise ServiceError("IMAGE_PROMPT_EMPTY", "图片描述不能为空", 422)
    request = {"provider": "apizn", "model": model, "size": size, "prompt": payload.prompt.strip(),
               "references": resolve_references(db, user.id, payload.image_urls)}
    digest = json_hash(request)
    if idempotency_key is not None and not idempotency_key.strip():
        idempotency_key = None
    if idempotency_key and payload.client_task_id and idempotency_key != payload.client_task_id:
        raise ServiceError("IDEMPOTENCY_CONFLICT", "Idempotency-Key 与 clientJobId 不一致", 409)
    key = idempotency_key or payload.client_task_id or new_id("imgreq")

    def existing_response():
        existing = db.scalar(select(ImagePoolJob).where(
            ImagePoolJob.user_id == user.id, ImagePoolJob.idempotency_key == key))
        if existing:
            if existing.provider != "apizn" or existing.request_hash != digest:
                raise ServiceError("IDEMPOTENCY_CONFLICT", "幂等键对应的请求内容不一致", 409)
            return response(existing)
        return None

    found = existing_response()
    if found:
        return found
    quote = price_quote(model, size)
    request["billing"] = quote  # Price snapshot is excluded from idempotency hash.
    wallet_for_update(db, user.id)  # Serialize quota and idempotency checks per user.
    found = existing_response()
    if found:
        return found
    active = db.scalar(select(func.count()).select_from(ImagePoolJob).where(
        ImagePoolJob.user_id == user.id, ImagePoolJob.status.in_(["queued", "submitting", "running"]))) or 0
    if active >= settings.image_pool_max_user_jobs:
        raise ServiceError("IMAGE_QUEUE_LIMIT", "图片队列已达上限", 429)
    job = ImagePoolJob(id=new_id("img"), user_id=user.id, provider="apizn", idempotency_key=key,
                       status="queued", request_json=request, request_hash=digest,
                       reserved_credits=Decimal(quote["credits"]))
    db.add(job)
    try:
        reserve_image_pool_credits(db, user_id=user.id, job_id=job.id, credits=job.reserved_credits)
        db.commit()
    except IntegrityError:
        db.rollback()
        found = existing_response()
        if found:
            return found
        raise
    except HTTPException as exc:
        db.rollback()
        if exc.status_code == 409:
            raise ServiceError("INSUFFICIENT_CREDITS", "积分不足", 402) from None
        raise
    return response(job)


def response(job):
    return {"code": 0, "data": {"taskId": job.id, "clientJobId": job.idempotency_key,
                                "provider": "apizn", "model": job.request_json["model"]},
            "reserved_credits": float(job.reserved_credits)}
