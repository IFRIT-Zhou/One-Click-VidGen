import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from backend.app import codex_bridge as bridge


class CodexBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.user = {'id': 1}
        for target, attribute, value in [(bridge, 'ROOT', self.root/'bridge'),
                (bridge.studio, 'ROOT', self.root/'video'), (bridge, 'enabled', lambda: True),
                (bridge, 'require_user', lambda request: self.user)]:
            p = patch.object(target, attribute, value); p.start(); self.addCleanup(p.stop)
        app = FastAPI(); app.include_router(bridge.router)
        self.client = TestClient(app)
        self.id = 'a'*32
        self.path = bridge.studio.directory(1, self.id)
        self.record = {'id': self.id, 'revision': 1, 'status': 'draft', 'settings': {'name': 'Test'},
            'scenes': [{'slide_id': 'scene_001', 'start': 0., 'end': 4., 'text': '第一句'},
                       {'slide_id': 'scene_002', 'start': 4., 'end': 9., 'text': '第二句'}],
            'audio': 'assets/audio.wav', 'references': [], 'shots': [], 'logs': [],
            'creation_parameters': {'api_key': 'must-not-export', 'dynamic_auto_advance': True}}
        bridge.studio.save(self.path, self.record)
        (self.path/'assets').mkdir()
        (self.path/'assets/audio.wav').write_bytes(b'fixture')
        self.payload = {'revision': 1, 'timeline_token': bridge.timeline_token(self.record, self.path),
            'audio_confirmed': True, 'shots': [{'id': 'shot01', 'slide_ids': ['scene_001', 'scene_002'],
                'kind': 'static', 'intent': '完整叙事', 'image_prompt': '简明画面', 'evidence': '原文第2页'}]}

    def endpoint(self, verb):
        return f'/api/codex-bridge/projects/{self.id}/{verb}'

    def load(self):
        return bridge.read_record(self.path)

    def test_pack_excludes_secrets_and_histories(self):
        r = self.client.get(self.endpoint('pack'))
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('must-not-export', r.text)
        self.assertEqual(len(r.json()['subtitles']), 2)
        self.assertNotIn('creation_parameters', r.json())

    def test_plan_rejects_reference_overflow_before_writing(self):
        ids = [f'ref_{i}' for i in range(8)]
        self.record['references'] = [{'id': rid} for rid in ids]
        bridge.studio.save(self.path, self.record)
        self.payload['shots'][0]['reference_ids'] = ids
        before = (self.path / 'record.json').read_bytes()
        with patch.object(bridge.studio.scene_references, 'enabled', return_value=True), \
             patch.object(bridge.studio, '_scene_asset', return_value={'id': 'scene'}), \
             patch.object(bridge.studio.image_continuity, 'previous_shot', return_value={'id': 'previous'}):
            with self.assertRaisesRegex(ValueError, '超过单镜 9 张'):
                bridge.compile_plan(self.record, self.path, bridge.Plan(**self.payload), 1)
        self.assertEqual(before, (self.path / 'record.json').read_bytes())

    def test_bundled_guide_is_generic_and_discoverable(self):
        info = self.client.get('/api/codex-bridge/info').json()
        guide = self.client.get(info['guide_url'])
        self.assertEqual(guide.status_code, 200)
        self.assertEqual(guide.json()['skill_path'], info['skill_path'])
        self.assertEqual(guide.json()['content'], Path(info['skill_path']).read_text(encoding='utf-8-sig'))
        self.assertNotIn('$ocv-medical-production', guide.text)
        self.assertIn('ocv-production-bridge', guide.json()['content'])
        with patch.object(bridge, 'enabled', return_value=False):
            self.assertEqual(self.client.get(info['guide_url']).status_code, 404)
        with patch.object(bridge, 'require_user', side_effect=HTTPException(401, 'login')):
            self.assertEqual(self.client.get(info['guide_url']).status_code, 401)
        with patch.object(bridge, 'PROJECT_ROOT', self.root):
            self.assertEqual(self.client.get(info['guide_url']).status_code, 404)

    def test_dry_run_has_no_writes(self):
        before = (self.path/'record.json').read_bytes()
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertTrue(result['ok']); self.assertFalse(result['written'])
        self.assertEqual((self.path/'record.json').read_bytes(), before)
        self.assertFalse((self.path/'codex_bridge_backups').exists())

    def test_ai_guide_matches_mcp_and_preserves_native_access_gate(self):
        from plugins.codex_bridge.ocv_mcp.guidance import TOPICS, read_guide
        before = (self.path/'record.json').read_bytes()
        info = self.client.get('/api/codex-bridge/info').json()
        response = self.client.get(info['ai_guide_url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), read_guide('start'))
        self.assertEqual(Path(info['ai_guide_path']).read_text(encoding='utf-8-sig'), read_guide('all')['content'])
        for topic in TOPICS:
            with self.subTest(topic=topic):
                self.assertEqual(self.client.get(info['ai_guide_url'], params={'topic': topic}).json(), read_guide(topic))
        self.assertEqual(self.client.get(info['ai_guide_url'], params={'topic': '../.env'}).status_code, 422)
        with patch.object(bridge, 'enabled', return_value=False):
            self.assertEqual(self.client.get(info['ai_guide_url']).status_code, 404)
        with patch.object(bridge, 'require_user', side_effect=HTTPException(401, 'login')):
            self.assertEqual(self.client.get(info['ai_guide_url']).status_code, 401)
        with patch.object(bridge, 'PROJECT_ROOT', self.root):
            self.assertEqual(self.client.get(info['ai_guide_url']).status_code, 404)
        self.assertEqual((self.path/'record.json').read_bytes(), before)

    def test_bundled_lipsync_example_passes_the_real_standalone_prompt_check(self):
        from backend.app.h3_prompt_agent import validate_standalone_h3
        from plugins.codex_bridge.ocv_mcp.guidance import read_guide
        text = read_guide('assets')['content']
        sample = text.split('```text\nsubject_definitions:', 1)[1].split('\n```', 1)[0]
        prompt = 'subject_definitions:' + sample
        checked = validate_standalone_h3(prompt, 4.6, lipsync=True)
        self.assertIn('[00:00-00:05]', checked)
        self.assertIn('<Audio 1>', checked)
        with self.assertRaisesRegex(ValueError, '音频标签'):
            validate_standalone_h3(prompt, 4.6, lipsync=False)

    def test_apply_backup_readback_idempotency_no_generation(self):
        result = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertTrue(result['written']); self.assertFalse(result['generation_started'])
        saved = self.load()
        self.assertEqual(saved['scenes'], self.record['scenes'])
        self.assertEqual(saved['audio'], self.record['audio'])
        self.assertEqual(saved['shots'][0]['end'], 9.)
        self.assertFalse(saved['creation_parameters']['dynamic_auto_advance'])
        self.assertEqual(saved['codex_bridge']['evidence']['shot01'], '原文第2页')
        backup = bridge.read_record(self.path/'codex_bridge_backups'/result['backup_id'])
        self.assertEqual(backup['shots'], [])
        retry = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertTrue(retry['already_applied']); self.assertEqual(self.load()['revision'], 2)
        validation = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertTrue(validation['already_applied'])

    def test_stale_revision_and_busy_rejected(self):
        for status, revision in [('planning', 1), ('draft', 2), ('video_generating', 1)]:
            self.record.update(status=status, revision=revision); bridge.studio.save(self.path, self.record)
            self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 409)

    def test_timeline_change_rejected(self):
        self.record['scenes'][0]['text'] = '新字幕'; bridge.studio.save(self.path, self.record)
        self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 409)

    def test_existing_assets_not_overwritten(self):
        self.record['shots'] = [{'id': 'paid', 'image': 'paid.jpg'}]
        bridge.studio.save(self.path, self.record)
        self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 409)
        self.assertEqual(self.load()['shots'][0]['image'], 'paid.jpg')

    def test_missing_subtitle_rejected_without_write(self):
        self.payload['shots'][0]['slide_ids'] = ['scene_001']
        result = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertFalse(result['ok']); self.assertEqual(self.load()['revision'], 1)

    def test_time_gap_at_cut_rejected_but_gap_inside_shot_allowed(self):
        self.record['scenes'][1]['start'] = 4.247; bridge.studio.save(self.path, self.record)
        self.payload['timeline_token'] = bridge.timeline_token(self.record, self.path)
        self.assertTrue(self.client.post(self.endpoint('validate'), json=self.payload).json()['ok'])
        second = copy.deepcopy(self.payload['shots'][0]); second.update(id='shot02', slide_ids=['scene_002'])
        self.payload['shots'][0]['slide_ids'] = ['scene_001']; self.payload['shots'].append(second)
        self.assertFalse(self.client.post(self.endpoint('validate'), json=self.payload).json()['ok'])

    def dynamic(self):
        row = self.payload['shots'][0]
        row.update(kind='video', image_prompt='主体处于初始状态', motion_plan={
            'version': 2, 'scene_anchor': '主体的固定视野', 'participants': ['主体'],
            'reference_participants': ['主体'], 'reference_texts': [], 'reference_beat': 1,
            'reference_visual': '主体处于初始状态', 'beats': [{'action': '主体逐步变化', 'texts': []}]})
        return row

    def test_motion_compiles_without_llm(self):
        self.dynamic()
        r = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertTrue(r['ok'], r)
        row = self.load()['shots'][0]
        self.assertIn('图1', row['video_prompt']); self.assertIn('主体逐步变化', row['action'])

    def test_overlong_video_is_error_not_silent_static(self):
        self.dynamic(); self.record['scenes'][1]['end'] = 18.
        bridge.studio.save(self.path, self.record)
        self.payload['timeline_token'] = bridge.timeline_token(self.record, self.path)
        result = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertFalse(result['ok']); self.assertIn('超过14秒', result['errors'][0])
        self.assertEqual(result['problems'][0]['rule'], 'max_duration')

    def test_all_problems_returned_with_shot_ids(self):
        self.payload['shots'] = [
            {'id': 'shot01', 'slide_ids': ['scene_001'], 'kind': 'static', 'intent': '一', 'image_prompt': '画面一',
             'video_prompt': '不该有'},
            {'id': 'shot02', 'slide_ids': ['scene_002'], 'kind': 'video', 'intent': '二', 'image_prompt': '画面二',
             'motion_plan': {'version': 2, 'scene_anchor': '固定', 'participants': ['主体'], 'reference_participants': ['主体'],
                             'reference_texts': [], 'reference_beat': 1, 'reference_visual': '主体', 'beats': []}}]
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertFalse(result['ok'])
        found = {(p['shot_id'], p['rule']) for p in result['problems']}
        self.assertIn(('shot01', 'static_has_motion'), found)
        self.assertIn(('shot02', 'motion_plan_format'), found)
        self.assertEqual(result['problem_count'], len(result['errors']))

    def test_coverage_problems_name_the_shot(self):
        self.payload['shots'] = [
            {'id': 'shot01', 'slide_ids': ['scene_002'], 'kind': 'static', 'intent': '一', 'image_prompt': '画面'},
            {'id': 'shot02', 'slide_ids': ['scene_001', 'scene_009'], 'kind': 'static', 'intent': '二', 'image_prompt': '画面'}]
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        rules = {(p['shot_id'], p['rule']) for p in result['problems']}
        self.assertIn(('shot02', 'known_subtitles'), rules)
        self.assertIn(('shot02', 'in_order'), rules)

    def test_duration_limit_follows_project_setting(self):
        self.dynamic(); self.record['scenes'][1]['end'] = 18.
        self.record['creation_parameters']['dynamic_max_shot_duration'] = 20
        bridge.studio.save(self.path, self.record)
        self.payload['timeline_token'] = bridge.timeline_token(self.record, self.path)
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertTrue(result['ok'], result)
        applied = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertTrue(applied['ok'], applied)
        self.assertFalse(self.load()['shots'][0].get('warning'))  # no stale default-limit warning
        pack = self.client.get(self.endpoint('pack')).json()
        self.assertEqual(pack['limits']['max_video_seconds'], 20)
        self.assertEqual(pack['direction']['dynamic_text_mode'], 'text_assisted')
        self.assertNotIn('must-not-export', json.dumps(pack))

    def test_motion_plan_contract_is_machine_readable(self):
        schema = bridge.Plan.model_json_schema()
        shot = schema['$defs']['Shot']['properties']['motion_plan']
        self.assertIn('beats', shot['properties'])
        self.assertIn('owner', json.dumps(shot, ensure_ascii=False))
        omitted = self.dynamic(); omitted['video_prompt'] = ''
        r = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertTrue(r['ok'], r)
        self.assertIn('画风、配色、材质与人物外观沿用图1', self.load()['shots'][0]['video_prompt'])

    def test_speech_owner_conflict_is_caught(self):
        row = self.dynamic()
        row['image_prompt'] = '老师在讲台前，学生举手'
        row['motion_plan'].update(participants=['老师', '学生'], reference_participants=['老师', '学生'],
                                  reference_visual='老师在讲台前，学生举手')
        row['motion_plan']['beats'] = [{'action': '学生说话', 'texts': [{'text': '第二句', 'owner': '学生', 'container': '对话气泡'}]}]
        row['semantic'] = {'speech_mode': 'dialogue', 'speech_turns': [
            {'source_text': '第二句', 'speaker': '老师', 'mode': 'spoken', 'on_screen': 'dialogue', 'certainty': 'explicit'}]}
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertFalse(result['ok'])
        self.assertIn('speech_owner', {p['rule'] for p in result['problems']})

    def test_prompt_mentioning_unselected_reference_is_caught(self):
        self.record['references'] = [{'id': 'ref_a', 'label': '图1'}]
        bridge.studio.save(self.path, self.record)
        self.payload['shots'][0]['image_prompt'] = '人物外观参照图1，简明画面'
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertFalse(result['ok'])
        self.assertEqual(result['problems'][0]['rule'], 'reference_mentioned_not_selected')

    def test_visual_first_limits_are_warnings_only(self):
        self.record['creation_parameters']['dynamic_text_mode'] = 'visual_first'
        bridge.studio.save(self.path, self.record)
        row = self.dynamic()
        long = '这是一句明显超过十个字的长标签文字'
        row['image_prompt'] = f'主体处于初始状态，画面标注“{long}”'
        row['motion_plan']['reference_texts'] = [{'text': long, 'owner': '画面标注', 'container': '画面标注'}]
        result = self.client.post(self.endpoint('validate'), json=self.payload).json()
        self.assertTrue(result['ok'], result)
        self.assertTrue(result['warnings'])
        self.assertEqual(result['warnings'][0]['rule'], 'visual_first')

    def test_pack_marks_legal_cuts_and_story_context(self):
        self.record['scenes'].append({'slide_id': 'scene_003', 'start': 9.5, 'end': 12., 'text': '第三句'})
        self.record['context'] = {'theme': '主题', 'logline': '一句话', 'secret': 'x',
                                  'speech_attribution': {'mode': 'none', 'turns': []}}
        bridge.studio.save(self.path, self.record)
        pack = self.client.get(self.endpoint('pack')).json()
        self.assertEqual([s['cut_allowed_before'] for s in pack['subtitles']], [True, True, False])
        self.assertEqual(pack['story_context']['theme'], '主题')
        self.assertNotIn('secret', pack['story_context'])

    def test_unknown_fields_rejected(self):
        self.payload['shots'][0]['start'] = 2
        self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 422)

    def test_no_audio_cannot_import(self):
        (self.path/'assets/audio.wav').unlink()
        result = self.client.post(self.endpoint('apply'), json=self.payload).json()
        self.assertFalse(result['ok']); self.assertIn('真实配音', result['errors'][0])

    def test_no_false_confirmation(self):
        self.payload['audio_confirmed'] = False
        self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 422)

    def test_invalid_reference_and_text_contract(self):
        self.payload['shots'][0]['reference_ids'] = ['other_user_ref']
        self.assertFalse(self.client.post(self.endpoint('apply'), json=self.payload).json()['ok'])
        self.payload['shots'][0]['reference_ids'] = []
        row = self.dynamic(); row['image_prompt'] = '空白房间'
        self.assertFalse(self.client.post(self.endpoint('apply'), json=self.payload).json()['ok'])

    def test_retry_after_other_edit_does_not_revert(self):
        self.assertTrue(self.client.post(self.endpoint('apply'), json=self.payload).json()['ok'])
        record = self.load(); record['revision'] += 1; record['shots'][0]['image_prompt'] = '用户新修改'
        bridge.studio.save(self.path, record)
        self.assertEqual(self.client.post(self.endpoint('apply'), json=self.payload).status_code, 409)
        self.assertEqual(self.load()['shots'][0]['image_prompt'], '用户新修改')

    def test_backup_failure_leaves_project_untouched(self):
        before = (self.path/'record.json').read_bytes()
        with patch.object(bridge.studio, 'save', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.client.post(self.endpoint('apply'), json=self.payload)
        self.assertEqual((self.path/'record.json').read_bytes(), before)

    def test_other_user_cannot_read_project(self):
        self.user = {'id': 2}
        self.assertEqual(self.client.get(self.endpoint('pack')).status_code, 404)

    def test_disabled_and_unauthenticated(self):
        with patch.object(bridge, 'enabled', return_value=False):
            self.assertEqual(self.client.get('/api/codex-bridge/info').status_code, 404)
        with patch.object(bridge, 'require_user', side_effect=HTTPException(401, 'login')):
            self.assertEqual(self.client.get('/api/codex-bridge/info').status_code, 401)

    def test_draft_only_saves_inputs_and_rejects_credentials(self):
        from backend.app import main
        payload = {'id': 'b'*32, 'parameters': {'project_name': '新项目', 'script': '完整文案'}}
        with patch.object(main, 'list_uploads', return_value=[]):
            result = self.client.put('/api/codex-bridge/drafts', json=payload)
            self.assertEqual(result.status_code, 200, result.text)
            value = result.json(); self.assertFalse(value['generation_started'])
            self.assertTrue(value['parameters']['step_mode'])
            self.assertFalse(value['parameters']['dynamic_auto_advance'])
            self.assertEqual(self.client.put('/api/codex-bridge/drafts', json=payload).json()['revision'], 1)
            payload['parameters']['script'] = '新文案'
            self.assertEqual(self.client.put('/api/codex-bridge/drafts', json=payload).status_code, 409)
            payload['parameters']['api_key'] = 'no'
            self.assertEqual(self.client.put('/api/codex-bridge/drafts', json=payload).status_code, 422)

    def test_draft_references_must_belong_to_user_and_match_kind(self):
        from backend.app import main
        payload = {'id': 'b'*32, 'parameters': {'project_name': '新项目', 'script': '文案', 'reference_image_ids': ['missing']}}
        with patch.object(main, 'list_uploads', return_value=[]):
            self.assertEqual(self.client.put('/api/codex-bridge/drafts', json=payload).status_code, 422)

    def test_draft_schema_declares_writable_and_server_managed_fields(self):
        from backend.app.main import GenerateRequest
        result = self.client.get('/api/codex-bridge/schema').json()
        schema = result['draft']['properties']['parameters']
        self.assertEqual(set(schema['properties']), bridge.DRAFT_FIELDS)
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['required'], ['project_name', 'script'])
        self.assertEqual(schema['properties']['script']['maxLength'], 12000)
        self.assertEqual(schema['properties']['content_mode']['default'], 'general')
        native = GenerateRequest.model_json_schema()['properties']
        for key in bridge.DRAFT_FIELDS - {'project_name', 'script', 'content_mode'}:
            self.assertEqual(schema['properties'][key], native[key])
        self.assertEqual(result['draft_server_managed_fields'], bridge.DRAFT_SERVER_PARAMETERS)
        for key, value in bridge.DRAFT_SERVER_PARAMETERS.items():
            self.assertNotIn(key, schema['properties'])
            self.assertEqual(schema['x-server-managed-fields'][key]['const'], value)
            self.assertTrue(schema['x-server-managed-fields'][key]['readOnly'])

    def test_server_managed_draft_fields_rejected_even_when_value_matches(self):
        from backend.app import main
        payload = {'id': 'b'*32, 'parameters': {'project_name': '新项目', 'script': '完整文案'}}
        with patch.object(main, 'list_uploads', return_value=[]):
            saved = self.client.put('/api/codex-bridge/drafts', json=payload).json()
            path = bridge.draft_path(1, payload['id']) / 'record.json'
            before = path.read_bytes()
            for key, value in bridge.DRAFT_SERVER_PARAMETERS.items():
                self.assertEqual(saved['parameters'][key], value)
                for submitted in (value, not value):
                    with self.subTest(key=key, value=submitted):
                        request = {**payload, 'revision': 1,
                                   'parameters': {**payload['parameters'], key: submitted}}
                        result = self.client.put('/api/codex-bridge/drafts', json=request)
                        self.assertEqual(result.status_code, 422)
                        self.assertIn('服务端自动设置', result.json()['detail'])
                        self.assertEqual(path.read_bytes(), before)
            # Native edit/revision behavior is unchanged for declared inputs.
            payload['revision'] = saved['revision']
            payload['parameters']['script'] = '修改后的完整文案'
            self.assertEqual(self.client.put('/api/codex-bridge/drafts', json=payload).json()['revision'], 2)

    def test_from_audio_requires_confirmation_and_reuses_existing(self):
        self.assertEqual(self.client.post('/api/codex-bridge/from-audio', json={'job_id': 'audio'}).status_code, 422)
        with patch.object(bridge.studio, 'find_audio_storyboard', return_value=self.record), \
             patch.object(bridge.studio, 'sync_edited_audio', return_value=self.record) as sync, \
             patch.object(bridge.studio, 'import_new_project') as create:
            result = self.client.post('/api/codex-bridge/from-audio', json={'job_id': 'audio', 'audio_confirmed': True})
            self.assertEqual(result.status_code, 200); sync.assert_called_once(); create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
