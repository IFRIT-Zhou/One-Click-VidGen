"""Routing is non-mutating advice, not a request to generate anything."""
import copy
import unittest
from unittest.mock import Mock, patch
from backend.app.vibe_routing import recommend_shot
from backend.app.vibe_files import publish


class VibeRoutingTests(unittest.TestCase):
    def test_route_by_visual_not_medical_topic(self):
        for intent, words, expected in [
            ('展示术式成功率的柱状图','切除肝脏','vibe'),
            ('演示手术刀沿血管移动','手术','video'),
            ('对照原文切片的比例尺','两组 35% 和 12%','static'),
            ('打开一张风景照','远望','static'),
            ('','两组反应率为15%和10%','vibe'),
        ]:
            shot={'id':'s','kind':'static','intent':intent}
            before=copy.deepcopy(shot)
            self.assertEqual(recommend_shot(shot,[{'text':words}])['route'],expected)
            self.assertEqual(before,shot)
        self.assertEqual(recommend_shot({'visual_design':{'presenter_speaking':True}})['route'],'video')
        self.assertEqual(recommend_shot({'intent': '讲解员对口型，右侧显示公式'})['route'], 'video')

    def test_general_scenes_prefer_dynamic_even_with_numeric_narration(self):
        for fields in (
            {'intent': '研究人员走进实验室'},
            {'intent': '研究团队围坐在窗前'},
            {'intent': '拿起清单后转身离开'},
            {'intent': '雨后的街景'},
            {'action': '细胞解体，碎片流入血液'},
            {'image_prompt': '黄昏，车站外的人群'},
        ):
            with self.subTest(fields=fields):
                shot = {'id': 's', 'kind': 'static', **fields}
                before = copy.deepcopy(shot)
                result = recommend_shot(shot, ['两组反应率分别是 15% 和 10%'])
                self.assertEqual(result['route'], 'video')
                self.assertIn('OCV 动态视频', result['reason'])
                self.assertEqual(shot, before)

    def test_diagrams_and_mixed_actions_use_different_bases(self):
        for intent in ('光的折射原理', '推导概率公式', '用流程图解释采血步骤', '两人同分，阈值下移'):
            with self.subTest(intent=intent):
                result = recommend_shot({'intent': intent}, ['人物伸手按下按钮'])
                self.assertEqual(result['route'], 'vibe')
                self.assertIn('Vibe', result['reason'])
        for shot in ({'intent': '仪表读数从 12 升到 18', 'action': '装置受压变形'},
                     {'intent': '研究人员走进实验室，右侧叠加折线图'}):
            with self.subTest(shot=shot):
                result = recommend_shot(shot)
                self.assertEqual(result['route'], 'video')
                self.assertIn('Vibe 叠层', result['reason'])

    def test_no_visual_direction_or_explicit_still_is_not_an_implied_video_request(self):
        for shot in ({}, {'intent': '只用原图展示阈值'}, {'intent': '静态画面展示实验室'},
                     {'kind': 'static', 'manual_locked': True, 'intent': '病人拿起报告'}):
            with self.subTest(shot=shot):
                self.assertEqual(recommend_shot(shot, ['患者走进检查室'])['route'], 'static')
        self.assertEqual(recommend_shot({'kind': 'video'})['route'], 'video')

    def test_brief_windows_scan_lock_can_retry_without_reencoding(self):
        src,dest=Mock(),Mock()
        locked=PermissionError()
        locked.winerror=32
        src.rename.side_effect=[locked,None];dest.exists.return_value=False
        with patch('backend.app.vibe_files.time.sleep') as wait:
            publish(src,dest)
            self.assertEqual(wait.call_count,1)
        self.assertEqual(src.rename.call_count,2)
        dest.exists.return_value=True;src.rename.side_effect=locked
        with self.assertRaises(PermissionError):
            publish(src,dest)
