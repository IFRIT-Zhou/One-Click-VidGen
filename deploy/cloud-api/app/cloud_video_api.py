"""Authenticated, metered H3 queue. GPU execution belongs to a separate worker.

Quotes freeze the price; job submission reserves credits and terminal states settle them.
No remote URL fetch or caller-supplied ComfyUI graph is allowed.
Enable explicitly with CLOUD_VIDEO_ENABLED=1; optionally restrict account IDs with
CLOUD_VIDEO_TEST_USER_IDS (comma-separated). Storage must not be served statically.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import re
import secrets
import tempfile
import uuid
import wave
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import DateTime, Float, Integer, JSON, String, Text, UniqueConstraint, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base
from .deps import CurrentUser, Db
from .models import User
from . import h3_billing, h3_tela_protocol as tela

router = APIRouter(prefix="/api/v1/cloud/video", tags=["cloud-video-test"])
MODEL = "minimax-h3"
REVISION = "h3-fast-linux-v1"
MAX_VIDEO_PIXELS = 1664 * 936
RESOLUTIONS = ((1664, 936), (936, 1664), (1536, 864), (864, 1536), (1280, 720), (720, 1280), (512, 512), (640, 384), (384, 640))
DEFAULT_RESOLUTIONS = {"landscape": {"width": 1664, "height": 936},
                       "portrait": {"width": 936, "height": 1664}}
TERMINAL = {"succeeded", "failed", "cancelled"}
MAX_UPLOAD = 20 * 1024 * 1024
MAX_AUDIO_UPLOAD = 2 * 1024 * 1024
MAX_PIXELS = 16_000_000


def utcnow():
    return datetime.now(timezone.utc)


def identifier(prefix):
    return f"{prefix}_{uuid.uuid4().hex}"


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class CloudVideoAsset(Base):
    __tablename__ = "cloud_video_assets"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="image")
    storage_key: Mapped[str] = mapped_column(String(160))
    sha256: Mapped[str] = mapped_column(String(64))
    byte_size: Mapped[int] = mapped_column(Integer)
    width: Mapped[int] = mapped_column(Integer)
    height: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CloudVideoQuote(Base):
    __tablename__ = "cloud_video_quotes"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), index=True)
    spec: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CloudVideoJob(Base):
    __tablename__ = "cloud_video_jobs"
    __table_args__ = (UniqueConstraint("user_id", "client_job_id", name="uq_cloud_video_client"),
                     UniqueConstraint("quote_id", name="uq_cloud_video_quote"))
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(40), index=True)
    quote_id: Mapped[str] = mapped_column(String(48))
    client_job_id: Mapped[str] = mapped_column(String(128))
    spec: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24), default="queued", index=True)
    progress: Mapped[float] = mapped_column(Float, default=0)
    lease_owner: Mapped[str | None] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    remote_prompt_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    result_path: Mapped[str | None] = mapped_column(String(256), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    timings: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def create_schema(engine):
    Base.metadata.create_all(engine, tables=[CloudVideoAsset.__table__, CloudVideoQuote.__table__, CloudVideoJob.__table__])


def feature_enabled(user):
    allowed = {v.strip() for v in os.environ.get("CLOUD_VIDEO_TEST_USER_IDS", "").split(",") if v.strip()}
    return os.environ.get("CLOUD_VIDEO_ENABLED", "0") == "1" and (not allowed or user.id in allowed)


def require_enabled(user):
    if not feature_enabled(user):
        raise HTTPException(503, "H3 测试功能暂未向当前账号开放")


def storage_path(key):
    if not re.fullmatch(r"(?:assets/h3asset_[0-9a-f]{32}\.(?:png|wav)|results/h3job_[0-9a-f]{32}\.mp4)", key):
        raise ValueError("Invalid H3 storage key")
    root = Path(os.environ.get("CLOUD_VIDEO_STORAGE_DIR", "/var/lib/cloud-api/h3")).resolve()
    target = (root / key).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Invalid H3 storage path")
    return target


def save_bytes(key, data):
    target = storage_path(key)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
    fd, temporary = tempfile.mkstemp(prefix=".upload-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o640)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class VideoSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    prompt: str = Field(min_length=1, max_length=12000)
    reference_image_asset_id: str = Field(pattern=r"^h3asset_[0-9a-f]{32}$")
    reference_audio_asset_id: str | None = Field(default=None, pattern=r"^h3asset_[0-9a-f]{32}$")
    width: int
    height: int
    duration_seconds: float = Field(gt=0, le=14, allow_inf_nan=False)
    seed: int | None = Field(default=None, ge=0, le=2**32 - 1)
    reference_audio_lipsync: StrictBool | None = None

    @model_validator(mode="before")
    @classmethod
    def check_tela(cls, data):
        return tela.validate_request(data)


class QuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: VideoSpec


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quote_id: str = Field(pattern=r"^h3quote_[0-9a-f]{32}$")
    client_job_id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


def normalize_spec(spec):
    if spec.width <= 0 or spec.height <= 0 or spec.width * spec.height > MAX_VIDEO_PIXELS:
        raise HTTPException(422, "H3 output exceeds the 1664 x 936 total-pixel limit")
    if (spec.width, spec.height) not in RESOLUTIONS:
        raise HTTPException(422, "Unsupported H3 resolution")
    prompt = spec.prompt.strip()
    if not prompt:
        raise HTTPException(422, "Prompt must not be empty")
    frames = math.ceil(spec.duration_seconds * 24)
    frames += (5 - frames) % 17
    return {**spec.model_dump(exclude_none=True), "prompt": prompt, "model": MODEL, "workflow_revision": REVISION,
            "fps": 24, "num_frames": frames, "seed": spec.seed if spec.seed is not None else secrets.randbelow(2**32),
            "actual_duration_seconds": frames / 24}


def owned_job(db, user, job_id, lock=False):
    statement = select(CloudVideoJob).where(CloudVideoJob.id == job_id, CloudVideoJob.user_id == user.id)
    job = db.scalar(statement.with_for_update() if lock else statement)
    if job is None:
        raise HTTPException(404, "Video job not found")
    return job


def snapshot(job, db=None):
    stage, message = {
        'queued': ('queued', '云端排队中，尚未派发到 GPU 节点'),
        'running': ('dispatching', '正在派发到 GPU 节点，尚未确认视频引擎接收'),
        'cancelling': ('cancelling', '正在停止原任务，请勿重复提交'),
        'succeeded': ('completed', '视频已生成，等待客户端下载'),
        'failed': ('failed', job.error_message or '视频生成失败，请查看错误详情'),
        'cancelled': ('cancelled', '视频任务已取消'),
    }.get(job.status, (job.status, '正在核对云端任务状态'))
    if job.status == 'running' and job.remote_prompt_id:
        stage, message = 'node_processing', 'GPU 节点已接收，正在加载模型或生成视频'
    if job.status == 'running' and job.heartbeat_at and (utcnow() - aware(job.heartbeat_at)).total_seconds() > 90:
        stage, message = 'reconnecting', '执行状态暂未更新，正在核对节点连接；请勿重复提交'
    row = {"job_id": job.id, "client_job_id": job.client_job_id, "status": job.status,
            "stage": stage, "message": message,
            "spec": job.spec, "progress": job.progress, "credits": h3_billing.frozen(job.spec)["credits"],
            "test_mode": not bool(job.spec.get("_billing")), "pricing": h3_billing.frozen(job.spec),
            "error": {"code": job.error_code, "message": job.error_message} if job.error_code else None,
            "result_url": f"/api/v1/cloud/video/jobs/{job.id}/result" if job.status == "succeeded" else None,
            "timings": job.timings, "created_at": job.created_at, "started_at": job.started_at,
            "finished_at": job.finished_at}
    return tela.receipt(row, db, job)


@router.get("/pricing")
def public_pricing():
    """Public price information; never expose account or node configuration."""
    from fastapi.responses import JSONResponse
    rates = h3_billing.pricing()
    return JSONResponse({"model": MODEL, "pricing": rates,
                         "examples": [{"seconds": seconds, "credits": h3_billing.price(seconds, rates=rates)["credits"]}
                                      for seconds in (10, 12, 14)]},
                        headers={"Cache-Control": "no-store"})


def _legacy_capabilities(user):
    return {"enabled": feature_enabled(user), "test_mode": False, "pricing": h3_billing.pricing(), "model": MODEL,
            "workflow_revision": REVISION, "fps": 24, "resolutions": [{"width": w, "height": h} for w, h in RESOLUTIONS],
            "default_resolutions": DEFAULT_RESOLUTIONS,
            "max_output_pixels": MAX_VIDEO_PIXELS,
            "duration_seconds": {"min": 2, "max": 14}, "duration_policy": "server",
            "duration_limit_enforced": True, "audio_supported": feature_enabled(user) and audio_enabled(user),
            "max_upload_bytes": MAX_UPLOAD, "frame_divisor": 17, "frame_remainder": 5,
            "frame_rule": {"divisor": 17, "remainder": 5}}


def _queue_full(db, user):
    count = db.scalar(select(func.count()).select_from(CloudVideoJob).where(
        CloudVideoJob.user_id == user.id, CloudVideoJob.status.not_in(TERMINAL)))
    return count >= int(os.environ.get("CLOUD_VIDEO_MAX_PENDING_PER_USER", "6"))


@router.get("/capabilities")
def capabilities(user: CurrentUser, db: Db, tela_protocol: str | None = None):
    legacy = _legacy_capabilities(user)
    # Old clients submit legacy quotes even when the account is enrolled in Tela.
    if tela_protocol != tela.ROUTE["protocol"]:
        return legacy
    return tela.capabilities(legacy, user,
                             queue_full=tela.enrolled(user) and _queue_full(db, user))


def _check_tela(user, spec):
    # Do not reload prices while accepting an unexpired, already frozen quote.
    caps = tela.capabilities({"enabled": feature_enabled(user), "audio_supported": audio_enabled(user)}, user)
    tela.check_spec(spec, caps)


def audio_enabled(user):
    enabled = os.getenv("CLOUD_VIDEO_AUDIO_ENABLED", os.getenv("CLOUD_VIDEO_REFERENCE_AUDIO_ENABLED", "0"))
    allow = {x.strip() for x in os.getenv("CLOUD_VIDEO_REFERENCE_AUDIO_TEST_USER_IDS", "").split(",") if x.strip()}
    return enabled == "1" and (not allow or str(user.id) in allow)


def reference_audio_frames(data):
    if len(data) > MAX_AUDIO_UPLOAD:
        raise HTTPException(413, "参考音频超过 2 MiB")
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            frames = wav.getnframes()
            if (wav.getnchannels() != 1 or wav.getsampwidth() != 2 or wav.getframerate() != 48000
                    or wav.getcomptype() != "NONE" or not 0 < frames <= 14 * 48000
                    or len(wav.readframes(frames)) != frames * 2):
                raise ValueError
            return frames
    except (ValueError, EOFError, wave.Error):
        raise HTTPException(422, "参考音频须为最长 14 秒的 48 kHz 单声道 16 位 PCM WAV") from None


def require_audio_asset(db, user, spec):
    identity = spec.get("reference_audio_asset_id")
    if not identity:
        return
    if not audio_enabled(user):
        raise HTTPException(503, "集群 H3 参考音频暂不可用")
    asset = db.get(CloudVideoAsset, identity)
    if asset is None or asset.user_id != user.id or asset.kind != "audio" or aware(asset.expires_at) <= utcnow():
        raise HTTPException(404, "参考音频不存在或已过期")
    try:
        with storage_path(asset.storage_key).open("rb") as stream:
            data = stream.read(MAX_AUDIO_UPLOAD + 1)
    except OSError:
        raise HTTPException(404, "参考音频不可用") from None
    if reference_audio_frames(data) > round(spec["duration_seconds"] * 48000):
        raise HTTPException(422, "参考音频长于本镜请求时长")


def normalize_reference_image(data):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as source:
                if source.format not in {"JPEG", "PNG", "WEBP"} or source.width * source.height > MAX_PIXELS:
                    raise HTTPException(422, "Only JPEG/PNG/WebP images up to 16 megapixels are supported")
                source.load()
                normalized = ImageOps.exif_transpose(source).convert("RGB")
                buffer = io.BytesIO()
                normalized.save(buffer, format="PNG")
                return buffer.getvalue(), *normalized.size
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise HTTPException(422, "Invalid reference image") from None


@router.post("/assets", status_code=201)
async def upload_asset(db: Db, user: CurrentUser, kind: Literal["image", "audio"] = Form(...), file: UploadFile = File(...)):
    require_enabled(user)
    limit = MAX_AUDIO_UPLOAD if kind == "audio" else MAX_UPLOAD
    chunks, total = [], 0
    try:
        if kind == "audio" and not audio_enabled(user):
            raise HTTPException(503, "集群 H3 参考音频暂不可用")
        while chunk := await file.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise HTTPException(413, "参考音频超过 2 MiB" if kind == "audio" else "Reference image exceeds 20 MiB")
            chunks.append(chunk)
    finally:
        await file.close()
    data = b"".join(chunks)
    if kind == "audio":
        frames = reference_audio_frames(data)
        width = height = 0  # The shared assets table stores image dimensions only.
        media = {"duration_seconds": frames / 48000, "sample_rate": 48000}
    else:
        data, width, height = normalize_reference_image(data)
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "Normalized reference image exceeds 20 MiB")
        media = {"width": width, "height": height}
    # Serializes per-account upload quota and job submission on PostgreSQL.
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    used = db.scalar(select(func.count()).select_from(CloudVideoAsset).where(
        CloudVideoAsset.user_id == user.id, CloudVideoAsset.kind == kind))
    if used >= int(os.environ.get("CLOUD_VIDEO_MAX_ASSETS_PER_USER", "500")):
        raise HTTPException(429, "H3 test asset quota reached")
    asset_id = identifier("h3asset")
    extension = "wav" if kind == "audio" else "png"
    key = f"assets/{asset_id}.{extension}"
    save_bytes(key, data)
    asset = CloudVideoAsset(id=asset_id, user_id=user.id, kind=kind, storage_key=key,
                            sha256=hashlib.sha256(data).hexdigest(), byte_size=len(data), width=width, height=height,
                            expires_at=utcnow() + timedelta(days=7))
    try:
        db.add(asset)
        db.commit()
    except Exception:
        db.rollback()
        storage_path(key).unlink(missing_ok=True)
        raise
    return {"asset_id": asset.id, "kind": kind, **media, "expires_at": asset.expires_at}


@router.post("/quotes", status_code=201)
def quote(body: QuoteRequest, db: Db, user: CurrentUser):
    require_enabled(user)
    spec = normalize_spec(body.spec)
    native = "reference_audio_lipsync" in spec
    if native:
        spec.update(tela.ROUTE)
        _check_tela(user, spec)
        if _queue_full(db, user):
            raise HTTPException(429, "当前账户集群任务已满，暂不接受新报价")
    spec["_billing"] = h3_billing.price(spec["duration_seconds"])
    asset = db.scalar(select(CloudVideoAsset).where(CloudVideoAsset.id == spec["reference_image_asset_id"], CloudVideoAsset.user_id == user.id))
    if asset is None or asset.kind != "image" or aware(asset.expires_at) <= utcnow() or not storage_path(asset.storage_key).is_file():
        raise HTTPException(404, "Reference image not found or expired")
    require_audio_asset(db, user, spec)
    record = CloudVideoQuote(id=identifier("h3quote"), user_id=user.id, spec=spec, expires_at=utcnow() + timedelta(minutes=15))
    db.add(record)
    db.commit()
    response = {"quote_id": record.id, "spec": record.spec, "credits": h3_billing.frozen(record.spec)["credits"],
                "test_mode": False, "pricing": h3_billing.frozen(record.spec), "expires_at": aware(record.expires_at)}
    if native:
        response.update(unit=tela.UNIT, available_credits=tela.available(db, user.id))
    return response


@router.post("/jobs", status_code=201)
def create_job(body: JobRequest, db: Db, user: CurrentUser,
               idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")):
    require_enabled(user)
    db.scalar(select(User).where(User.id == user.id).with_for_update())
    client_id = body.client_job_id or identifier("h3client")
    existing = db.scalar(select(CloudVideoJob).where(CloudVideoJob.user_id == user.id, CloudVideoJob.client_job_id == client_id))
    if existing:
        if existing.quote_id != body.quote_id:
            raise HTTPException(409, "client_job_id already used for a different quote")
        tela.check_identity(existing.spec, body.client_job_id, idempotency_key)
        return snapshot(existing, db)
    record = db.scalar(select(CloudVideoQuote).where(CloudVideoQuote.id == body.quote_id, CloudVideoQuote.user_id == user.id).with_for_update())
    if record is None:
        raise HTTPException(404, "Quote not found")
    tela.check_identity(record.spec, body.client_job_id, idempotency_key)
    existing = db.scalar(select(CloudVideoJob).where(CloudVideoJob.quote_id == record.id))
    if existing:
        if body.client_job_id is not None and existing.client_job_id != client_id:
            raise HTTPException(409, "Quote already submitted with a different client_job_id")
        return snapshot(existing, db)
    native = "reference_audio_lipsync" in record.spec
    if aware(record.expires_at) <= utcnow():
        if native:
            return tela.rejected(422, "QUOTE_EXPIRED", "报价已过期，请重新确认")
        raise HTTPException(409, "Quote expired; request a new quote")
    if native:
        _check_tela(user, record.spec)
        if not record.spec.get("_billing"):
            raise HTTPException(409, "Tela 报价缺少冻结费率")
    if record.spec['width'] * record.spec['height'] > MAX_VIDEO_PIXELS:
        raise HTTPException(422, "H3 output exceeds the 1664 x 936 total-pixel limit; request a new quote")
    asset = db.get(CloudVideoAsset, record.spec["reference_image_asset_id"])
    if native and asset and aware(asset.expires_at) <= utcnow():
        raise HTTPException(404, "Reference image expired")
    if asset is None or asset.kind != "image" or asset.user_id != user.id or not storage_path(asset.storage_key).is_file():
        raise HTTPException(404, "Reference image unavailable")
    require_audio_asset(db, user, record.spec)
    if _queue_full(db, user):
        if native:
            return tela.rejected(429, "CONCURRENCY_FULL", "当前账户集群任务已满")
        raise HTTPException(429, "Too many pending H3 test jobs")
    job = CloudVideoJob(id=identifier("h3job"), user_id=user.id, quote_id=record.id, client_job_id=client_id, spec=dict(record.spec), status="queued")
    db.add(job)
    try:
        h3_billing.reserve(db, job)
        db.commit()
    except HTTPException as exc:
        db.rollback()
        if native and exc.status_code == 409 and exc.detail == "Insufficient credits":
            return tela.rejected(402, "INSUFFICIENT_CREDITS", "可用积分不足")
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Submission conflict; look up client_job_id before retrying") from None
    return snapshot(job, db)


@router.get("/jobs/by-client-id/{client_job_id}")
def get_by_client(client_job_id: str, db: Db, user: CurrentUser):
    job = db.scalar(select(CloudVideoJob).where(CloudVideoJob.user_id == user.id, CloudVideoJob.client_job_id == client_job_id))
    if job is None:
        raise HTTPException(404, "Video job not found")
    return snapshot(job, db)


@router.get("/jobs/{job_id}")
def get_job(job_id: str, db: Db, user: CurrentUser):
    return snapshot(owned_job(db, user, job_id), db)


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, db: Db, user: CurrentUser):
    job = owned_job(db, user, job_id, lock=True)
    if job.status == "queued":
        job.status, job.finished_at = "cancelled", utcnow()
    elif job.status == "running":
        job.status = "cancelling"
    h3_billing.settle(db, job)
    db.commit()
    return snapshot(job, db)


@router.get("/jobs/{job_id}/result")
def result(job_id: str, db: Db, user: CurrentUser):
    job = owned_job(db, user, job_id)
    if job.status != "succeeded" or not job.result_path:
        raise HTTPException(409, "Video result is not ready")
    if job.result_path != f"results/{job.id}.mp4":
        raise HTTPException(404, "Video result unavailable")
    path = storage_path(job.result_path)
    if not path.is_file():
        raise HTTPException(404, "Video result unavailable")
    tela.check_download(job, path)
    return FileResponse(path, media_type="video/mp4", filename=f"{job.id}.mp4", headers={"Cache-Control": "private, no-store"})
