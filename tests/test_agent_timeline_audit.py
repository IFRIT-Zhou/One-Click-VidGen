"""仅用虚拟剪辑记录检查 OCV-T 时间线统计。"""
import unittest

from backend.app.agent_timeline_audit import audit_timeline


def shot(sid, start, end, base='gen', source='clip', **extra):
    return dict(id=sid, start=start, end=end, base=base, source=source, **extra)


class TimelineAuditTests(unittest.TestCase):
    def assert_unverified(self, shots, total=24, fps=24):
        result = audit_timeline(shots, total, fps)
        self.assertFalse(result['verified'])
        self.assertTrue(result['warnings'])
        for field in ('generated_ratio', 'participation_ratio', 'lip_ratio'):
            self.assertIsNone(result[field])

    def test_no_record_is_not_verified_zero(self):
        self.assert_unverified([])
        self.assert_unverified(None)
        # 讲解员 + 程序动画是已登记的 0% 非口型视频；不代表关键动作已兑现。
        result = audit_timeline([shot('a', 0, 24, 'lip'), shot('b', 24, 96, 'code', '')], 96, 24)
        self.assertTrue(result['verified'])
        self.assertEqual(result['lip_ratio'], .25)
        self.assertEqual(result['generated_ratio'], 0)
        self.assertEqual(result['participation_ratio'], 0)

    def test_mixed_shot_hold_and_overlay_union(self):
        # 主画面末尾定格，局部放大窗仍有动态。两层重叠、跨镜头均只计一次。
        shots = [
            shot('preview', 60, 90, role='overlay'),
            shot('freeze', 72, 96, 'hold', ''),
            shot('graphic', 24, 48, 'png', 'layer'),
            shot('opening', 0, 24, 'lip', 'presenter'),
            shot('detail', 48, 72, plan_id='p'),
            shot('zoom', 36, 66, role='overlay', plan_id='p'),
            shot('title', 0, 96, 'code', '', role='overlay'),
        ]
        result = audit_timeline(shots, 96, 23.976)
        self.assertTrue(result['verified'])
        self.assertEqual(sum(result['frames'].values()), 96)
        self.assertEqual(result['frames']['hold'], 24)
        self.assertEqual(result['generated_ratio'], .25)
        self.assertEqual(result['participation_ratio'], 54 / 96)
        self.assertEqual(result['new_gen_frames'], 24)
        self.assertEqual(shots[0]['id'], 'preview')

    def test_source_overlap_and_slow_motion(self):
        shots = [
            shot('a', 0, 24, source_start=24, source_end=48),
            shot('b', 24, 48, source_start=72, source_end=96),
            # 第三镜将 48 个源帧放慢为 96 帧；两端各 12 个源帧已使用。
            shot('c', 48, 144, source_start=36, source_end=84),
            shot('d', 144, 168, source_start=24, source_end=48),
            shot('e', 168, 192, source='old', reuse=True),
        ]
        result = audit_timeline(shots, 192, 24)
        self.assertEqual(result['generated_ratio'], 1)
        self.assertEqual(result['reused_gen_frames'], 48 + 24 + 24)
        self.assertEqual(result['new_gen_frames'], 96)
        self.assertEqual(result['warnings'], [])

    def test_repeat_without_source_bounds_not_double_counted_as_new(self):
        result = audit_timeline([shot('a', 0, 12), shot('b', 12, 24)], 24, 24)
        self.assertTrue(result['verified'])
        self.assertEqual(result['reused_gen_frames'], 12)
        self.assertEqual(result['new_gen_frames'], 12)
        self.assertIn('暂按复用', result['warnings'][0])

    def test_overlay_cannot_fill_main_gap_or_hide_overlap(self):
        overlay = shot('o', 0, 24, role='overlay')
        self.assert_unverified([overlay])
        self.assert_unverified([shot('a', 0, 12), overlay])
        for start in (11, 13):
            self.assert_unverified([shot('a', 0, 12), shot('b', start, 24), overlay])
        self.assert_unverified([shot('a', 0, 12), shot('a', 12, 24)])

    def test_bad_reference_or_interval_is_not_zero(self):
        for base in ('gen', 'lip', 'png', 'static', 'real'):
            with self.subTest(base=base):
                self.assert_unverified([shot('s', 0, 24, base, ' ')])
        self.assert_unverified([shot('s', 0, 24), shot('o', 0, 18, source='', role='overlay')])
        for changes in (dict(start=-1), dict(end=25), dict(start=True), dict(end=0),
                        dict(source_start=0), dict(source_end=1), dict(source_start=4, source_end=4),
                        dict(role='bogus'), dict(base='bogus'), dict(reuse=1)):
            with self.subTest(changes=changes):
                self.assert_unverified([shot('s', 0, 24) | changes])
        for total, fps in ((0, 24), (True, 24), (24, float('nan')), (24, 0)):
            self.assert_unverified([shot('s', 0, 24)], total, fps)
