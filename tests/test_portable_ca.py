"""Offline Launcher checks. Never change the developer's real CA file or contact a server."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import portable_preflight as preflight
from tools.create_portable_archive import is_excluded

ROOT = Path(__file__).resolve().parents[1]


class PortableCaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "測試 OCV (1)"
        self.target = self.root / preflight.CA_TARGET
        self.target.parent.mkdir(parents=True)
        for name in ("__init__.py", "core.py"):
            (self.target.parent / name).touch()
        (self.root / "runtime/python/python.exe").touch()
        self.source = self.root / preflight.CA_BACKUP
        self.source.parent.mkdir(parents=True)
        for rel in (preflight.CA_BACKUP, preflight.CA_LICENSE):
            shutil.copyfile(ROOT / rel, self.root / rel)

    def run_preflight(self, *args):
        script = self.root / "tools/portable_preflight.py"
        script.parent.mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "tools/portable_preflight.py", script)
        for folder, names in (
            ("tools/whisper_models/faster-whisper-base", ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt")),
            ("runtime/hyperframes/.cache/hyperframes/chrome", ("chrome-headless-shell.exe",)),
        ):
            directory = self.root / folder
            directory.mkdir(parents=True, exist_ok=True)
            for name in names:
                (directory / name).touch()
        env = {k: v for k, v in os.environ.items() if k not in preflight.PORTABLE_ENV_KEYS}
        return subprocess.run([sys.executable, str(script), *args], cwd=self.root, env=env,
                              text=True, encoding="utf-8", capture_output=True, timeout=15)

    def test_startup_repairs_once_before_backend(self):
        batch = (ROOT / "start_windows.bat").read_text(encoding="utf-8")
        self.assertLess(batch.index('portable_preflight.py" --startup'), batch.index("-m uvicorn"))
        first = self.run_preflight("--startup")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("已离线修复", first.stdout)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        self.assertTrue(preflight._valid_ca(self.target))
        installed = self.target.stat().st_mtime_ns
        second = self.run_preflight("--startup")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn("修复", second.stdout)
        self.assertEqual(self.target.stat().st_mtime_ns, installed)
        self.assertFalse((self.root / "Archives").exists())

    def test_manual_check_repairs_corruption_and_keeps_original(self):
        self.target.write_bytes(b"broken")
        result = self.run_preflight()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.target.read_bytes(), self.source.read_bytes())
        backups = list((self.root / "Archives/tls_repair").glob("*/cacert.pem"))
        self.assertEqual([p.read_bytes() for p in backups], [b"broken"])

    def test_valid_custom_bundle_and_settings_are_untouched(self):
        custom = self.source.read_bytes() + b"\n# custom\n"
        self.target.write_bytes(custom)
        self.source.unlink()
        config = self.root / ".env"
        config.write_bytes(b"REQUESTS_CA_BUNDLE=private-path\n")
        result = self.run_preflight("--startup")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.target.read_bytes(), custom)
        self.assertEqual(config.read_bytes(), b"REQUESTS_CA_BUNDLE=private-path\n")
        self.assertNotIn("private-path", result.stdout + result.stderr)

    def test_changed_backup_is_rejected_without_blocking_local_work(self):
        self.source.write_bytes(self.source.read_bytes() + b"\n")
        for args, code in ((("--startup",), 0), ((), 1)):
            result = self.run_preflight(*args)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertIn("备用证书校验失败", result.stderr)
            self.assertFalse(self.target.exists())
        with self.assertRaises(ValueError):
            preflight.validate_ca_payload(self.root)

    def test_missing_component_is_not_silently_recreated(self):
        (self.target.parent / "core.py").unlink()
        self.assertIn("组件不完整", preflight.check_portable_ca(self.root))
        self.assertFalse(self.target.exists())

    def test_locked_target_stays_intact(self):
        self.target.write_bytes(b"damaged")
        with patch.object(preflight.os, "replace", side_effect=PermissionError):
            self.assertIn("权限", preflight.check_portable_ca(self.root))
        self.assertEqual(self.target.read_bytes(), b"damaged")
        self.assertFalse(list(self.target.parent.glob(".ocv-ca-*")))

    def test_windows_junction_cannot_redirect_repair(self):
        import stat
        from types import SimpleNamespace
        original = Path.lstat

        def lstat(path):
            if path == self.target.parent:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(path)

        with patch.object(Path, "lstat", lstat):
            self.assertIn("链接", preflight.check_portable_ca(self.root))
        self.assertFalse(self.target.exists())

    def test_all_editions_keep_the_fallback(self):
        preflight.validate_ca_payload(self.root)
        for rel in (preflight.CA_BACKUP, preflight.CA_LICENSE):
            self.assertFalse(is_excluded(Path(rel)))
            self.assertFalse(is_excluded(Path(rel), without_local_tts=True, without_models=True))
        (self.root / preflight.CA_LICENSE).unlink()
        with self.assertRaises(FileNotFoundError):
            preflight.validate_ca_payload(self.root)
