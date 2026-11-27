import unittest
from pathlib import Path
from tools.create_portable_archive import is_excluded


class OptionalReleaseBoundaries(unittest.TestCase):
    def test_private_optional_runtimes_never_packaged(self):
        for path in ('runtime/drama3-eval/engine/audiocpp_cli.exe',
                     'runtime/drama3-eval/models/model.gguf',
                     'runtime/ocv_mcp/http-token.txt',
                     'runtime/agent-mailbox/messages/private.txt'):
            self.assertTrue(is_excluded(Path(path)), path)

    def test_http_adapter_is_public_source(self):
        self.assertFalse(is_excluded(Path('plugins/codex_bridge/ocv_mcp/http_transport.py')))


if __name__ == '__main__':
    unittest.main()
