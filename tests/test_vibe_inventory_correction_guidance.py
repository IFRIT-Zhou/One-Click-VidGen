"""Keep source-text correction available without weakening conservation."""
import unittest
from backend.app import vibe_layered_assembly as assembly


class InventoryCorrectionGuidanceTests(unittest.TestCase):
    def test_same_region_bullet_correction_requires_inventory_revision(self):
        recovered = [assembly.RecoveredText(text='·运动协调障碍', source_box=[.1,.1,.5,.2])]
        entries = [dict(path='inventory.labels[0]', text='运动协调障碍',
                        normalized='运动协调障碍', source_box=[.1,.1,.5,.2])]
        with self.assertRaises(assembly.RecoveredTextConflict) as caught:
            assembly._validate_recovered_occurrences(recovered, entries)
        self.assertIn('set_inventory', str(caught.exception))
        self.assertIn('独立验收', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
