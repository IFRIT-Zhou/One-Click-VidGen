"""External-plan review cases (Codex review 20261205-232547): speaker records, reference numbers,
export history on kind changes and contract consistency. Synthetic data only, no models, no network."""
import copy
from pathlib import Path
import unittest

import test_codex_bridge as fixtures
import test_codex_bridge_patch as patch_fixtures
from backend.app import codex_bridge as bridge

TURN = dict(source_text='第二句', speaker='老师', addressee='学生', mode='spoken',
            on_screen='dialogue', certainty='explicit', basis='合成测试原文')


class SpeakerRecordTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.CodexBridgeTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.record['context'] = {'speech_attribution': {'mode': 'dialogue', 'turns': [TURN]}}
        bridge.studio.save(self.case.path, self.case.record)

    def post(self, route, data):
        response = self.case.client.post(self.case.endpoint(route), json=data)
        response.raise_for_status()
        return response.json()

    def speakers(self):
        return [t['speaker'] for t in self.case.load()['shots'][0]['semantic'].get('speech_turns', [])]

    def plan(self, **semantic):
        data = copy.deepcopy(self.case.payload)
        if semantic:
            data['shots'][0]['semantic'] = semantic
        return data

    def test_no_semantic_inherits_full_text_attribution(self):
        self.assertTrue(self.post('apply', self.plan())['ok'])
        self.assertEqual(self.speakers(), ['老师'])

    def test_partial_semantic_keeps_confirmed_speaker(self):
        self.assertTrue(self.post('apply', self.plan(message='交代表达目的', source_basis='原文第二句'))['ok'])
        saved = self.case.load()['shots'][0]['semantic']
        self.assertEqual(self.speakers(), ['老师'])
        self.assertEqual((saved['message'], saved['source_basis']), ('交代表达目的', '原文第二句'))

    def test_clearing_or_changing_speaker_needs_a_reason(self):
        for semantic in ({'speech_turns': []}, {'speech_mode': 'none'},
                         {'speech_turns': [{**TURN, 'speaker': '学生'}]}):
            with self.subTest(semantic=semantic):
                result = self.post('validate', self.plan(**semantic))
                self.assertFalse(result['ok'])
                self.assertIn('speech_change', {p['rule'] for p in result['problems']})
        result = self.post('apply', self.plan(speech_turns=[{**TURN, 'speaker': '学生'}],
                                              attribution_correction='用户设定：这句改由学生提问'))
        self.assertTrue(result['ok'], result)
        self.assertEqual(self.speakers(), ['学生'])

    def test_validate_never_writes(self):
        before = (self.case.path / 'record.json').read_bytes()
        self.post('validate', self.plan(message='只是预检'))
        self.post('validate', self.plan(speech_turns=[]))
        self.assertEqual((self.case.path / 'record.json').read_bytes(), before)

    def test_patch_partial_semantic_keeps_turns(self):
        data = self.plan()
        self.assertTrue(self.post('apply', data)['ok'])
        before = self.case.load()
        turns = before['shots'][0]['semantic']['speech_turns']
        patch = {**data, 'revision': before['revision'],
                 'shots': [{'id': 'shot01', 'semantic': {'message': '只改表达目的'}}]}
        self.assertTrue(self.post('patch-apply', patch)['ok'])
        self.assertEqual(self.case.load()['shots'][0]['semantic']['speech_turns'], turns)
        patch['revision'] += 1
        patch['shots'] = [{'id': 'shot01', 'semantic': {'speech_turns': []}}]
        self.assertFalse(self.post('patch-validate', patch)['ok'])

    def test_static_bubble_owner_is_checked(self):
        for prompt, accepted in (('学生的对话气泡写着“第二句”', False), ('老师的对话气泡写着“第二句”', True),
                                 ('老师站在黑板前讲解，学生认真听', True)):
            with self.subTest(prompt=prompt):
                data = self.plan()
                data['shots'][0]['image_prompt'] = prompt
                result = self.post('validate', data)
                self.assertEqual(result['ok'], accepted, result)
                if not accepted:
                    self.assertIn('speech_owner', {p['rule'] for p in result['problems']})

    def test_static_bubble_owner_is_checked_in_patch(self):
        data = self.plan()
        self.assertTrue(self.post('apply', data)['ok'])
        record = self.case.load()
        patch = {**data, 'revision': record['revision'],
                 'shots': [{'id': 'shot01', 'image_prompt': '学生的对话气泡写着“第二句”'}]}
        result = self.post('patch-validate', patch)
        self.assertFalse(result['ok'])
        self.assertEqual(result['problems'][0]['shot_id'], 'shot01')


class LegacyShotTests(SpeakerRecordTests):
    """Old shots saved without a speaker record still get the full-text attribution; recorded ones win."""

    def legacy(self):
        context = self.case.record.pop('context')
        bridge.studio.save(self.case.path, self.case.record)
        self.assertTrue(self.post('apply', self.plan())['written'])
        record = self.case.load()
        self.assertNotIn('speech_turns', record['shots'][0].get('semantic', {}))
        record['context'] = context
        bridge.studio.save(self.case.path, record)
        return record

    def test_old_shot_wrong_bubble_is_caught_in_full_plan_and_patch(self):
        record = self.legacy()
        for prompt, accepted in (('学生的对话气泡写着“第二句”', False), ('老师的对话气泡写着“第二句”', True),
                                 ('老师站在黑板前讲解', True)):
            with self.subTest(prompt=prompt, path='full'):
                data = self.plan()
                data.update(revision=record['revision'])
                data['shots'][0]['image_prompt'] = prompt
                self.assertEqual(self.post('validate', data)['ok'], accepted)
            with self.subTest(prompt=prompt, path='patch'):
                patch = {**self.plan(), 'revision': record['revision'], 'shots': [{'id': 'shot01', 'image_prompt': prompt}]}
                self.assertEqual(self.post('patch-validate', patch)['ok'], accepted)
        self.assertEqual(self.case.load(), record)  # validation never writes

    def test_recorded_correction_beats_full_text_and_is_kept(self):
        reason = '用户设定：这句改由学生提问'
        self.assertTrue(self.post('apply', self.plan(speech_turns=[{**TURN, 'speaker': '学生'}],
                                                     attribution_correction=reason))['written'])
        record = self.case.load()
        edit = self.plan(message='只改这一镜表达目的'); edit['revision'] = record['revision']
        self.assertTrue(self.post('apply', edit)['written'])
        shot = self.case.load()['shots'][0]
        self.assertEqual((self.speakers(), shot['attribution_correction']), (['学生'], reason))
        data = self.plan(); data['revision'] = shot and self.case.load()['revision']
        data['shots'][0]['image_prompt'] = '学生的对话气泡写着“第二句”'  # matches the corrected speaker
        self.assertTrue(self.post('validate', data)['ok'])
        changed = self.plan(speech_turns=[{**TURN, 'speaker': '校长'}]); changed['revision'] = data['revision']
        self.assertFalse(self.post('validate', changed)['ok'])  # an old reason is not a new correction

    def test_confirmed_narration_can_be_edited_again_without_a_new_reason(self):
        reason = '用户：本镜改为全片旁白'
        self.assertTrue(self.post('apply', self.plan(speech_mode='none', attribution_correction=reason))['written'])
        record = self.case.load()
        self.assertEqual(record['shots'][0]['semantic'].get('speech_turns'), [])
        edit = self.plan(message='只改表达目的'); edit['revision'] = record['revision']
        self.assertTrue(self.post('validate', edit)['ok'])
        patch = {**self.plan(), 'revision': record['revision'], 'shots': [{'id': 'shot01', 'semantic': {'message': '单镜只改目的'}}]}
        self.assertTrue(self.post('patch-validate', patch)['ok'])
        self.assertEqual(self.case.load(), record)  # previews never write
        self.assertTrue(self.post('apply', edit)['written'])
        shot = self.case.load()['shots'][0]
        self.assertEqual((shot['semantic']['speech_mode'], shot['attribution_correction']), ('none', reason))
        patch['revision'] = self.case.load()['revision']
        self.assertTrue(self.post('patch-apply', patch)['written'])
        back = {**patch, 'revision': self.case.load()['revision'],
                'shots': [{'id': 'shot01', 'semantic': {'speech_mode': 'dialogue', 'speech_turns': [TURN]}}]}
        self.assertFalse(self.post('patch-validate', back)['ok'])  # back to on-screen dialogue needs a new reason

    def test_old_none_record_with_leftover_turns_is_editable(self):
        self.assertTrue(self.post('apply', self.plan(speech_mode='none', attribution_correction='用户：旁白'))['written'])
        record = self.case.load()
        record['shots'][0]['semantic']['speech_turns'] = [TURN]  # how earlier builds stored it
        bridge.studio.save(self.case.path, record)
        edit = self.plan(message='只改表达目的'); edit['revision'] = record['revision']
        self.assertTrue(self.post('validate', edit)['ok'])

    def test_explicit_none_is_not_overridden(self):
        self.assertTrue(self.post('apply', self.plan(speech_mode='none', attribution_correction='用户：全片旁白'))['written'])
        record = self.case.load()
        data = self.plan(); data['revision'] = record['revision']
        self.assertTrue(self.post('apply', data)['written'])
        self.assertEqual(self.case.load()['shots'][0]['semantic'].get('speech_mode'), 'none')


class ReferenceNumberTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.CodexBridgeTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def validate(self, prompt, references, selected=()):
        self.case.record['references'] = references
        bridge.studio.save(self.case.path, self.case.record)
        data = copy.deepcopy(self.case.payload)
        data['shots'][0].update(image_prompt=prompt, reference_ids=list(selected))
        return self.case.client.post(self.case.endpoint('validate'), json=data).json()

    def test_missing_and_unselected_are_told_apart(self):
        one = [{'id': 'ref_1', 'label': '图1'}]
        result = self.validate('人物外形参照图2。', one)
        self.assertEqual(result['problems'][0]['rule'], 'reference_not_in_project')
        result = self.validate('人物外形参照图1。', one)
        self.assertEqual(result['problems'][0]['rule'], 'reference_mentioned_not_selected')

    def test_numbers_above_six_and_negation(self):
        catalog = [{'id': f'ref_{i}', 'label': f'图{i}'} for i in range(1, 9)]
        for number in (6, 7, 8):
            with self.subTest(number=number):
                self.assertFalse(self.validate(f'人物外形参照图{number}。', catalog)['ok'])
        self.assertTrue(self.validate('人物外形参照图8。', catalog, ['ref_8'])['ok'])
        self.assertTrue(self.validate('不要参照图2，按文字描述人物。', catalog)['ok'])

    def test_reference_numbers_parser(self):
        self.assertEqual(bridge.reference_numbers('参照图1、2和图7；不参照图3。参考图片图12'), [1, 2, 7, 12])
        cases = {'人物外形参照图片2。': [2], '不参照图1，人物外形改为参照图2。': [2], '人物外形不要参照图2。': [],
                 '不要对照图2，按原文构图。': [], '避免沿用图3的配色，参考图4': [4],
                 '按照16:9构图': [], '按照3列排版': [], '参照图1、3列排版': [1], '参照图2，按照4:3裁切': [2],
                 '参照图像3和图片5': [3, 5], '构图参照图1，图2。': [1, 2], '人物外观参照图2：保留衣服颜色。': [2],
                 '参照图1. 再按照16:9': [1], '参照图1，按照4:3裁切': [1]}
        for prompt, expected in cases.items():
            with self.subTest(prompt=prompt):
                self.assertEqual(bridge.reference_numbers(prompt), expected)

    def test_explicit_missing_picture_in_list_is_blocked(self):
        one = [{'id': 'ref_1', 'label': '图1'}]
        for prompt in ('构图参照图1，图2。', '人物外观参照图2：保留衣服颜色。'):
            with self.subTest(prompt=prompt):
                result = self.validate(prompt, one, ['ref_1'])
                self.assertFalse(result['ok'])
                self.assertIn('reference_not_in_project', {p['rule'] for p in result['problems']})
        for prompt in ('构图参照图1，按照16:9构图', '参照图1、3列排版'):
            with self.subTest(prompt=prompt):
                self.assertTrue(self.validate(prompt, one, ['ref_1'])['ok'])

    def test_readable_variants_in_validate(self):
        one = [{'id': 'ref_1', 'label': '图1'}]
        for prompt, accepted in (('人物外形参照图片2。', False), ('不参照图1，人物外形改为参照图2。', False),
                                 ('人物外形不要参照图2。', True), ('不要对照图2，按原文构图。', True)):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.validate(prompt, one)['ok'], accepted)


class PictureBindingTests(ReferenceNumberTests):
    def test_project_number_written_as_picture_is_rebound_to_attachment_order(self):
        refs = [{'id': 'r1', 'label': '图1', 'file': 'assets/r1.png'}, {'id': 'r2', 'label': '图2', 'file': 'assets/r2.png'}]
        for row in refs:
            (self.case.path / row['file']).write_bytes(b'fixture')
        self.case.record['references'] = refs
        bridge.studio.save(self.case.path, self.case.record)
        shot = {'id': 'shot01', 'reference_ids': ['r2'], 'image_prompt': '人物外形参照图片2，服装参照图像2。'}
        bound = bridge.studio._bind_material_numbers(self.case.record, shot, shot['image_prompt'])
        self.assertEqual(bound, '人物外形参照图1，服装参照图1。')
        self.assertEqual(bridge.studio._bind_material_numbers(self.case.record, shot, '按照16:9构图'), '按照16:9构图')


class PatchReferenceNumberTests(unittest.TestCase):
    endpoint = fixtures.CodexBridgeTests.endpoint
    load = fixtures.CodexBridgeTests.load
    dynamic = fixtures.CodexBridgeTests.dynamic
    run_patch = patch_fixtures.PatchTests.run_patch

    def setUp(self):
        patch_fixtures.PatchTests.setUp(self)

    def attach(self, count):
        record = self.load()
        refs = []
        for i in range(1, count + 1):
            (self.path / f'assets/ref{i}.png').write_bytes(b'fixture')
            refs.append({'id': f'r{i}', 'label': f'图{i}', 'file': f'assets/ref{i}.png'})
        record['references'] = refs
        bridge.studio.save(self.path, record)
        return refs

    def test_current_image_counts_toward_attachment_limit(self):
        refs = self.attach(4)
        for ids, current, ok in ((refs, True, False), (refs[:3], True, True), (refs, False, True)):
            with self.subTest(count=len(ids), current=current):
                self.repair['shots'] = [{'id': 'shot01', 'image_prompt': f'主体处于初始状态，人物外套参照图{len(ids) + current}。',
                                         'reference_ids': [r['id'] for r in ids],
                                         'image_reference_context': {'use_current_image': current, 'use_scene_reference': False}}]
                self.assertEqual(self.run_patch(commit=False).json()['ok'], ok)
        before = (self.path / 'record.json').read_bytes()
        self.repair['shots'] = [{'id': 'shot01', 'image_prompt': '主体处于初始状态，人物外套参照图5。',
                                 'reference_ids': [r['id'] for r in refs],
                                 'image_reference_context': {'use_current_image': True, 'use_scene_reference': False}}]
        result = self.run_patch().json()
        self.assertFalse(result.get('written'))
        self.assertEqual((self.path / 'record.json').read_bytes(), before)

    def test_patch_number_beyond_attached_images(self):
        self.repair['shots'] = [{'id': 'shot01', 'image_prompt': '主体处于初始状态，人物外形参照图2'}]
        result = self.run_patch(commit=False).json()
        self.assertFalse(result['ok'])
        self.assertIn('本次只附带', result['errors'][0])


class ExportHistoryTests(unittest.TestCase):
    endpoint = fixtures.CodexBridgeTests.endpoint
    load = fixtures.CodexBridgeTests.load
    dynamic = fixtures.CodexBridgeTests.dynamic
    run_patch = patch_fixtures.PatchTests.run_patch

    def setUp(self):
        patch_fixtures.PatchTests.setUp(self)

    def history(self):
        return [e['export'] for e in self.load().get('codex_bridge', {}).get('export_history', [])]

    def test_switch_to_static_archives_export_and_video(self):
        old = self.load()['export']
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'static'}]
        before = (self.path / 'record.json').read_bytes()
        self.assertTrue(self.run_patch(commit=False).json()['ok'])
        self.assertEqual((self.path / 'record.json').read_bytes(), before)  # validate has no side effects
        self.assertTrue(self.run_patch().json()['ok'])
        after = self.load()
        self.assertNotIn('export', after)
        self.assertEqual(self.history(), [old])
        self.assertEqual(after['shots'][0]['video_history'][-1]['video'], 'assets/video.mp4')
        again = self.run_patch().json()  # same request again: no second archive
        self.assertTrue(again.get('already_applied'), again)
        self.assertEqual(self.history(), [old])

    def test_switch_back_to_video_also_retires_export(self):
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'static'}]
        self.assertTrue(self.run_patch().json()['ok'])
        record = self.load()
        record['export'] = {'raw': '/second-output.mp4'}
        bridge.studio.save(self.path, record)
        motion = copy.deepcopy(self.payload['shots'][0]['motion_plan'])
        self.repair.update(revision=record['revision'], timeline_token=bridge.timeline_token(record, self.path))
        self.repair['shots'] = [{'id': 'shot01', 'kind': 'video', 'motion_plan': motion}]
        self.assertTrue(self.run_patch().json()['ok'])
        self.assertNotIn('export', self.load())
        self.assertIn({'raw': '/second-output.mp4'}, self.history())


class ContractConsistencyTests(unittest.TestCase):
    def test_guides_and_schema_agree_that_kind_can_be_patched(self):
        self.assertIn('kind', bridge.ShotPatch.model_fields)
        root = Path(bridge.PROJECT_ROOT) / 'plugins' / 'codex_bridge'
        texts = {name: (root / name).read_text(encoding='utf-8-sig')
                 for name in ('AI_GUIDE.md', 'README.md', 'skills/ocv-production-bridge/SKILL.md')}
        for name, text in texts.items():
            with self.subTest(file=name):
                self.assertNotIn('禁止提交 kind', text)
                self.assertNotIn('保持时间轴、动静类型', text)
        case = fixtures.CodexBridgeTests()
        case.setUp()
        try:
            notes = '\n'.join(case.client.get('/api/codex-bridge/schema').json()['notes'])
        finally:
            case.doCleanups()
        self.assertIn('可显式切换 kind', notes)
        self.assertNotIn('动静类型、素材路径', notes)


if __name__ == '__main__':
    unittest.main()
