import unittest
from unittest.mock import Mock

from backend.app.video_agents import design_core_images, direct_motion, write_image_prompts, write_video_prompts
from backend.app.video_motion_plan import count_render_risk, motion_execution_notes
from backend.app.video_plan import _motion_inputs
from backend.app.video_prompt_notices import has_prompt_warning


def beat(action, *labels):
    return dict(action=action, texts=[dict(owner='第二组', container='记录板', text=t) for t in labels])


class MotionExecutionTests(unittest.TestCase):
    def test_statistic_and_symbol_count_are_different(self):
        for text in ['牌上写“需排列95个圆形标记”', '第二轮乙线100件95合格',
                     '不用逐个排出九十五个标签', '无需画出95个圆形合格标记', '第95个纸盒']:
            self.assertFalse(count_render_risk(text), text)
        self.assertEqual(count_render_risk('右侧并配九十五个圆形标记'), '九十五个')

    def test_count_cannot_hide_in_reference_or_return_in_finalizers_unnoticed(self):
        risk = '旁边排列95个圆形合格标记与5个未标记位置。'
        shot = dict(id='s', kind='video', intent='乙线合格率', reference_ids=[], duration=6)
        plan = dict(version=2, participants=[], reference_participants=[], reference_texts=[],
                    scene_anchor='检测台', reference_beat=1, reference_visual=risk,
                    beats=[beat('记录板亮起')])
        ask = Mock(side_effect=[
            dict(shots=[dict(id='s', visual_description=risk, visual_design={})]),
            dict(shots=[dict(id='s', motion_plan=plan)]),
            dict(shots=[dict(id='s', image_prompt=risk)]),
            dict(shots=[dict(id='s', continuity_prompt='检测台', ending_prompt='保持',
                             beat_prompts=[dict(beat=1, prompt=risk)])])])
        core = design_core_images({}, [], [shot], [], ask=ask)[0]
        shot['visual_description'] = core['visual_description']
        shot.update(direct_motion({}, [shot], [], ask=ask)[0])
        image = write_image_prompts({}, '', [shot], [], ask=ask)[0]
        video = write_video_prompts({}, [shot], [], ask=ask)[0]
        self.assertEqual(ask.call_count, 4)
        for index, call in enumerate(ask.call_args_list):
            self.assertIn('数量表达', call.args[0])
            if index:
                self.assertIn('95个', call.args[1]['shots'][0]['execution_check'])
        for output, field in [(image, 'image_prompt'), (video, 'video_prompt')]:
            self.assertTrue(has_prompt_warning(output[field + '_warnings']))
            self.assertIn('95个', output[field + '_warnings'][0])
        self.assertNotIn('execution_check', shot)

    def test_numbers_are_not_instructions_to_count(self):
        for action in ['逐一点亮三个灯泡', '显示“95件合格”，两张卡片依次亮起',
                       '数据为100件，依次高亮两列', '不要逐个标记一百件样品', '第95个样品盖上印章']:
            self.assertEqual(motion_execution_notes(dict(beats=[beat(action)]), 6), [], action)
        for action in ['95个盖上圆形印章', '其中95件旁依次出现圆形标记', '逐个点亮九十枚标记']:
            notes = motion_execution_notes(dict(beats=[beat(action), beat(action)]), 6)
            self.assertEqual(len(notes), 1, action)
            self.assertTrue(has_prompt_warning(notes))

    def test_keep_data_but_only_name_registered(self):
        old = beat('展示第二组', '第二组', '103件')
        for action, text, warn in [('保留第二组结果', '第二组', True),
                                   ('保留第二组结果', '第二组 103件', False),
                                   ('只保留第二组名称', '第二组', False),
                                   ('保留第一组结果，第二组清空', '第二组', False)]:
            self.assertEqual(bool(motion_execution_notes(
                dict(beats=[old, beat(action, text)]), 6)), warn)

    def test_boundary_tracks_timeline_not_dynamic_subset(self):
        shots = [dict(id=str(i), kind='video', source_subtitles=[dict(text=str(i))],
                      motion_plan=dict(beats=[beat('开始'), beat('结束' + str(i))])) for i in range(5)]
        shots[1]['kind'] = 'static'
        rows = _motion_inputs(shots, shots[2:4], ['0', '1', '2'])
        self.assertEqual(rows[0]['motion_boundary'], dict(previous_line='1', next_line='3'))
        self.assertEqual(rows[1]['motion_boundary'], dict(previous_line='2', previous_end='结束2', next_line='4'))
        self.assertNotIn('motion_boundary', shots[3])
        self.assertNotIn('previous_end', _motion_inputs(shots, [shots[3]], [])[0]['motion_boundary'])

    def test_advice_uses_actual_duration_and_never_requests_retry(self):
        beats = [beat('依次标记100个样品'), beat('高亮'), beat('收尾')]
        plan = dict(version=2, scene_anchor='桌面', reference_beat=1, reference_visual='样品',
                    participants=[], reference_participants=[], reference_texts=[], beats=beats)
        shot = dict(id='a', kind='video', motion_plan=plan, duration=2, generation_duration=5)
        ask = Mock(return_value=dict(shots=[dict(id='a', continuity_prompt='固定机位',
                   beat_prompts=[dict(beat=i, prompt=b['action']) for i,b in enumerate(beats, 1)],
                   ending_prompt='自然停留')]))
        draft = Mock()
        rows = write_video_prompts({}, [shot], [], ask=ask, on_draft=draft)
        self.assertEqual(ask.call_count, 1)
        self.assertEqual(rows, draft.call_args.args[0])
        self.assertIn('依次标记100个样品', rows[0]['video_prompt'])
        self.assertEqual(len(rows[0]['video_prompt_warnings']), 2)
        self.assertFalse(motion_execution_notes(None, 0))
