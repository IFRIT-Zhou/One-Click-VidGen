import json
import unittest
from unittest.mock import patch

from backend.app.gemini_client import GeminiError, GeminiOutputTruncated
from backend.app.video_agents import ask_json, write_image_prompts, write_video_prompts


class VideoJSONRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.shot = dict(id='s4', kind='video', intent='靠岸', reference_ids=[])
        self.good = json.dumps({'shots': [dict(id='s4', image_sections=dict(
            characters_and_style='纸雕', scene='小船靠岸。', constraints=''))]}, ensure_ascii=False)

    def test_unambiguous_punctuation_is_local_and_preserves_values(self):
        raw = '''\ufeff{"shots"：[{"id":"s4" "scene":"甲线，90/100；乙线，95/100。
保留\\"标题\\"和字符,}。"，}{"id":"s5"},]}'''
        with patch('backend.app.video_agents.generate_gemini_text', return_value=raw) as gen:
            result = ask_json('定稿', {})
        self.assertEqual(gen.call_count, 1)
        self.assertEqual(result['shots'], [
            dict(id='s4', scene='甲线，90/100；乙线，95/100。\n保留"标题"和字符,}。'), dict(id='s5')])

    def test_local_repair_keeps_structural_validation(self):
        wrong = self.good.replace('s4', 'wrong').replace('}]}', '},]}')
        with patch('backend.app.video_agents.generate_gemini_text', side_effect=[wrong, self.good]) as gen:
            rows = write_image_prompts({}, '', [self.shot], [])
        self.assertEqual(rows[0]['id'], 's4')
        self.assertEqual(gen.call_count, 2)
        self.assertIn('顺序', gen.call_args.kwargs['user_prompt'])

    def test_ambiguous_quotes_use_one_correction_without_raw_echo(self):
        bad = '{"shots":[{"id":"s4","scene":"保留"纸船"的颜色"}]}'
        with patch('backend.app.video_agents.generate_gemini_text', side_effect=[bad, self.good]) as gen:
            rows = write_image_prompts({}, '', [self.shot], [])
        self.assertIn('小船靠岸', rows[0]['image_prompt'])
        payload = json.loads(gen.call_args.kwargs['user_prompt'])
        self.assertIn('JSON', payload['validation_errors'][0])
        self.assertNotIn('纸船', gen.call_args.kwargs['user_prompt'])
        self.assertEqual(gen.call_count, 2)

    def test_repair_cannot_reopen_budget_or_pass_partial_plan(self):
        for broken in ('{"shots":[', '{"shots":[{"id":"s4","id":"other",}]}', '{"shots":[1 2]}'):
            with self.subTest(broken=broken), patch(
                    'backend.app.video_agents.generate_gemini_text', return_value=broken) as gen:
                with self.assertRaisesRegex(ValueError, 'JSON'):
                    write_video_prompts({}, [self.shot], [])
                self.assertEqual(gen.call_count, 2)
        with patch('backend.app.video_agents.generate_gemini_text', side_effect=['{"shots":[]}', '{"shots":']) as gen:
            with self.assertRaisesRegex(ValueError, 'JSON'):
                write_image_prompts({}, '', [self.shot], [])
        self.assertEqual(gen.call_count, 2)

    def test_provider_errors_are_not_retried_by_parser(self):
        for exc in (GeminiError('429'), GeminiOutputTruncated('length'),
                    json.JSONDecodeError('gateway', '<html>', 0)):
            with self.subTest(exc=exc), patch('backend.app.video_agents.generate_gemini_text', side_effect=exc) as gen:
                with self.assertRaises(type(exc)):
                    write_image_prompts({}, '', [self.shot], [])
                self.assertEqual(gen.call_count, 1)
