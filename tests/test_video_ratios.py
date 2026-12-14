"""Other aspect ratios for H3 cluster and ComfyUI; 16:9 / 9:16 sizes must stay exactly as before."""
import unittest

from backend.app import cloud_video as c
from backend.app.comfyui_bridge import _video_dimensions
from backend.app.h3_limits import fit_ratio, same_area, validate_dimensions

ADVERTISED = [(1664, 936), (936, 1664), (1280, 720), (720, 1280), (512, 512), (640, 384), (384, 640)]


def caps(**extra):
    return {'workflows': [{'workflow_id': 'h3-fast', 'available': True, 'dimensions': [list(p) for p in ADVERTISED],
                           'default_resolutions': {'landscape': {'width': 1664, 'height': 936},
                                                   'portrait': {'width': 936, 'height': 1664}}, **extra}]}


class RatioMathTests(unittest.TestCase):
    def test_exact_proportions_multiples_of_16_inside_h3_box(self):
        for ratio in ('1:1', '4:3', '3:4', '21:9', '5:3', '2:3', '16:10'):
            with self.subTest(ratio=ratio):
                w, h = fit_ratio(ratio)
                a, b = map(int, ratio.split(':'))
                self.assertEqual(w * b, h * a)
                self.assertEqual((w % 16, h % 16), (0, 0))
                validate_dimensions(w, h, 14)
        with self.assertRaises(ValueError):
            fit_ratio('64:1')
        with self.assertRaises(ValueError):
            fit_ratio('abc')

    def test_same_area_never_exceeds_preset(self):
        for ratio in ('1:1', '4:3', '21:9'):
            w, h = same_area(ratio, 1280 * 720)
            self.assertLessEqual(w * h, 1280 * 720)


class ComfyTests(unittest.TestCase):
    def test_existing_ratios_unchanged_and_new_ones_exact(self):
        profile = {'resolution_preset': '720p'}
        self.assertEqual(_video_dimensions(profile, '16:9'), (1280, 720))
        self.assertEqual(_video_dimensions(profile, '9:16'), (720, 1280))
        self.assertEqual(_video_dimensions(profile, '1:1'), (960, 960))
        self.assertEqual(_video_dimensions(profile, '4:3'), (1088, 816))
        self.assertEqual(_video_dimensions(profile, 'nonsense'), (1280, 720))  # old fallback kept


class ClusterTests(unittest.TestCase):
    def test_existing_ratios_unchanged(self):
        self.assertEqual(c.dimensions_for(caps(), {}, '16:9')[1], (1664, 936))
        self.assertEqual(c.dimensions_for(caps(), {}, '9:16')[1], (936, 1664))

    def test_other_ratio_keeps_old_choice_until_cluster_allows_free_sizes(self):
        self.assertEqual(c.dimensions_for(caps(), {}, '4:3')[1], c.dimensions_for(caps(), {}, '16:9')[1])
        self.assertEqual(c.dimensions_for(caps(free_dimensions=True), {}, '4:3')[1], (1216, 912))
        self.assertEqual(c.dimensions_for(caps(free_dimensions=True), {}, '1:1')[1], (928, 928))
        self.assertEqual(c.dimensions_for(caps(free_dimensions=True), {}, '16:9')[1], (1664, 936))
        flat = {'enabled': True, 'resolutions': [{'width': 1664, 'height': 936}], 'free_dimensions': True}
        self.assertEqual(c.dimensions_for(flat, {}, '3:4')[1], (912, 1216))


if __name__ == '__main__':
    unittest.main()
