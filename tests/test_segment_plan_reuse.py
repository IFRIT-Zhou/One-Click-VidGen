import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import story_agents as agents
from backend.app.semantic_timeline import normalize_scene


class SegmentReuseTests(unittest.TestCase):
    def scenes(self):
        return [dict(slide_id=f'scene_{i:03d}',start=i*3,end=i*3+3,
                     text_content='完整字幕。',source_paragraph_id='p1',
                     source_boundary_after='none') for i in range(120)]

    def test_module3_preserves_planning_fingerprint(self):
        for boundary in ('none', 'line', 'paragraph', ''):
            rows=self.scenes()
            rows[0]['source_boundary_after']=boundary
            fine=[normalize_scene(row,i) for i,row in enumerate(rows,1)]
            self.assertEqual(agents.story_fingerprint(rows),agents.story_fingerprint(fine))

    def test_projected_plan_reused_without_model_and_mismatch_stops(self):
        rows=self.scenes()
        plan=agents._fallback_story_plan(rows)
        plan.update(source_fingerprint=agents.story_fingerprint(rows),
                    planning_scope='global_agent1_projection',generation_source='gemini',
                    agent_version=agents.STORY_AGENT_VERSION,
                    character_continuity_version=agents.CHARACTER_CONTINUITY_VERSION)
        with tempfile.TemporaryDirectory() as tmp, patch.object(agents,'gemini_configured',return_value=True), patch.object(agents,'generate_gemini_text') as model:
            path=Path(tmp)/'part.json'
            path.write_text(json.dumps(plan),encoding='utf-8')
            fine=[normalize_scene(row,i) for i,row in enumerate(rows,1)]
            result=agents.load_or_create_story_plan(fine,path=path,require_ai_success=True)
            self.assertEqual(result['planning_scope'],'global_agent1_projection')
            fine[0]['text_content']='变化的字幕'
            with self.assertRaisesRegex(agents.AgentPlanningFatalError,'不自动重新调用模型'):
                agents.load_or_create_story_plan(fine,path=path,require_ai_success=True)
            model.assert_not_called()
