import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import story_agents as agents


class LongPlanningTests(unittest.TestCase):
    def test_busy_pool_gives_actionable_message_only_for_pool_capacity_errors(self):
        reason = 'auto: HTTP 503 Upstream service busy；auto: HTTP 503 Provider account pool is temporarily exhausted'
        from backend.app.gemini_client import language_environment
        with language_environment({'LANGUAGE_PROVIDER':'gemini', 'GEMINI_API_BASE':'https://example.test/model-pool/v1'}):
            self.assertIn('3～5 分钟', str(agents._planning_failure('Agent 0', reason)))
            for other in ('HTTP 401 Unauthorized', 'HTTP 402 积分不足', 'HTTP 503 invalid response'):
                self.assertNotIn('3～5 分钟', str(agents._planning_failure('Agent 0', other)))
        with patch.object(agents, 'language_base_url', return_value='https://example.test/v1'):
            self.assertNotIn('3～5 分钟', str(agents._planning_failure('Agent 0', reason)))

    def scenes(self, count):
        return [dict(slide_id=f's{i}', start=i*5, end=(i+1)*5,
                     text_content='这是完整的一句话。') for i in range(count)]

    def test_budget_and_chunks(self):
        with patch.dict(os.environ, {'OCV_AGENT1_MAX_OUTPUT_TOKENS':'65536'}):
            self.assertEqual(agents._planning_output_budget(self.scenes(437)), 65536)
            self.assertEqual(agents._planning_output_budget(self.scenes(1)), 8192)
        chunks = agents._planning_chunks(self.scenes(437))
        self.assertEqual(sum(map(len, chunks)), 437)
        self.assertLessEqual(max(map(len, chunks)), 40)

    def test_partial_failure_resumes_completed_chunks(self):
        scenes = self.scenes(85)
        context = dict(source_fingerprint='global', characters=[], locations=[], continuity_rules=[])
        calls = []
        fail = [True]
        def create(rows, mode, **kwargs):
            calls.append(rows[0]['slide_id'])
            if rows[0]['slide_id']=='s40' and fail[0]:
                raise agents._planning_failure('Agent 1', 'timeout')
            plan = agents._fallback_story_plan(rows, mode)
            plan.update(generation_source='gemini', agent0_source_fingerprint='global')
            return plan
        with tempfile.TemporaryDirectory() as tmp, patch.object(agents, 'gemini_configured', return_value=True), patch.object(agents, 'create_story_plan', side_effect=create):
            path = Path(tmp)/'plan.json'
            with self.assertRaises(agents.AgentPlanningFatalError):
                agents.load_or_create_story_plan(scenes, path=path, story_context=context, require_ai_success=True)
            fail[0] = False
            result = agents.load_or_create_story_plan(scenes, path=path, story_context=context, require_ai_success=True, resume=True)
            self.assertEqual(calls, ['s0', 's40', 's40', 's80'])
            self.assertTrue(agents._normalize_semantic_units(result['semantic_units'], scenes))
            self.assertEqual(len({u['unit_id'] for u in result['semantic_units']}), len(result['semantic_units']))

    def test_truncation_message_is_actionable(self):
        message = str(agents._planning_failure('Agent 1', agents.GeminiOutputTruncated('length')))
        self.assertIn('不要原样反复重试', message)

    def test_enhanced_437_units_merge_and_cached_resume(self):
        scenes = self.scenes(437)
        context = dict(source_fingerprint='global', characters=[], locations=[], continuity_rules=[])
        intent = {key: '依据原文' for key in ('message', 'viewer_takeaway', 'source_basis', 'narrative_role', 'fact_status', 'progression')}
        def create(rows, mode, **kwargs):
            units = [dict(unit_id='local', start_slide_id=r['slide_id'], end_slide_id=r['slide_id'], visual_intent=dict(intent)) for r in rows]
            plan = agents._normalize_story_plan(dict(context, semantic_units=units, story_beats=agents._beats_from_semantic_units(agents._normalize_semantic_units(units, rows))), rows, mode, 'enhanced_beta')
            plan.update(generation_source='gemini', agent0_source_fingerprint='global')
            return plan
        with tempfile.TemporaryDirectory() as tmp, patch.object(agents, 'gemini_configured', return_value=True), patch.object(agents, 'create_story_plan', side_effect=create) as generate:
            path = Path(tmp)/'full.json'
            result = agents.load_or_create_story_plan(scenes, path=path, story_context=context, require_ai_success=True, director_strategy='enhanced_beta')
            self.assertEqual(len(result['semantic_units']), 437)
            self.assertTrue(all(u['visual_intent'] == intent for u in result['semantic_units']))
            path.unlink()  # Simulate failure after all parts persisted, before full plan.
            generate.reset_mock()
            resumed = agents.load_or_create_story_plan(scenes, path=path, story_context=context, require_ai_success=True, director_strategy='enhanced_beta', resume=True)
            generate.assert_not_called()
            self.assertEqual(resumed['semantic_units'], result['semantic_units'])

if __name__ == '__main__':
    unittest.main()
