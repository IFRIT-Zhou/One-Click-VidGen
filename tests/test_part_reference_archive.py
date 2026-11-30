import json
import tempfile
import unittest
from pathlib import Path

from backend.app.pipeline import (
    _copy_visual_segment, _rebind_part_references, _resolve_part_reference,
)


class PartReferenceArchiveTests(unittest.TestCase):
    def test_legacy_archive_uses_part_copy_even_if_shared_file_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / 'part_001_images'
            images.mkdir()
            shared = root / 'shared'
            shared.mkdir()
            old = shared / 'scene_ref_location_1.png'
            old.write_bytes(b'other part')
            (images / old.name).write_bytes(b'correct part')
            (images / 'poster_001_abcdef1234.png').write_bytes(b'poster')
            mapping = root / 'mapping.json'
            mapping.write_text(json.dumps([{
                'macro_scene_id': 'poster_001', 'includes_slides': ['s1'],
                'reference_image_paths': [str(old)],
                'scene_reference': {'path': str(old), 'reference_image_paths': []},
            }]), encoding='utf-8')
            timeline = root / 'timeline.json'
            timeline.write_text(json.dumps([{'slide_id': 's1', 'start': 0, 'end': 3}]))
            output = root / 'archive' / 'image'
            output.mkdir(parents=True)
            for deleted in (False, True):
                if deleted:
                    old.unlink()
                _, _, _, archived = _copy_visual_segment(
                    mapping_path=mapping, timeline_path=timeline,
                    source_image_dir=images, output_image_dir=output,
                    file_prefix='part_001', time_offset=0,
                )
                path = archived[0]['reference_image_paths'][0]
                self.assertEqual(Path(path).read_bytes(), b'correct part')
                self.assertEqual(archived[0]['scene_reference']['path'], path)

    def test_checkpoint_rebinds_nested_and_main_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / 'images'
            images.mkdir()
            saved = images / 'ref.png'
            saved.write_bytes(b'image')
            old = str(root / 'removed' / saved.name)
            mapping = root / 'mapping.json'
            mapping.write_text(json.dumps([{'reference_image_paths': [old],
                'scene_reference': {'path': old, 'reference_image_paths': [old]}}]))
            _rebind_part_references(mapping, images)
            row = json.loads(mapping.read_text())[0]
            self.assertEqual(row['reference_image_paths'], [str(saved.resolve())])
            self.assertEqual(row['scene_reference']['path'], str(saved.resolve()))
            self.assertEqual(row['scene_reference']['reference_image_paths'], [str(saved.resolve())])

    def test_missing_or_empty_does_not_search_other_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            images = root / 'part1'
            images.mkdir()
            (root / 'ref.png').write_bytes(b'other part')
            for empty in (False, True):
                if empty:
                    (images / 'ref.png').touch()
                with self.assertRaisesRegex(ValueError, 'part1/poster_001.*不自动重新出图'):
                    _resolve_part_reference(str(root / 'removed' / 'ref.png'), images,
                                            label='part1/poster_001')


if __name__ == '__main__':
    unittest.main()
