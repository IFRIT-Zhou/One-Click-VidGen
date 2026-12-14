"""Exercise both public finalizers, including their bounded correction paths."""
import copy
import unittest
from unittest.mock import Mock, patch

from backend.app.video_agents import write_image_prompts, write_video_prompts
from backend.app.video_text_policy import stage_display_issues


class PromptFinalizerCallbackTests(unittest.TestCase):
    def setUp(self):
        self.shot = dict(id='shot-3', kind='video', intent='展示鸡蛋裂开的过程',
                         reference_ids=[], duration=5, generation_duration=5,
                         motion_plan=dict(
                             version=2, scene_anchor='厨房', participants=['鸡蛋'],
                             reference_beat=1, reference_visual='鸡蛋',
                             reference_participants=['鸡蛋'], reference_texts=[],
                             beats=[dict(action='鸡蛋出现裂纹', texts=[]),
                                    dict(action='鸡蛋裂开', texts=[])]))
        self.image_row = dict(id='shot-3', image_sections=dict(
            characters_and_style='写实风格，无人物出镜',
            scene='厨房台面上的鸡蛋出现裂纹。', constraints=''))
        self.video_row = dict(id='shot-3', continuity_prompt='厨房内保持鸡蛋造型与画风。',
                              beat_prompts=[dict(beat=1, prompt='鸡蛋出现裂纹。'),
                                            dict(beat=2, prompt='鸡蛋裂开。')],
                              ending_prompt='鸡蛋裂开后自然停留。')

    def ask_rows(self, *rows):
        return Mock(side_effect=[{'shots': [copy.deepcopy(row)]} for row in rows])

    def test_image_first_attempt_supports_static_and_dynamic_shots(self):
        for kind in ('static', 'video'):
            with self.subTest(kind=kind):
                shot = copy.deepcopy(self.shot)
                shot['kind'] = kind
                if kind == 'static':
                    shot.pop('motion_plan')
                ask = self.ask_rows(self.image_row)
                draft = Mock()
                rows = write_image_prompts({}, '写实', [shot], [], ask=ask, on_draft=draft)
                self.assertEqual(ask.call_count, 1)
                self.assertIn('【画面内容】厨房台面上的鸡蛋出现裂纹。', rows[0]['image_prompt'])
                self.assertEqual(draft.call_args.args[0], rows)

    def test_image_retry_keeps_two_argument_assembler_contract(self):
        blank = copy.deepcopy(self.image_row)
        blank['image_sections']['scene'] = ''
        ask = self.ask_rows(blank, self.image_row)
        rows = write_image_prompts({}, '写实', [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 2)
        self.assertIn('画面内容', ask.call_args.args[1]['validation_errors'][0])
        self.assertIn('鸡蛋出现裂纹', rows[0]['image_prompt'])

    def test_image_empty_fields_still_fail_after_retry(self):
        blank = copy.deepcopy(self.image_row)
        blank['image_sections']['scene'] = ''
        ask = self.ask_rows(blank, blank)
        with self.assertRaisesRegex(ValueError, '画面内容'):
            write_image_prompts({}, '写实', [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 2)

    def test_legacy_image_prompt_remains_supported(self):
        ask = self.ask_rows(dict(id='shot-3', image_prompt='厨房台面上的鸡蛋出现裂纹。'))
        rows = write_image_prompts({}, '写实', [self.shot], [], ask=ask)
        self.assertEqual(rows[0]['image_prompt'], '【本图旨在】展示鸡蛋裂开的过程\n厨房台面上的鸡蛋出现裂纹。')

    def test_video_complete_first_attempt_needs_no_fallback(self):
        ask = self.ask_rows(self.video_row)
        rows = write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 1)
        self.assertIn('鸡蛋裂开后自然停留。', rows[0]['video_prompt'])
        self.assertFalse(any('空字段' in note for note in rows[0]['video_prompt_warnings']))

    def test_video_retry_fills_only_empty_fields_from_existing_plan(self):
        blank = copy.deepcopy(self.video_row)
        blank.update(continuity_prompt='', ending_prompt=None)
        blank['beat_prompts'][1]['prompt'] = ''
        ask = self.ask_rows(blank, blank)
        rows = write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 2)
        self.assertIn('continuity_prompt', ask.call_args.args[1]['validation_errors'][0])
        self.assertIn('鸡蛋出现裂纹。', rows[0]['video_prompt'])
        self.assertIn('鸡蛋裂开', rows[0]['video_prompt'])
        self.assertTrue(any('空字段' in note for note in rows[0]['video_prompt_warnings']))

    def test_video_missing_phase_is_not_hidden_by_fallback(self):
        missing = copy.deepcopy(self.video_row)
        missing['beat_prompts'].pop()
        ask = self.ask_rows(missing, missing)
        with self.assertRaisesRegex(ValueError, 'shot-3.*阶段缺失'):
            write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 2)

    def test_deepseek_restores_only_bad_finalization_from_the_director(self):
        self.shot['motion_plan']['beats'][0]['texts'] = [
            dict(text='裂纹', owner='鸡蛋', container='提示标签')]
        for parts in (None, [], ['乱写的段落']):
            ask = self.ask_rows(dict(id='shot-3', beat_prompts=parts, video_prompt='乱写的剧情'))
            with patch('backend.app.video_agents.language_model', return_value='deepseek-flash'):
                row, = write_video_prompts({}, [self.shot], [], ask=ask)
            self.assertEqual(ask.call_count, 1)
            self.assertNotIn('旧 version=1', ask.call_args.args[0])
            self.assertIn('鸡蛋出现裂纹', row['video_prompt'])
            self.assertIn('显示“裂纹”', row['video_prompt'])
            self.assertIn('鸡蛋裂开', row['video_prompt'])
            self.assertNotIn('乱写', row['video_prompt'])
            self.assertTrue(any('逐阶段动作' in note for note in row['video_prompt_warnings']))

    def test_gemini_keeps_original_format_and_correction_path(self):
        ask = self.ask_rows(dict(id='shot-3'), self.video_row)
        with patch('backend.app.video_agents.language_model', return_value='google/gemini-3.1-flash-lite-preview'):
            row, = write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertEqual(ask.call_count, 2)
        self.assertIn('旧 version=1', ask.call_args.args[0])
        self.assertIn('缺少逐阶段定稿段落', ask.call_args.args[1]['validation_errors'][0])
        self.assertIn('鸡蛋裂开后自然停留', row['video_prompt'])

    @patch('backend.app.video_agents.language_model', return_value='deepseek/deepseek-v4-flash')
    def test_deepseek_preserves_good_draft_rejects_reordered_or_invalid_source(self, _):
        ask = self.ask_rows(self.video_row)
        row, = write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertIn('鸡蛋裂开后自然停留', row['video_prompt'])
        self.video_row['beat_prompts'].reverse()
        with self.assertRaisesRegex(ValueError, '顺序改变'):
            write_video_prompts({}, [self.shot], [], ask=self.ask_rows(self.video_row, self.video_row))
        self.shot['motion_plan']['beats'][0]['action'] = '鸡蛋上出现“100件”和“95件合格”'
        bad = dict(id='shot-3')
        with self.assertRaisesRegex(ValueError, '95件合格'):
            write_video_prompts({}, [self.shot], [], ask=self.ask_rows(bad, bad))

    def test_display_state_must_match_this_beat_not_the_next(self):
        plan = self.shot['motion_plan']
        first, last = plan['beats']
        first['action'] = '乙线出现“100件”和“95件合格”，旁边带“简单样本”短标签。'
        first['texts'] = [dict(text='乙线简单样本多', owner='乙线', container='原因标注')]
        last['action'] = '乙线记录板与原因标注保留。'
        last['texts'] = [dict(text=t, owner='乙线', container='记录板') for t in ('100件', '95件合格')]
        issues = '；'.join(stage_display_issues(plan))
        for text in ('100件', '95件合格', '简单样本', '原因标注'):
            self.assertIn(text, issues)
        first['action'] = '显示原因标注。'
        last['action'] = '原因标注不再显示，乙线出现“100件”和“95件合格”。'
        self.assertFalse(stage_display_issues(plan))

    @patch('backend.app.video_agents.language_model', return_value='deepseek-flash')
    def test_deepseek_does_not_preserve_a_removed_label_in_ending(self, _):
        self.shot['motion_plan']['beats'][0]['texts'] = [
            dict(text='裂纹', owner='鸡蛋', container='原因标注')]
        self.video_row['ending_prompt'] = '原因标注保留。'
        ask = self.ask_rows(self.video_row)
        row, = write_video_prompts({}, [self.shot], [], ask=ask)
        self.assertNotIn('原因标注保留', row['video_prompt'])
        self.assertIn('显示“裂纹”', row['video_prompt'])


if __name__ == '__main__':
    unittest.main()
