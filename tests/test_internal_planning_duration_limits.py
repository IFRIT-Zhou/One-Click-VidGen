"""Internal planning, manual editing and optional director limits, without model calls."""
import unittest
from unittest.mock import Mock, patch

from backend.app.video_agents import plan_groups
from backend.app.video_boundary_review import review_boundaries
from backend.app.video_duration_limits import max_video_duration
from backend.app.video_group_repair import legal_ranges, repair_groups, safe_partitions
from backend.app.video_plan import edit_structure, enforce_opening_motion, normalize_shots
from backend.app.video_split_agent import plan_split_groups


def scenes_for(*ends):
    return [dict(slide_id=f's{i}', start=start, end=end, text=f'第{i + 1}句。')
            for i, (start, end) in enumerate(zip((0, *ends), ends))]


def group(identity, *ids):
    return dict(id=identity, slide_ids=list(ids), kind='video', intent='演示过程',
                motion_basis='动作顺序变化', progression_plan='依次呈现',
                semantic=dict(message='演示过程', source_basis='来源字幕', fact_status='fact'))


class InternalPlanningDurationTests(unittest.TestCase):
    def test_dynamic_first_without_extending_the_group_contract(self):
        ask = Mock(return_value={'shots': [group('a', 's0'), group('b', 's1')]})
        plan_groups({}, scenes_for(4, 8), {}, ask)
        prompt = ask.call_args_list[0].args[0]
        for text in ('普通场景优先 OCV 动态视频', '原理', 'Vibe', '留白', '原始证据', 'kind:"static|video"'):
            self.assertIn(text, prompt)

    def test_default_at_limit_and_one_millisecond_over(self):
        maximum = max_video_duration()
        scenes = scenes_for(maximum, maximum + .001)
        rows = [group('long', 's0', 's1')]
        self.assertEqual(normalize_shots([group('fits', 's0')], scenes[:1])[0]['warning'], '')
        shot = normalize_shots(rows, scenes)[0]
        self.assertIn(f'{maximum} 秒', shot['warning'])
        self.assertEqual(shot['duration'], maximum + .001)
        opened = enforce_opening_motion([dict(shot, kind='static')])
        self.assertEqual(opened[0]['kind'], 'static')
        ranges = legal_ranges(scenes)
        self.assertTrue(any(r['first_slide_id'] == 's0' and r['last_slide_id'] == 's0' for r in ranges))
        self.assertFalse(any(r['first_slide_id'] == 's0' and r['last_slide_id'] == 's1' for r in ranges))
        self.assertEqual([len(part) for part in safe_partitions(scenes)], [1, 1])

    def test_manual_split_insert_merge_and_unchanged_boundary_honor_plan_limit(self):
        # Check both directions: a tighter custom plan and a longer personal/mixed plan.
        scenes = scenes_for(5, 16, 21)
        full = [group('all', 's0', 's1', 's2')]
        for parameters, over in [
            ({'video_generation_backend': 'cloud_h3', 'dynamic_max_shot_duration': 22}, True),
            ({'video_generation_backend': 'api', 'dynamic_max_shot_duration': 10}, True),
            ({'video_generation_backend': 'comfyui', 'dynamic_max_shot_duration': 22}, False),
            ({'video_generation_backend': 'cloud_h3', 'dynamic_cluster_duration_recommended': False,
              'dynamic_max_shot_duration': 22}, False),
        ]:
            with self.subTest(parameters=parameters):
                max_s = max_video_duration(parameters)
                for action in ('split', 'insert'):
                    result = edit_structure(full, scenes, action, 0, 2, max_duration=max_s)
                    self.assertEqual([s['duration'] for s in result], [16, 5])
                    self.assertEqual(bool(result[0]['warning']), over)
                    self.assertEqual(result[1]['kind'], 'static' if action == 'insert' else 'video')
                    checked = edit_structure(result, scenes, 'boundary', 0, 2, max_duration=max_s)
                    self.assertEqual(bool(checked[0]['warning']), over)
                    merged = edit_structure(result, scenes, 'merge', 0, max_duration=max_s)
                    self.assertEqual(merged[0]['duration'], 21)
                    self.assertEqual(bool(merged[0]['warning']), over)

    def test_medical_planning_repair_boundary_and_split_agree_with_actual_limit(self):
        # Private plugin need not be installed. Timing observations elsewhere in
        # its prose must not be rewritten as if they were generation limits.
        profile = {'common': '', 'stages': {'groups': '动态最多15秒；过程示例：观察15秒。'}}
        for backend, expected in [('cloud_h3', 14), ('api', 18)]:
            with self.subTest(backend=backend), patch(
                    'backend.app.video_medical_director.get_profile', return_value=profile):
                context = dict(video_generation_backend=backend, dynamic_max_shot_duration=18,
                               video_direction={'dynamic_text_mode': 'medical_paper'},
                               final_narration_script='第1句。第2句。')
                scenes = scenes_for(9, 19)
                rows = [group('a', 's0'), group('b', 's1')]
                parent = [group('parent', 's0', 's1')]
                first = Mock(return_value={'shots': rows})
                plan_groups(context, scenes, {}, first)
                arrangement = first.call_args_list[0].args[1]['arrangement']
                self.assertEqual(arrangement['max_video_duration'], expected)
                self.assertEqual(arrangement['opening_motion_shots'], 0)
                repair = Mock(return_value={'shots': rows})
                fixed = repair_groups(context, scenes, parent, repair)
                self.assertEqual([s['slide_ids'] for s in fixed], [['s0'], ['s1']])
                boundary = Mock(return_value={'moves': []})
                review_boundaries(context, scenes, rows, boundary)
                split = Mock(return_value={'shots': []})
                plan_split_groups(context, scenes, parent, split, expected)
                self.assertEqual(split.call_args.args[1]['max_request_seconds'], expected)
                for ask in (first, repair, boundary, split):
                    prompt = ask.call_args_list[0].args[0]
                    self.assertIn(f'动态最多{expected}秒', prompt)
                    self.assertNotIn('动态最多15秒', prompt)
                    self.assertIn('观察15秒', prompt)


if __name__ == '__main__':
    unittest.main()
