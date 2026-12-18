"""Browser-selected MCP copies only; no live app, MCP process or user files."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app import local_access, ocv_mcp_endpoint as ep


class ImportTests(unittest.TestCase):
    url = '/api/ocv-mcp-endpoint/imports'
    headers = {'X-OCV-Import': '1'}
    payload = b'\x89PNG\r\n' + b'x' * 256

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / 'mcp' / 'imports' / '7'
        self.patch(ep, 'MCP_DIR', self.root / 'mcp')
        self.patch(local_access, 'local_auth_enabled', return_value=True)
        self.local = self.patch(ep, 'local_auth_enabled', return_value=True)
        self.user = self.patch(ep, 'require_user', return_value={'id': 7})
        app = FastAPI()
        app.middleware('http')(local_access.local_request_boundary)
        app.include_router(ep.router)
        self.client = TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 1234))
        self.addCleanup(self.client.close)

    def patch(self, *args, **kwargs):
        p = patch.object(*args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def upload(self, name='角色.PNG', payload=payload):
        return self.client.post(self.url, files={'file': (name, payload)}, headers=self.headers)

    def revoke(self, uri):
        return self.client.post(self.url + '/revoke', json={'uri': uri}, headers=self.headers)

    def items(self):
        result = self.client.get(self.url)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.headers.get('cache-control'), 'no-store')
        return result.json()['items']

    def test_owned_copy_contract_and_revocation(self):
        self.assertEqual(self.items(), [])
        self.assertFalse(ep.MCP_DIR.exists())
        original = self.root / '角色.PNG'
        original.write_bytes(self.payload)
        result = self.upload(original.name, original.read_bytes())
        self.assertEqual(result.status_code, 200, result.text)
        item = result.json()
        uri = item['uri']
        self.assertRegex(uri, r'^ocv://imports/[0-9a-f]{32}$')
        ident = uri.rsplit('/', 1)[1]
        digest = hashlib.sha256(self.payload).hexdigest()
        self.assertNotEqual(ident, digest[:32])
        self.assertEqual(item, {'name': original.name, 'uri': uri, 'bytes': len(self.payload)})
        self.assertEqual((self.folder / (ident + '.png')).read_bytes(), self.payload)
        self.assertEqual(json.loads((self.folder / (ident + '.json')).read_text(encoding='utf-8')),
                         {'name': original.name, 'sha256': digest, 'bytes': len(self.payload)})
        self.assertEqual(self.items(), [item])
        self.assertEqual(self.revoke(uri).json(), {'items': []})
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(original.read_bytes(), self.payload)
        self.assertEqual(self.revoke(uri).status_code, 404)
        self.assertNotEqual(self.upload().json()['uri'], uri)

    def test_concurrent_duplicates_and_user_isolation(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            items = list(pool.map(lambda i: self.upload(f'{i}.png').json(), range(4)))
        self.assertEqual(items, [items[0]] * 4)
        self.assertEqual(len(list(self.folder.iterdir())), 2)
        first = items[0]
        self.assertEqual(self.upload().json(), first)
        second = self.upload('clip.jpg').json()
        self.assertNotEqual(first['uri'], second['uri'])
        self.user.return_value = {'id': 8}
        self.assertEqual(self.items(), [])
        self.assertEqual(self.revoke(first['uri']).status_code, 404)
        self.assertNotEqual(self.upload().json()['uri'], first['uri'])
        self.user.return_value = {'id': 7}
        self.assertEqual(self.revoke(first['uri']).json(), {'items': [second]})
        self.assertEqual(self.items(), [second])

    def test_local_user_only_and_explicit_write_header(self):
        self.assertFalse(any(path.startswith(self.url) for path in self.client.app.openapi()['paths']))
        self.assertEqual(self.client.post(self.url, files={'file': ('a.png', b'x')}).status_code, 403)
        self.assertEqual(self.client.post(self.url + '/revoke', json={'uri': 'x'}).status_code, 403)
        for invalid in ({'origin': 'https://other.example'}, {'sec-fetch-site': 'cross-site'}):
            denied = self.client.post(self.url, files={'file': ('a.png', b'x')}, headers={**self.headers, **invalid})
            self.assertEqual(denied.status_code, 403)
            denied = self.client.post(self.url + '/revoke', json={'uri': 'x'}, headers={**self.headers, **invalid})
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(self.client.get(self.url, headers=invalid).status_code, 403)
        self.local.return_value = False
        self.assertEqual(self.client.get(self.url).status_code, 409)
        self.assertEqual(self.upload().status_code, 409)
        self.assertEqual(self.revoke('x').status_code, 409)
        self.user.side_effect = HTTPException(401, '请先登录')
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertFalse(ep.MCP_DIR.exists())

    def test_only_one_supported_file_and_no_path_parameters(self):
        for name in ('../private/a.png', 'folder/private.wav', 'a.png:private.png', 'private.exe', 'a' * 256 + '.png'):
            result = self.upload(name)
            self.assertEqual(result.status_code, 400, name)
            self.assertNotIn('private', result.text)
        for uri in ('ocv://imports/../private.png', 'ocv://imports/' + '0' * 33, 'ocv://imports/' + 'A' * 32, None):
            result = self.revoke(uri)
            self.assertEqual(result.status_code, 400)
            self.assertNotIn('private', result.text)
        two = [('file', ('a.png', b'x')), ('file', ('b.png', b'y'))]
        for options in ({'files': two}, {'files': {'other': ('a.png', b'x')}}, {'json': {'path': 'a.png'}},
                        {'files': two[:1], 'data': {'path': 'a.png'}}):
            self.assertEqual(self.client.post(self.url, headers=self.headers, **options).status_code, 400)
        self.assertFalse(ep.MCP_DIR.exists())

    def test_empty_exact_limit_and_oversize_leave_no_partials(self):
        self.assertEqual(ep._IMPORT_LIMIT, 100 * 1024 * 1024)
        limit = 1024 * 1024 + 32
        with patch.object(ep, '_IMPORT_LIMIT', limit):
            self.assertEqual(self.upload(payload=b'').status_code, 400)
            self.assertEqual(self.upload(payload=b'x' * (limit + 1)).status_code, 413)
            self.assertEqual(self.upload(payload=b'x' * (limit + 65536)).status_code, 413)
            self.assertEqual(list(self.folder.iterdir()), [])
            self.assertEqual(self.upload(payload=b'x' * limit).json()['bytes'], limit)

    def test_publishing_failure_removes_uncommitted_copies_without_disclosing_paths(self):
        with patch.object(Path, 'replace', side_effect=PermissionError(str(self.root / 'private'))):
            result = self.upload()
        self.assertEqual(result.status_code, 409)
        self.assertNotIn('private', result.text)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(self.items(), [])

    def test_replaced_copy_is_not_deleted_or_reused(self):
        uri = self.upload().json()['uri']
        media = next(self.folder.glob('*.png'))
        media.write_bytes(b'z' * len(self.payload))
        fresh = self.upload().json()
        self.assertNotEqual(fresh['uri'], uri)
        result = self.revoke(uri).json()
        self.assertEqual(result['items'], [fresh])
        self.assertIn('保留', result['warning'])
        self.assertTrue(media.exists())
        self.assertFalse(media.with_suffix('.json').exists())

    def test_missing_or_truncated_copy_cannot_revive_after_revocation(self):
        for missing in (True, False):
            item = self.upload().json()
            media = self.folder / (item['uri'].split('/')[-1] + '.png')
            if missing:
                media.unlink()
            else:
                media.write_bytes(b'short')
            self.assertEqual(self.items(), [dict(item, stale=True)])
            self.assertIn('warning', self.revoke(item['uri']).json())
            self.assertFalse(media.with_suffix('.json').exists())
            self.assertEqual(media.exists(), not missing)
            media.write_bytes(self.payload)
            self.assertFalse(self.items())

    def simulate_link(self, target, **properties):
        # Some Windows installations and app sandboxes forbid link creation.
        lstat = Path.lstat

        def linked(path):
            info = lstat(path)
            if path != target:
                return info
            return SimpleNamespace(st_mode=info.st_mode, st_size=info.st_size, **properties)

        return patch.object(Path, 'lstat', linked)

    def test_hardlinked_copy_and_sidecar_are_not_trusted(self):
        uri = self.upload().json()['uri']
        for path in list(self.folder.iterdir()):
            with self.subTest(file=path.suffix):
                other = self.root / path.name
                simulate = nullcontext()
                try:
                    other.hardlink_to(path)
                except OSError:
                    simulate = self.simulate_link(path, st_nlink=2)
                with simulate:
                    self.assertEqual(self.items(), [])
                    self.assertEqual(self.revoke(uri).status_code, 404)
                self.assertTrue(path.exists())
                other.unlink(missing_ok=True)

    def test_directory_link_cannot_redirect_storage(self):
        outside = self.root / 'private'
        outside.mkdir()
        self.folder.parent.mkdir(parents=True)
        simulate = nullcontext()
        try:
            self.folder.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.folder.mkdir()
            simulate = self.simulate_link(self.folder, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with simulate:
            self.assertEqual(self.client.get(self.url).status_code, 409)
            self.assertEqual(self.upload().status_code, 409)
        self.assertEqual(list(outside.iterdir()), [])

    def test_broken_or_forged_metadata_cannot_redirect_listing_or_deletion(self):
        uri = self.upload().json()['uri']
        meta = next(self.folder.glob('*.json'))
        record = json.loads(meta.read_text(encoding='utf-8'))
        for invalid in ([42], 'x', {**record, 'name': '../other.png'}, {**record, 'bytes': 0}, {**record, 'sha256': None}):
            meta.write_text(json.dumps(invalid), encoding='utf-8')
            self.assertEqual(self.items(), [])
            self.assertEqual(self.revoke(uri).status_code, 404)
        self.assertTrue(meta.with_suffix('.png').exists())
