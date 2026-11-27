import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from backend.app import video_studio as studio
from backend.app.video_plan import normalize_shots


class ReviewReferenceCatalogTests(unittest.TestCase):
    def test_review_accepts_mcp_added_reference_catalog(self):
        record = dict(revision=1, status='storyboard_review', references=[],
                      redraw_references=[{'id': 'mcp_image'}], scenes=[], shots=[], logs=[])
        def normalize(shots, scenes, references, **kwargs):
            self.assertIn('mcp_image', references)
            return []
        def audit(shots, references):
            self.assertIn('mcp_image', references)
            return shots
        with ExitStack() as stack:
            for name, kwargs in {
                'require_user': {'return_value': {'id': 1}},
                'directory': {'return_value': Path('.')},
                'read': {'return_value': record}, 'editable': {},
                'normalize_shots': {'side_effect': normalize},
                '_audit_studio_shots': {'side_effect': audit},
                '_preserve_generation_options': {}, '_validate_project_video_durations': {},
                '_keep_unedited_mixed_assets': {}, 'discard_planning_resume': {}, 'save': {},
            }.items():
                stack.enter_context(patch.object(studio, name, **kwargs))
            self.assertEqual(studio.review('test', studio.Review(revision=1), None)['status'], 'generation_ready')

    def test_missing_reference_is_not_reported_as_overflow(self):
        row = dict(id='shot1', kind='static', slide_ids=['s1'], reference_ids=['missing'])
        scenes = [dict(slide_id='s1', start=0, end=3, text='测试')]
        with self.assertRaisesRegex(ValueError, '不是数量超限'):
            normalize_shots([row], scenes, [])
        row['reference_ids'] = [str(i) for i in range(9)]
        with self.assertRaisesRegex(ValueError, '已选 9 张'):
            normalize_shots([row], scenes, row['reference_ids'])
