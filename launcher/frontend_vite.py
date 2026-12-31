"""Offline, single-package migration for portable installations with older Vite 6."""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import socket
import sys
import tarfile
import tempfile
import uuid


PATCH = '6.4.6'
MIN_VERSION = tuple(map(int, PATCH.split('.')))


def version(directory: Path) -> tuple[int, int, int]:
    info = json.loads((directory / 'package.json').read_text(encoding='utf-8'))
    value = info.get('version', '')
    if (info.get('name') != 'vite' or not re.fullmatch(r'6[.]\d+[.]\d+', value)
            or not (directory / 'bin/vite.js').is_file()
            or not (directory / 'dist/node/index.js').is_file()):
        raise ValueError('Expected the bundled Vite 6 installation')
    return tuple(map(int, value.split('.')))


def unpack(frontend: Path, target: Path) -> None:
    lock = json.loads((frontend / 'package-lock.json').read_text(encoding='utf-8'))
    entry = lock['packages']['node_modules/vite']
    source = frontend.parent / 'launcher' / 'patches' / f'vite-{PATCH}.tgz'
    data = source.read_bytes()
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode('ascii')
    if entry['version'] != PATCH or entry['integrity'] != 'sha512-' + digest:
        raise ValueError('Vite offline package does not match frontend/package-lock.json')
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        for member in archive:
            parts = member.name.split('/')
            if (not member.isfile() or parts[0] != 'package' or len(parts) < 2
                    or any(not p or p.endswith(('.', ' ')) or ':' in p or '\\' in p for p in parts)):
                raise ValueError('Invalid file in Vite offline package')
            output = target.joinpath(*parts[1:])
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as src, output.open('xb') as dst:
                shutil.copyfileobj(src, dst)
    if version(target) != MIN_VERSION:
        raise ValueError('Unexpected Vite package version')


def ensure_vite(root: Path, *, check_only: bool = False) -> None:
    root = root.resolve(strict=True)
    frontend = root / 'frontend'
    installed = frontend / 'node_modules' / 'vite'
    if installed.resolve(strict=True) != installed:
        raise ValueError('Cannot replace a linked Vite installation')
    current = version(installed)
    if current >= MIN_VERSION:
        return
    if check_only:
        raise ValueError('Stop the old frontend and update Vite before starting OCV')
    # Preserve the protected node_modules tree and all other packages. Stage on
    # the same volume and keep the old directory until the new one is in place.
    backup_dir = root / 'runtime' / 'temp'
    if backup_dir.resolve() != backup_dir:
        raise ValueError('Cannot use a linked backup directory')
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / ('vite-before-update-' + uuid.uuid4().hex)
    with tempfile.TemporaryDirectory(dir=installed.parent, prefix='.ocv-vite-') as stage:
        ready = Path(stage) / 'vite'
        unpack(frontend, ready)
        installed.rename(backup)
        try:
            ready.rename(installed)
        except OSError:
            backup.rename(installed)
            raise
    print(f'[OK] Vite {PATCH} installed offline. Backup: {backup.name}')


if __name__ == '__main__':
    try:
        root = Path(__file__).resolve().parents[1]
        if version(root / 'frontend/node_modules/vite') < MIN_VERSION:
            with socket.socket() as probe:
                probe.settimeout(1)
                running = probe.connect_ex(('127.0.0.1', 5173)) == 0
            ensure_vite(root, check_only=running)
    except (OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        print(f'[ERROR] Vite security update: {error}', file=sys.stderr)
        print('请关闭旧的 OCV 前端再启动。如仍失败，请检查整合包或按 README 重装前端依赖。', file=sys.stderr)
        sys.exit(1)
