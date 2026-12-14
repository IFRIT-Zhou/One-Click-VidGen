import copy
import unittest
from unittest.mock import patch

import test_codex_bridge as fixtures
from backend.app import codex_bridge as bridge


class PatchTests(unittest.TestCase):
    endpoint = fixtures.CodexBridgeTests.endpoint
    load = fixtures.CodexBridgeTests.load
    dynamic = fixtures.CodexBridgeTests.dynamic

    def setUp(self):
        fixtures.CodexBridgeTests.setUp(self)
        self.dynamic()
        self.assertTrue(self.client.post(self.endpoint('apply'), json=self.payload).json()['ok'])
        r = self.load()
        r['shots'].append({'id': 'untouched', 'kind': 'static', 'slide_ids': [], 'image': 'assets/other.jpg',
                           'image_prompt': 'legacy draft', 'private_field': {'keep': True}})
        s = r['shots'][0]
        s.update(image='assets/image.jpg', image_status='completed', video='assets/video.mp4',
                 video_status='completed', video_version='old', generation_options={'backend': 'api'})
        r.update(status='completed', export={'raw': '/paid-output.mp4'})
        bridge.studio.save(self.path, r)
        for name in ('image.jpg', 'video.mp4', 'other.jpg'):
            (self.path/'assets'/name).write_bytes(b'paid-asset')
        self.before = self.load()
        self.repair = {'revision': r['revision'], 'timeline_token': bridge.timeline_token(r, self.path),
                       'audio_confirmed': True, 'shots': [{'id': 'shot01', 'image_prompt': '主体处于初始状态，清晰全景'}]}

    def run_patch(self, commit=True):
        return self.client.post(self.endpoint('patch-apply' if commit else 'patch-validate'), json=self.repair)

    def test_redraw_library_bindings_reach_native_and_bridge_generation(self):
        from backend.app import codex_image_generation as images
        r = self.load()
        r['redraw_references'] = [{'id': 'uploaded-photo', 'file': 'assets/other.jpg', 'label': '照片'}]
        r['shots'][0]['redraw_selection'] = {'reference_ids': [], 'use_current_image': True, 'use_scene_reference': False}
        bridge.studio.save(self.path, r)
        self.repair['shots'][0].update(reference_ids=['uploaded-photo'], image_prompt='主体处于初始状态，图1为主体外观参考，清晰全景')
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        after = self.load(); shot = after['shots'][0]
        self.assertEqual(shot['reference_ids'], ['uploaded-photo'])
        self.assertEqual(shot['redraw_selection']['reference_ids'], ['uploaded-photo'])
        self.assertFalse(shot['redraw_selection']['use_current_image'])
        self.assertEqual(bridge.studio._shot_reference_paths(self.path, after, shot), [str((self.path/'assets/other.jpg').resolve())])
        pack = bridge.compact_pack(after, self.path)
        row = next(r for r in pack['references'] if r['id']=='uploaded-photo')
        self.assertEqual(row['source'], 'redraw')
        self.assertEqual(self.client.get(row['url']).status_code, 200)
        item = images.BatchItem(shot_id=shot['id'], request_id='reference-binding-test')
        with patch.object(bridge.studio, '_image_configs', return_value=[{'method': 'mock'}]):
            public, frozen = images.prepare(self.path, after, item, {'id': 1})
        self.assertEqual(public['reference_ids'], ['uploaded-photo'])
        self.assertEqual(public['actual_reference_count'], 1)
        self.assertEqual(frozen['refs'], [str((self.path/'assets/other.jpg').resolve())])
        self.assertEqual(after['audio'], self.before['audio'])
        self.assertEqual(after['scenes'], self.before['scenes'])

    def test_redraw_library_missing_or_external_files_rejected(self):
        for file in ('assets/not-found.jpg', '../outside.jpg'):
            r = self.load(); r['redraw_references'] = [{'id': 'bad-ref', 'file': file}]
            bridge.studio.save(self.path, r)
            self.repair['shots'][0].update(reference_ids=['bad-ref'])
            result = self.run_patch(False).json()
            self.assertFalse(result['ok'], result)
            self.assertEqual(self.load()['shots'][0].get('reference_ids'), self.before['shots'][0].get('reference_ids'))

    def test_clear_binding_clears_stale_redraw_selection(self):
        r = self.load(); r['redraw_references'] = [{'id':'photo', 'file':'assets/other.jpg'}]
        r['shots'][0]['reference_ids']=['photo']
        r['shots'][0]['redraw_selection']={'reference_ids':['photo'], 'use_current_image':True}
        bridge.studio.save(self.path,r)
        self.repair['shots'][0]['reference_ids']=[]
        result=self.run_patch().json()
        self.assertTrue(result['ok'],result)
        self.assertEqual(self.load()['shots'][0]['redraw_selection']['reference_ids'],[])

    def test_patch_dry_run_no_writes(self):
        raw = (self.path/'record.json').read_bytes()
        result = self.run_patch(False).json()
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['impacts'][0]['image_needs_review'])
        self.assertTrue(result['impacts'][0]['video_needs_review'])
        self.assertEqual((self.path/'record.json').read_bytes(), raw)

    def test_pending_design_can_be_repaired_but_is_not_implicitly_confirmed(self):
        r = self.load()
        r['shots'][0].update(design_needs_review=True, design_review_confirmed=False)
        bridge.studio.save(self.path, r)
        raw = (self.path / 'record.json').read_bytes()
        preview = self.run_patch(False).json()
        self.assertTrue(preview['ok'], preview)
        self.assertEqual(preview['design_review_required'], ['shot01'])
        self.assertEqual((self.path / 'record.json').read_bytes(), raw)
        result = self.run_patch().json()
        self.assertTrue(result['written'], result)
        self.assertFalse(result['generation_started'])
        self.assertEqual(result['design_review_required'], ['shot01'])
        after = self.load()
        self.assertTrue(after['shots'][0]['design_needs_review'])
        self.assertFalse(after['shots'][0]['design_review_confirmed'])
        self.assertEqual(after['shots'][1], r['shots'][1])
        self.assertEqual(after['audio'], r['audio'])
        self.assertEqual(after['scenes'], r['scenes'])
        with self.assertRaisesRegex(ValueError, '字幕范围已调整'):
            bridge.audit_storyboard([after['shots'][0]], set())

    def test_pending_design_does_not_bypass_actual_design_validation(self):
        r = self.load()
        r['shots'][0].update(design_needs_review=True, intent='')
        bridge.studio.save(self.path, r)
        raw = (self.path / 'record.json').read_bytes()
        result = self.run_patch().json()
        self.assertFalse(result['ok'], result)
        self.assertIn('缺少本镜头表达目的', str(result['errors']))
        self.assertEqual((self.path / 'record.json').read_bytes(), raw)

    def test_split_patch_and_confirm_with_uploaded_reference_end_to_end(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.include_router(bridge.studio.router)
        client = TestClient(app)
        base = f'/api/video-studio/{self.id}'
        r = self.load()
        r['shots'] = r['shots'][:1]
        r.update(status='image_review', redraw_references=[
            {'id': 'img_uploaded', 'file': 'assets/other.jpg'}])
        r['shots'][0]['reference_ids'] = ['img_uploaded']
        motion = copy.deepcopy(r['shots'][0]['motion_plan'])
        bridge.studio.save(self.path, r)
        with patch.object(bridge.studio, 'require_user', return_value=self.user):
            split = client.post(base + '/structure', json={
                'revision': r['revision'], 'action': 'split', 'index': 0, 'boundary': 1})
            self.assertEqual(split.status_code, 200, split.text)
            split_record = self.load()
            ids = [s['id'] for s in split_record['shots']]
            self.repair.update(revision=split_record['revision'],
                timeline_token=bridge.timeline_token(split_record, self.path),
                shots=[{'id': sid, 'intent': f'第{index+1}段新设计',
                        'image_prompt': '图1为主体参考，主体处于初始状态，清晰全景',
                        'motion_plan': motion} for index, sid in enumerate(ids)])
            result = self.run_patch().json()
            self.assertTrue(result['written'], result)
            self.assertEqual(result['design_review_required'], ids)
            self.assertFalse(result['generation_started'])
            for sid in ids:
                current = self.load()
                response = client.post(base + '/design/confirm', json={
                    'revision': current['revision'], 'shot_id': sid})
                self.assertEqual(response.status_code, 200, response.text)
            final = self.load()
            self.assertTrue(all(s['design_review_confirmed'] for s in final['shots']))
            self.assertFalse(any(s['design_needs_review'] for s in final['shots']))
            self.assertEqual(final['audio'], r['audio'])
            self.assertEqual(final['scenes'], r['scenes'])
            self.assertTrue(all(s['reference_ids'] == ['img_uploaded'] for s in final['shots']))

    def test_patch_preserves_timeline_other_shots_assets_settings(self):
        result = self.run_patch().json()
        self.assertTrue(result['written'], result)
        after = self.load()
        for key in ('audio', 'scenes', 'settings', 'references'):
            self.assertEqual(after[key], self.before[key])
        self.assertEqual(after['shots'][1], self.before['shots'][1])
        a, b = after['shots'][0], self.before['shots'][0]
        for key in ('id', 'slide_ids', 'start', 'end', 'duration', 'kind', 'generation_options', 'image'):
            self.assertEqual(a[key], b[key], key)
        self.assertTrue(a['image_prompt_out_of_sync'])
        self.assertTrue(a['image_material_numbers_bound'])
        self.assertNotIn('video', a)
        self.assertEqual(a['video_history'][-1]['video'], b['video'])
        self.assertEqual(a['video_status'], 'pending')
        self.assertNotIn('export', after)
        self.assertEqual(after['codex_bridge']['export_history'][-1]['export'], self.before['export'])
        self.assertEqual(after['status'], 'image_review')
        self.assertEqual(after['codex_bridge']['evidence'], self.before['codex_bridge']['evidence'])
        self.assertFalse(result['generation_started'])
        for name in ('image.jpg', 'video.mp4', 'other.jpg'):
            self.assertEqual((self.path/'assets'/name).read_bytes(), b'paid-asset')
        backup = bridge.read_record(self.path/'codex_bridge_backups'/result['backup_id'])
        for key in self.before:
            if key != 'updated_at':
                self.assertEqual(backup[key], self.before[key], key)

    def test_patch_before_any_core_image_keeps_storyboard_stage(self):
        r = self.load()
        for shot in r['shots']:
            for key in ('image', 'image_status', 'video', 'video_status', 'video_version'):
                shot.pop(key, None)
        r['status'] = 'storyboard_review'
        r.pop('export', None)
        bridge.studio.save(self.path, r)
        self.repair.update(revision=r['revision'], timeline_token=bridge.timeline_token(r, self.path))
        result = self.run_patch().json()
        self.assertTrue(result['written'], result)
        self.assertEqual(self.load()['status'], 'storyboard_review')

    def test_missing_global_image_key_is_readable_not_internal_error(self):
        import module4_video_render as visual
        r = self.load()
        r['creation_parameters'] = {'use_cloud_image_pool': False}
        with patch.object(visual, '_provider_configs', side_effect=RuntimeError('missing key')):
            with self.assertRaisesRegex(ValueError, '还没有选择出图渠道'):
                bridge.studio._image_configs(r, 1)

    def test_video_only_does_not_invalidate_image(self):
        self.repair['shots'] = [{'id': 'shot01', 'video_prompt': '图1为主体参考，主体逐步变化，固定机位。'}]
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        self.assertFalse(result['impacts'][0]['image_needs_review'])
        self.assertEqual(self.load()['shots'][0]['image'], self.before['shots'][0]['image'])
        self.assertNotIn('image_prompt_out_of_sync', self.load()['shots'][0])
        self.assertEqual(self.load()['status'], 'video_review')

    def test_motion_update_compiles_new_video_prompt(self):
        motion = copy.deepcopy(self.before['shots'][0]['motion_plan'])
        motion['beats'][0]['action'] = '主体缓慢上升后停住'
        self.repair['shots'] = [{'id': 'shot01', 'motion_plan': motion}]
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        self.assertIn('主体缓慢上升后停住', self.load()['shots'][0]['video_prompt'])
        self.assertIn('主体缓慢上升后停住', self.load()['shots'][0]['action'])

    def test_receipt_idempotent_then_rejects_other_edits(self):
        result = self.run_patch().json()
        self.assertTrue(result['written'], result)
        raw = (self.path/'record.json').read_bytes()
        self.assertTrue(self.run_patch().json()['already_applied'])
        self.assertEqual((self.path/'record.json').read_bytes(), raw)
        r = self.load(); r['revision'] += 1; bridge.studio.save(self.path, r)
        self.assertEqual(self.run_patch().status_code, 409)

    def test_noop_no_revision_or_backup(self):
        self.repair['shots'][0]['image_prompt'] = self.before['shots'][0]['image_prompt']
        raw = (self.path/'record.json').read_bytes()
        result = self.run_patch().json()
        self.assertTrue(result['ok']); self.assertFalse(result['written'])
        self.assertEqual(result['changed'], [])
        self.assertEqual((self.path/'record.json').read_bytes(), raw)

    def test_frozen_fields_null_and_empty_patch_rejected(self):
        for field, value in [('kind', None), ('slide_ids', []), ('start', 0), ('video', ''),
                             ('image_prompt', None), ('reference_ids', None)]:
            self.repair['shots'] = [{'id': 'shot01', field: value}]
            self.assertEqual(self.run_patch().status_code, 422, field)
        self.repair['shots'] = [{'id': 'shot01'}]
        self.assertEqual(self.run_patch().status_code, 422)

    def test_kind_change_to_static_archives_video_and_clears_motion(self):
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'static'}]
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        self.assertNotIn('shot_kind', result['preserved'])
        shot = self.load()['shots'][0]
        self.assertEqual(shot['kind'], 'static')
        self.assertEqual(shot['motion_plan'], {})
        self.assertFalse(shot.get('video'))
        self.assertEqual(shot['video_history'][-1]['video'], 'assets/video.mp4')
        self.assertEqual(self.load()['scenes'], self.before['scenes'])

    def test_kind_change_rules(self):
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'static', 'video_prompt': '不该有'}]
        self.assertFalse(self.run_patch().json()['ok'])
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'static'}]
        self.assertTrue(self.run_patch().json()['ok'])
        r = self.load(); r['shots'][0]['duration'] = 20.0; bridge.studio.save(self.path, r)
        motion = copy.deepcopy(self.payload['shots'][0]['motion_plan'])
        self.repair.update(revision=r['revision'], timeline_token=bridge.timeline_token(r, self.path))
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'video', 'motion_plan': motion}]
        result = self.run_patch(commit=False).json()
        self.assertFalse(result['ok'])
        self.assertIn('不能改为动态', result['errors'][0])
        r['shots'][0]['duration'] = 9.0; bridge.studio.save(self.path, r)
        self.repair['timeline_token'] = bridge.timeline_token(r, self.path)
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        shot = self.load()['shots'][0]
        self.assertEqual((shot['kind'], shot['generation_duration']), ('video', 9))
        self.assertTrue(shot['video_prompt'])

    def test_semantic_turns_must_be_found_in_shot(self):
        self.repair['shots'] = [{'id': 'shot01', 'semantic': {'speech_mode': 'dialogue', 'speech_turns': [
            {'source_text': '完全不存在的话', 'speaker': '老师', 'mode': 'spoken', 'on_screen': 'dialogue', 'certainty': 'explicit'}]}}]
        result = self.run_patch(commit=False).json()
        self.assertFalse(result['ok'])
        self.assertEqual(result['problems'][0]['shot_id'], 'shot01')

    def test_unknown_duplicate_and_atomic_batch(self):
        raw = (self.path/'record.json').read_bytes()
        for identity in ('missing', 'shot01'):
            self.repair['shots'] = [{'id': 'shot01', 'intent': 'new'}, {'id': identity, 'intent': 'new'}]
            self.assertFalse(self.run_patch().json()['ok'])
            self.assertEqual((self.path/'record.json').read_bytes(), raw)

    def test_reference_binding_requires_prompt_and_real_file(self):
        r = self.load(); r['references'] = [{'id': 'r5', 'label': '图5', 'file': 'assets/ref.jpg'}]
        bridge.studio.save(self.path, r)
        self.repair['shots'] = [{'id': 'shot01', 'reference_ids': ['r5']}]
        self.assertFalse(self.run_patch().json()['ok'])
        self.repair['shots'][0]['image_prompt'] = '主体处于初始状态，按图1形象'
        self.assertFalse(self.run_patch().json()['ok'])
        (self.path/'assets/ref.jpg').write_bytes(b'ref')
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        row = self.load()['shots'][0]
        self.assertIn('图1', bridge.studio._bind_material_numbers(self.load(), row, row['image_prompt']))

    def test_evidence_only_preserves_media_and_stage(self):
        self.repair['shots'] = [{'id': 'shot01', 'evidence': '第8页'}]
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        self.assertFalse(result['impacts'][0]['video_needs_review'])
        self.assertEqual(self.load()['export'], self.before['export'])
        self.assertEqual(self.load()['status'], 'completed')
        self.assertEqual(self.load()['shots'][0]['video'], self.before['shots'][0]['video'])

    def test_busy_timeline_and_ownership_guards(self):
        with patch.object(bridge.studio, 'ACTIVE', {str(self.path)}):
            self.assertEqual(self.run_patch().status_code, 409)
        with patch.object(bridge.studio, 'project_has_image_edits', return_value=True):
            self.assertEqual(self.run_patch().status_code, 409)
        self.repair['timeline_token'] = '0'*64
        self.assertEqual(self.run_patch().status_code, 409)
        self.user = {'id': 2}
        self.assertEqual(self.run_patch().status_code, 404)

    def test_patch_backup_failure_no_write(self):
        raw = (self.path/'record.json').read_bytes()
        with patch.object(bridge.studio, 'save', side_effect=OSError('full')):
            with self.assertRaises(OSError):
                self.run_patch()
        self.assertEqual((self.path/'record.json').read_bytes(), raw)

    def test_static_repair_keeps_kind_and_reference_only_clear_is_explicit(self):
        r = self.load(); s = r['shots'][0]
        s.update(kind='static', action='', motion_plan={}, video_prompt='')
        for key in ('video', 'video_version', 'video_status'):
            s.pop(key, None)
        bridge.studio.save(self.path, r)
        result = self.run_patch().json()
        self.assertTrue(result['ok'], result)
        self.assertFalse(result['impacts'][0]['video_needs_review'])
        self.assertEqual(self.load()['shots'][0]['kind'], 'static')
        self.assertEqual(self.load()['shots'][0]['image'], s['image'])

    def test_pending_paid_task_identity_is_not_discarded(self):
        r = self.load(); r['shots'][0].update(video_status='failed', video_task_id='paid', video_terminal=False)
        bridge.studio.save(self.path, r)
        self.assertEqual(self.run_patch().status_code, 409)
        self.assertEqual(self.load()['shots'][0]['video_task_id'], 'paid')

    def test_source_audio_edit_requires_sync(self):
        from backend.app.tts_editor import tts_editor
        r = self.load(); r['source_project'] = {'id': 'audio-job'}
        bridge.studio.save(self.path, r)
        with patch.object(tts_editor, 'status', return_value={'status': 'running'}):
            self.assertEqual(self.run_patch().status_code, 409)
        with patch.object(tts_editor, 'status', return_value={'status': 'done'}), \
             patch.object(tts_editor, '_project_dir', return_value=self.root/'missing'):
            self.assertEqual(self.run_patch().status_code, 409)

    def test_readback_failure_restores_record(self):
        real_read = bridge.read_record
        reads = 0

        def broken(path):
            nonlocal reads
            r = real_read(path)
            if path == self.path:
                reads += 1
                if reads == 2:
                    r['shots'] = []
            return r

        with patch.object(bridge, 'read_record', side_effect=broken):
            self.assertEqual(self.run_patch().status_code, 500)
        r = self.load()
        for key in self.before:
            if key != 'updated_at':
                self.assertEqual(r[key], self.before[key], key)

    def test_invalid_dynamic_text_contract_no_partial_write(self):
        self.repair['shots'] = [{'id': 'shot01', 'image_prompt': '空白房间'}]
        raw = (self.path/'record.json').read_bytes()
        self.assertFalse(self.run_patch().json()['ok'])
        self.assertEqual((self.path/'record.json').read_bytes(), raw)
