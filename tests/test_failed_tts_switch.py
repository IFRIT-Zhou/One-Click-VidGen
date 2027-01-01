"""Exercise the real failed-job transition; no GPU, external requests or live job storage."""
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException

from backend.app import cloud_client, main, pipeline


class FailedTtsSwitchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = pipeline.JobStore()
        self.cloud = Mock()
        self.cloud.session_snapshot.return_value = {"configured": True, "authenticated": True}
        self.cloud.cluster_health.return_value = {"ok": True}
        self.cloud.config.max_wait_seconds = 20
        self.cloud.create_job.return_value = {
            "job_id": "new-cloud-id", "status": "completed",
            "result": {"chunks": [{"index": 0, "audio_url": "/0"}]},
        }
        for p in (
            patch.object(main, "store", self.store),
            patch.object(main, "require_user", return_value={"id": 1}),
            patch.object(main, "cloud_client_for", return_value=self.cloud),
            patch.object(cloud_client, "cloud_client_for", return_value=self.cloud),
            patch.object(pipeline, "JOBS_DIR", self.root / "jobs"),
            patch.object(pipeline, "WORKSPACE_DIR", self.root),
            patch.object(pipeline, "FINAL_DIR", self.root / "final"),
            patch.object(pipeline, "upsert_generation_job"),
            patch.object(pipeline, "append_generation_job_log"),
            patch.object(pipeline, "register_job_asset"),
            patch.object(self.store, "run_async"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.job = self.store.create({
            "tts_engine": "indextts25", "script": "保留原文测试。", "tts_voice_id": "male.wav",
            "tts_speed": 1.15, "visual_style_prompt": "keep", "module1_only": True,
        }, user_id=1)
        self.job.status, self.job.step, self.job.progress = "failed", "tts", 8
        self.job.error = "本地 IndexTTS 无法使用 NVIDIA 显卡或驱动"
        self.params = dict(tts_engine="cluster", cluster_voice_id="voice_02.wav", cluster_voice_type="preset")

    def switch(self, *, expected="indextts25", confirm=True, **params):
        return main.resume_with_tts(self.job.id, main.SwitchTtsRequest(
            parameters={**self.params, **params}, expected_tts_engine=expected, confirm_remote_tts=confirm,
        ), None)

    def test_local_failure_to_cluster_runs_original_job_and_replaces_shared_audio(self):
        out = self.root / "2_audio_srt"
        out.mkdir()
        for name in ("final_output.wav", "final_output.srt"):
            (out / name).write_bytes(b"unrelated previous job")
        snap = self.switch()
        self.store.run_async.assert_called_once_with(self.job, resume=False, priority=True)
        self.assertEqual((snap["id"], snap["status"], snap["error"]), (self.job.id, "queued", None))
        self.assertEqual(snap["request"]["visual_style_prompt"], "keep")
        quote = self.cloud.quote.call_args.args[0]
        self.assertEqual(quote["voice"]["id"], "voice_02.wav")
        self.assertEqual(quote["chunks"][0]["text"], "保留原文测试。")

        def download(url, path):
            with wave.open(str(path), "wb") as dst:
                dst.setparams((1, 2, 24000, 0, "NONE", "NONE"))
                dst.writeframes(b"\x00\x00" * 4800)
        self.cloud.download_to.side_effect = download
        with patch.object(pipeline, "run_command", side_effect=AssertionError("local synthesis")), \
             patch.object(pipeline, "organize_tts_output"), patch.object(pipeline, "copy_artifacts", return_value={}):
            pipeline.run_pipeline(self.job, self.store, resume=False)
        self.assertEqual(self.job.status, "completed")
        self.cloud.create_job.assert_called_once()
        payload = self.cloud.create_job.call_args.args[0]
        self.assertEqual(payload["voice"], quote["voice"])
        self.assertEqual(payload["audio"]["speed"], 1.15)
        checkpoint = pipeline.tts_checkpoint_dir(self.job)
        self.assertTrue((checkpoint / "final_output.wav").read_bytes().startswith(b"RIFF"))
        self.assertIn("保留原文测试", (checkpoint / "final_output.srt").read_text(encoding="utf-8-sig"))
        self.assertTrue(any("使用集群 GPU" in line for line in self.job.logs))

    def test_reject_before_quote_no_mutation(self):
        for args in ({"confirm": False}, {"cluster_voice_id": ""}, {"script": "覆盖"},
                     {"_cloud_job_id": "other"}, {"tts_speed": 10}, {"tts_engine": "indextts25"},
                     {"expected": "qwen"}, {"tts_engine": "qwen", "confirm": False}):
            before = dict(self.job.request)
            with self.subTest(args=args), self.assertRaises(HTTPException):
                self.switch(**args)
            self.assertEqual(self.job.request, before)
        self.job.user_id = 2
        with self.assertRaises(HTTPException) as ctx:
            self.switch()
        self.assertEqual(ctx.exception.status_code, 404)
        self.store.run_async.assert_not_called()
        self.cloud.quote.assert_not_called()

    def test_uncertain_cluster_post_replays_same_key_before_switching(self):
        self.switch()
        def lost_reply(*args, **kwargs):
            self.assertTrue(self.job.request["_cloud_tts_submit_pending"])
            raise cloud_client.CloudApiError("timeout", status_code=503, code="CLOUD_CONNECTION_ERROR")
        self.cloud.create_job.side_effect = lost_reply
        self.store._run_guarded(self.job)
        self.assertEqual((self.job.status, self.job.step), ("failed", "tts"))
        self.assertIn("尚未确认", self.job.message)
        self.params = {"tts_engine": "indextts25", "tts_voice_id": "male.wav"}
        with self.assertRaises(HTTPException) as err:
            self.switch(expected="cluster")
        self.assertIn("待核对", str(err.exception.detail))
        self.cloud.create_job.assert_called_once()

        # A fresh login failure during recovery doesn't disprove the old POST.
        self.cloud.create_job.side_effect = cloud_client.CloudApiError(
            "expired", status_code=401, code="CLOUD_LOGIN_REQUIRED")
        self.store.resume(self.job)
        self.store._run_guarded(self.job)
        self.assertTrue(self.job.request["_cloud_tts_submit_pending"])
        with self.assertRaises(ValueError):
            self.store.check_tts_switch(self.job, "cluster")

        # Even a cancelled client must not bump the attempt until reconciled.
        self.job.status = "cancelled"
        self.store.resume(self.job)
        self.store.run_async.assert_called_with(self.job, resume=False, priority=True)
        self.cloud.create_job.side_effect = None
        self.cloud.create_job.return_value = {"job_id": "original-cloud-id", "status": "failed"}
        self.store._run_guarded(self.job)
        self.assertEqual(self.job.request["_cloud_job_id"], "original-cloud-id")
        self.assertNotIn("_cloud_tts_submit_pending", self.job.request)
        self.store.check_tts_switch(self.job, "cluster")
        self.assertEqual(self.cloud.create_job.call_count, 3)
        for call in self.cloud.create_job.call_args_list:
            self.assertEqual(call.kwargs["idempotency_key"], f"{self.job.id}:tts:v1")
            self.assertEqual(call.args[0]["client_job_id"], call.kwargs["idempotency_key"])

    def test_missing_job_id_and_generic_rate_limit_stay_pending(self):
        self.switch()
        self.cloud.create_job.side_effect = [{}, cloud_client.CloudApiError("rate", status_code=429)]
        for _ in range(2):
            self.store._run_guarded(self.job)
            self.assertTrue(self.job.request["_cloud_tts_submit_pending"])
            with self.assertRaisesRegex(ValueError, "待核对"):
                self.store.check_tts_switch(self.job, "cluster")
            self.store.resume(self.job)

    def test_refused_cluster_submit_does_not_lock_switch(self):
        self.switch()
        for exc in (
            cloud_client.CloudApiError("Queue quota exceeded", status_code=429),
            cloud_client.CloudApiError("Concurrent job quota exceeded", status_code=429),
            cloud_client.CloudApiError("Insufficient credits", status_code=409),
            cloud_client.CloudApiError("expired", status_code=401, code="CLOUD_LOGIN_REQUIRED"),
        ):
            with self.subTest(error=str(exc)):
                self.cloud.create_job.side_effect = exc
                self.store._run_guarded(self.job)
                self.assertNotIn("_cloud_tts_submit_pending", self.job.request)
                self.store.check_tts_switch(self.job, "cluster")
                self.store.resume(self.job)

    def test_non_audio_or_already_paid_is_not_a_fresh_attempt(self):
        for changes in ({"skip_tts": True}, {"subtitle_only": True}, {"_step_mode_stage": "visual_running"},
                        {"_cloud_job_id": "pending", "_cloud_job_status": "running"},
                        {"_cloud_job_id": "finished", "_cloud_job_status": "completed"}):
            with self.subTest(changes=changes), patch.dict(self.job.request, changes), self.assertRaises(HTTPException):
                self.switch()
        self.job.step = "visual"
        with self.assertRaises(HTTPException):
            self.switch()
        self.job.step = "tts"
        checkpoint = pipeline.tts_checkpoint_dir(self.job)
        checkpoint.mkdir(parents=True)
        wav = checkpoint / "final_output.wav"
        wav.write_bytes(b"protected")
        with self.assertRaises(HTTPException):
            self.switch()
        self.assertEqual(wav.read_bytes(), b"protected")
        self.store.run_async.assert_not_called()
        self.cloud.quote.assert_not_called()

    def test_auth_health_quote_failures_preserve_original_job(self):
        original = self.job.snapshot()
        self.cloud.session_snapshot.return_value["authenticated"] = False
        with self.assertRaises(HTTPException) as err:
            self.switch()
        self.assertEqual(err.exception.status_code, 401)
        self.cloud.session_snapshot.return_value["authenticated"] = True
        self.cloud.cluster_health.return_value = {"ok": False}
        with self.assertRaises(HTTPException):
            self.switch()
        self.cloud.cluster_health.return_value = {"ok": True}
        self.cloud.quote.side_effect = cloud_client.CloudApiError("insufficient", status_code=402)
        with self.assertRaises(HTTPException):
            self.switch()
        self.assertEqual(original, self.job.snapshot())
        self.store.run_async.assert_not_called()

    def test_duplicate_and_racing_clicks(self):
        self.job.request.update(step_mode=True, _step_mode_stage="audio_running", dynamic_video=True)
        self.cloud.quote.side_effect = lambda _: self.store.resume(self.job)
        with self.assertRaises(HTTPException):
            self.switch()
        self.store.run_async.assert_called_once_with(self.job, resume=True, priority=True)
        self.assertEqual(self.job.request["tts_engine"], "indextts25")
        self.cloud.quote.side_effect = None
        self.job.status, self.job.step = "failed", "tts"
        self.store.run_async.reset_mock()
        self.switch()
        with self.assertRaises(HTTPException):
            self.switch()
        self.store.run_async.assert_called_once_with(self.job, resume=False, priority=True)
        self.assertEqual(self.job.request["_step_mode_stage"], "audio_running")

    def test_switch_away_from_failed_cloud_forgets_terminal_attempt(self):
        self.job.request.update(tts_engine="cluster", _cloud_job_id="old",
                                _cloud_job_status="failed", _cloud_reserved_credits=1)
        self.params = {"tts_engine": "qwen", "qwen_tts_voice": "Elias"}
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": ""}), self.assertRaises(HTTPException):
            self.switch(expected="cluster")
        with patch.dict(os.environ, {"DASHSCOPE_API_KEY": "test-only"}):
            self.switch(expected="cluster")
        self.assertEqual(self.job.request["_cloud_tts_attempt"], 2)
        self.assertNotIn("_cloud_job_id", self.job.request)
        self.assertNotIn("_cloud_reserved_credits", self.job.request)
        self.assertEqual(self.job.request["tts_engine"], "qwen")
        self.store.run_async.assert_called_once()
