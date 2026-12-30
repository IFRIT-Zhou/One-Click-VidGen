"""In-process digital-human input library tests. No real uploads, GPU, or network."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

with patch('backend.app.config._parse_env_lines', return_value={}):
    from backend.app import realita_inputs as library, realita_studio as studio


class RealitaInputTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        use = stack.enter_context
        self.root = Path(use(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / 'workspace/input/realita/7'
        use(patch.object(library, 'INPUT_DIR', self.home.parent))
        use(patch.object(studio.editor, 'EDITOR_DIR', self.root / 'editor'))
        self.user = use(patch.object(studio, 'require_user', return_value={'id': 7}))
        self.lab = use(patch.object(studio.realita_c, 'run_checked', return_value=dict(
            width=1056, height=1408, duration=4, target_frames=96, part_count=1)))
        self.app = FastAPI()
        self.app.include_router(studio.router)
        self.client = use(TestClient(self.app, base_url='http://testserver/api/realita/'))

    def upload(self, filename, content):
        response = self.client.post('inputs', files={'file': (filename, content)})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_manual_files_preview_preflight_and_recall(self):
        initial = self.client.get('inputs').json()
        self.assertEqual(initial, dict(directory='workspace/input/realita/7', assets=[], last=None))
        (self.home / 'audio/原声.WAV').write_bytes(b'xyz')
        (self.home / 'audio/wrong.png').write_bytes(b'x')
        (self.home / 'audio/private.txt').write_bytes(b'secret')
        (self.home / 'images/角色.png').write_bytes(b'png')
        (self.home / 'images/empty.png').touch()
        listing = self.client.get('inputs').json()
        self.assertCountEqual([item['name'] for item in listing['assets']], ['角色.png', '原声.WAV'])
        items = {a['kind']: a for a in listing['assets']}
        for kind, item in items.items():
            self.assertEqual(item['url'], '/api/realita/inputs/' + item['id'])
            response = self.client.get('http://testserver' + item['url'])
            self.assertEqual(response.content, b'xyz' if kind == 'audio' else b'png')
            self.assertIn('no-store', response.headers['cache-control'])
        self.assertTrue(self.upload('same.wav', b'xyz')['reused'])
        pair = dict(image_id=items['image']['id'], audio_id=items['audio']['id'])
        self.assertEqual(self.client.post('preflight', json=dict(pair, confirm_rights=False)).status_code, 422)
        self.assertIsNone(self.client.get('inputs').json()['last'])
        self.assertEqual(self.client.post('preflight', json=dict(pair, confirm_rights=True)).status_code, 200)
        args = self.lab.call_args.args[0]
        self.assertEqual(args.image, self.home / 'images/角色.png')
        self.assertEqual(args.audio, self.home / 'audio/原声.WAV')
        with TestClient(self.app) as other:
            self.assertEqual(other.get('/api/realita/inputs').json()['last'], pair)
        (self.home / 'audio/原声.WAV').unlink()
        self.assertIsNone(self.client.get('inputs').json()['last'])
        self.assertEqual(self.client.get('http://testserver' + items['audio']['url']).status_code, 404)

    def test_content_reuse_and_same_name_collision(self):
        image = self.upload('角色.png', b'abc')
        self.assertFalse(image['reused'])
        self.assertEqual(image['asset']['name'], '角色.png')
        again = self.upload('new.png', b'abc')
        self.assertTrue(again['reused'])
        self.assertEqual(image['asset'], again['asset'])
        other = self.upload('角色.png', b'xyz')
        self.assertFalse(other['reused'])
        self.assertNotEqual(image['asset']['id'], other['asset']['id'])
        self.assertEqual(len(list((self.home / 'images').iterdir())), 2)
        self.assertEqual(self.client.get('http://testserver' + image['asset']['url']).content, b'abc')
        self.assertEqual(self.client.get('http://testserver' + other['asset']['url']).content, b'xyz')
        self.assertFalse(self.upload('original.wav', b'abc')['reused'])
        self.assertFalse(studio.editor.EDITOR_DIR.exists())

    def test_scoped_ids_and_legacy_editor_files(self):
        asset = self.upload('a.png', b'abc')['asset']
        legacy = studio.editor.user_upload_dir(7) / '1234567890_private.png'
        legacy.write_bytes(b'old')
        self.assertEqual(library.resolve(7, legacy.name, 'image'), legacy)
        self.assertEqual(self.client.get('inputs').json()['assets'], [asset])
        self.assertEqual(self.client.get('inputs/' + legacy.name).status_code, 404)
        for key, kind in ((asset['id'], 'audio'), ('../' + asset['id'], 'image'),
                          (str(legacy), 'image'), ('1234567890_file.exe', 'image')):
            with self.assertRaises(HTTPException):
                library.resolve(7, key, kind)
        self.user.return_value = {'id': 8}
        self.assertEqual(self.client.get('inputs').json()['assets'], [])
        self.assertEqual(self.client.get('http://testserver' + asset['url']).status_code, 404)
        with self.assertRaises(HTTPException):
            library.resolve(8, asset['id'], 'image')
        with patch.object(studio, 'require_user', side_effect=HTTPException(401)):
            for path in ('inputs', 'http://testserver' + asset['url']):
                self.assertEqual(self.client.get(path).status_code, 401)
            self.assertEqual(self.client.post('inputs', files={'file': ('a.wav', b'ok')}).status_code, 401)

    def test_size_type_and_name_validation(self):
        with patch.object(studio.editor, 'editor_upload_limit', return_value=3):
            for filename, data in (('a.wav', b''), ('b.mp4', b'x'), ('a.jpg', b'four')):
                result = self.client.post('inputs', files={'file': (filename, data)})
                self.assertEqual(result.status_code, 422)
            item = self.upload('../../secret.wav', b'abc')['asset']
            self.assertEqual(item['name'], 'secret.wav')
            self.assertEqual(library.resolve(7, item['id'], 'audio'), self.home / 'audio/secret.wav')
        (self.home / 'last.json').write_text('{"image_id":"secret"}', encoding='utf-8')
        self.assertIsNone(self.client.get('inputs').json()['last'])

    def test_hardlinked_file_not_listed_or_overwritten(self):
        self.client.get('inputs')
        private = self.root / 'private.png'
        private.write_bytes(b'private')
        target = self.home / 'images/redirect.png'
        try:
            os.link(private, target)
        except OSError:
            self.skipTest('hardlinks unavailable')
        self.assertEqual(self.client.get('inputs').json()['assets'], [])
        self.assertFalse(self.upload('redirect.png', b'new')['reused'])
        self.assertEqual(private.read_bytes(), b'private')

    def test_redirected_directory_rejected(self):
        self.home.mkdir(parents=True)
        private = self.root / 'private'
        private.mkdir()
        if os.name == 'nt':
            # A Windows junction needs no symlink privilege and is not detected
            # by Path.is_symlink() on the bundled Python 3.10.
            import _winapi
            _winapi.CreateJunction(str(private), str(self.home / 'images'))
        else:
            (self.home / 'images').symlink_to(private, target_is_directory=True)
        self.assertEqual(self.client.get('inputs').status_code, 422)
        self.assertEqual(self.client.post('inputs', files={'file': ('a.png', b'abc')}).status_code, 422)
        self.assertEqual(list(private.iterdir()), [])
