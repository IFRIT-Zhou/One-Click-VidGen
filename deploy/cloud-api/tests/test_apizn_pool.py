"""Isolated contract, transport and accounting tests. No real credentials or network."""
import asyncio
import base64
import io
import json
from importlib.util import find_spec
from dataclasses import replace
from datetime import timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import api, apizn_images as images, apizn_image_worker as worker, services, ican_images
from app.adapters import apizn_image as adapter
from app.apizn_contract import MODEL, SIZES
from app.config import Settings
from app.db import Base
from app.exceptions import ServiceError
from app.models import (ImagePoolJob, QuotaPolicy, User, WalletAccount,
                        WalletLedger, utcnow)
from app.schemas import ImagePoolGenerateRequest as Generate, VideoOutputSpec
from app.video_providers import VideoImageProvider

# In the hosted edition the wallet registers additional tables lazily.
if find_spec("app.bonus_credits"):
    from app import bonus_credits
else:
    bonus_credits = None


@pytest.fixture
def pool(tmp_path, monkeypatch):
    monkeypatch.delenv("APIZN_IMAGE_PRICE_CNY", raising=False)
    cfg = Settings(apizn_image_api_keys=("test-a", "test-b"),
                   apizn_image_storage_dir=str(tmp_path / "new"),
                   ican_image_storage_dir=str(tmp_path / "old"))
    for mod in (api, adapter, images, worker, ican_images):
        monkeypatch.setattr(mod, "settings", cfg)
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    worker.ensure_accounts()
    with sessions.begin() as db:
        user = User(id="a", email="user@example.org", password_hash="-")
        db.add_all([user, WalletAccount(user_id=user.id, available=1),
                    QuotaPolicy(user_id=user.id, max_concurrent_jobs=2, max_queue_jobs=5,
                                daily_characters_limit=2000)])
    stream = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(stream, "PNG")
    raw = stream.getvalue()
    requests = []
    def respond(req):
        requests.append(req)
        return result.reply(req)
    client = httpx.Client
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=transport, **kw))
    result = SimpleNamespace(user=user, sessions=sessions, raw=raw, calls=requests, cfg=cfg,
                             reply=lambda _: httpx.Response(200, json={"data": [
                                 {"b64_json": base64.b64encode(raw).decode()}]}))
    yield result
    engine.dispose()


def generate(pool, key="test-id-0001", **kw):
    payload = Generate(method="apizn", prompt="tea", clientJobId=key, **kw)
    with pool.sessions() as db:
        return api.image_pool_generate(payload, pool.user, db, key)["data"]["taskId"]


def totals(db):
    w = db.get(WalletAccount, "a")
    return (w.available, w.reserved, w.consumed, len(db.scalars(select(WalletLedger)).all()))


def test_default_price_does_not_enable_channel_without_keys(pool, monkeypatch):
    monkeypatch.setattr(adapter, "settings", replace(pool.cfg, apizn_image_api_keys=()))
    with pytest.raises(ServiceError, match="APIZN_NOT_CONFIGURED"):
        generate(pool)
    with pool.sessions() as db:
        assert api.image_pool_account_status(pool.user, db, "apizn")["data"]["credits"] is None
        assert totals(db) == (1, 0, 0, 0)


def test_zero_price_disables_channel_and_does_not_reuse_legacy_keys(pool, monkeypatch):
    monkeypatch.setenv("ICAN_API_KEYS", "legacy")
    monkeypatch.setenv("APIZN_API_KEYS", "new,new")
    monkeypatch.delenv("APIZN_API_KEY", raising=False)
    assert Settings().ican_image_api_keys == ()
    assert Settings().apizn_image_api_keys == ("new",)
    assert "test-a" not in repr(pool.cfg)
    monkeypatch.setenv("APIZN_IMAGE_PRICE_CNY", "0")
    monkeypatch.setattr(adapter, "settings", Settings())
    with pytest.raises(ServiceError, match="APIZN_NOT_CONFIGURED"):
        generate(pool)
    with pool.sessions() as db:
        assert not api.image_pool_account_status(pool.user, db, "apizn")["data"]["available"]
        assert totals(db) == (1, 0, 0, 0)


@pytest.mark.parametrize("extra", [
    {"provider": "ican"}, {"provider": "runninghub"}, {"size": "2560x1440"},
    {"model": "gpt-image-2.6"}, {"resolution": "2k"}, {"aspectRatio": "16:9"},
    {"imageUrls": ["ref"] * 5},
])
def test_reject_invalid_routes(extra):
    with pytest.raises(ValidationError):
        Generate(method="apizn", prompt="tea", **extra)


def test_slot_cooldown_handles_local_offset_and_naive_utc():
    now = utcnow()
    assert worker.cooldown_expired((now - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=8))), now)
    assert not worker.cooldown_expired((now + timedelta(seconds=1)).replace(tzinfo=None), now)


def test_canvases_and_rh_default():
    assert Generate(prompt="tea").provider == "runninghub"
    for ratio, size in SIZES.items():
        assert Generate(method="apizn", prompt="tea", size=size).size == size
        if ratio in ("16:9", "9:16", "2:1", "1:1"):
            assert VideoOutputSpec(method="apizn", aspect_ratio=ratio).size == size
    with pytest.raises(ValidationError):
        VideoOutputSpec(method="apizn", resolution="2k")


def test_single_submit_replay_and_price_snapshot(pool, monkeypatch):
    quote = api.image_provider_quote(Generate(method="apizn", prompt="tea"), pool.user)
    assert quote["data"]["credits"] == "0.02"
    assert quote["data"]["markup_percent"] == 0
    job_id = generate(pool)
    with pool.sessions() as db:
        assert api.image_pool_account_status(pool.user, db, "apizn")["data"]["credits"] == "0.02"
        assert totals(db) == (Decimal("0.98"), Decimal("0.02"), 0, 1)
    assert generate(pool) == job_id
    with pytest.raises(ServiceError, match="IDEMPOTENCY_CONFLICT"):
        generate(pool, size="720x1280")
    monkeypatch.setattr(images, "settings", replace(pool.cfg, apizn_image_price_cny=Decimal(1)))
    assert worker.submit_one()
    assert not worker.submit_one()
    assert generate(pool) == job_id
    [req] = pool.calls
    assert str(req.url) == "https://ai.apizn.com/v1/images/generations"
    assert req.headers["Authorization"] == "Bearer test-a"
    assert json.loads(req.content) == {"model": MODEL, "size": "1280x720", "prompt": "tea",
                                      "n": 1, "response_format": "b64_json"}
    with pool.sessions() as db:
        job = db.get(ImagePoolJob, job_id)
        assert job.status == "completed"
        assert images.read_image(job.result_url) == pool.raw
        assert totals(db) == (Decimal("0.98"), 0, Decimal("0.02"), 2)


@pytest.mark.parametrize("http_status", [301, 401, 429, 500, 502, 200])
def test_bad_or_unknown_result_no_repost_no_charge(pool, http_status):
    def fail(req):
        return httpx.Response(http_status, headers={"location": "https://invalid.example"},
                              json={"secret": "test-a", "data": [{"b64_json": "bm90YW5pbWFnZQ=="}]})
    pool.reply = fail
    job_id = generate(pool)
    assert worker.submit_one()
    assert not worker.submit_one()
    assert generate(pool) == job_id
    assert len(pool.calls) == 1
    with pool.sessions() as db:
        job = db.get(ImagePoolJob, job_id)
        assert job.status == "failed" and "test-a" not in job.error_message
        assert job.released_credits == Decimal("0.02")
        assert totals(db) == (1, 0, 0, 2)


@pytest.mark.parametrize("count", [1, 4])
def test_reference_upload_ownership_and_multipart(pool, count):
    request = SimpleNamespace(url_for=lambda _, asset_id: f"/api/v1/image-pool/media/{asset_id}")
    from starlette.datastructures import Headers, UploadFile
    upload = UploadFile(io.BytesIO(pool.raw), headers=Headers({"content-type": "image/png"}))
    with pool.sessions() as db:
        receipt = asyncio.run(api.image_pool_media_upload(request, pool.user, db, upload, "apizn"))
        url = receipt["data"]["download_url"]
        assert receipt["data"]["provider"] == "apizn"
    with pool.sessions() as db:
        for resolve, owner in [(ican_images.resolve_references, "a"), (images.resolve_references, "b")]:
            with pytest.raises(ServiceError, match="IMAGE_ASSET_NOT_FOUND"):
                resolve(db, owner, [url])
        with pytest.raises(ServiceError, match="IMAGE_ASSET_NOT_FOUND"):
            api._resolve_image_references(db, pool.user, [url])
    generate(pool, imageUrls=[url] * count, size="720x1280")
    assert worker.submit_one()
    [req] = pool.calls
    assert req.url.path == "/v1/images/edits"
    assert "multipart/form-data" in req.headers["content-type"]
    assert req.content.count(pool.raw) == count
    assert b"720x1280" in req.content and b"imgasset_" not in req.content


@pytest.mark.parametrize("saved", [True, False])
def test_recover_without_repost(pool, saved):
    job_id = generate(pool)
    with pool.sessions.begin() as db:
        job = db.get(ImagePoolJob, job_id)
        job.status, job.lease_expires_at = "running", utcnow() - timedelta(minutes=1)
        job.account_slot = 0
        if saved:
            images.save_image(f"result/{job_id}.bin", pool.raw)
    worker.recover_expired()
    worker.recover_expired()
    assert not worker.submit_one()
    assert not pool.calls
    with pool.sessions() as db:
        assert db.get(ImagePoolJob, job_id).status == ("completed" if saved else "failed")
        charged = Decimal("0.02") if saved else 0
        assert totals(db) == (1-charged, 0, charged, 2)


def test_video_child_uses_parent_snapshot_without_second_reservation(pool, monkeypatch):
    video = VideoOutputSpec(method="apizn", scene_count=2).model_dump()
    request = {"video": video, "script": "hello"}
    assert services.video_job_quote(request)["breakdown"]["images"] == Decimal("0.04")
    with pool.sessions.begin() as db:
        parent, created = services.create_video_job(
            db, user=pool.user, client_job_id="client-video-01", request_json=request)
        assert created
        before = totals(db)
    provider = VideoImageProvider(user_id="a", job_id=parent.id, method="apizn",
                                  size=video["size"], session_factory=pool.sessions,
                                  billing_credits=parent.request_json["image_billing_credits"])
    monkeypatch.setattr(images, "settings", replace(pool.cfg, apizn_image_price_cny=Decimal(1)))
    args = dict(prompt="tea", aspect_ratio="16:9", scene_index=0,
                action_token=f"video:{parent.id}:images:image_submit:0")
    child = provider.submit(**args)
    assert provider.submit(**args) == child
    assert worker.submit_one()
    assert provider.poll(provider_id=child)["actual_credits"] == 0.02
    assert b"".join(provider.stream(provider_id=child)) == pool.raw
    with pool.sessions() as db:
        assert totals(db) == before
        assert db.get(ImagePoolJob, child).reserved_credits == 0


@pytest.mark.skipif(bonus_credits is None, reason="Hosted wallet extension")
@pytest.mark.parametrize("success", [True, False])
def test_bonus_reservation_only_once(pool, success):
    with pool.sessions.begin() as db:
        grant = bonus_credits.grant_credits(db, user_id="a", amount="0.1", source_type="trial",
                                           source_id="demo", idempotency_key="trial:demo")
    if not success:
        pool.reply = lambda _: httpx.Response(502)
    job_id = generate(pool)
    assert worker.submit_one()
    assert generate(pool) == job_id
    with pool.sessions() as db:
        grant = db.get(bonus_credits.BonusCreditGrant, grant.id)
        charge = Decimal("0.02") if success else 0
        assert (grant.reserved, grant.consumed, grant.available) == (0, charge, Decimal("0.1") - charge)
        assert totals(db) == (Decimal("1.1") - charge, 0, charge, 3)


def test_signed_download_never_forwards_key_or_follows_redirects(pool, monkeypatch):
    from contextlib import contextmanager
    url = "https://cdn.example.org/result.png?signed=temporary"
    pool.reply = lambda _: httpx.Response(200, json={"data": [{"url": url}]})
    monkeypatch.setattr(adapter, "settings", replace(pool.cfg, apizn_image_download_hosts=("cdn.example.org",)))
    monkeypatch.setattr(adapter.socket, "getaddrinfo", lambda *a, **kw: [(None,) * 4 + (("8.8.8.8", 443),)])
    seen = []

    @contextmanager
    def download(method, target, **kwargs):
        seen.append((method, target, kwargs))
        yield httpx.Response(200, content=pool.raw)

    monkeypatch.setattr(httpx, "stream", download)
    job_id = generate(pool)
    assert worker.submit_one()
    [(method, target, opts)] = seen
    assert method == "GET" and target == url
    assert opts["follow_redirects"] is False and "headers" not in opts and "auth" not in opts
    with pool.sessions() as db:
        assert db.get(ImagePoolJob, job_id).status == "completed"


def test_unknown_result_host_and_io_error_both_release_without_resubmitting(pool, monkeypatch):
    def timeout(_):
        raise httpx.ReadTimeout("unknown outcome")
    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: pytest.fail("unapproved download"))
    pool.reply = lambda _: httpx.Response(200, json={"data": [{"url": "https://wrong.example.org/"}]})
    generate(pool)
    assert worker.submit_one()
    pool.reply = timeout
    generate(pool, key="test-id-0002")
    assert worker.submit_one()
    assert not worker.submit_one()
    assert len(pool.calls) == 2
    with pool.sessions() as db:
        assert totals(db) == (1, 0, 0, 4)


def test_retired_ican_replay_only(pool):
    old = Generate(method="ican", prompt="tea", clientJobId="legacy-job")
    with pool.sessions.begin() as db:
        with pytest.raises(ServiceError, match="ICAN_RETIRED"):
            api.image_pool_generate(old, pool.user, db, "legacy-job")
        assert totals(db) == (1, 0, 0, 0)
        request = {"provider": "ican", "size": "2560x1440", "model": "gpt-image-2.5",
                   "prompt": "tea", "references": []}
        db.add(ImagePoolJob(id="old", user_id="a", provider="ican", idempotency_key="legacy-job",
                            status="completed", request_json=request, request_hash=services.json_hash(request),
                            reserved_credits=Decimal("0.04")))
    with pool.sessions() as db:
        assert api.image_pool_generate(old, pool.user, db, "legacy-job")["data"]["taskId"] == "old"
        assert totals(db) == (1, 0, 0, 0)
    assert not pool.calls
