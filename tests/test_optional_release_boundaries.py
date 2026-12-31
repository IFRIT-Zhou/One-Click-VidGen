import unittest
from pathlib import Path
from tools.create_portable_archive import is_excluded


class OptionalReleaseBoundaries(unittest.TestCase):
    def test_drama3_installer_ships_without_the_optional_runtime(self):
        from tools.portable_release_audit import REQUIRED_FILES, FORBIDDEN_PATHS
        self.assertIn('runtime/drama3-eval', FORBIDDEN_PATHS)
        for name in ('backend/app/drama3_component.py', 'backend/app/drama3_local.py',
                     'frontend/src/components/Drama3Install.vue', 'docs/DRAMA3_LOCAL.md'):
            self.assertIn(name, REQUIRED_FILES)
            self.assertFalse(is_excluded(Path(name), without_local_tts=True, without_models=True))

    def test_realita_code_is_required_but_machine_and_model_data_are_separate(self):
        from tools.portable_release_audit import REQUIRED_FILES, FORBIDDEN_PATHS
        for directory, leaf in (('runtime/realita', 'node.json'), ('runtime/realita', 'bin/tela.dll'),
                                ('models/realita', 'diffusion_models/checkpoint.safetensors')):
            self.assertIn(directory, FORBIDDEN_PATHS)
            self.assertTrue(is_excluded(Path(directory, leaf)))
            self.assertTrue(is_excluded(Path(directory.upper(), leaf), without_local_tts=True))
        for name in ('realita_lab.py', 'realita_c.py', 'realita_media.py', 'realita_node.py',
                     'realita_studio.py', 'realita_weights.json', 'realita_diagnostics.py',
                     'realita_system_info.py', 'realita_engine_diagnostics.py',
                     'realita_inputs.py', 'realita_outputs.py'):
            path = 'backend/app/' + name
            self.assertIn(path, REQUIRED_FILES)
            self.assertFalse(is_excluded(Path(path)))
        self.assertIn('frontend/src/components/RealitaStudio.vue', REQUIRED_FILES)
        for path in ('workspace/input/realita/7/images/avatar.png', 'workspace/input/realita/7/audio/voice.wav',
                     'workspace/input/realita/7/last.json', 'output/数字人/7/clip.mp4'):
            self.assertTrue(is_excluded(Path(path)), path)

    def test_private_optional_runtimes_never_packaged(self):
        for path in ('runtime/app.sqlite3', 'Runtime/APP.SQLITE3-wal', 'runtime/security_scan_results.json',
                     'models/vibe_ocr/.cache/test', 'Runtime/Drama3-eval/ocv-test.txt',
                     'runtime/drama3-eval/engine/audiocpp_cli.exe',
                     'runtime/drama3-eval/models/model.gguf',
                     'runtime/ocv_mcp/http-token.txt',
                     'runtime/agent-mailbox/messages/private.txt'):
            self.assertTrue(is_excluded(Path(path)), path)

    def test_http_adapter_is_public_source(self):
        self.assertFalse(is_excluded(Path('plugins/codex_bridge/ocv_mcp/server.py')))
        self.assertFalse(is_excluded(Path('plugins/codex_bridge/README_HTTP.md')))
        self.assertFalse(is_excluded(Path('tools/start_ocv_mcp_http.ps1')))

    def test_prompt_review_files_ship_in_all_editions(self):
        from tools.portable_release_audit import REQUIRED_FILES
        for path in ('backend/app/poster_review.py', 'frontend/src/components/GuidedPromptReview.vue'):
            self.assertIn(path, REQUIRED_FILES)
            self.assertTrue((Path(__file__).resolve().parents[1] / path).is_file())
            self.assertFalse(is_excluded(Path(path)), path)
            self.assertFalse(is_excluded(Path(path), without_local_tts=True, without_local_video=True,
                                         without_models=True), path)

    def test_motion_analysis_modules_are_required_in_all_editions(self):
        from tools.portable_release_audit import REQUIRED_FILES
        for name in ('music_analysis', 'seam_review', 'seam_project'):
            path = f'backend/app/{name}.py'
            self.assertIn(path, REQUIRED_FILES)
            self.assertFalse(is_excluded(Path(path)), path)
            self.assertFalse(is_excluded(Path(path), without_local_tts=True, without_local_video=True,
                                         without_models=True), path)


if __name__ == '__main__':
    unittest.main()
