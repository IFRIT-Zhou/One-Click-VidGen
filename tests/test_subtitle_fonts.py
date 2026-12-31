"""Offline tests using Pillow's own bundled face and a temporary workspace."""
import hashlib
import os
import struct
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import ImageFont

with patch('backend.app.config._parse_env_lines', return_value={}):
    from backend.app import local_access, subtitle_fonts as fonts


def _with_names(data, records):
    """Replace only the bundled face's SFNT name table for differing font locales."""
    strings = bytearray()
    table = bytearray(struct.pack('>3H', 0, len(records), 6 + 12 * len(records)))
    for platform, lang, name_id, value in records:
        encoded = value.encode('utf-16-be')
        table.extend(struct.pack('>6H', platform, 1, lang, name_id, len(encoded), len(strings)))
        strings.extend(encoded)
    table.extend(strings)
    font = bytearray(data)
    count = struct.unpack_from('>H', font, 4)[0]
    entry = next(i for i in range(12, 12 + 16 * count, 16) if font[i:i + 4] == b'name')
    struct.pack_into('>2I', font, entry + 8, len(font), len(table))
    return bytes(font + table)


class SubtitleFontTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.root = Path(use(tempfile.TemporaryDirectory())).resolve()
        use(patch.object(fonts, 'FONT_DIR', self.root / 'workspace' / '.subtitle-fonts'))
        self.user = use(patch.object(fonts, 'require_user', return_value={'id': 7}))
        self.home = fonts.FONT_DIR / '7'
        app = FastAPI()
        app.include_router(fonts.router)
        self.client = use(TestClient(app))
        self.url = '/api/subtitle-fonts'
        face = ImageFont.load_default()
        self.data = face.font_bytes
        self.family = face.getname()[0]
        self.font = 'OCVFont-' + hashlib.sha256(self.data).hexdigest()
        self.file = self.url + '/' + self.font + '/file'

    def upload(self, name='字幕.ttf', data=None):
        response = self.client.post(self.url, files={'file': (name, self.data if data is None else data)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_import_describe_preview_duplicate_and_delete(self):
        self.assertEqual(fonts.list_fonts(7), [])
        self.assertFalse(self.home.exists())
        result = self.upload('../../same.TTF')
        self.assertFalse(result.pop('duplicate'))
        self.assertEqual(result['font'], self.font)
        self.assertEqual(result['family'], self.family)
        self.assertIn(self.family, result['label'])
        self.assertEqual(fonts.describe(7, self.font), result)
        self.assertEqual(fonts.list_fonts(7), [result])
        self.assertEqual(self.upload('renamed.ttf'), dict(result, duplicate=True))
        path = fonts.resolve(7, self.font)
        self.assertEqual(path.parent.parent, self.home)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(list(self.home.iterdir()), [path.parent])
        self.assertEqual(path.read_bytes(), self.data)
        preview = self.client.get(self.file)
        self.assertEqual(preview.content, self.data)
        self.assertEqual(preview.headers['content-type'], 'font/ttf')
        self.assertIn('no-store', preview.headers['cache-control'])
        self.assertEqual(self.client.delete(self.url + '/' + self.font).json(), {'ok': True})
        self.assertFalse(path.parent.exists())
        self.assertEqual(fonts.list_fonts(7), [])
        self.assertEqual(self.client.get(self.file).status_code, 404)
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 404)
        with self.assertRaisesRegex(ValueError, '重新导入'):
            fonts.resolve(7, self.font)

    def test_same_name_different_contents(self):
        first = self.upload()
        # Extra padding leaves all SFNT tables intact but changes the content ID.
        second = self.upload(data=self.data + b'\0\0\0\0')
        self.assertNotEqual(first['font'], second['font'])
        self.assertFalse(second['duplicate'])
        self.assertEqual(len(fonts.list_fonts(7)), 2)
        self.assertEqual(self.client.get(self.file).content, self.data)

    def test_windows_legacy_family_for_libass_and_chinese_label(self):
        data = _with_names(self.data, [
            (0, 0, 1, 'Unicode'),
            (3, 0x0404, 1, '繁體 Heavy'),
            (3, 0x0409, 1, 'Example Heavy'),
            (3, 0x0409, 2, 'Regular'),
            (3, 0x0409, 16, 'Example'),
            (3, 0x0409, 17, 'Heavy'),
            (3, 0x0804, 1, '简体 Heavy'),
        ])
        result = self.upload(data=data)
        self.assertEqual(result['family'], 'Example Heavy')
        self.assertEqual(result['label'], '简体 Heavy')
        self.assertEqual(fonts.describe(7, result['font'])['family'], 'Example Heavy')

    def test_name_record_fallback_and_rejection(self):
        base = [(0, 0, 1, 'Unicode'), (3, 0x0409, 16, 'Typographic')]
        self.assertEqual(fonts._inspect(_with_names(self.data, base))[1], 'Unicode')
        extra = [(3, 0x0411, 1, 'Windows')]
        self.assertEqual(fonts._inspect(_with_names(self.data, base + extra))[1], 'Windows')
        unsafe = [(3, 0x0409, 1, 'Unsafe,Style')]
        with self.assertRaisesRegex(ValueError, '内部名称'):
            fonts._inspect(_with_names(self.data, base + unsafe))

    def test_account_isolation_and_login(self):
        self.upload()
        self.user.return_value = {'id': 8}
        self.assertEqual(fonts.list_fonts(8), [])
        with self.assertRaises(ValueError):
            fonts.resolve(8, self.font)
        self.assertEqual(self.client.get(self.file).status_code, 404)
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 404)
        self.assertFalse(self.upload()['duplicate'])
        self.assertNotEqual(fonts.resolve(8, self.font), fonts.resolve(7, self.font))
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 200)
        self.assertEqual(fonts.resolve(7, self.font).read_bytes(), self.data)
        self.user.side_effect = HTTPException(401)
        self.assertEqual(self.client.get(self.file).status_code, 401)
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 401)
        self.assertEqual(self.client.post(self.url, files={'file': ('a.ttf', self.data)}).status_code, 401)

    def test_workspace_static_route_cannot_serve_fonts(self):
        self.upload()
        app = FastAPI()
        workspace = fonts.FONT_DIR.parent
        app.mount('/workspace', local_access.WorkspaceMediaFiles(directory=workspace))
        path = fonts.resolve(7, self.font).relative_to(workspace)
        with TestClient(app) as client, patch.object(local_access, 'require_user', return_value={'id': 7}):
            for local in (True, False):
                with patch.object(local_access, 'local_auth_enabled', return_value=local):
                    self.assertEqual(client.get('/workspace/' + path.as_posix()).status_code, 403)

    def test_file_validation_and_ids(self):
        for name, data in [('a.exe', self.data), ('a.woff', self.data), ('a.ttf', b''),
                           ('a.otf', b'ttcf' + self.data), ('b.ttf', self.data[:1500]),
                           ('fake.otf', b'OTTO\x00\x01' + bytes(64)), ('fake.ttf', b'not a font')]:
            with self.subTest(name=name, size=len(data)):
                response = self.client.post(self.url, files={'file': (name, data)})
                self.assertEqual(response.status_code, 422)
        with patch.object(fonts, '_MAX_BYTES', len(self.data) - 1):
            response = self.client.post(self.url, files={'file': ('a.ttf', self.data)})
            self.assertEqual(response.status_code, 413)
        self.assertFalse(self.home.exists())
        self.assertTrue(fonts.is_imported(self.font))
        for key in ('Arial', self.font.upper(), '../' + self.font, self.font[:-1], self.font + '\n', None):
            self.assertFalse(fonts.is_imported(key))
            with self.assertRaises(ValueError):
                fonts.resolve(7, key)

    def test_directory_redirection_rejected(self):
        fonts.FONT_DIR.mkdir(parents=True)
        private = self.root / 'private'
        private.mkdir()
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(private), str(self.home))
        else:
            self.home.symlink_to(private, target_is_directory=True)
        result = self.client.post(self.url, files={'file': ('a.ttf', self.data)})
        self.assertEqual(result.status_code, 422)
        self.assertEqual(list(private.iterdir()), [])

    def test_reject_extra_faces_and_tampering(self):
        self.upload()
        path = fonts.resolve(7, self.font)
        extra = path.with_suffix('.otf')
        extra.write_bytes(self.data)
        self.assertEqual(fonts.list_fonts(7), [])
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 404)
        self.assertEqual(self.client.post(self.url, files={'file': ('a.ttf', self.data)}).status_code, 422)
        extra.unlink()
        path.write_bytes(self.data + b'changed')
        self.assertEqual(self.client.get(self.file).status_code, 404)
        self.assertEqual(fonts.list_fonts(7), [])
        self.assertFalse(self.upload()['duplicate'])
        self.assertEqual(path.read_bytes(), self.data)
        path.unlink()
        self.assertFalse(self.upload()['duplicate'])
        self.assertEqual(self.client.get(self.file).content, self.data)

    def test_hardlinks_rejected(self):
        self.upload()
        path = fonts.resolve(7, self.font)
        private = self.root / 'private'
        try:
            os.link(path, private)
        except OSError:
            self.skipTest('hardlinks unavailable')
        self.assertEqual(self.client.get(self.file).status_code, 404)
        self.assertEqual(self.client.delete(self.url + '/' + self.font).status_code, 404)
        self.assertEqual(private.read_bytes(), self.data)


if __name__ == '__main__':
    unittest.main()
