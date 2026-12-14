import json
import re
import unittest
from unittest.mock import patch

from backend.app import h3_prompt_agent as agent


INLINE = ('subject_definitions: <Picture 1> is the visual reference. '
          'summary: A white-robed man watches clouds. '
          'retention_analysis: Preserve compatible landscape details from <Picture 1>. '
          'detailed_description: [Shot 1] [00:00-00:10] The white-robed man stays still '
          'on the mountain while the camera slowly pushes closer and clouds drift. '
          'overall_soundscape: Wind. non_diegetic_music: N/A.')


class H3PromptAuthorityTests(unittest.TestCase):
    def test_invented_case_label_is_corrected_without_changing_source(self):
        bad = INLINE.replace('The white-robed man stays still', '标签显示“病例 01”。 The white-robed man stays still')
        shot = {'video_prompt': 'Three blank cards appear.'}
        with patch.object(agent, 'generate_gemini_text', side_effect=[json.dumps({'h3_prompt': bad}), json.dumps({'h3_prompt': INLINE})]) as generate:
            prompt, _ = agent.convert_for_h3(shot, 10)
        self.assertEqual(generate.call_count, 2)
        self.assertNotIn('病例 01', prompt)
        self.assertIn('Cards may remain blank', generate.call_args.kwargs['system_prompt'])
        self.assertEqual(shot, {'video_prompt': 'Three blank cards appear.'})

    def test_invented_case_label_repair_remains_bounded(self):
        bad = INLINE.replace('The white-robed man stays still', '标签显示“病例 01”。 The white-robed man stays still')
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': bad})) as generate:
            with self.assertRaisesRegex(ValueError, '尚未提交视频生成'):
                agent.convert_for_h3({'video_prompt': 'Three blank cards.'}, 10)
        self.assertEqual(generate.call_count, 3)

    def test_invalid_json_retries_same_inputs_then_succeeds(self):
        with patch.object(agent, 'generate_gemini_text', side_effect=['{"h3_prompt" "broken"}', json.dumps({'h3_prompt': INLINE})]) as generate:
            prompt, _ = agent.convert_for_h3({'video_prompt': 'Approved scene.'}, 10)
        self.assertIn('white-robed man', prompt)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(generate.call_args_list[0].kwargs['user_prompt'], generate.call_args_list[1].kwargs['user_prompt'])

    def test_format_retry_is_bounded_and_does_not_mutate_shot(self):
        shot = {'video_prompt': 'Approved scene.'}
        with patch.object(agent, 'generate_gemini_text', return_value='{"h3_prompt" "broken"}') as generate:
            with self.assertRaisesRegex(ValueError, '已自动重试 2 次.*尚未提交视频生成'):
                agent.convert_for_h3(shot, 10)
        self.assertEqual(generate.call_count, 3)
        self.assertEqual(shot, {'video_prompt': 'Approved scene.'})

    def test_semantic_error_is_not_retried(self):
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE + ' summary: Duplicate.'})) as generate:
            with self.assertRaisesRegex(ValueError, '重复'):
                agent.convert_for_h3({'video_prompt': 'Approved scene.'}, 10)
        self.assertEqual(generate.call_count, 1)

    def test_inline_sections_preserve_real_bodies_without_placeholders(self):
        result = agent._validate(INLINE, 10)
        for name in agent._SECTIONS:
            self.assertEqual(len(re.findall(rf'(?m)^\s*{name}:', result)), 1)
        self.assertIn('white-robed man stays still', agent._section_body(result, 'detailed_description'))
        self.assertNotIn('The approved action unfolds continuously', result)
        self.assertEqual(agent._validate(result, 10), result)

    def test_duplicate_sections_fail_before_gpu_submission(self):
        with self.assertRaisesRegex(ValueError, '重复'):
            agent._validate(INLINE + ' summary: Another design.', 10)

    def test_manual_video_prompt_is_only_creative_text_sent(self):
        shot = {'video_prompt': '白衣男子静立山巅，镜头缓慢推近。',
                'intent': '古今左右分屏', 'action': '庄子持钓竿',
                'image_prompt': '灰褐色旧衣', 'motion_plan': {}}
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})) as generate:
            agent.convert_for_h3(shot, 10)
        payload = json.loads(generate.call_args.kwargs['user_prompt'])
        self.assertEqual(payload['model_neutral_video_prompt'], shot['video_prompt'])
        for key in ('storyboard_intent', 'approved_dynamic_expression', 'core_image_prompt_for_context'):
            self.assertNotIn(key, payload)
        for stale in ('古今左右分屏', '庄子持钓竿', '灰褐色旧衣'):
            self.assertNotIn(stale, generate.call_args.kwargs['user_prompt'])
        self.assertIn('sole approved creative instruction', generate.call_args.kwargs['system_prompt'])
        self.assertIn('one [Shot 1]', generate.call_args.kwargs['system_prompt'])

    def test_final_prompt_changes_invalidate_cache(self):
        shot = {'video_prompt': 'A white-robed man.'}
        before = agent.source_fingerprint(shot, 10)
        shot['action'] = 'Outdated fishing action'
        self.assertEqual(before, agent.source_fingerprint(shot, 10))
        shot['video_prompt'] = 'Clouds only.'
        self.assertNotEqual(before, agent.source_fingerprint(shot, 10))

    def test_inherited_style_is_context_not_a_rewrite_of_timed_instructions(self):
        source = '保持手绘漫画风。先让光点沿箭头移动，随后画面逐渐变成素描。'
        shot = {'video_prompt': source}
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})) as generate:
            _, key = agent.convert_for_h3(shot, 10, project_default_style='科教手绘漫画风')
        args = generate.call_args.kwargs
        payload = json.loads(args['user_prompt'])
        self.assertEqual(payload['model_neutral_video_prompt'], source)
        self.assertEqual(payload['project_default_style'], '科教手绘漫画风')
        self.assertIn('take precedence over static textual descriptions', args['system_prompt'])
        self.assertIn('as a timed event', args['system_prompt'])
        self.assertNotEqual(key, agent.source_fingerprint(shot, 10))
        self.assertEqual(shot, {'video_prompt': source})

    def test_reference_at_later_reveal_does_not_override_approved_opening(self):
        # Same pattern as a storyboard that uses a later wide view as its single
        # core reference. The converter omits the reference label in the action.
        action = ('Start on one blue node. Only in the second stage reveal the complete diagram.')
        shot = {'video_prompt': action}
        raw = 'detailed_description: [Shot 1] [00:00-00:10] ' + action
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': raw})) as ask:
            prompt, _ = agent.convert_for_h3(shot, 10)
        ask.assert_called_once()
        payload = json.loads(ask.call_args.kwargs['user_prompt'])
        self.assertEqual(payload['model_neutral_video_prompt'], action)
        self.assertIn('appearance reference', payload['reference_assets'][0]['role'])
        body = agent._section_body(prompt, 'detailed_description')
        self.assertIn('<Picture 1>', body)
        self.assertIn(action, body)
        self.assertNotIn('opening composition', prompt)
        self.assertEqual(agent._validate(prompt, 10), prompt)

    def test_explicit_reference_first_frame_and_hold_are_preserved(self):
        action = 'Open on the exact composition of <Picture 1> and hold still for the full shot.'
        raw = 'detailed_description: [Shot 1] [00:00-00:10] ' + action
        result = agent._validate(raw, 10)
        self.assertEqual(agent._section_body(result, 'detailed_description').count('<Picture 1>'), 1)
        self.assertIn(action, agent._section_body(result, 'detailed_description'))

    def test_appearance_anchor_without_actions_cannot_be_submitted(self):
        with self.assertRaises(agent.H3PromptIncomplete):
            agent._validate('detailed_description: [Shot 1] [00:00-00:10] ' + agent._PICTURE_APPEARANCE_ANCHOR, 10)

    def test_old_policy_cache_only_reconverts_when_this_shot_is_requested(self):
        shot = {'video_prompt': 'The man watches clouds.', 'h3_prompt': INLINE}
        with patch.object(agent, '_CONTRACT_REVISION', 16):
            shot['h3_prompt_source'] = agent.source_fingerprint(shot, 10)
        before = dict(shot)
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})) as ask:
            prompt, key = agent.convert_for_h3(shot, 10)
            self.assertEqual(shot, before)
            self.assertNotEqual(key, before['h3_prompt_source'])
            self.assertEqual(agent.convert_for_h3(dict(shot, h3_prompt=prompt, h3_prompt_source=key), 10),
                             (prompt, key))
            ask.assert_called_once()

    def test_contour_emphasis_must_not_become_glow(self):
        bad = INLINE.replace('The white-robed man stays still',
            'The target is highlighted with a subtle glow. The white-robed man stays still')
        shot = {'video_prompt': '固定半透明观察窗，靶点轮廓轻强调，器械沿轴推进。'}
        before = dict(shot)
        with patch.object(agent, 'generate_gemini_text', side_effect=[
                json.dumps({'h3_prompt': bad}), json.dumps({'h3_prompt': INLINE})]) as generate:
            prompt, _ = agent.convert_for_h3(shot, 10)
        self.assertEqual(generate.call_count, 2)
        self.assertNotIn('subtle glow', prompt)
        self.assertIn('steady contour contrast', generate.call_args.kwargs['system_prompt'])
        self.assertEqual(shot, before)

    def test_unapproved_glow_failure_is_bounded_and_retryable(self):
        bad = INLINE.replace('The white-robed man stays still',
            'The target is highlighted with a subtle glow. The white-robed man stays still')
        shot = {'video_prompt': '固定透明窗口，轮廓强调。'}
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': bad})) as generate:
            with self.assertRaisesRegex(ValueError, '未授权光效.*尚未提交视频生成'):
                agent.convert_for_h3(shot, 10)
        self.assertEqual(generate.call_count, 3)
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})):
            self.assertIn('white-robed man', agent.convert_for_h3(shot, 10)[0])

    def test_explicit_glow_and_negative_constraints_are_not_rejected(self):
        positive = INLINE.replace('The white-robed man stays still',
            'The target is highlighted with a subtle glow. The white-robed man stays still')
        positive = agent._validate(positive, 10)
        self.assertEqual(agent._unapproved_emphasis_issues(positive, '让靶点发光，亮起柔和光晕。'), [])
        negative = positive.replace('The target is highlighted', 'Do not highlight the target')
        self.assertEqual(agent._unapproved_emphasis_issues(negative, '强调轮廓。'), [])
        self.assertTrue(agent._unapproved_emphasis_issues(positive, '强调轮廓，不要发光。'))
        self.assertEqual(agent._unapproved_emphasis_issues(INLINE, '强调轮廓。'), [])

    def test_invalid_glow_cache_is_reconverted(self):
        bad = INLINE.replace('The white-robed man stays still',
            'The target is highlighted with a subtle glow. The white-robed man stays still')
        shot = {'video_prompt': '固定透明观察窗，轮廓强调。', 'h3_prompt': bad}
        shot['h3_prompt_source'] = agent.source_fingerprint(shot, 10)
        with patch.object(agent, 'generate_gemini_text', return_value=json.dumps({'h3_prompt': INLINE})) as generate:
            prompt, _ = agent.convert_for_h3(shot, 10)
        generate.assert_called_once()
        self.assertNotIn('subtle glow', prompt)


if __name__ == '__main__':
    unittest.main()
