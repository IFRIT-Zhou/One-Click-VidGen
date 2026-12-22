"""Opt-in Tela 4+2 admission and receipts. No GPU operations in the HTTP process."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import func, select


ROUTE = dict(protocol="ocv-h3/1", engine="tela", recipe="4+2",
             workflow_revision="h3-tela42-linux-v1", model="minimax-h3")
SIZES = ((1280, 720), (720, 1280), (1664, 936), (936, 1664), (1536, 864),
         (864, 1536), (512, 512), (640, 384), (384, 640))
SECTIONS = ("subject_definitions", "summary", "retention_analysis", "detailed_description",
            "overall_soundscape", "non_diegetic_music")
UNIT = "积分"


def _setting(name, default=""):
    return {s.strip() for s in os.getenv("CLOUD_VIDEO_TELA42_" + name, default).split(",") if s.strip()}


def enrolled(user):
    return (os.getenv("CLOUD_VIDEO_TELA42_ENABLED") == "1"
            and (os.getenv("CLOUD_VIDEO_TELA42_ALL_USERS") == "1"
                 or str(user.id) in _setting("USER_IDS")))


def _fresh(path, seconds):
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
        stamp = row["time"]
        if type(stamp) in (float, int) and -5 <= time.time() - stamp <= seconds:
            return row
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return {}


def _health():
    directory = Path(os.getenv("GPU_SCHEDULER_STATE_DIR", "/var/lib/cloud-api/gpu-scheduler"))
    beat = _fresh(directory / "heartbeat.json", 30)
    node = _fresh(directory / "node-health.json", 45)
    # Empty/idle is normal for on-demand operation; h3_running is not readiness.
    if (beat.get("scheduler_ready") is not True or beat.get("queue_ready") is not True
            or node.get("reachable") is not True or node.get("tela42_ready") is not True
            or beat.get("h3_state") not in (None, "idle", "ready", "running", "starting")):
        return False
    if beat.get("policy") != "dedicated":
        return True
    # The dedicated scheduler can report idle despite a manual stop or a TTS
    # residency override. Do not accept paid jobs that cannot be dispatched.
    from .service_control import desired_state, list_pending
    node_ip = beat.get("h3_node")
    if not isinstance(node_ip, str) or beat.get("h3_state") is None:
        return False
    try:
        return (desired_state(node_ip, "h3", root=directory) is not False
                and desired_state(node_ip, "tts", root=directory) is not True
                and not any(row.get("node_ip") == node_ip for row in list_pending(root=directory)))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def capabilities(legacy, user, *, queue_full=False):
    if not legacy["enabled"] or not enrolled(user):
        return legacy
    modes = _setting("MODES", "image")
    enabled = [m for m in ("image", "rhythm", "lip") if m in modes
               and (m == "image" or legacy["audio_supported"])]
    selected = _setting("RESOLUTIONS", "1280x720")
    sizes = [dict(width=w, height=h) for w, h in SIZES if f"{w}x{h}" in selected]
    defaults = {}
    for size in sizes:
        orientation = "portrait" if size["height"] > size["width"] else "landscape"
        defaults.setdefault(orientation, size)
    ready = bool(enabled and sizes and _health())
    # Keep the route explicit during a transient outage: a Tela-aware client
    # must not silently send the same paid intent to a legacy renderer.
    return {**legacy, **ROUTE, "unit": UNIT, "node_ready": ready,
            "accepting_jobs": ready and not queue_full, "duration_policy": "fractional",
            "modes": enabled if ready else [], "resolutions": sizes if ready else [],
            "audio_supported": ready and any(m != "image" for m in enabled),
            "default_resolutions": defaults if ready else {}}


def validate_request(data):
    """Run before Pydantic coercion. Missing flag is the only legacy spelling."""
    if not isinstance(data, dict) or "reference_audio_lipsync" not in data:
        return data
    if (type(data["reference_audio_lipsync"]) is not bool
            or any(type(data.get(key)) is not int for key in ("width", "height", "seed"))
            or type(data.get("duration_seconds")) not in (int, float)
            or ("reference_audio_asset_id" in data and not data["reference_audio_asset_id"])
            or (data["reference_audio_lipsync"] and not data.get("reference_audio_asset_id"))):
        raise ValueError("Invalid Tela parameters or missing audio")
    return data


def check_spec(spec, caps):
    """Re-check a frozen route on both quote and submit, never at replay."""
    if (caps.get("accepting_jobs") is not True or caps.get("node_ready") is not True
            or any(caps.get(k) != v or spec.get(k) != v for k, v in ROUTE.items())):
        raise HTTPException(503, "当前账号或节点未开放 Tela 4+2，未提交生成")
    lip = spec.get("reference_audio_lipsync")
    audio = bool(spec.get("reference_audio_asset_id"))
    mode = "lip" if lip else ("rhythm" if audio else "image")
    seconds = spec.get("duration_seconds")
    size = {"width": spec.get("width"), "height": spec.get("height")}
    if (type(lip) is not bool or (lip and not audio) or mode not in caps["modes"]
            or type(spec.get("seed")) is not int or not 0 <= spec["seed"] < 2**32
            or any(type(n) is not int for n in size.values()) or size not in caps["resolutions"]
            or type(seconds) not in (int, float)
            or not 2 <= seconds <= 14 or spec.get("fps") != 24
            or spec.get("num_frames") != 5 + 17 * math.ceil((math.ceil(24 * seconds) - 5) / 17)):
        raise HTTPException(422, "本次 Tela 模式、尺寸或时长不可用，请重新询价")
    text = spec["prompt"]
    labels = list(re.finditer(r"(?im)^[ \t]*(" + "|".join(SECTIONS) + r")[ \t]*:", text))
    if (tuple(m[1].lower() for m in labels) != SECTIONS
            or not all(text[m.end():labels[i+1].start() if i+1 < len(labels) else None].strip()
                       for i, m in enumerate(labels))):
        raise HTTPException(422, "请先完成 H3 六段式提示词转换")


def check_identity(spec, client_id, header):
    if "reference_audio_lipsync" in spec and (not client_id or header != client_id):
        raise HTTPException(422, "Tela 请求编号和幂等键必须一致")


def rejected(status_code, code, message):
    # Only use before job creation, or after a definitive transaction rollback.
    return JSONResponse(status_code=status_code, content={
        "code": code, "message": message, "details": {"job_created": False, "charged": False}})


def available(db, user_id):
    # The wallet may include expired grants until the next account transaction.
    # Quoting is read-only: deduct stale bonus credits without writing a ledger.
    from .bonus_credits import BonusCreditGrant
    from .models import WalletAccount
    expired = select(func.coalesce(func.sum(BonusCreditGrant.available), 0)).where(
        BonusCreditGrant.user_id == user_id, BonusCreditGrant.expires_at <= datetime.now(timezone.utc),
        BonusCreditGrant.available > 0).scalar_subquery()
    amount = db.scalar(select(WalletAccount.available - expired).where(WalletAccount.user_id == user_id))
    return format(max(amount or Decimal(0), Decimal(0)), "f")


def _settlement(db, job):
    """Only report amounts backed by the matching account, job and wallet entries."""
    from .models import WalletLedger
    unknown = dict(unit=UNIT, status="unknown", reserved=None, charged=None, refunded=None)
    if db is None:
        return unknown
    entries = db.scalars(select(WalletLedger).where(
        WalletLedger.user_id == job.user_id, WalletLedger.reference_type == "cloud_h3",
        WalletLedger.reference_id == job.id)).all()
    try:
        cost = Decimal(job.spec["_billing"]["credits"])
    except (KeyError, TypeError, ArithmeticError):
        return unknown
    if not cost.is_finite() or cost <= 0:
        return unknown
    expected = {"reserve": ("reserve_h3", -cost, cost, 0)}
    state = "reserved"
    if job.status == "succeeded":
        expected["settle"] = ("consume_h3", 0, -cost, cost)
        state = "settled"
    elif job.status in ("cancelled", "failed"):
        expected["settle"] = ("release_h3", cost, -cost, 0)
        state = "released"
    elif job.status not in ("queued", "running", "cancelling"):
        return unknown
    actual = {e.idempotency_key: (e.entry_type, e.available_delta, e.reserved_delta, e.consumed_delta)
              for e in entries}
    if (len(entries) != len(expected)
            or any(actual.get(f"h3:{job.id}:{k}") != v for k, v in expected.items())):
        # E.g. expired bonus credits: don't claim a full refund that didn't occur.
        return unknown
    amount = format(cost, "f")
    return dict(unit=UNIT, status=state, reserved=amount if state == "reserved" else "0",
                charged=amount if state == "settled" else "0", refunded=amount if state == "released" else "0")


def _metadata(job):
    data = (job.timings or {}).get("tela_result")
    fields = (*ROUTE, "width", "height", "fps", "num_frames", "reference_audio_lipsync")
    if (not isinstance(data, dict) or not isinstance(data.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", data["sha256"])
            or any(k not in job.spec or type(data.get(k)) is not type(job.spec[k])
                   or data.get(k) != job.spec[k] for k in fields)):
        raise HTTPException(409, "Tela 成片回执待核对，请保留原任务编号")
    return {k: data[k] for k in (*fields, "sha256")}


def receipt(row, db, job):
    if "reference_audio_lipsync" not in job.spec:
        return row
    row.update(quote_id=job.quote_id, unit=UNIT, settlement=_settlement(db, job))
    row["timings"] = {k: v for k, v in (job.timings or {}).items() if k != "tela_result"}
    if job.status == "succeeded":
        row["result"] = _metadata(job)
    elif not row["progress"] and job.status != "queued":
        row["progress"] = None
    return row


def check_download(job, path):
    if "reference_audio_lipsync" not in job.spec:
        return
    expected = _metadata(job)["sha256"]
    digest = hashlib.sha256()
    if not 0 < path.stat().st_size <= 250 * 1024 * 1024:
        raise HTTPException(409, "Tela 成片大小异常")
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    if digest.hexdigest() != expected:
        raise HTTPException(409, "Tela 成片与原单不一致，已停止下载")
