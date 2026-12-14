"""Opt-in Tela migration. Only use pinned files; never modify an old installation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
from urllib.parse import urlsplit

from . import local_tela as tela, tela_delta as delta

SOURCES = json.loads(Path(__file__).with_name('tela_sources.json').read_text('utf-8'))
MODELS = json.loads(Path(__file__).with_name('model_sources.json').read_text('utf-8'))
ENGINE = 'runtime/tela/'
WEIGHTS = 'models/tela/'


def catalog():
    files = {WEIGHTS + name: (size, MODELS[Path(name).name]['sha256'])
             for name, size in tela.WEIGHTS.items()}
    files.update({ENGINE + name: tuple(entry) for name, entry in SOURCES['runtime'].items()})
    return files


def check(path, entry):
    if not path.is_file() or path.stat().st_size != entry[0] or delta.digest(path) != entry[1]:
        raise ValueError(f'{path.name} 大小或 SHA-256 不匹配，未覆盖原文件。')


def safe_target(root, name):
    result = root / name
    if not result.resolve().is_relative_to(root.resolve()) or result.is_symlink():
        raise ValueError('目标不在安装目录内：' + name)
    return result


def download(url, partial, entry, notify):
    """Resume only a verified byte range. Never execute or publish a partial file."""
    import requests
    if urlsplit(url).scheme != 'https' or not urlsplit(url).hostname:
        raise ValueError('组件源必须使用 HTTPS')
    size, sha = entry
    pos = partial.stat().st_size if partial.exists() else 0
    if pos > size:
        raise ValueError('下载缓存异常，请移走 ' + partial.name)
    if pos < size:
        headers = {'Accept-Encoding': 'identity'}
        if pos:
            headers['Range'] = f'bytes={pos}-'
        with requests.get(url, headers=headers, stream=True, timeout=(15, 60)) as r:
            if urlsplit(r.url).scheme != 'https' or r.headers.get('Content-Encoding', 'identity') != 'identity':
                raise ValueError('下载通道或编码异常')
            if r.status_code == 206:
                if r.headers.get('Content-Range') != f'bytes {pos}-{size-1}/{size}':
                    raise ValueError('下载续传范围不匹配')
            elif r.status_code == 200:
                pos = 0
            else:
                raise ValueError(f'组件下载失败 HTTP {r.status_code}，可稍后继续')
            with partial.open('ab' if pos else 'wb') as dst:
                for chunk in r.iter_content(1024 * 1024):
                    pos += len(chunk)
                    if pos > size:
                        raise ValueError('组件大小异常')
                    dst.write(chunk)
                    notify(pos, size)
    if pos != size:
        raise ValueError('组件尚未下载完整，可稍后继续')
    if delta.digest(partial) != sha:
        partial.unlink()
        raise ValueError('下载文件校验失败，请重新下载')


def install_new(src, dest):
    # Atomic, no-clobber. Windows rename refuses an existing destination.
    if os.name == 'nt':
        src.rename(dest)
    else:
        os.link(src, dest)
        src.unlink()


class Migration:
    def __init__(self, root, old_roots, source=None, url=None, *, full=False):
        self.root = root.resolve()
        self.old_roots = list(old_roots)
        self.source = source or self.root / 'optional_packages/tela'
        self.url = (url if url is not None else os.getenv('OCV_TELA_BASE_URL') or SOURCES['base_url']).rstrip('/')
        self.full = full

    def find(self, relative, size):
        for root in self.old_roots:
            p = root / relative
            if p.is_file() and p.stat().st_size == size:
                return p
        return None

    def actions(self):
        for name, entry in catalog().items():
            dest = safe_target(self.root, name)
            old = None
            transfer, incoming = name, entry
            if dest.exists():
                kind = 'installed' if dest.is_file() and dest.stat().st_size == entry[0] else 'conflict'
            else:
                if name.startswith(WEIGHTS) and not self.full:
                    old = self.find(name[len(WEIGHTS):], entry[0])
                if old:
                    kind = 'reuse'
                else:
                    if name == WEIGHTS + tela.CHECKPOINT and not self.full and not (self.source / name).is_file():
                        old = self.find(delta.OLD, delta.OLD_SIZE)
                        if old:
                            transfer, incoming = delta.PATCH, SOURCES['delta']
                    package = self.source / transfer
                    if package.is_file() and package.stat().st_size == incoming[0]:
                        kind = 'offline'
                    elif self.url:
                        kind = 'download'
                    else:
                        kind = 'missing'
            yield dict(name=name, kind=kind, file=transfer, old=old, entry=entry, incoming=incoming)

    def plan(self):
        rows = list(self.actions())
        missing = [a['file'] for a in rows if a['kind'] in ('missing', 'conflict')]
        return dict(missing=missing, source=str(self.source), full=self.full,
                    conflicts=[a['name'] for a in rows if a['kind'] == 'conflict'],
                    reuse=sum(a['kind'] == 'reuse' for a in rows),
                    delta=any(a['file'] == delta.PATCH for a in rows),
                    download=sum(a['incoming'][0] for a in rows if a['kind'] == 'download'),
                    need=sum(a['incoming'][0] for a in rows if a['kind'] == 'missing'),
                    space=sum(a['entry'][0] for a in rows if a['kind'] != 'installed'),
                    host=urlsplit(self.url).hostname or '',
                    free=shutil.disk_usage(self.root).free,
                    complete=all(a['kind'] == 'installed' for a in rows))

    def run(self, notify=print, *, confirmed=None):
        rows = list(self.actions())
        if confirmed is not None and confirmed != sum(a['incoming'][0] for a in rows if a['kind'] == 'download'):
            raise ValueError('下载量已变化，请重新确认')
        if any(a['kind'] in ('missing', 'conflict') for a in rows):
            raise ValueError('安装条件已变化，请重新检查缺项或移走大小不符的目标文件。')
        # Models before executables. The launcher never needs a new Python environment.
        for action in rows:
            name, kind, entry = action['name'], action['kind'], action['entry']
            dest = safe_target(self.root, name)
            notify('核对 ' + name)
            if kind == 'installed':
                check(dest, entry)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            old = action['old']
            if kind == 'reuse':
                check(old, entry)
                try:
                    os.link(old.resolve(), dest)
                    continue
                except FileExistsError:
                    raise
                except OSError:
                    notify('无法硬链接，改为校验后复制 ' + name)
            extra = action['incoming'][0] if kind == 'download' and action['file'] == delta.PATCH else 0
            if shutil.disk_usage(dest.parent).free < entry[0] + extra:
                raise ValueError(f'磁盘空间不足，{dest.name} 需要 {(entry[0]+extra)/2**30:.2f} GiB 可用空间')
            package = old if kind == 'reuse' else self.source / action['file']
            if kind == 'download':
                package = safe_target(self.root, name + '.part-' + action['incoming'][1][:16])
                if package.exists() and (not package.is_file() or package.stat().st_nlink != 1):
                    raise ValueError('下载临时文件不可用')
                download(self.url + '/' + action['file'], package, action['incoming'],
                         lambda pos, total: notify(f'下载 {dest.name} {pos/total:.1%}'))
                if action['file'] != delta.PATCH:
                    install_new(package, dest)
                    continue
            with tempfile.TemporaryDirectory(dir=dest.parent, prefix='.ocv-tela-') as work:
                staged = Path(work) / 'staged'
                if action['file'] == delta.PATCH:
                    check(package, action['incoming'])
                    notify('校验原 aiwood 主模型')
                    check(old, (delta.OLD_SIZE, delta.OLD_HASH))
                    notify('从旧模型重建 ' + dest.name)
                    delta.reconstruct(old, package, staged, *entry)
                else:
                    shutil.copyfile(package, staged)
                    check(staged, entry)
                install_new(staged, dest)
            if kind == 'download':
                package.unlink()
        notify('安装和校验已完成，原模型保留。')


_lock = threading.Lock()
_state = dict(running=False, message='', error='')


def state():
    with _lock:
        return dict(_state)


def start(migration, confirmed):
    def update(message):
        with _lock:
            _state['message'] = message

    def worker():
        try:
            migration.run(update, confirmed=confirmed)
        except Exception as exc:
            with _lock:
                _state['error'] = str(exc) if isinstance(exc, (OSError, ValueError)) and not hasattr(exc, 'request') else '安装中断，可重新检查后继续。'
                _state['message'] = '安装未完成，已校验的文件会保留。'
        finally:
            with _lock:
                _state['running'] = False

    with _lock:
        if _state['running']:
            raise ValueError('已有迁移任务正在运行')
        plan = migration.plan()
        if plan['missing'] or plan['download'] != confirmed:
            raise ValueError('下载量或文件状态变化，请重新检查后确认。')
        _state.update(running=True, message='正在检查组件', error='')
        threading.Thread(target=worker, daemon=True).start()
        return dict(_state)
