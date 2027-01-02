"""Offline regression for a final segment with one rejected shot and 54 paid results."""
import io
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

import module4_video_render as visual
from backend.app import main, pipeline, poster_rescue as rescue


class PosterRescueTest(unittest.TestCase):
    def setUp(self):
        s = ExitStack()
        self.addCleanup(s.close)
        temp = Path(s.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.store = pipeline.JobStore()
        s.enter_context(patch.object(main, 'store', self.store))
        self.auth = s.enter_context(patch.object(main, 'require_user', return_value={'id': 1}))
        s.enter_context(patch.object(pipeline, 'JOBS_DIR', temp))
        s.enter_context(patch.object(pipeline, 'upsert_generation_job'))
        s.enter_context(patch.object(pipeline, 'append_generation_job_log'))
        s.enter_context(patch.object(self.store, 'run_async'))
        self.job = self.store.create({'script': 'test'}, user_id=1)
        self.job.status, self.job.step = 'failed', 'visual'
        self.root = temp / self.job.id / 'artifacts' / 'visual_runtime'
        self.part = self.root / 'story_plan.part_003'
        self.url = '/api/jobs/' + self.job.id + '/poster-rescue'
        self.http = TestClient(main.app)
        self.addCleanup(self.http.close)
        v = temp / 'visual'
        s.enter_context(patch.multiple(visual, VISUAL_DIR=v, ASSETS_DIR=v / 'assets',
            STORY_PLAN_PATH=v / 'story_plan.json', CLOUD_RETRY_STATE_PATH=v / 'retry.json',
            POSTER_MAPPING_PATH=v / 'poster_mapping.json',
            VISUAL_PROMPT_PLAN_PATH=v / 'visual_prompt_plan.json'))
        visual.ASSETS_DIR.mkdir(parents=True)
        s.enter_context(patch.dict(os.environ, {'VISUAL_CHECKPOINT_DIR': str(self.part),
                                               'OCV_POSTER_PROMPT_PHASE': 'approved'}))
        self.shot = dict(macro_scene_id='poster_001', includes_slides=['s1'], image_prompt='原提示词',
                         reference_image_paths=['private.jpg', 'scene.jpg'], reference_image_ids=['图3'],
                         scene_reference={'input_number': 2, 'path': 'scene.jpg'})
        self.provider = [dict(cloud_pool='1', api_key='test')]
        buf = io.BytesIO()
        Image.new('RGB', (32, 24)).save(buf, format='PNG')
        self.png = buf.getvalue()

    def form(self):
        response = self.http.get(self.url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('private.jpg', response.text)
        row, = response.json()['items']
        return {key: row[key] for key in ['id', 'part', 'revision']}

    def fail(self):
        rescue.record_failure(self.part, self.shot, moderation=True)
        return self.form()

    def test_55_with_one_rejected_then_local_replacement(self):
        mapping = [dict(self.shot, macro_scene_id=f'poster_{i:03d}') for i in range(1, 56)]
        def result(macro, _):
            if macro['macro_scene_id'] == 'poster_001':
                raise visual.RunningHubModerationError('1501', confirmed_terminal=True, error_code=1501)
            path = visual._poster_output_path(macro)
            path.write_bytes(self.png)
            return path
        with patch.object(visual, '_render_poster_attempts', side_effect=result) as attempt:
            with self.assertRaisesRegex(RuntimeError, '处理失败图片'):
                visual.render_posters_concurrently(mapping, self.provider)
            self.assertEqual(attempt.call_count, 55)
            self.assertEqual(len(list((self.part / 'assets').glob('*'))), 54)
            with self.assertRaisesRegex(ValueError, '处理失败图片'):
                self.store.resume(self.job)
            with self.assertRaisesRegex(ValueError, '处理失败图片'):
                visual.render_posters_concurrently(mapping, self.provider)
            data = self.form()
            self.assertEqual(data['part'], self.part.name)
            files = {'image': ('x.png', self.png, 'image/png')}
            saved = self.http.post(self.url, data=data, files=files)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(saved.json()['items'][0]['resolved'])
            self.assertEqual(self.http.post(self.url, data=data, files=files).status_code, 409)
            self.store.run_async.assert_not_called()
            self.store.resume(self.job)
            self.store.run_async.assert_called_once()
            self.assertTrue(visual._restore_visual_checkpoint())
            original = json.loads(visual.POSTER_MAPPING_PATH.read_text(encoding='utf-8'))
            paths = visual.render_posters_concurrently(original, self.provider)
            self.assertEqual(attempt.call_count, 55)
            self.assertEqual(len(set(paths)), 55)
            self.assertIn('poster_001_local_', paths[0].name)
            self.assertEqual(rescue.items(self.root), [])
            self.assertEqual(paths[1].read_bytes(), self.png)

    def test_edit_and_reject_again_without_mutating_approved_structure(self):
        form = self.fail()
        for keep in ('[-1]', '[true]', '["0"]', '[0,0]', '[2]', '[0,1]'):
            self.assertEqual(self.http.post(self.url, data={
                **form, 'prompt': self.shot['image_prompt'], 'keep': keep}).status_code, 409)
        saved = self.http.post(self.url, data={**form, 'keep': '[1]', 'prompt': '图1为场景'})
        self.assertEqual(saved.status_code, 200, saved.text)
        with patch.object(visual, '_render_poster_attempts', side_effect=visual.RunningHubModerationError(
                'rejected again', confirmed_terminal=True)) as submit:
            with self.assertRaisesRegex(RuntimeError, '处理失败图片'):
                visual.render_posters_concurrently([self.shot], self.provider)
        effective = submit.call_args.args[0]
        self.assertEqual(effective['image_prompt'], '图1为场景')
        self.assertEqual(effective['reference_image_paths'], ['scene.jpg'])
        self.assertEqual(effective['scene_reference']['input_number'], 1)
        self.assertEqual(self.shot['scene_reference']['input_number'], 2)
        self.assertEqual(self.shot['image_prompt'], '原提示词')
        self.assertEqual(self.http.get(self.url).json()['items'][0]['keep'], [1])
        self.assertNotEqual(form, self.form())
        self.assertEqual(self.http.post(self.url, data={**self.form(), 'prompt': '无参考', 'keep': '[]'}).status_code, 200)
        edited, _ = rescue.prepare(self.part, self.shot, visual.ASSETS_DIR)
        self.assertEqual(edited['reference_image_paths'], [])
        self.assertTrue(edited['reference_binding_version'])
        self.assertNotIn('scene_reference', edited)
        with self.assertRaisesRegex(ValueError, '不匹配'):
            rescue.prepare(self.part, dict(self.shot, includes_slides=['another']), visual.ASSETS_DIR)
        self.assertIs(self.shot, rescue.prepare(self.root / 'story_plan.part_001', self.shot, visual.ASSETS_DIR)[0])

    def test_no_decision_for_unknown_receipt(self):
        with patch.object(visual, '_render_poster_attempts', side_effect=visual.CloudImagePaused('pending')):
            with self.assertRaises(visual.CloudImagePaused):
                visual.render_posters_concurrently([self.shot], self.provider)
        self.assertEqual(rescue.items(self.root), [])

    def test_ownership_state_bad_path_or_image(self):
        form = self.fail()
        self.auth.return_value = {'id': 2}
        self.assertEqual(self.http.get(self.url).status_code, 404)
        data = {**form, 'keep': '[]', 'prompt': 'new'}
        self.assertEqual(self.http.post(self.url, data=data).status_code, 404)
        self.auth.return_value = {'id': 1}
        self.assertEqual(self.http.post(self.url, data={**data, 'part': '../'}).status_code, 409)
        self.assertEqual(self.http.post(self.url, data=form, files={'image': ('x.jpg', b'nope')}).status_code, 400)
        self.job.status = 'running'
        self.assertEqual(self.http.post(self.url, data=data).status_code, 409)
        self.assertEqual(self.store.run_async.call_count, 0)

    def test_lost_replacement_reopens_choice(self):
        form = self.fail()
        saved = self.http.post(self.url, data=form, files={'image': ('sample.png', self.png)})
        self.assertEqual(saved.status_code, 200)
        next(self.part.glob('poster_rescue/*.jpg')).write_bytes(b'truncated')
        with self.assertRaisesRegex(ValueError, '处理失败图片'):
            rescue.validate_part(self.part, [self.shot])
        self.assertFalse(self.http.get(self.url).json()['items'][0]['resolved'])
        self.assertNotEqual(self.form()['revision'], form['revision'])

    def test_recover_queued_one_click_after_restart(self):
        form = self.fail()
        self.assertEqual(self.http.post(self.url, data={**form, 'prompt': 'edited', 'keep': '[]'}).status_code, 200)
        self.job.status = 'queued'
        with patch.object(pipeline, 'load_generation_jobs', return_value=[self.job.snapshot()]):
            self.store.load_persisted()
        self.store.run_async.assert_called_once_with(self.store.get(self.job.id), resume=True)
