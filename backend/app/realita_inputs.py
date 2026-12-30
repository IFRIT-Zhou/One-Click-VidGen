"""User-scoped local inputs for the digital human studio, independent of job output."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import FileResponse

from . import editor, realita_media

INPUT_DIR = editor.WORKSPACE_DIR / 'input' / 'realita'
_FOLDERS = {'image': 'images', 'audio': 'audio'}
_ID = re.compile(r'[a-f0-9]{10}_\.ri\.[a-f0-9]{54}\.[a-z0-9]{2,5}')
_LEGACY = re.compile(r'[a-f0-9]{10}_[a-zA-Z0-9_.-]{1,80}\.[a-z0-9]{2,5}')
_LOCK = threading.Lock()
_CHUNK = 1024 * 1024


def _directory(root: Path, *, create=False) -> Path:
    # Check each existing component before creating its child. resolve() alone
    # would treat a junction to another user's folder as an acceptable root.
    for path in (*reversed(root.parents), root):
        try:
            info = path.lstat()
        except FileNotFoundError:
            if not create:
                raise
            path.mkdir(exist_ok=True)
            info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError('Invalid input directory')
    return root


def _regular(path: Path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('Invalid input file')
    return info


def _limit(kind: str) -> int:
    maximum = editor.editor_upload_limit(kind)
    return min(maximum, realita_media.C_AUDIO_MIB * _CHUNK) if kind == 'audio' else maximum


def _asset(user: int, path: Path, kind: str) -> dict:
    info = _regular(path)
    if not 0 < info.st_size <= _limit(kind):
        raise OSError('Invalid input size')
    # Never accept client-supplied filenames as library paths. The opaque ID
    # also changes when a manually supplied file is replaced in Explorer.
    identity = f'{user}:{kind}:{path.name}:{info.st_size}:{info.st_mtime_ns}'
    digest = hashlib.sha256(identity.encode('utf-8')).hexdigest()
    key = digest[:10] + '_.ri.' + digest[10:] + path.suffix.lower()
    return dict(id=key, name=path.name, kind=kind, size=info.st_size,
                url='/api/realita/inputs/' + key)


def _entries(user: int, kind: str, root: Path):
    for path in root.iterdir():
        if path.name.startswith('.') or editor.media_kind(path) != kind:
            continue
        try:
            yield path, _asset(user, path, kind)
        except (OSError, UnicodeError):
            continue  # A stale, invalid or unsafe file must not hide the rest.


def resolve(user: int, key: str, kind: str) -> Path:
    """Only legacy callers may refer to an existing editor upload by its exact ID."""
    try:
        if kind in _FOLDERS and _LEGACY.fullmatch(key) and editor.media_kind(Path(key)) == kind:
            if _ID.fullmatch(key):
                root = _directory(INPUT_DIR / str(user) / _FOLDERS[kind])
                for path, asset in _entries(user, kind, root):
                    if asset['id'] == key:
                        return path
            else:
                path = _directory(editor.user_upload_dir(user, create=False)) / key
                _regular(path)
                return path
    except OSError:
        pass
    raise HTTPException(422, '请从本机素材库选择有效的图片与音频。')


def remember(user: int, image_id: str, audio_id: str) -> None:
    """Called only after successful preflight. Never persist rights or GPU consent."""
    if not (_ID.fullmatch(image_id) and _ID.fullmatch(audio_id)):
        return
    try:
        home = _directory(INPUT_DIR / str(user))
        with tempfile.TemporaryDirectory(dir=home) as folder:
            path = Path(folder) / 'last.json'
            path.write_text(json.dumps(dict(image_id=image_id, audio_id=audio_id)), encoding='utf-8')
            os.replace(path, home / 'last.json')
    except OSError:
        pass  # Saving the last selection is optional.


def _last(home: Path, assets: list[dict]):
    path = home / 'last.json'
    try:
        if _regular(path).st_size <= 512:
            pair = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(pair, dict) and set(pair) == {'image_id', 'audio_id'}:
                known = {item['id']: item['kind'] for item in assets}
                if all(known.get(pair[k + '_id']) == k for k in _FOLDERS):
                    return pair
    except (OSError, ValueError, TypeError):
        pass
    return None


def _same_content(path: Path, source) -> bool:
    source.seek(0)
    with path.open('rb') as existing:
        while data := existing.read(_CHUNK):
            if source.read(len(data)) != data:
                return False
        return not source.read(1)


def _save(user: int, file: UploadFile) -> dict:
    original = (file.filename or '').replace('\\', '/').rsplit('/', 1)[-1]
    name = Path(re.sub(r'[\x00-\x1F<>:"|?*]', '_', original))
    kind = editor.media_kind(name)
    if kind not in _FOLDERS:
        raise HTTPException(422, '数字人素材仅支持角色图片和原声音频。')
    maximum = _limit(kind)
    source = file.file
    size = source.seek(0, os.SEEK_END)
    if not size or size > maximum:
        raise HTTPException(422, f'素材不能为空或超过 {maximum / _CHUNK:g} MiB。')
    root = _directory(INPUT_DIR / str(user) / _FOLDERS[kind], create=True)
    # Compare equal-sized candidates in bounded chunks, including manual files.
    # Re-uploading identical bytes never creates a second permanent copy.
    for path, asset in _entries(user, kind, root):
        if asset['size'] == size and _same_content(path, source):
            return dict(asset=asset, reused=True)
    stem = name.stem[:80].strip('. ') or 'asset'
    if name.is_reserved():
        stem = '_' + stem
    path = root / (stem + name.suffix.lower())
    if os.path.lexists(path):
        path = root / f'{stem}-{uuid.uuid4().hex[:10]}{name.suffix.lower()}'
    source.seek(0)
    with path.open('xb') as out:
        try:
            shutil.copyfileobj(source, out, length=_CHUNK)
            out.flush()
        except OSError:
            out.close()
            path.unlink(missing_ok=True)
            raise
    return dict(asset=_asset(user, path, kind), reused=False)


def make_router(current_user) -> APIRouter:
    router = APIRouter()

    @router.get('/inputs')
    def library(user: int = Depends(current_user)):
        home = INPUT_DIR / str(user)
        assets = []
        try:
            with _LOCK:
                for kind, subdir in _FOLDERS.items():
                    root = _directory(home / subdir, create=True)
                    assets.extend(item for _, item in _entries(user, kind, root))
        except OSError:
            raise HTTPException(422, '无法读取数字人素材目录，请检查目录权限。') from None
        assets.sort(key=lambda item: (item['kind'], item['name'].casefold()))
        return dict(assets=assets, last=_last(home, assets), directory=f'workspace/input/realita/{user}')

    @router.post('/inputs')
    def upload(file: UploadFile, user: int = Depends(current_user)):
        try:
            with _LOCK:
                return _save(user, file)
        except OSError:
            raise HTTPException(422, '无法存入数字人素材库，请检查目录权限和磁盘空间。') from None

    @router.get('/inputs/{key}')
    def preview(key: str, user: int = Depends(current_user)):
        if not _ID.fullmatch(key):
            raise HTTPException(404, '未找到该数字人素材。')
        try:
            path = resolve(user, key, editor.media_kind(Path(key)))
        except HTTPException:
            raise HTTPException(404, '未找到该数字人素材。') from None
        return FileResponse(path, headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
                                           'Content-Security-Policy': 'sandbox'})

    return router
