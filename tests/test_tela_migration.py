import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from backend.app import tela_delta as d, tela_migration as m
from tools.create_portable_archive import is_excluded, tela_payload


def file_entry(data):
    return len(data), hashlib.sha256(data).hexdigest()


def tensor(items):
    pos = 0
    table = {}
    for key, value in items:
        table[key] = {'data_offsets': [pos, pos + len(value)]}
        pos += len(value)
    head = json.dumps(table).encode()
    return struct.pack('<Q', len(head)) + head + b''.join(v for _, v in items)


class TelaMigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / 'optional_packages/tela'
        self.legacy = self.root / 'models/comfyui'
        self.m = m.Migration(self.root, [self.legacy], url='')
        self.name = m.WEIGHTS + 'vae/test'
        self.data = b'abc123'
        p = patch.object(m, 'catalog', return_value={self.name: file_entry(self.data)})
        self.addCleanup(p.stop)
        self.files = p.start()

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_real_delta_format_and_no_overwrite(self):
        orig = tensor([('a', b'unchanged'*50), ('b', b'old'), ('c', b'drop')])
        new = tensor([('b', b'new'), ('x', b'added'), ('a', b'unchanged'*50)])
        old = self.put(self.legacy/d.OLD, orig)
        path = self.put('new', new)
        diff = self.source / d.PATCH
        diff.parent.mkdir(parents=True)
        d.build_delta(old, path, diff)
        self.assertLess(diff.stat().st_size, len(new))
        name = m.WEIGHTS + m.tela.CHECKPOINT
        self.files.return_value = {name: file_entry(new)}
        with patch.object(d,'OLD_SIZE',len(orig)), patch.object(d,'OLD_HASH',file_entry(orig)[1]), \
                patch.dict(m.SOURCES, delta=file_entry(diff.read_bytes())):
            self.assertTrue(self.m.plan()['delta'])
            old.write_bytes(b'X'+orig[1:])
            with self.assertRaises(ValueError):
                self.m.run()
            self.assertFalse((self.root/name).exists())
            old.write_bytes(orig)
            self.m.run()
            self.assertTrue(self.m.plan()['complete'])
            self.assertEqual((self.root/name).read_bytes(), new)
            self.assertEqual(old.read_bytes(), orig)
            self.m.run()
            diff.write_bytes(diff.read_bytes()[:-1])
            with self.assertRaises(ValueError):
                d.reconstruct(old, diff, self.root/'broken', *file_entry(new))

    def test_fallback_to_copy_and_no_legacy_change(self):
        old = self.put(self.legacy/'vae/test', self.data)
        self.assertEqual(self.m.plan()['reuse'], 1)
        with patch.object(m.os, 'link', side_effect=OSError) if m.os.name == 'nt' else patch.object(m, 'install_new', lambda p,q:p.rename(q)):
            self.m.run()
        self.assertEqual(old.read_bytes(), self.data)
        self.assertEqual((self.root/self.name).read_bytes(), self.data)

    def test_hardlink(self):
        old = self.put(self.legacy/'vae/test', self.data)
        self.m.run()
        self.assertTrue(old.samefile(self.root / self.name))

    def test_wrong_size_or_content_never_overwritten(self):
        self.put(self.source/self.name, self.data)
        dest = self.put(self.name,b'wrong')
        self.assertTrue(self.m.plan()['conflicts'])
        with self.assertRaises(ValueError):
            self.m.run()
        self.assertEqual(dest.read_bytes(), b'wrong')
        dest.write_bytes(b'wrong!')
        with self.assertRaises(ValueError):
            self.m.run()
        self.assertEqual(dest.read_bytes(), b'wrong!')

    def test_download_requires_confirmation_and_hash(self):
        self.assertEqual(self.m.plan()['missing'],[self.name])
        self.m.url = 'https://example.invalid/models'
        self.assertEqual(self.m.plan()['download'],len(self.data))
        with patch('requests.get') as get:
            with self.assertRaises(ValueError):
                self.m.run(confirmed=0)
            get.assert_not_called()
            response = get.return_value.__enter__.return_value
            response.url = self.m.url
            response.headers = {}
            response.status_code = 200
            response.iter_content.return_value = [b'wrong!']
            with self.assertRaises(ValueError):
                self.m.run(confirmed=6)
            self.assertFalse((self.root/self.name).exists())
            response.iter_content.return_value = [self.data]
            self.m.run(confirmed=6)
            self.assertEqual((self.root/self.name).read_bytes(), self.data)

    def test_resume_range(self):
        partial = self.put('test.partial',self.data[:2])
        with patch('requests.get') as get:
            r = get.return_value.__enter__.return_value
            r.url = 'https://example.invalid/test'
            r.headers = {'Content-Range':'bytes 1-5/6'}
            r.status_code = 206
            r.iter_content.return_value = [self.data[2:]]
            with self.assertRaises(ValueError):
                m.download(r.url, partial, file_entry(self.data), MagicMock())
            self.assertEqual(partial.read_bytes(),self.data[:2])
            r.headers = {'Content-Range':'bytes 2-5/6'}
            m.download(r.url, partial, file_entry(self.data), MagicMock())
            self.assertEqual(get.call_args.kwargs['headers']['Range'],'bytes=2-')
            self.assertEqual(partial.read_bytes(),self.data)

    def test_release_only_pinned_and_never_private(self):
        target = self.put(self.name, self.data)
        self.put('runtime/tela/token.txt', b'secret')
        self.assertEqual(list(tela_payload(self.root)), [target])
        for path in ['runtime/tela/token.txt', 'runtime/dev/debug.json',
                     'optional_packages/tela/extra', 'puppeteer_dev_chrome_profile-xyz/foo',
                     '.env.backup','runtime/release_packages/old.zip']:
            self.assertTrue(is_excluded(Path(path)))
        target.write_bytes(b'wrong!')
        with self.assertRaises(ValueError):
            list(tela_payload(self.root))

    def test_remote_installation_blocked_and_untrusted_sources_not_accepted(self):
        from backend.app import managed_comfyui as api
        from fastapi import HTTPException
        request = MagicMock()
        request.client.host = '192.0.2.1'
        with patch.object(api, 'require_user'), self.assertRaises(HTTPException) as exc:
            api.tela_install(api.TelaInstall(download=0),request)
        self.assertEqual(exc.exception.status_code,403)
        with self.assertRaises(ValueError):
            m.download('http://example.invalid',self.root/'bad',file_entry(b'a'), MagicMock())
        with self.assertRaises(ValueError):
            m.safe_target(self.root, '../outside')
