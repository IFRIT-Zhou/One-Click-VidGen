import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import story_agents as agents


class LongPlanningTests(unittest.TestCase):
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

if __name__ == '__main__':
    unittest.main()
