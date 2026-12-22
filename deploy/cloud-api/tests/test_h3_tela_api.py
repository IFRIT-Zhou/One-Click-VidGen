"""Exercise real FastAPI, SQLite, wallet, queue and result retrieval. No GPU or network."""
import base64
from datetime import timedelta
from decimal import Decimal
import hashlib
import io
import json
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch
import wave

from PIL import Image
from sqlalchemy import func, select

from app import cloud_video_api as api
from app.bonus_credits import BonusCreditGrant, grant_credits
from app.cloud_video_worker import H3Queue
from app.models import User, WalletAccount, WalletLedger
from app.security import create_access_token
import test_h3_billing as billing_tests


BASE = "/api/v1/cloud/video"
PROMPT = """subject_definitions: <Picture 1> A boat.
summary: It floats.
retention_analysis: Keep the sail.
detailed_description: [Shot 1] [00:00-00:04] The boat drifts to the right.
overall_soundscape: Waves.
non_diegetic_music: None."""


class Node:
    data = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00"

    def __init__(self):
        self.submitted = []

    def call(self, action, **kw):
        if action == "status":
            return dict(busy=False, tela42_ready=True, tela42_installed=True)
        if action == "submit":
            self.submitted.append(kw)
            return dict(prompt_id="requested")
        if action == "poll":
            return dict(status="succeeded", prompt_id="requested")
        if action == "result":
            spec = self.submitted[-1]["spec"]
            meta = {k: spec[k] for k in ("width", "height", "fps", "num_frames")}
            hashes = dict(sha256=hashlib.sha256(self.data).hexdigest(), bytes=len(self.data))
            return dict(**hashes, data_b64=base64.b64encode(self.data).decode(),
                        metadata=dict(**meta, **hashes))
        raise AssertionError(action)


class TelaTests(unittest.TestCase):
    tearDown = billing_tests.BillingTests.tearDown
    balance = billing_tests.BillingTests.balance

    def setUp(self):
        billing_tests.BillingTests.setUp(self)
        self.root = Path(self.temp.name)
        os.environ.update(CLOUD_VIDEO_TELA42_ENABLED="1", CLOUD_VIDEO_TELA42_USER_IDS="member",
                          CLOUD_VIDEO_TELA42_ALL_USERS="0",
                          CLOUD_VIDEO_TELA42_MODES="image,rhythm,lip",
                          CLOUD_VIDEO_TELA42_RESOLUTIONS="1280x720,936x1664", CLOUD_VIDEO_AUDIO_ENABLED="1",
                          GPU_SCHEDULER_STATE_DIR=self.temp.name, CLOUD_VIDEO_MAX_PENDING_PER_USER="6")
        self.health()
        img = io.BytesIO()
        Image.new("RGB", (64, 64)).save(img, format="PNG")
        self.spec = dict(prompt=PROMPT, reference_image_asset_id=self.upload("image", img.getvalue()),
                         width=1280, height=720, duration_seconds=4.123, seed=42, reference_audio_lipsync=False)

    def health(self, *, age=0, ready=True, state="idle"):
        now = time.time()
        (self.root / "heartbeat.json").write_text(json.dumps(
            dict(time=now, scheduler_ready=True, queue_ready=True, h3_state=state)))
        (self.root / "node-health.json").write_text(json.dumps(
            dict(time=now-age, reachable=True, tela42_ready=ready)))

    def upload(self, kind, data):
        res = self.client.post(BASE+"/assets", headers=self.headers, data={"kind": kind},
                               files={"file": ("upload", data)})
        self.assertEqual(res.status_code, 201, res.text)
        return res.json()["asset_id"]

    def voice(self):
        buf = io.BytesIO()
        with wave.open(buf, "wb") as out:
            out.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
            out.writeframes(bytes(round(4.123 * 48000) * 2))
        return self.upload("audio", buf.getvalue())

    def caps(self, protocol="ocv-h3/1"):
        params = {} if protocol is None else {"tela_protocol": protocol}
        result = self.client.get(BASE+"/capabilities", headers=self.headers, params=params)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def quote(self, **changes):
        return self.client.post(BASE+"/quotes", headers=self.headers, json={"spec": {**self.spec, **changes}})

    def submit(self, q, key="order", *, header=None):
        return self.client.post(BASE+"/jobs", headers={**self.headers, "Idempotency-Key": header or key},
                                json=dict(quote_id=q["quote_id"], client_job_id=key))

    def test_legacy_clients_keep_their_capabilities_during_full_rollout_and_node_outage(self):
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_ENABLED="0"):
            legacy = self.caps(None)
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_USER_IDS="", CLOUD_VIDEO_TELA42_ALL_USERS="1"):
            for ready in (True, False):
                self.health(ready=ready)
                self.assertEqual(self.caps(None), legacy)
                self.assertEqual(self.caps("unknown"), legacy)
                native = self.caps()
                self.assertEqual(native["engine"], "tela")
                self.assertEqual(native["node_ready"], ready)
                self.assertNotEqual(native["resolutions"], legacy["resolutions"])

    def test_explicit_enrollment_and_live_health(self):
        self.assertEqual(self.caps()["modes"], ["image", "rhythm", "lip"])
        for setting in [dict(CLOUD_VIDEO_TELA42_ENABLED="0"), dict(CLOUD_VIDEO_TELA42_USER_IDS=""),
                        dict(CLOUD_VIDEO_TELA42_USER_IDS="other")]:
            with patch.dict(os.environ, setting):
                self.assertNotIn("engine", self.caps())
                self.assertEqual(self.quote().status_code, 503)
        for stale in [dict(age=65), dict(age=-60), dict(state="blocked"), dict(state="stopped"), dict(ready=False)]:
            self.health(**stale)
            self.assertFalse(self.caps()["node_ready"])
            self.assertFalse(self.caps()["accepting_jobs"])
            self.assertEqual(self.quote().status_code, 503)
        self.health()
        (self.root / "heartbeat.json").write_text("invalid")
        self.assertFalse(self.caps()["node_ready"])

    def test_strict_opt_in_but_missing_flag_stays_legacy(self):
        for value in [0, 1, None, "false", "true", True]:
            self.assertEqual(self.quote(reference_audio_lipsync=value).status_code, 422)
        for data in [dict(width=640, height=384), dict(seed=True), dict(duration_seconds=1.999),
                     dict(prompt="unconverted"), dict(engine="tela"), dict(width="1280")]:
            self.assertEqual(self.quote(**data).status_code, 422)
        del self.spec["reference_audio_lipsync"]
        self.assertEqual(self.quote().json()["spec"]["workflow_revision"], api.REVISION)

    def test_explicit_full_rollout_and_dedicated_scheduler_overrides(self):
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_USER_IDS="", CLOUD_VIDEO_TELA42_ALL_USERS="1"):
            self.assertEqual(self.caps()["engine"], "tela")
            with patch.dict(os.environ, CLOUD_VIDEO_TELA42_ENABLED="0"):
                self.assertNotIn("engine", self.caps())
            with patch.dict(os.environ, CLOUD_VIDEO_TEST_USER_IDS="other"):
                self.assertNotIn("engine", self.caps())
        (self.root / "heartbeat.json").write_text(json.dumps(
            dict(time=time.time(), scheduler_ready=True, queue_ready=True,
                 policy="dedicated", h3_node="10.250.0.3", h3_state="idle")))
        self.assertTrue(self.caps()["node_ready"])
        for controls in [(False, None), (None, True)]:
            with patch("app.service_control.desired_state", side_effect=lambda ip, name, root:
                       controls[0] if name == "h3" else controls[1]):
                self.assertFalse(self.caps()["node_ready"])
        with patch("app.service_control.list_pending", return_value=[dict(node_ip="10.250.0.3")]):
            self.assertFalse(self.caps()["node_ready"])

    def test_expired_grant_excluded_from_quote_without_ledger_writes(self):
        with self.sessions() as db:
            grant = grant_credits(db, user_id="member", amount=1, source_type="promo",
                                  source_id="test", idempotency_key="test-promo")
            grant.expires_at = api.utcnow() - timedelta(minutes=1)
            db.commit()
        self.assertEqual(self.quote().json()["available_credits"], "10.000000")
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(WalletLedger)), 1)
            self.assertEqual(db.scalar(select(BonusCreditGrant.available)), 1)

    def test_quote_revalidated_before_reserve_and_idempotency_required(self):
        q = self.quote().json()
        self.assertEqual(q["available_credits"], "10.000000")
        self.assertEqual(self.submit(q, header="mismatch").status_code, 422)
        self.health(ready=False)
        self.assertEqual(self.submit(q).status_code, 503)
        self.health()
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_RESOLUTIONS="936x1664"):
            self.assertEqual(self.submit(q).status_code, 422)
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_ENABLED="0"):
            self.assertEqual(self.submit(q).status_code, 503)
        self.assertEqual(self.balance(), (10, 0, 0))
        with patch.object(api.h3_billing, "pricing", side_effect=AssertionError("must not reprice")):
            self.assertEqual(self.submit(q).status_code, 201)
        self.assertEqual(self.submit(q, "other").status_code, 409)

    def test_definitive_rejections_do_not_create_jobs_or_entries(self):
        q = self.quote().json()
        with patch.dict(os.environ, CLOUD_VIDEO_MAX_PENDING_PER_USER="0"):
            self.assertFalse(self.caps()["accepting_jobs"])
            self.assertEqual(self.submit(q).json()["code"], "CONCURRENCY_FULL")
        with self.sessions() as db:
            db.get(WalletAccount, "member").available = 0
            db.commit()
        res = self.submit(q)
        self.assertEqual(res.status_code, 402, res.text)
        self.assertEqual(res.json()["details"], dict(job_created=False, charged=False))
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(api.CloudVideoJob)), 0)
            self.assertEqual(db.scalar(select(func.count()).select_from(WalletLedger)), 0)
            db.get(api.CloudVideoQuote, q["quote_id"]).expires_at = api.utcnow()-timedelta(seconds=2)
            db.commit()
        self.assertEqual(self.submit(q).json()["code"], "QUOTE_EXPIRED")

    def test_replay_cancel_and_account_isolation_when_canary_disabled(self):
        q = self.quote().json()
        original = self.submit(q).json()
        self.assertEqual(original["settlement"]["status"], "reserved")
        job = BASE+"/jobs/"+original["job_id"]
        with self.sessions() as db:
            db.add(User(id="other", email="other@example.invalid", password_hash="unused", status="active", role="user"))
            db.commit()
        foreign = {"Authorization": "Bearer "+create_access_token("other", "user")[0]}
        self.assertEqual(self.client.get(job, headers=foreign).status_code, 404)
        with patch.dict(os.environ, CLOUD_VIDEO_TELA42_ENABLED="0"):
            self.assertEqual(self.submit(q).json()["job_id"], original["job_id"])
            for _ in range(2):
                row = self.client.post(job+"/cancel", headers=self.headers).json()
                self.assertEqual(row["settlement"], dict(unit="积分", status="released", refunded="0.29",
                                                        charged="0", reserved="0"))
            self.assertEqual(self.balance(), (10, 0, 0))
            self.assertEqual(self.client.get(BASE+"/jobs/by-client-id/order", headers=self.headers).json()["status"],
                             "cancelled")
        with self.sessions() as db:
            self.assertEqual(db.scalar(select(func.count()).select_from(WalletLedger)), 2)
            db.scalar(select(WalletLedger).where(WalletLedger.entry_type == "release_h3")).available_delta = 0
            db.commit()
        self.assertEqual(self.client.get(job, headers=self.headers).json()["settlement"]["status"], "unknown")

    def test_queue_receipts_and_authenticated_content_across_three_modes(self):
        node = Node()
        worker = H3Queue(node, self.sessions, sleep=lambda _: None)
        voice = self.voice()
        for mode in ("image", "lip", "rhythm"):
            extra = {} if mode == "image" else dict(reference_audio_asset_id=voice, reference_audio_lipsync=mode=="lip")
            q = self.quote(**extra).json()
            self.assertIs(q["spec"]["reference_audio_lipsync"], mode=="lip")
            self.assertEqual(q["unit"], "积分")
            job = self.submit(q, mode).json()
            self.assertTrue(worker.run_one())
            self.assertEqual(node.submitted[-1]["spec"], q["spec"])
            endpoint = BASE+"/jobs/"+job["job_id"]
            row = self.client.get(endpoint, headers=self.headers).json()
            self.assertEqual(row["quote_id"], q["quote_id"])
            self.assertEqual(row["settlement"]["status"], "settled")
            self.assertEqual(row["result"]["sha256"], hashlib.sha256(node.data).hexdigest())
            self.assertIs(row["result"]["reference_audio_lipsync"], mode=="lip")
            self.assertEqual(self.client.get(endpoint+"/result", headers=self.headers).content, node.data)
            api.save_bytes("results/"+job["job_id"]+".mp4", b"bad")
            self.assertEqual(self.client.get(endpoint+"/result", headers=self.headers).status_code, 409)
        self.assertEqual(len(node.submitted), 3)
        self.assertEqual(self.balance(), (Decimal("9.13"), 0, Decimal(".87")))
