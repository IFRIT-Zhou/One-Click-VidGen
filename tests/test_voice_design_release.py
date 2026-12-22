"""Check only disposable local archives; never invoke the publisher's main entry point."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import publish_launcher_release as release


class VoiceDesignReleaseTests(unittest.TestCase):
    main = 'from .agent_voice_design import router as agent_voice_design_router'
    modules = ('agent_voice_design.py', 'qwen_voice_design.py')

    def verify(self, source, files):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'test.zip'
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('OCV/backend/app/main.py', source)
                for name, data in files.items():
                    z.writestr('OCV/backend/app/' + name, data)
            with patch.object(release, 'validate_ca_payload'), \
                    patch.object(release, 'fingerprint', return_value=('same', [])):
                release.verify_archive(archive, 'same')

    def test_old_release_needs_no_voice_design_modules(self):
        self.verify('from .agent_tools import router', {})
        self.verify('# from .agent_voice_design import router', {})

    def test_independent_h3_modules_required_only_by_new_video_router(self):
        self.verify('', {'agent_video_tool.py': b'from . import local_tela'})
        files = {'agent_video_tool.py': b'from . import agent_cloud_h3 as cloud',
                 **{name + '.py': b'# module' for name in
                    ('agent_cloud_h3', 'agent_h3_batch', 'agent_h3_examples', 'agent_h3_media', 'agent_h3_protocol')}}
        self.verify('', files)
        for name in files.keys() - {'agent_video_tool.py'}:
            with self.subTest(module=name), self.assertRaisesRegex(RuntimeError, name):
                self.verify('', {**files, name: b''})

    def test_complete_bundle_and_import_alias(self):
        self.verify(self.main, {name: b'# module' for name in self.modules})
        with self.assertRaisesRegex(RuntimeError, 'qwen_voice_design.py'):
            self.verify('from . import agent_voice_design as vd', {'agent_voice_design.py': b'# module'})

    def test_missing_or_empty_module_cannot_pass_on_launcher_fingerprint_alone(self):
        for name in self.modules:
            files = {n: b'# module' for n in self.modules if n != name}
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, name):
                self.verify(self.main, files)
            with self.subTest(empty=name), self.assertRaisesRegex(RuntimeError, name):
                self.verify(self.main, {**files, name: b''})


if __name__ == '__main__':
    unittest.main()
