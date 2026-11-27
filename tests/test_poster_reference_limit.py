import unittest
from unittest.mock import patch

import module4_video_render as visual
from backend.app import reference_materials as materials


class PosterReferenceLimitTests(unittest.TestCase):
    def test_selected_and_recovered_four_are_preserved(self):
        catalog = {f'图{i}': f'{i}.png' for i in range(1, 5)}
        with patch.object(visual, '_reference_image_catalog', return_value=catalog), \
             patch.object(materials, 'reference_metadata', return_value=[{'label': '图1'}]), \
             patch.object(materials, 'required_every_shot_labels', return_value=[]), \
             patch.object(materials, 'recover_visible_character_references', return_value=['图4']):
            result = visual._synchronized_reference_image_ids(
                {'macro_scene_id': 'poster_003', 'reference_image_ids': ['图1', '图2', '图3']},
                '', '', {})
        self.assertEqual(result, list(catalog))

    def test_eight_bind_without_truncation(self):
        catalog = {f'图{i}': f'{i}.png' for i in range(1, 9)}
        with patch.object(materials, 'reference_metadata', return_value=[]):
            result = materials.bind_material_references([{
                'macro_scene_id': 'poster_003', 'image_prompt': '产品展示',
                'reference_image_ids': list(catalog),
            }], catalog)[0]
        self.assertEqual(len(result['reference_image_paths']), 8)

    def test_nine_report_shot_and_conflicting_labels(self):
        with self.assertRaises(ValueError) as caught:
            materials.validate_shot_reference_count([f'图{i}' for i in range(1, 10)], 'poster_003')
        message = str(caught.exception)
        for expected in ('[REFERENCE_SELECTION_ERROR]', 'poster_003', '图9', '最多 8 张', '请勿反复续跑'):
            self.assertIn(expected, message)


if __name__ == '__main__':
    unittest.main()
