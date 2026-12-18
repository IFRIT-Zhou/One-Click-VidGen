"""Exercise module 4's free-to-review boundary without live images, models or credentials."""
import copy
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import module4_video_render as poster
from scene_reference_coordinator import bind_scene_references


class PosterPromptReviewTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        work = root / "work"
        work.mkdir()
        self.checkpoint = root / "job" / "story_plan.part_002"
        self.approval = root / "approved.json"
        stack.enter_context(patch.dict(os.environ, {
            "VOICE_OVER_VIDEO_JOB_ID": "job",
            "VOICE_OVER_VIDEO_RESUME": "1",
            "VISUAL_CHECKPOINT_DIR": str(self.checkpoint),
            "STORY_AGENT_PLAN_PATH": str(root / "story_plan.part_002.json"),
            "USER_REFERENCE_IMAGE_PATHS_JSON": "[]",
            "USER_PROTAGONIST_REFERENCE_IMAGE_PATH": "",
            "OCV_POSTER_PROMPT_PHASE": "planning",
            "OCV_POSTER_APPROVAL_PATH": "",
            "OCV_SCENE_REFERENCES_ENABLED": "1", "DIRECTOR_STRATEGY": "stable",
        }))
        for name, filename in {
            "VISUAL_DIR": ".", "ASSETS_DIR": "assets", "TIMELINE_PATH": "timeline.json",
            "STORY_PLAN_PATH": "story_plan.json", "POSTER_MAPPING_PATH": "poster_mapping.json",
            "VISUAL_PROMPT_PLAN_PATH": "visual_prompt_plan.json", "CLOUD_RETRY_STATE_PATH": "retry.json",
        }.items():
            stack.enter_context(patch.object(poster, name, work / filename))
        self.scenes = [dict(slide_id=str(i), text_content=str(i), start=i, end=i+1, visual_summary="室内")
                       for i in (1, 2)]
        self.write(poster.TIMELINE_PATH, self.scenes)
        mapping = [dict(macro_scene_id=f"poster_{i:03d}", includes_slides=[str(i)], image_prompt=f"讲解{i}")
                   for i in (1, 2)]
        self.story = dict(source_fingerprint="unit-test-story", generation_source="gemini",
                          agent_version=1, character_continuity_version=1)
        self.scene_plan = {"scenes": [dict(scene_id="location_1", members=[0, 1],
                                           reason="共同场景", reference_prompt="教室")]}
        mock = lambda *a, **k: stack.enter_context(patch.object(poster, *a, **k))
        mock("backup_poster_mapping")
        mock("write_html")
        mock("_bind_material_references_with_diagnostics", side_effect=lambda rows: rows)
        self.agent1 = mock("load_or_create_story_plan", return_value=self.story)
        self.agent2 = mock("build_macro_mapping", return_value=mapping)
        self.provider = mock("_provider_configs", return_value=[{"api_key": "test"}])
        self.batch = mock("render_posters_concurrently", return_value=[work / "a.jpg", work / "b.jpg"])
        self.render_poster = poster._render_poster_with_retry
        self.scene = mock("_render_poster_with_retry", side_effect=self.render_scene)
        stack.enter_context(patch("director_prompt_editor.finalize_prompts", side_effect=lambda rows, *_: rows))
        self.plan_rooms = stack.enter_context(patch("scene_reference_coordinator.plan_scene_references",
                                                   return_value=self.scene_plan))

    @staticmethod
    def render_scene(macro, pool):
        output = poster._poster_output_path(macro)
        output.write_bytes(b"mock paid asset")
        return output

    @staticmethod
    def write(path, data):
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def plan(self, enhanced=False):
        if enhanced:
            os.environ["DIRECTOR_STRATEGY"] = "enhanced_beta"
        with patch.object(poster, "_recover_missing_scene_references") as recover:
            poster.run_online_poster_engine()
            recover.assert_not_called()
        self.provider.assert_not_called()
        self.scene.assert_not_called()
        self.batch.assert_not_called()
        self.assertFalse(list(poster.ASSETS_DIR.iterdir()))
        plan = json.loads((self.checkpoint / "visual_prompt_plan.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((self.checkpoint / "story_plan.json").read_text(encoding="utf-8")), self.story)
        self.assertEqual(json.loads((self.checkpoint / "poster_mapping.json").read_text(encoding="utf-8")), plan["mapping"])
        return {key: plan[key] for key in ("mapping", "scene_source_fingerprint", "story_source_fingerprint")}

    def approve(self, approval):
        self.write(self.approval, approval)
        os.environ.update(OCV_POSTER_PROMPT_PHASE="approved", OCV_POSTER_APPROVAL_PATH=str(self.approval))
        self.agent1.side_effect = self.agent2.side_effect = AssertionError("must not replan")
        poster.run_online_poster_engine()

    def test_stable_approval_reuses_checkpoint_and_applies_only_edited_text(self):
        approval = self.plan()
        approval["mapping"][1]["image_prompt"] = "用户手动修改的文字"
        poster.POSTER_MAPPING_PATH.write_text("[]", encoding="utf-8")
        self.approve(approval)
        self.batch.assert_called_once()
        self.assertEqual(self.batch.call_args.args[0][1]["image_prompt"], "用户手动修改的文字")
        self.assertEqual(self.agent1.call_count, 1)
        self.assertEqual(self.agent2.call_count, 1)

    def test_enhanced_preview_reserves_real_slots_without_creating_fake_images(self):
        approval = self.plan(enhanced=True)
        self.assertEqual(approval, self.plan(enhanced=True))
        self.plan_rooms.assert_called_once()
        scene = approval["mapping"][0]["scene_reference"]
        self.assertEqual(scene["input_number"], 1)
        self.assertFalse(Path(scene["path"]).exists())
        with self.assertRaisesRegex(ValueError, "不存在"):
            bind_scene_references(approval["mapping"], self.scene_plan, {"location_1": scene["path"]}, {})

    def test_scene_prompt_edits_submit_one_reference_and_reuse_it_after_interruption(self):
        approval = self.plan(enhanced=True)
        for row in approval["mapping"]:
            row["scene_reference"]["prompt"] = "蓝色教室"
        self.batch.side_effect = RuntimeError("interrupted")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.approve(approval)
        self.scene.assert_called_once()
        self.assertTrue(self.scene.call_args.args[0]["image_prompt"].startswith("蓝色教室"))
        paths = [row["scene_reference"]["path"] for row in self.batch.call_args.args[0]]
        self.assertEqual(paths[0], paths[1])
        scene = Path(paths[0])
        self.assertEqual(scene.read_bytes(), b"mock paid asset")
        scene.unlink()  # Simulate shared workspace cleanup. The per-job checkpoint is authoritative.
        self.batch.side_effect = None
        self.approve(approval)
        self.scene.assert_called_once()
        self.assertEqual(scene.read_bytes(), b"mock paid asset")
        self.assertEqual(self.batch.call_args.args[0][1]["reference_image_paths"], [str(scene)])
        approval["mapping"][0]["image_prompt"] = "another version"
        with self.assertRaisesRegex(ValueError, "其他提示词"):
            self.approve(approval)
        self.assertEqual(self.batch.call_count, 2)

    def test_approved_partial_poster_uses_actual_checkpointed_name(self):
        approval = self.plan()
        self.approve(approval)
        saved = self.checkpoint / "assets" / "poster_001_moderation.jpg"
        saved.parent.mkdir(exist_ok=True)
        saved.write_bytes(b"paid")
        mapping = json.loads((self.checkpoint / "poster_mapping.json").read_text(encoding="utf-8"))
        mapping[0]["asset_filename"] = saved.name
        self.write(self.checkpoint / "poster_mapping.json", mapping)
        # The final export sets asset_filename by mutating the list in-place;
        # inspect what the renderer received before the export.
        self.batch.side_effect = lambda rows, _: [self.render_poster(rows[0], None), poster.ASSETS_DIR / "b.jpg"]
        with patch.object(poster, "_render_poster_attempts", side_effect=AssertionError("already generated")):
            self.approve(approval)
        self.assertEqual((poster.ASSETS_DIR / saved.name).read_bytes(), b"paid")

    def test_interrupted_second_room_preserves_first_rooms_rewritten_output_name(self):
        self.scenes.extend(dict(slide_id=str(i), text_content=str(i), start=i, end=i+1, visual_summary="室外")
                           for i in (3, 4))
        self.write(poster.TIMELINE_PATH, self.scenes)
        self.agent2.return_value.extend(dict(macro_scene_id=f"poster_{i:03d}", includes_slides=[str(i)],
                                             image_prompt=f"讲解{i}") for i in (3, 4))
        self.scene_plan["scenes"].append(dict(scene_id="location_2", members=[2, 3],
                                              reason="另一个场景", reference_prompt="操场"))
        approval = self.plan(enhanced=True)
        room = poster.ASSETS_DIR / "scene_ref_location_1_rewritten.jpg"
        def interrupted(macro, pool):
            if macro["macro_scene_id"] == "scene_ref_location_1":
                room.write_bytes(b"paid")
                return room
            raise RuntimeError("interrupted")
        self.scene.side_effect = interrupted
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.approve(approval)
        room.unlink()
        self.scene.reset_mock()
        self.scene.side_effect = self.render_scene
        self.batch.return_value *= 2
        self.approve(approval)
        self.scene.assert_called_once()
        self.assertEqual(self.scene.call_args.args[0]["macro_scene_id"], "scene_ref_location_2")
        self.assertEqual(room.read_bytes(), b"paid")

    def test_invalid_approvals_fail_before_any_paid_scene(self):
        approval = self.plan(enhanced=True)
        for key in ("story_source_fingerprint", "scene_source_fingerprint"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.approve({**approval, key: "stale"})
        for change in ({"image_prompt": " "}, {"macro_scene_id": "wrong"}, {"includes_slides": ["2"]},
                       {"reference_image_paths": ["other.jpg"]}, {"_output_path": "foreign"}):
            other = copy.deepcopy(approval)
            other["mapping"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.approve(other)
        other = copy.deepcopy(approval)
        other["mapping"][1]["scene_reference"]["prompt"] = "矛盾的房间"
        with self.assertRaises(ValueError):
            self.approve(other)
        self.write(poster.TIMELINE_PATH, [{**s, "text_content": "changed"} for s in self.scenes])
        with self.assertRaisesRegex(ValueError, "字幕场景已变化"):
            self.approve(approval)
        self.scene.assert_not_called()
        self.batch.assert_not_called()

    def test_preview_cannot_adopt_another_parts_image_or_approval(self):
        poster.ASSETS_DIR.mkdir()
        orphan = poster.ASSETS_DIR / "scene_ref_location_1_other.jpg"
        orphan.write_bytes(b"foreign")
        self.write(poster.POSTER_MAPPING_PATH, [{"image_prompt": "foreign"}])
        self.write(poster.VISUAL_PROMPT_PLAN_PATH, {"approval_digest": "foreign"})
        poster.run_online_poster_engine()
        self.agent2.assert_called_once()
        self.assertFalse((self.checkpoint / "assets" / orphan.name).exists())
        self.batch.assert_not_called()
        self.scene.assert_not_called()

    def test_preview_retry_never_forgets_prior_approval(self):
        approval = self.plan()
        self.approve(approval)
        os.environ.update(OCV_POSTER_PROMPT_PHASE="planning", OCV_POSTER_APPROVAL_PATH="")
        self.agent1.side_effect = None
        with self.assertRaisesRegex(ValueError, "已经确认"):
            poster.run_online_poster_engine()
        self.batch.assert_called_once()

    def test_preview_phase_cannot_silently_default_to_render(self):
        for phase, path in (("unknown", ""), ("", "approved.json")):
            with self.subTest(phase=phase), patch.dict(os.environ, {
                    "OCV_POSTER_PROMPT_PHASE": phase, "OCV_POSTER_APPROVAL_PATH": path}):
                with self.assertRaises(ValueError):
                    poster.run_online_poster_engine()
        self.batch.assert_not_called()
        self.provider.assert_not_called()

    def test_missing_or_expired_plan_cannot_fall_back_to_live_workspace(self):
        approval = self.plan()
        for filename in ("story_plan.json", "poster_mapping.json", "visual_prompt_plan.json"):
            path = self.checkpoint / filename
            saved = path.read_bytes()
            path.unlink()
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "检查点不完整"):
                self.approve(approval)
            path.write_bytes(saved)
        path = self.checkpoint / "visual_prompt_plan.json"
        self.write(path, {**json.loads(path.read_text(encoding="utf-8")), "agent_version": 0})
        with self.assertRaisesRegex(ValueError, "版本"):
            self.approve(approval)
        self.scene.assert_not_called()
        self.batch.assert_not_called()

    def test_one_click_still_submits_without_review(self):
        os.environ.pop("OCV_POSTER_PROMPT_PHASE")
        os.environ["DIRECTOR_STRATEGY"] = "enhanced_beta"
        poster.run_online_poster_engine()
        self.scene.assert_called_once()
        self.batch.assert_called_once()
