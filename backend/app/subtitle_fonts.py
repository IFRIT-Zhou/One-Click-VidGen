"""Per-user subtitle fonts. Each fontsdir contains just the chosen face for libass."""
from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import struct
import tempfile
import threading
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from .auth import require_user
from .config import PROJECT_ROOT

router = APIRouter(prefix='/api/subtitle-fonts')
FONT_DIR = PROJECT_ROOT / 'workspace' / '.subtitle-fonts'
_PREFIX = 'OCVFont-'
_MAX_BYTES = 32 * 1024 * 1024
_SIGNATURES = {b'\x00\x01\x00\x00': '.ttf', b'true': '.ttf', b'OTTO': '.otf'}
_LOCK = threading.Lock()


def is_imported(font: str) -> bool:
    return isinstance(font, str) and bool(re.fullmatch(r'OCVFont-[0-9a-f]{64}', font))


def _check_dir(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError('Unsafe font directory')
    return path


def _home(user_id: int, *, create: bool = False) -> Path:
    # Check each component before creating its child, including Windows junctions.
    _check_dir(FONT_DIR.parent, create=create)
    _check_dir(FONT_DIR, create=create)
    return _check_dir(FONT_DIR / str(int(user_id)), create=create)


def _family_names(table: memoryview) -> tuple[str, str]:
    """libass matches the legacy family (name ID 1), not always FreeType's ID 16."""
    if len(table) < 6:
        return '', ''
    version, count, base = struct.unpack_from('>3H', table)
    if version not in (0, 1) or not 6 + 12 * count <= base <= len(table):
        raise ValueError('字体名称表损坏，请检查后重新导入。')
    family = chinese = ''
    best = 4
    for pos in range(6, 6 + 12 * count, 12):
        platform, encoding, language, name_id, size, offset = struct.unpack_from('>6H', table, pos)
        if name_id != 1 or not (platform == 0 or platform == 3 and encoding in (0, 1, 10)):
            continue
        start = base + offset
        if size > 400 or start + size > len(table):
            continue
        try:
            name = bytes(table[start:start + size]).decode('utf-16-be').strip()
        except UnicodeDecodeError:
            continue
        if not name or not name.isprintable():
            continue
        rank = 3  # Unicode only; prefer Windows English, then other Windows names.
        if platform == 3:
            primary = language & 0x3ff
            rank = 0 if language == 0x0409 else 1 if primary == 9 else 2
            if primary == 4 and (language == 0x0804 or not chinese):
                chinese = name
        if rank < best:
            family, best = name, rank
    return family, chinese


def _inspect(data: bytes) -> tuple[str, str, str]:
    suffix = _SIGNATURES.get(data[:4])
    if not suffix:
        raise ValueError('仅支持单字体 TTF 或 OTF 文件，不支持字体合集或网页字体。')
    # FreeType may ignore truncated optional tables that fail in browser previews.
    count = int.from_bytes(data[4:6], 'big')
    end = 12 + count * 16
    if not count or end > len(data):
        raise ValueError('字体文件不完整，请检查后重新导入。')
    names = None
    for pos in range(12, end, 16):
        tag, offset, length = struct.unpack_from('>4s4xII', data, pos)
        if offset + length > len(data):
            raise ValueError('字体文件不完整，请检查后重新导入。')
        if tag == b'name':
            if names is not None:
                raise ValueError('字体文件包含重复的名称表。')
            names = memoryview(data)[offset:offset + length]
    legacy, chinese = _family_names(names) if names is not None else ('', '')
    try:
        from PIL import ImageFont

        face = ImageFont.truetype(io.BytesIO(data), size=24)
        family, style = face.getname()
        face.getbbox('字幕Aa0')
    except ImportError:
        raise ValueError('当前环境缺少 Pillow 字体读取组件，请检查安装。') from None
    except (OSError, ValueError, TypeError, OverflowError):
        raise ValueError('无法读取字体，请选择有效的 TTF 或 OTF 文件。') from None
    # This name, unlike the opaque browser ID, goes into ASS and FFmpeg filters.
    family = legacy or family
    if not family or not family.strip() or not re.fullmatch(r'[\w .()（）·-]{1,100}', family):
        raise ValueError('字体内部名称为空或包含字幕渲染不支持的字符。')
    label = chinese or family
    if (style and style.isprintable() and style.casefold() not in ('regular', 'normal')
            and not label.casefold().endswith(style.casefold())):
        label += ' ' + style[:64]
    return suffix, family, label


def _single_file(directory: Path) -> tuple[Path, os.stat_result]:
    entries = list(directory.iterdir())
    if len(entries) != 1 or entries[0].name not in ('font.ttf', 'font.otf'):
        raise OSError('Unexpected fontsdir contents')
    path = entries[0]
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink > 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError('Unsafe font file')
    return path, info


@lru_cache(maxsize=256)
def _metadata(path: Path, size: int, mtime: int, ctime: int, inode: int) -> tuple[str, str]:
    # Cache names, never file bytes or FreeType handles. Restat before each lookup.
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != path.parent.name:
        raise ValueError('已导入的字幕字体文件发生变化，请重新导入。')
    suffix, family, label = _inspect(data)
    if path.suffix != suffix:
        raise ValueError('已导入的字幕字体格式不匹配。')
    return family, label


def _lookup(user_id: int, font: str) -> tuple[Path, dict]:
    if not is_imported(font):
        raise ValueError('无效的导入字体编号。')
    try:
        directory = _check_dir(_home(user_id) / font[len(_PREFIX):])
        path, info = _single_file(directory)
        if not 0 < info.st_size <= _MAX_BYTES:
            raise OSError('Invalid font size')
        family, label = _metadata(path, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
        return path, dict(font=font, family=family, label=label)
    except OSError:
        raise ValueError('找不到该用户导入的字幕字体，或文件不可用，请重新导入。') from None


def resolve(user_id: int, font: str) -> Path:
    return _lookup(user_id, font)[0]


def describe(user_id: int, font: str) -> dict:
    return _lookup(user_id, font)[1]


def list_fonts(user_id: int) -> list[dict]:
    try:
        entries = list(_home(user_id).iterdir())
    except OSError:
        return []
    result = []
    for entry in entries:
        try:
            result.append(describe(user_id, _PREFIX + entry.name))
        except ValueError:
            continue  # A stale or unsafe entry must not hide the remaining fonts.
    return sorted(result, key=lambda item: (item['label'].casefold(), item['font']))


@router.post('')
def upload_font(request: Request, file: UploadFile) -> dict:
    user_id = int(require_user(request)['id'])
    if Path(file.filename or '').suffix.lower() not in ('.ttf', '.otf'):
        raise HTTPException(422, '请上传 .ttf 或 .otf 字体文件。')
    try:
        data = file.file.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise HTTPException(413, '单个字幕字体不能超过 32 MiB。')
        suffix, family, label = _inspect(data)
        digest = hashlib.sha256(data).hexdigest()
        font = _PREFIX + digest
        with _LOCK:
            home = _home(user_id, create=True)
            target = _check_dir(home / digest, create=True)
            if any(target.iterdir()):
                path, info = _single_file(target)
                if path.suffix != suffix:
                    raise ValueError('字体目录异常，请检查该字体文件。')
                if info.st_size == len(data) and path.read_bytes() == data:
                    return dict(font=font, family=family, label=label, duplicate=True)
            # Also repairs a missing or truncated file on explicit re-import.
            with tempfile.TemporaryDirectory(dir=home) as stage:
                source = Path(stage) / ('font' + suffix)
                source.write_bytes(data)
                source.replace(target / source.name)
        return dict(font=font, family=family, label=label, duplicate=False)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except OSError:
        raise HTTPException(422, '无法保存字幕字体，请检查目录权限和磁盘空间。') from None


@router.get('/{font}/file')
def font_file(request: Request, font: str) -> FileResponse:
    user_id = int(require_user(request)['id'])
    try:
        path = resolve(user_id, font)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    return FileResponse(path, media_type='font/' + path.suffix[1:],
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})


@router.delete('/{font}')
def delete_font(request: Request, font: str) -> dict:
    user_id = int(require_user(request)['id'])
    try:
        with _LOCK:
            path = resolve(user_id, font)
            path.unlink()
            path.parent.rmdir()
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    except OSError:
        raise HTTPException(409, '无法删除字幕字体，请确认字体未被占用并检查目录权限。') from None
    return {'ok': True}
