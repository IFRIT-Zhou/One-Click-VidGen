"""Transition dependencies remain strict; errors identify the affected shots."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from backend.app import vibe_transition_source as transition


class TransitionValidationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name)
        (self.project / 'record.json').write_text(json.dumps({'shots': [
            {'id': 'intro'}, {'id': 'previous'}, {'id': 'target'}]}), encoding='utf-8')
        self.saved = dict(shot_id='previous', kind='video', duration=8.5, sha256='old')

    def failure(self, current):
        with patch.object(transition, 'source', return_value=(current, None)):
            with self.assertRaises(HTTPException) as result:
                transition.validate(self.project, 'target', self.saved)
        self.assertEqual(result.exception.status_code, 409)
        text = result.exception.detail
        self.assertIn('第 03 镜', text)
        self.assertIn('已有素材和旧版本保留', text)
        return text

    def test_changed_media_names_both_shots(self):
        text = self.failure({**self.saved, 'sha256': 'new'})
        self.assertIn('第 02 镜的采用画面已变化', text)
        self.assertIn('重新生成本地预览并采用', text)

    def test_changed_duration(self):
        self.assertIn('第 02 镜的时长已变化', self.failure({**self.saved, 'duration': 9}))

    def test_changed_order(self):
        self.assertIn('前序镜头顺序已变化', self.failure({**self.saved, 'shot_id': 'intro'}))

    def test_becoming_first_shot(self):
        self.assertIn('前序镜头顺序已变化', self.failure({'first_shot': True}))

    def test_unchanged_passes(self):
        with patch.object(transition, 'source', return_value=(dict(self.saved), None)):
            transition.validate(self.project, 'target', self.saved)

    def test_no_dependency_does_not_read_project(self):
        with patch.object(transition, 'source') as source:
            transition.validate(self.project, 'target', None)
        source.assert_not_called()


if __name__ == '__main__':
    unittest.main()
