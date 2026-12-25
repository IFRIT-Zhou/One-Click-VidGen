"""Exercise the opt-in Drama 3 installer with tiny, entirely offline payloads."""
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import zipfile

from backend.app import drama3_component as d


ENGINE_FILES = {
    'audiocpp_cli.exe': b'fake CLI',
    'ggml-cuda.dll': b'fake CUDA',
    'model_specs/fish_drama3.json': b'{}',
    'LICENSE': b'engine license',
}
MODEL = b'small fake GGUF'


def archive(files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(name, content)
    return data.getvalue()


def pin(data):
    return len(data), hashlib.sha256(data).hexdigest()


class Drama3ComponentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / 'runtime/drama3-eval'
        self.model = self.home / 'models' / d.MODEL_NAME
        self.engine = self.home / 'engine'
        self.payloads = {d.ENGINE_URL: archive(ENGINE_FILES), d.MODEL_URL: MODEL}
        self.transfers = []
        self.interrupt = False
        self.notify = MagicMock()
        # Keep the real downloader's range, length and SHA-256 checks. Only
        # replace the HTTP transport and the two release pins.
        for p in (patch.object(d, 'ENGINE', pin(self.payloads[d.ENGINE_URL])),
                  patch.object(d, 'MODEL', pin(MODEL)),
                  patch('requests.get', side_effect=self.response)):
            p.start()
            self.addCleanup(p.stop)

    def response(self, url, *, headers, **kwargs):
        data = self.payloads[url]
        offset = int(headers.get('Range', 'bytes=0-')[6:-1])
        self.transfers.append((url, offset))
        response = MagicMock()
        body = response.__enter__.return_value
        body.url = url
        body.status_code = 206 if offset else 200
        body.headers = {'Content-Range': f'bytes {offset}-{len(data)-1}/{len(data)}'}
        if self.interrupt and url == d.MODEL_URL:
            body.iter_content.return_value = [data[:4]]
        else:
            body.iter_content.return_value = [data[offset:]]
        return response

    def assert_installed(self):
        self.assertEqual(self.model.read_bytes(), MODEL)
        for name, data in ENGINE_FILES.items():
            self.assertEqual((self.engine / name).read_bytes(), data)

    def test_install_from_pinned_sources(self):
        d._install(self.home, self.notify)
        self.assert_installed()
        self.assertCountEqual(self.transfers, [(d.ENGINE_URL, 0), (d.MODEL_URL, 0)])

    def test_retry_resumes_without_publishing_a_short_model(self):
        self.interrupt = True
        with self.assertRaises(ValueError):
            d._install(self.home, self.notify)
        self.assertFalse(self.model.exists())
        self.interrupt = False
        d._install(self.home, self.notify)
        self.assert_installed()
        self.assertEqual([pos for url, pos in self.transfers if url == d.MODEL_URL], [0, 4])

    def test_wrong_digest_does_not_publish_model(self):
        self.payloads[d.MODEL_URL] = b'X' + MODEL[1:]
        with self.assertRaises(ValueError):
            d._install(self.home, self.notify)
        self.assertFalse(self.model.exists())

    def test_existing_model_is_not_overwritten(self):
        self.model.parent.mkdir(parents=True)
        self.model.write_bytes(b'custom model')
        with self.assertRaises((ValueError, FileExistsError)):
            d._install(self.home, self.notify)
        self.assertEqual(self.model.read_bytes(), b'custom model')

    def test_existing_engine_is_not_overwritten(self):
        self.engine.mkdir(parents=True)
        cli = self.engine / 'audiocpp_cli.exe'
        cli.write_bytes(b'custom CLI')
        with self.assertRaises((ValueError, FileExistsError)):
            d._install(self.home, self.notify)
        self.assertEqual(cli.read_bytes(), b'custom CLI')

    def test_incomplete_archive_is_not_published_as_an_engine(self):
        data = archive({k: v for k, v in ENGINE_FILES.items() if k != 'ggml-cuda.dll'})
        self.payloads[d.ENGINE_URL] = data
        with patch.object(d, 'ENGINE', pin(data)), self.assertRaises(ValueError):
            d._install(self.home, self.notify)
        self.assertFalse((self.engine / 'audiocpp_cli.exe').exists())

    def test_extract_rejects_missing_required_files(self):
        src = self.root / 'engine.zip'
        for index, missing in enumerate(ENGINE_FILES):
            with self.subTest(missing=missing):
                dest = self.root / str(index)
                dest.mkdir()
                src.write_bytes(archive({k: v for k, v in ENGINE_FILES.items() if k != missing}))
                with self.assertRaises(ValueError):
                    d._extract(src, dest)

    def test_extract_rejects_traversal_before_writing_outside_destination(self):
        src = self.root / 'engine.zip'
        for index, name in enumerate(('../escape.dll', r'..\escape.dll', 'sub/../../escape.dll')):
            with self.subTest(name=name):
                dest = self.root / str(index)
                dest.mkdir()
                src.write_bytes(archive({name: b'bad', **ENGINE_FILES}))
                with self.assertRaises(ValueError):
                    d._extract(src, dest)
                self.assertFalse((self.root / 'escape.dll').exists())


class InstallerBoundaryTests(unittest.TestCase):
    def test_no_download_without_explicit_consent(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        api = FastAPI()
        api.include_router(d.router)
        client = TestClient(api)
        url = '/api/tts/drama3-component'
        with patch.object(d, 'local_auth_enabled', return_value=True) as local_auth, \
                patch.object(d, 'require_user'), patch.object(d, 'component_status', return_value={}), \
                patch.object(d, 'start_install', return_value={'installing': True}) as start:
            self.assertEqual(client.get(url).status_code, 200)
            for body in ({}, {'accept_license': False}, {'accept_license': 'true'},
                         {'accept_license': True, 'url': 'https://example.invalid/'}):
                self.assertIn(client.post(url+'/install', json=body).status_code, (400, 422))
            local_auth.return_value = False
            self.assertEqual(client.post(url+'/install', json={'accept_license': True}).status_code, 403)
            start.assert_not_called()
            local_auth.return_value = True
            self.assertTrue(client.post(url+'/install', json={'accept_license': True}).json()['installing'])
            start.assert_called_once_with()

    def test_portable_cuda_is_copied_from_private_runtime(self):
        with tempfile.TemporaryDirectory() as temp:
            runtime = Path(temp).resolve()
            lib = runtime / 'python/Lib/site-packages/torch/lib'
            lib.mkdir(parents=True)
            out = runtime / 'installed'
            out.mkdir()
            for name in d.CUDA_LIBS:
                (lib / name).write_bytes(name.encode())
            d._portable_cuda(runtime, out)
            for name in d.CUDA_LIBS:
                self.assertEqual((out / name).read_bytes(), name.encode())
                self.assertFalse((out / name).samefile(lib / name))


if __name__ == '__main__':
    unittest.main()
