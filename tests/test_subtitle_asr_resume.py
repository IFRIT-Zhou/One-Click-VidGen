"""Offline run_pipeline integration: never correct a neighbouring project's ASR."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import pipeline


class SubtitleAsrResumeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.work = root / "workspace"
        self.jobs = self.work / "jobs"
        self.output = root / "outputs"
        self.final = self.work / "4_final_video"
        self.audio = self.work / "2_audio_srt" / "final_output.wav"
        self.srt = self.audio.with_name("final_short.srt")
        self.timeline = self.work / "3_visual_template" / "scene_timeline.json"
        self.upload = self.work / "editor" / "user_9" / "uploads" / "mine.wav"
        self.upload.parent.mkdir(parents=True)
        self.upload.write_bytes(b"my original audio")
        self.job = pipeline.Job(id="asr-resume", user_id=9, request={
            "subtitle_only": True, "skip_tts": True, "subtitle_use_correction": True,
            "source_audio_id": self.upload.name,
        })
        self.store = Mock()
        for name, value in dict(WORKSPACE_DIR=self.work, JOBS_DIR=self.jobs,
                                OUTPUT_DIR=self.output, FINAL_DIR=self.final,
                                PROJECT_ROOT=root, register_job_asset=Mock(),
                                resolve_asr_python=Mock(return_value="local")).items():
            p = patch.object(pipeline, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.recognized = []

    def put_text(self, text):
        self.timeline.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"id": "segment_001", "start": 0.1, "end": 2.3, "text_content": text}]
        self.timeline.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        pipeline.write_srt_from_scenes(rows, self.srt)

    def recognize(self, *_):
        self.assertEqual(self.audio.read_bytes(), self.upload.read_bytes())
        self.recognized.append(self.audio.read_bytes())
        self.put_text("我的原始识别")

    def correct(self, *_):
        self.assertEqual(pipeline.load_scene_timeline()[0]["text_content"], "我的原始识别")
        self.assertIn("我的原始识别", self.srt.read_text(encoding="utf-8"))
        self.put_text("我的校对结果")

    def foreign_workspace(self):
        self.put_text("别人的字幕")
        self.audio.write_bytes(b"foreign audio")
        self.srt.with_name("final_output.srt").write_bytes(b"foreign TTS")
        self.final.mkdir(exist_ok=True)
        (self.final / "final_with_subtitles.mp4").write_bytes(b"foreign video")

    def pipeline(self, *, resume, correct):
        with patch.object(pipeline, "run_asr_stage", side_effect=self.recognize), \
                patch.object(pipeline, "correct_asr_subtitles_with_language_model", side_effect=correct):
            pipeline.run_pipeline(self.job, self.store, resume=resume)

    def test_legacy_resume_recognizes_own_upload_then_resumes_privately(self):
        self.foreign_workspace()
        with self.assertRaisesRegex(RuntimeError, "模拟中断"):
            self.pipeline(resume=True, correct=RuntimeError("模拟中断"))
        self.assertEqual(len(self.recognized), 1)
        self.foreign_workspace()
        self.pipeline(resume=True, correct=self.correct)
        self.assertEqual(len(self.recognized), 1)
        artifacts = self.jobs / self.job.id / "artifacts"
        self.assertEqual((artifacts / self.audio.name).read_bytes(), self.upload.read_bytes())
        self.assertEqual({p.name for p in artifacts.iterdir()}, {
            self.audio.name, self.srt.name, self.timeline.name})
        self.assertIn("我的校对结果", (self.output / self.job.id / "最终字幕.srt").read_text(encoding="utf-8"))

    def test_new_task_snapshots_raw_asr_before_correction_and_checks_source_on_resume(self):
        with self.assertRaisesRegex(RuntimeError, "中断"):
            self.pipeline(resume=False, correct=RuntimeError("中断"))
        self.foreign_workspace()
        other = self.upload.with_name("replacement.wav")
        other.write_bytes(b"new source audio")
        self.upload = other
        self.job.request["source_audio_id"] = other.name
        self.pipeline(resume=True, correct=self.correct)
        self.assertEqual(self.recognized, [b"my original audio", b"new source audio"])

    def test_missing_upload_cannot_use_neighbours_audio_or_publish_raw_subtitles(self):
        self.foreign_workspace()
        self.upload.unlink()
        with self.assertRaises(FileNotFoundError):
            self.pipeline(resume=True, correct=self.correct)
        self.assertFalse(self.recognized)
        self.assertFalse((self.output / self.job.id / "最终字幕.srt").exists())

    def test_interrupted_final_srt_write_can_finish_offline_without_paying_again(self):
        final_srt = self.output / self.job.id / "最终字幕.srt"
        reply = json.dumps({"items": [{"id": "segment_001", "text": "确认后的文字"}]})
        with patch.object(pipeline, "run_asr_stage", side_effect=self.recognize), \
                patch.object(pipeline, "gemini_configured", return_value=True), \
                patch.object(pipeline, "generate_gemini_text", return_value=reply) as model, \
                patch.object(pipeline, "_replace_file_with_retry", side_effect=PermissionError("SRT 被占用")):
            with self.assertRaisesRegex(PermissionError, "SRT 被占用"):
                pipeline.run_pipeline(self.job, self.store)
            model.assert_called_once()
        self.assertFalse(final_srt.exists())
        self.foreign_workspace()
        with patch.object(pipeline, "run_asr_stage", side_effect=AssertionError("不应重新识别")), \
                patch.object(pipeline, "gemini_configured", return_value=False), \
                patch.object(pipeline, "generate_gemini_text", side_effect=AssertionError("不应再次付费")):
            pipeline.run_pipeline(self.job, self.store, resume=True)
        self.assertIn("确认后的文字", final_srt.read_text(encoding="utf-8"))
        self.assertNotIn("别人的字幕", final_srt.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
