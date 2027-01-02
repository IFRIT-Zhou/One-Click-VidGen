"""Offline reproduction of a long illustrated part and the guided workspace reset."""
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import director_prompt_editor as editor
from backend.app import pipeline
from backend.app.gemini_client import GeminiOutputTruncated, ModelPoolOutputLimit, ModelPoolRequestError


class DirectorRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.checkpoint = self.root / "story_plan.part_001"
        self.story = {"characters": [{"name": "小王"}], "generation_source": "gemini"}
        self.scenes = [
            dict(slide_id=str(i), start=i, end=i+1, text_content=str(i), visual_summary="室外")
            for i in range(114)
        ]
        self.mapping = [
            dict(macro_scene_id=f"poster_{i+1:03d}", includes_slides=[str(2*i), str(2*i+1)],
                 visual_design={"message": f"目的{i}"}, image_prompt=f"镜头{i}")
            for i in range(57)
        ]
        self.build = Mock(return_value=copy.deepcopy(self.mapping))
        env = patch.dict(os.environ, {"VOICE_OVER_VIDEO_JOB_ID": "myjob",
                                     "USER_REFERENCE_IMAGE_METADATA_JSON": "[]",
                                     "VISUAL_STYLE_PROMPT": "水彩"})
        env.start()
        self.addCleanup(env.stop)

    def plan(self, resume=True):
        return editor.plan_and_finalize(self.scenes, self.story, self.build, checkpoint=self.checkpoint,
                                        resume=resume, version=1, write_json=pipeline._write_json_atomic)

    def answer(self, **kwargs):
        data = json.loads(kwargs["user_prompt"])
        items = data["items"]
        self.assertEqual(data["characters"], self.story["characters"])
        slides = [slide for item in items for slide in
                  self.mapping[int(item["image_prompt"][2:])]["includes_slides"]]
        self.assertEqual([s["slide_id"] for s in data["source"]], slides)
        return json.dumps({"items": [dict(index=item["index"], image_prompt="定稿" + item["image_prompt"],
                                          conflicts=[]) for item in items]})

    def test_shrink_complete_groups_and_resume_from_first_unfinished_after_unknown_error(self):
        spans = []

        def generate(**kwargs):
            batch = json.loads(kwargs["user_prompt"])["items"]
            spans.append((batch[0]["image_prompt"], len(batch)))
            if len(batch) > 2:
                raise ModelPoolOutputLimit("422", outcome_unknown=False)
            if batch[0]["image_prompt"] == "镜头4":
                raise ModelPoolRequestError()
            return self.answer(**kwargs)

        with patch.object(editor, "generate_gemini_text", side_effect=generate):
            with self.assertRaises(ModelPoolRequestError):
                self.plan(resume=False)
        self.assertEqual(spans, [("镜头0", 8), ("镜头0", 4), ("镜头0", 2), ("镜头2", 2), ("镜头4", 2)])
        with patch.object(editor, "generate_gemini_text", side_effect=self.answer) as call:
            rows = self.plan()
            self.assertEqual(call.call_count, 27)
            self.assertEqual(self.plan(), rows)
            self.assertEqual(call.call_count, 27)
        self.build.assert_called_once()
        self.assertEqual(self.build.return_value, self.mapping)
        self.assertEqual([m["macro_scene_id"] for m in rows], [m["macro_scene_id"] for m in self.mapping])
        self.assertEqual([m["includes_slides"] for m in rows], [m["includes_slides"] for m in self.mapping])
        for i, row in enumerate(rows):
            self.assertTrue(row["image_prompt"].endswith(f"定稿镜头{i}"))

    def test_unknown_outcomes_and_malformed_replies_never_automatically_replay(self):
        for failure in (ModelPoolOutputLimit(outcome_unknown=True), ModelPoolRequestError(outcome_unknown=False),
                        TimeoutError("pending"), '{"items":[]}'):
            with self.subTest(failure=failure), patch.object(editor, "generate_gemini_text",
                                                              side_effect=[failure]) as call:
                with self.assertRaises((ModelPoolRequestError, TimeoutError, ValueError)):
                    self.plan()
                call.assert_called_once()
        self.build.assert_called_once()

    def test_single_long_shot_stops_with_specific_message(self):
        for failure in (ModelPoolOutputLimit("422", outcome_unknown=False), GeminiOutputTruncated("truncated")):
            with self.subTest(failure=failure), patch.object(editor, "generate_gemini_text",
                                                              side_effect=failure) as call:
                with self.assertRaisesRegex(type(failure), "单独定稿"):
                    editor.finalize_prompts(self.mapping[:1], self.scenes, self.story)
                call.assert_called_once()

    def test_checkpoint_cannot_cross_job_part_timing_or_settings(self):
        with patch.object(editor, "generate_gemini_text", side_effect=self.answer):
            self.plan()
            self.plan()
            self.checkpoint = self.root / "story_plan.part_002"
            self.plan()
            os.environ["VOICE_OVER_VIDEO_JOB_ID"] = "another"
            self.plan()
            self.scenes[0]["start"] = 0.2
            self.plan()
            self.story["characters"][0]["name"] = "小李"
            self.plan()
            os.environ["VISUAL_STYLE_PROMPT"] = "写实"
            self.plan()
            self.plan(resume=False)
        self.assertEqual(self.build.call_count, 7)

    def test_tampered_progress_stops_before_reuse_or_billing(self):
        with patch.object(editor, "generate_gemini_text", side_effect=self.answer):
            self.plan()
        path = self.checkpoint / "director_prompt_progress.json"
        body = json.loads(path.read_text(encoding="utf-8"))
        body["body"]["done"].reverse()
        pipeline._write_json_atomic(path, body)
        with patch.object(editor, "generate_gemini_text") as call, self.assertRaisesRegex(ValueError, "检查点"):
            self.plan()
        self.build.assert_called_once()
        call.assert_not_called()

    def test_timeline_survives_workspace_reset_and_preserves_short_story(self):
        job = pipeline.Job(id="test", request={})
        checkpoint = self.root / "jobs" / job.id / "artifacts" / "visual_runtime" / "story_plan"
        visual = self.root / "work" / "3_visual_template"
        context = visual / "story_context.json"
        fine = visual / "fine_grained_timeline.json"
        pipeline._write_json_atomic(context, {"source_fingerprint": "short-story"})

        def generate(**_):
            pipeline._write_json_atomic(fine, self.scenes)
            return fine

        def prepare(resume):
            return pipeline._prepare_director_timeline(
                job, Mock(), checkpoint, self.scenes, self.story, resume=resume)

        with patch.object(pipeline, "WORKSPACE_DIR", visual.parent), patch.object(
                pipeline, "JOBS_DIR", self.root / "jobs"), patch.object(
                pipeline, "generate_fine_grained_timeline", side_effect=generate) as call:
            prepare(False)
            fine.unlink()
            context.unlink()
            self.assertTrue(pipeline.restore_step_visual_runtime_checkpoint(job))
            self.assertTrue(context.exists())
            self.assertEqual(json.loads((visual / "story_plan.json").read_text(encoding="utf-8")), self.story)
            self.assertEqual(json.loads(prepare(True).read_text(encoding="utf-8")), self.scenes)
            call.assert_called_once()
            self.scenes[0]["end"] = 0.8
            prepare(True)
            self.assertEqual(call.call_count, 2)
