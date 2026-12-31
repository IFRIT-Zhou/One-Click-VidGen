"""Offline Vite update regression tests; never change the installed workbench."""
import base64
import hashlib
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from launcher.frontend_vite import ensure_vite


ROOT = Path(__file__).resolve().parents[1]
LOCK = Path('frontend/package-lock.json')
ARCHIVE = Path('launcher/patches/vite-6.4.6.tgz')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


class FrontendViteUpdateTests(unittest.TestCase):
    def test_source_start_and_offline_patch_match_the_lock(self):
        package = read_json(ROOT / 'frontend/package.json')
        self.assertEqual(package['scripts']['dev'].split(), ['vite', '--host', '127.0.0.1'])
        lock = read_json(ROOT / LOCK)['packages']
        self.assertEqual(package['dependencies']['vite'], lock['']['dependencies']['vite'])
        vite = lock['node_modules/vite']
        self.assertEqual(vite['version'], '6.4.6')
        self.assertEqual(vite['resolved'], 'https://registry.npmjs.org/vite/-/' + ARCHIVE.name)
        digest = hashlib.sha512((ROOT / ARCHIVE).read_bytes()).digest()
        self.assertEqual(vite['integrity'], 'sha512-' + base64.b64encode(digest).decode('ascii'))
        with tarfile.open(ROOT / ARCHIVE, 'r:gz') as archive:
            manifest = json.load(archive.extractfile('package/package.json'))
        self.assertEqual((manifest['name'], manifest['version']), ('vite', vite['version']))

    def installation(self, version):
        temp = tempfile.TemporaryDirectory(prefix='OCV 更新 (test) ')
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        for relative in (LOCK, ARCHIVE):
            (root / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, root / relative)
        modules = root / 'frontend/node_modules'
        vite = modules / 'vite'
        (vite / 'bin').mkdir(parents=True)
        (vite / 'dist/node').mkdir(parents=True)
        (vite / 'package.json').write_text(json.dumps(dict(name='vite', version=version)), encoding='utf-8')
        (vite / 'bin/vite.js').write_bytes(b'original CLI')
        (vite / 'dist/node/index.js').write_bytes(b'original index')
        (vite / 'old-only.txt').write_bytes(b'backup marker')
        (modules / 'vue').mkdir()
        (modules / 'vue/index.js').write_bytes(b'other dependency')
        return root, vite

    def test_upgrade_replaces_only_vite_and_keeps_one_backup_across_restarts(self):
        root, vite = self.installation('6.4.3')
        ensure_vite(root)
        self.assertEqual(read_json(vite / 'package.json')['version'], '6.4.6')
        self.assertFalse((vite / 'old-only.txt').exists())
        with tarfile.open(root / ARCHIVE, 'r:gz') as archive:
            for name in ('bin/vite.js', 'dist/node/index.js'):
                self.assertEqual((vite / name).read_bytes(), archive.extractfile('package/' + name).read())
        (vite / 'keep.txt').write_bytes(b'no reinstall')
        ensure_vite(root)
        self.assertEqual((vite / 'keep.txt').read_bytes(), b'no reinstall')
        self.assertEqual((vite.parent / 'vue/index.js').read_bytes(), b'other dependency')
        backups = list(root.rglob('old-only.txt'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b'backup marker')
        self.assertEqual(read_json(backups[0].parent / 'package.json')['version'], '6.4.3')

    def test_current_and_newer_stable_six_are_not_overwritten(self):
        for version in ('6.4.6', '6.4.10', '6.5.0'):
            with self.subTest(version=version):
                root, vite = self.installation(version)
                ensure_vite(root)
                self.assertEqual(read_json(vite / 'package.json')['version'], version)
                self.assertEqual((vite / 'bin/vite.js').read_bytes(), b'original CLI')
                self.assertEqual(list(root.rglob('old-only.txt')), [vite / 'old-only.txt'])

    def test_running_frontend_can_be_checked_but_not_upgraded(self):
        root, vite = self.installation('6.4.3')
        with self.assertRaises(ValueError):
            ensure_vite(root, check_only=True)
        self.assertEqual((vite / 'bin/vite.js').read_bytes(), b'original CLI')
        self.assertFalse((root / 'runtime').exists())
        root, vite = self.installation('6.4.6')
        ensure_vite(root, check_only=True)
        self.assertEqual((vite / 'bin/vite.js').read_bytes(), b'original CLI')

    def test_rename_failure_restores_old_vite_and_cleans_staging(self):
        root, vite = self.installation('6.4.3')
        rename = Path.rename

        def refuse_new_package(source, dest):
            if dest == vite and (source / 'package.json').is_file():
                if read_json(source / 'package.json')['version'] == '6.4.6':
                    raise PermissionError('simulated busy frontend')
            return rename(source, dest)

        with patch.object(Path, 'rename', refuse_new_package), self.assertRaisesRegex(PermissionError, 'simulated busy'):
            ensure_vite(root)
        self.assertEqual(read_json(vite / 'package.json')['version'], '6.4.3')
        self.assertEqual((vite / 'bin/vite.js').read_bytes(), b'original CLI')
        self.assertEqual(set(p.name for p in vite.parent.iterdir()), {'vite', 'vue'})

    def test_lock_mismatch_prevents_migration(self):
        root, vite = self.installation('6.4.3')
        lock = read_json(root / LOCK)
        lock['packages']['node_modules/vite']['version'] = '6.4.3'
        (root / LOCK).write_text(json.dumps(lock), encoding='utf-8')
        with self.assertRaises(ValueError):
            ensure_vite(root)
        self.assertEqual((vite / 'bin/vite.js').read_bytes(), b'original CLI')

    def test_corrupt_archive_leaves_original_installation_in_place(self):
        root, vite = self.installation('6.4.3')
        # A gzip reader could still accept this: require verification of the exact bytes.
        with (root / ARCHIVE).open('ab') as archive:
            archive.write(b'\x00')
        with self.assertRaises((ValueError, RuntimeError)):
            ensure_vite(root)
        self.assertEqual(read_json(vite / 'package.json')['version'], '6.4.3')
        self.assertEqual((vite / 'dist/node/index.js').read_bytes(), b'original index')
        self.assertEqual((vite / 'old-only.txt').read_bytes(), b'backup marker')
        self.assertEqual((vite.parent / 'vue/index.js').read_bytes(), b'other dependency')
