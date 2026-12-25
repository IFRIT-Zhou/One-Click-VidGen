"""Explicit, local-only installation of the optional Drama 3 voice engine."""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
import threading
import zipfile
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool

from . import drama3_local as local
from .auth import local_auth_enabled, require_user
from .local_access import loopback
from .tela_migration import check, download, install_new

MODEL_NAME = 'drama-3-backbone-8bit-experts-Q3_K_S.gguf'
MODEL_URL = 'https://huggingface.co/Jmica/Drama-3-GGUF/resolve/main/' + MODEL_NAME
MODEL = (20325204480, 'c3f86b7e831e05769f21561950d6604d48edda684aa123b7ca763314fc5a6223')
ENGINE_URL = ('https://github.com/0xShug0/audio.cpp/releases/download/v0.9.6/'
              'audio-v0.9.6-bin-windows-x64-cuda12.4.zip')
ENGINE = (471249296, 'ff7783e29b02e9006fa4304b9cdeffa030cd5a184998090f769f0a1d221b2698')
TOTAL = MODEL[0] + ENGINE[0]
REQUIRED = ('audiocpp_cli.exe', 'ggml-cuda.dll', 'model_specs/fish_drama3.json', 'LICENSE')
CUDA_LIBS = ('cudart64_12.dll', 'cublas64_12.dll', 'cublasLt64_12.dll', 'cufft64_11.dll')
_LOCK = threading.RLock()
_status = {'state': 'not_installed', 'downloaded_bytes': 0, 'estimated_total_bytes': TOTAL,
           'message': '组件未安装，不影响使用其他配音。'}


def _extract(archive: Path, dest: Path):
    # Never merge a downloaded directory into a user's installation.
    with zipfile.ZipFile(archive) as pack:
        if sum(i.file_size for i in pack.infolist()) > 2 * 1024**3:
            raise ValueError('引擎解压体积异常。')
        for item in pack.infolist():
            name = item.filename
            relative = PurePosixPath(name)
            if (not relative.parts or relative.is_absolute() or '\\' in name or ':' in name
                    or any(p in ('.', '..') or p.endswith(('.', ' ')) for p in relative.parts)
                    or stat.S_ISLNK(item.external_attr >> 16)):
                raise ValueError('引擎压缩包内有不安全的路径。')
            path = dest.joinpath(*relative.parts)
            if item.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with pack.open(item) as src, path.open('xb') as dst:
                shutil.copyfileobj(src, dst, 1024**2)
    if not all((dest / name).is_file() and (dest / name).stat().st_size for name in REQUIRED):
        raise ValueError('引擎压缩包缺少必要文件。')


def _paths(home: Path):
    engine = home / 'engine'
    model = home / 'models' / MODEL_NAME
    cache = home / '.ocv-download'
    arc, weights = cache / 'audio-0.9.6.zip.part', cache / (MODEL_NAME + '.part')
    for p in (home.parent, home, engine, model.parent, model, cache, arc, weights, home / 'generation.lock'):
        if p.resolve() != p or p.is_symlink():
            raise ValueError('安装路径含链接或重定向，未修改。')
        if p.exists() and getattr(p.stat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('安装路径含重解析点，未修改。')
        if p.is_file() and p.stat().st_nlink != 1:
            raise ValueError('安装路径含硬链接，未修改。')
    if engine.exists():
        raise ValueError('已存在独立引擎目录，未覆盖。请先按 docs/DRAMA3_LOCAL.md 核对缺失文件。')
    if model.exists() and (not model.is_file() or model.stat().st_size != MODEL[0]):
        raise ValueError('同名模型大小不符，请先备份并移走，安装器不会覆盖。')
    return engine, model, arc, weights


def _size(path):
    return path.stat().st_size if path.is_file() else 0


def _portable_cuda(runtime, dest):
    # LoadLibraryEx can ignore PATH. Keep dependencies beside the optional CLI,
    # not in the system path or any other engine. Source installs use system CUDA.
    lib = runtime / 'python/Lib/site-packages/torch/lib'
    if not lib.is_dir():
        return
    for name in CUDA_LIBS:
        source = lib / name
        if not source.is_file() or source.resolve() != source:
            raise ValueError('便携环境的 CUDA 12 库不完整：' + name)
        with source.open('rb') as src, (dest / name).open('xb') as dst:
            shutil.copyfileobj(src, dst, 1024**2)


def _install(home: Path, notify):
    engine, model, arc, weights = _paths(home)
    arc.parent.mkdir(parents=True, exist_ok=True)
    model.parent.mkdir(parents=True, exist_ok=True)
    cached = _size(arc) + (_size(model) or _size(weights))
    if shutil.disk_usage(home).free < TOTAL - cached + 3 * 1024**3:
        raise ValueError('安装盘空间不足。首次安装建议至少预留 24 GiB。')
    reuse = model.exists()
    notify(message='正在下载并校验 audio.cpp 引擎…')
    download(ENGINE_URL, arc, ENGINE, lambda n, _: notify(downloaded_bytes=n))
    if not reuse:
        notify(message='正在下载 Drama 3 模型；下载后将校验 SHA-256…')
        download(MODEL_URL, weights, MODEL,
                 lambda n, _: notify(downloaded_bytes=ENGINE[0] + n))
    notify(message='正在安装已校验的本地组件…', downloaded_bytes=TOTAL)
    with tempfile.TemporaryDirectory(dir=home, prefix='.unpack-') as staging:
        unpacked = Path(staging) / 'engine'
        unpacked.mkdir()
        _extract(arc, unpacked)
        _portable_cuda(home.parent, unpacked)
        _paths(home)
        if not reuse:
            install_new(weights, model)
        else:
            notify(message='正在核验已有模型…')
            check(model, MODEL)
        unpacked.rename(engine)
    arc.unlink(missing_ok=True)


def _update(**kwargs):
    with _LOCK:
        _status.update(kwargs)


def _worker(home):
    try:
        with local.generation_lock():
            _install(home, _update)
        _update(state='ready', message='Drama 3 已安装。')
    except (ValueError, RuntimeError) as exc:
        _update(state='failed', message=str(exc))
    except Exception:
        _update(state='failed', message='安装中断。请检查网络、磁盘空间和写入权限后继续下载。')


def component_status():
    with _LOCK:
        result = dict(_status)
    if result['state'] != 'installing':
        try:
            if local.ready():
                result.update(state='ready', message='Drama 3 已安装。', downloaded_bytes=TOTAL)
            elif os.name != 'nt' or os.getenv('OCV_DRAMA3_HOME'):
                result.update(state='blocked', message='仅支持 Windows 默认安装目录。自定义目录请按安装说明手动部署。')
            else:
                _, model, arc, weights = _paths(local.ROOT / 'runtime/drama3-eval')
                cached = _size(arc) + (_size(model) or _size(weights))
                result['downloaded_bytes'] = cached
                if result['state'] != 'failed':
                    result.update(state='partial' if cached else 'not_installed',
                                  message='上次下载尚未完成，可继续安装。' if cached else '尚未安装 Drama 3。')
        except (ValueError, OSError, RuntimeError) as exc:
            result.update(state='blocked', message=str(exc) if isinstance(exc, ValueError) else '无法检查安装目录。')
    return dict(result, ready=result['state'] == 'ready', installing=result['state'] == 'installing')


def start_install():
    with _LOCK:
        current = component_status()
        if current['state'] in ('ready', 'blocked', 'installing'):
            return current
        _update(state='installing', message='正在检查可用空间…', downloaded_bytes=current['downloaded_bytes'])
        try:
            threading.Thread(target=_worker, args=(local.ROOT / 'runtime/drama3-eval',),
                             name='drama3-install', daemon=True).start()
        except RuntimeError:
            _update(state='failed', message='安装任务启动失败，请稍后再试。')
        return component_status()


router = APIRouter(prefix='/api/tts/drama3-component')


class Consent(BaseModel):
    model_config = ConfigDict(extra='forbid')
    accept_license: StrictBool


def _desktop(request: Request):
    if (not local_auth_enabled() or not request.client
            or request.client.host != 'testclient' and not loopback(request.client.host)):
        raise HTTPException(403, '仅限本机本地模式安装。')
    require_user(request)


@router.get('')
def inspect_component(request: Request):
    _desktop(request)
    return component_status()


@router.post('/install')
def install_component(request: Request, data: Consent):
    _desktop(request)
    if not data.accept_license:
        raise HTTPException(400, '请先阅读并同意 Fish Audio 社区许可。')
    return start_install()
