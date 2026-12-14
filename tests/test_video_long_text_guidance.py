import unittest
from unittest.mock import Mock
from backend.app.video_text_policy import visual_first_long_text_issues
from backend.app.video_agents import design_core_images, direct_motion, _finalize_prompts


class LongTextGuidanceTests(unittest.TestCase):
    def test_visible_long_sentence_not_short_labels_or_removal(self):
        self.assertTrue(visual_first_long_text_issues('主持人头顶出现对话气泡“这是一句很长很长的解释性台词。”'))
        for prompt in ('观众的对话气泡写着“危险”。', '店招写着“面馆”。',
                       '移除对话气泡“这是一句很长很长的解释性台词。”'):
            self.assertEqual(visual_first_long_text_issues(prompt), [])

    def test_core_keeps_complete_equipment_label_without_paid_rewrite(self):
        visual = '设备的铭牌标签显示“再循环回水压力监测装置”。'
        self.assertTrue(visual_first_long_text_issues(visual))
        ask = Mock(return_value={'shots': [{'id': 'a', 'visual_description': visual}]})
        rows = design_core_images({'video_direction': {'dynamic_text_mode': 'visual_first'}},
                                  [], [{'id': 'a'}], [], ask=ask)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(rows[0]['visual_description'], visual)

    def test_density_does_not_retry_but_an_unregistered_label_still_does(self):
        context = {'video_direction': {'dynamic_text_mode': 'visual_first'}}
        labels = [dict(text=t, owner='机器', container='面板') for t in ('压力', '流量', '温度')]
        plan = dict(version=2, participants=['机器'], scene_anchor='设备操作台',
                    beats=[dict(action='面板亮起，说明框显示“压力”、“流量”和“温度”。', texts=labels)],
                    reference_beat=1, reference_visual='机器面板尚未亮起。',
                    reference_participants=['机器'], reference_texts=[])
        shots = [dict(id=i, kind='video', visual_description=plan['reference_visual'],
                      intent='认识仪表', reference_ids=[]) for i in ('a', 'b')]
        good = dict(id='a', motion_plan=plan)
        fixed = dict(id='b', motion_plan=plan)
        broken = dict(id='b', motion_plan={**plan, 'beats': [{**plan['beats'][0], 'texts': labels[:2]}]})
        ask = Mock(side_effect=[{'shots': [good, broken]}, {'shots': [fixed]}])
        rows = direct_motion(context, shots, [], ask=ask)
        self.assertEqual(ask.call_count, 2)
        retry = ask.call_args.args[1]
        self.assertEqual([s['id'] for s in retry['shots']], ['b'])
        self.assertIn('漏登', retry['validation_errors'][0])
        self.assertEqual(rows[0]['motion_plan']['beats'][0]['texts'], labels)
        self.assertTrue(rows[0]['text_policy_warnings'])

    def test_selected_long_text_is_visible_warning_without_repeated_paid_retry(self):
        text = '这是一句很长很长的解释性台词。'
        shot = {'id': 'a', 'motion_plan': {'version': 1, 'participants': ['主持人'],
            'scene_anchor': '讲台', 'reference_beat': 1, 'reference_visual': '主持人站在讲台',
            'beats': [{'action': '主持人抬手', 'texts': [{'text': text, 'owner': '主持人', 'container': '对话气泡'}]}]}}
        calls = []
        def ask(system, data):
            calls.append(data)
            return {'shots': [{'id': 'a', 'video_prompt': '主持人的对话气泡写着“' + text + '”'}]}
        rows = _finalize_prompts('', {'story_context': {'video_direction': {'dynamic_text_mode': 'visual_first'}}},
                                 [shot], 'video_prompt', 'video', ['a'], ask)
        self.assertEqual(len(calls), 1)
        self.assertTrue(any(v.startswith('少字表达建议：') for v in rows[0]['video_prompt_warnings']))

    def test_retry_removes_unselected_visible_words_without_losing_scene(self):
        shot = {'id': 'a', 'motion_plan': {'version': 1, 'participants': ['主持人'],
            'scene_anchor': '讲台', 'reference_beat': 1, 'reference_visual': '主持人站在讲台',
            'beats': [{'action': '主持人指向图表', 'texts': []}]}}
        calls = []
        def ask(system, data):
            calls.append(data)
            return {'shots': [{'id': 'a', 'video_prompt': '主持人站在讲台，指向图表；说明框显示“述评框架”。'}]}
        rows = _finalize_prompts('', {'story_context': {'video_direction': {'dynamic_text_mode': 'visual_first'}}},
                                 [shot], 'video_prompt', 'video', ['a'], ask)
        self.assertEqual(len(calls), 2)
        self.assertIn('无字图案', rows[0]['video_prompt'])
        self.assertIn('主持人站在讲台', rows[0]['video_prompt'])
        self.assertNotIn('述评框架', rows[0]['video_prompt'])


if __name__ == '__main__':
    unittest.main()
