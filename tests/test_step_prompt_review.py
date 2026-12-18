"""Exercise the guided pause, editable plan, and replay without any live providers."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from backend.app import main, pipeline as p, poster_review


class GuidedPosterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.folder = root / "3_visual_template"
        self.store = p.JobStore()
        self.job = p.Job(id="guided", user_id=3, status="waiting_confirmation", request={
            "step_mode": True, "_step_workflow_version": 2, "_step_mode_stage": "visual_setup",
            "project_name": "图文", "visual_backend": "poster", "language_route": "personal",
            "use_cloud_image_pool": False, "script": "第一句。第二句。"})
        self.store._jobs[self.job.id] = self.job
        self.audio = {"sentence_count": 2, "fingerprint": "original"}
        self.story = dict(generation_source="gemini", source_fingerprint="story")
        self.sent = []
        self.phases = []
        for key, value in (("JOBS_DIR", root / "jobs"), ("WORKSPACE_DIR", root),
                           ("OUTPUT_DIR", root / "out"), ("FINAL_DIR", root / "4_final_video")):
            self.stub(p, key, new=value)
        self.stub(main, "store", new=self.store)
        self.auth = self.stub(main, "require_user", return_value={"id": 3})
        self.stub(main, "_required_job_config_error", return_value="")
        self.stub(main, "validate_step_audio_snapshot", return_value=self.audio)
        self.stub(p, "validate_step_audio_snapshot", return_value=self.audio)
        self.queue = self.stub(self.store, "run_async")
        for name in ("register_job_asset", "upsert_generation_job", "append_generation_job_log",
                     "slice_audio", "copy_part_visual_outputs",
                     "sync_step_visual_snapshot"):
            self.stub(p, name)
        self.stub(p, 'validate_visual_coverage', return_value={'ok': True})
        self.context = self.stub(p, "load_or_create_story_context", return_value={})
        self.plans = self.stub(p, "load_or_create_story_plan", side_effect=self.write_story)
        self.stub(p, "project_global_agent1_plan_to_segment", return_value=self.story)
        self.stub(p, "generate_fine_grained_timeline", side_effect=self.make_fine)
        self.stub(p, "run_command", side_effect=self.module4)
        self.scenes = [dict(slide_id=f"scene_{i+1:03d}", start=i, end=i+1, text_content=text)
                       for i, text in enumerate(("第一句。", "第二句。"))]
        p._write_json_atomic(self.folder / "scene_timeline.json", self.scenes)
        audio = root / "2_audio_srt"
        audio.mkdir()
        (audio / "final_output.wav").write_bytes(b"audio")
        (audio / "final_short.srt").write_bytes(b"srt")

    def stub(self, obj, name, **options):
        mock = patch.object(obj, name, **options)
        self.addCleanup(mock.stop)
        return mock.start()

    def write_story(self, *args, path, **kwargs):
        p._write_json_atomic(path, self.story)
        return self.story

    def make_fine(self, **kwargs):
        dest = self.folder / "fine_grained_timeline.json"
        p._write_json_atomic(dest, p.load_scene_timeline())
        return dest

    def module4(self, job, store, args, label, extra_env):
        phase = extra_env["OCV_POSTER_PROMPT_PHASE"]
        self.phases.append(phase)
        ck = Path(extra_env["VISUAL_CHECKPOINT_DIR"])
        if phase == "planning":
            mapping = [dict(image_prompt=s["text_content"] + "画面", includes_slides=[s["slide_id"]],
                            reference_image_paths=["private.png"]) for s in p.load_scene_timeline()]
            p._write_json_atomic(ck / "poster_mapping.json", mapping)
            p._write_json_atomic(ck / "story_plan.json", self.story)
            p._write_json_atomic(ck / "visual_prompt_plan.json", {"mapping": mapping})
        elif phase == "approved":
            plan = json.loads(Path(extra_env["OCV_POSTER_APPROVAL_PATH"]).read_text(encoding="utf-8"))
            self.sent.extend(plan["mapping"])

    def advance(self, action, **params):
        return main.advance_step_workflow(self.job.id, main.StepWorkflowAdvanceRequest(
            action=action, parameters=params), None)

    def run_stage(self, expected):
        with self.assertRaises(p.GenerationPaused):
            p.render_downstream(self.job, self.store, self.job.request, resume=True)
        self.assertEqual(self.job.request["_step_mode_stage"], expected)
        self.assertEqual(self.job.status, "waiting_confirmation")

    def preview(self):
        self.advance("preview_prompts")
        self.run_stage("prompt_review")
        self.assertFalse(self.sent)
        return main.get_step_prompts(self.job.id, None)

    def test_edit_and_submit_once_without_replanning(self):
        data = self.preview()
        self.assertNotIn('private.png', str(data))
        params = dict(revision=data['revision'], updates={data['items'][1]['id']: '新画面'})
        self.advance("confirm_prompts", **params)
        with self.assertRaises(HTTPException):
            self.advance("confirm_prompts", **params)
        self.run_stage("visual_review")
        self.assertEqual(self.phases, ['planning', 'approved'])
        self.assertEqual([r['image_prompt'] for r in self.sent], ['第一句。画面', '新画面'])
        self.assertEqual(self.sent[1]['reference_image_paths'], ['private.png'])
        self.assertEqual(self.queue.call_count, 2)
        self.context.assert_called_once()
        self.plans.assert_called_once()

    def test_all_parts_pause_before_any_submission_and_keep_local_ids_independent(self):
        self.job.request.update(split_text_threshold=2, auto_split_long_text=True)
        split = self.stub(p, "split_scenes_by_agent1_boundaries", return_value=[[s] for s in self.scenes])
        data = self.preview()
        self.assertEqual(self.phases, ['planning', 'planning'])
        self.assertEqual([i['part'] for i in data['items']], [1, 2])
        self.advance('confirm_prompts', revision=data['revision'], updates={data['items'][1]['id']: '第二段修改'})
        self.run_stage('visual_review')
        self.assertEqual(self.phases, ['planning', 'planning', 'approved', 'approved'])
        self.assertEqual([r['image_prompt'] for r in self.sent], ['第一句。画面', '第二段修改'])
        self.assertEqual([r['includes_slides'] for r in self.sent], [['scene_001'], ['scene_001']])
        split.assert_called_once()
        self.plans.assert_called_once()

    def test_confirmation_cannot_be_bypassed_or_rebound(self):
        data = self.preview()
        revision = data["revision"]
        for action, params in [('start_visual', {'visual_style_prompt': '覆盖'}),
                               ('confirm_prompts', {'revision': 'stale'}),
                               ('confirm_prompts', {'revision': revision, 'updates': {'1:poster:1': ' '}}),
                               ('confirm_prompts', {'revision': revision, 'updates': {'other': '覆盖'}}),
                               ('confirm_prompts', {'revision': revision, 'method': 'other'})]:
            with self.assertRaises(HTTPException):
                self.advance(action, **params)
        with self.assertRaises(HTTPException):
            main.resume_job(self.job.id, None)
        with self.assertRaises(ValueError):
            self.store.resume(self.job)
        self.assertNotIn('visual_style_prompt', self.job.request)
        self.audio['fingerprint'] = 'changed'
        with self.assertRaises(HTTPException):
            self.advance('confirm_prompts', revision=revision)
        self.auth.return_value = {'id': 4}
        with self.assertRaises(HTTPException) as exc:
            main.get_step_prompts(self.job.id, None)
        self.assertEqual(exc.exception.status_code, 404)
        self.queue.assert_called_once()
        self.assertFalse(self.sent)

    def test_missing_approval_fails_closed_even_after_restart(self):
        data = self.preview()
        self.advance('confirm_prompts', revision=data['revision'])
        self.job.request['_step_prompt_revision'] = '0' * 64
        with self.assertRaisesRegex(ValueError, '未找到'):
            p.render_downstream(self.job, self.store, self.job.request, resume=True)
        self.assertFalse(self.sent)

    def test_direct_generation_preserves_old_path(self):
        self.advance('start_visual')
        self.run_stage('visual_review')
        self.assertEqual(self.phases, [''])

    def test_shared_scene_appears_once_and_edit_applies_to_each_binding(self):
        shots = [dict(includes_slides=[s['slide_id']], image_prompt='海报',
                      scene_reference=dict(scene_id='location_1', name='书房', prompt='旧书房'))
                 for s in self.scenes]
        parts = [dict(fine=self.scenes, plan=dict(mapping=shots))]
        rows = poster_review.items(parts)
        self.assertEqual([r['kind'] for r in rows], ['scene', 'poster', 'poster'])
        poster_review.items(parts, {rows[0]['id']: '新书房'})
        self.assertTrue(all(s['scene_reference']['prompt'] == '新书房' for s in shots))
