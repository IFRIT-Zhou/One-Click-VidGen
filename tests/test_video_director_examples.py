"""Exercise the examples as the directors see them; no model or media calls."""
import unittest
from unittest.mock import Mock

from backend.app.video_agents import design_core_images, direct_motion
from backend.app.video_director_examples import (
    CORE_DESIGN_EXAMPLE, MOTION_DESIGN_EXAMPLE, VISUAL_FIRST_CORE_DESIGN_EXAMPLE,
    VISUAL_FIRST_MOTION_DESIGN_EXAMPLE,
)
from backend.app.video_text_policy import motion_text_handoff_issues


class DirectorExampleTests(unittest.TestCase):
    def test_clear_owner_and_later_reference_in_actual_motion_contract(self):
        for mode, core, motion in (('text_assisted', CORE_DESIGN_EXAMPLE, MOTION_DESIGN_EXAMPLE),
                                   ('visual_first', VISUAL_FIRST_CORE_DESIGN_EXAMPLE,
                                    VISUAL_FIRST_MOTION_DESIGN_EXAMPLE)):
            with self.subTest(mode=mode):
                context = {'video_direction': {'dynamic_text_mode': mode}}
                scene = {'slide_id': 's1', 'text': core['source'], 'start': 0., 'end': 10.}
                shot = {'id': 'a', 'kind': 'video', 'slide_ids': ['s1'], 'source_subtitles': [scene],
                        'intent': core['intent'], 'duration': 10, 'generation_duration': 10}
                image = core['illustrative_image_prompt']
                ask_core = Mock(return_value={'shots': [{'id': 'a', 'visual_description': image}]})
                result = design_core_images(context, [scene], [shot], [], ask_core)
                self.assertEqual(ask_core.call_args.args[1]['method_example'], core)
                self.assertEqual(motion['core_image'], result[0]['visual_description'])
                ask_motion = Mock(return_value={'shots': [{'id': 'a', 'motion_plan': motion['motion_plan']}]})
                designed = direct_motion(context, [{**shot, 'visual_description': image}], [], ask_motion)
                self.assertEqual(ask_motion.call_args.args[1]['method_example'], motion)
                plan = designed[0]['motion_plan']
                self.assertEqual(plan['reference_visual'], image)
                self.assertEqual(plan['reference_beat'], 2)
                self.assertFalse(motion_text_handoff_issues(plan))
                self.assertEqual([b['texts'] for b in plan['beats']], [[], plan['reference_texts'], []])
                if mode == 'visual_first':
                    self.assertEqual(plan['reference_texts'], [])
                else:
                    self.assertEqual([t['owner'] for t in plan['reference_texts']], ['小林'])
                    self.assertIn(plan['reference_texts'][0]['text'], core['source'])


if __name__ == '__main__':
    unittest.main()
