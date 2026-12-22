"""OCV MCP 本机入口（给 Cindy 等只支持网址连接的 AI 客户端用；Claude Code/Codex 等直接运行 mcp_server.py，见 local_client_config）。

只负责开关现有的 plugins/codex_bridge/mcp_server.py --transport http 进程，不改它的协议或权限逻辑：
- 只绑定 127.0.0.1，Bearer 令牌鉴权（令牌在 runtime/ocv_mcp/http-token.txt）；
- 「随 OCV 启动」打开时，后端启动后自动拉起入口；OCV 关闭（Launcher、stop_dev.bat 或异常退出）约 10 秒后入口自行关闭；
- 停止只结束命令行确认为本入口（mcp_server.py + http + 该端口）的进程；
- 仅本机免登录模式开放：入口以本地用户身份操作 OCV，账号模式不能共享给他人。
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import threading
import time

from fastapi import APIRouter, Body, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.formparsers import MultiPartException, MultiPartParser

from .auth import local_auth_enabled, require_user

ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = ROOT / 'runtime' / 'ocv_mcp'
PYTHON = MCP_DIR / 'Scripts' / ('python.exe' if os.name == 'nt' else 'python')
SERVER = ROOT / 'plugins' / 'codex_bridge' / 'mcp_server.py'
TOKEN = MCP_DIR / 'http-token.txt'
SETTINGS = ROOT / 'workspace' / 'settings' / 'ocv_mcp_endpoint.json'
_lock = threading.Lock()
_client_config_lock = threading.Lock()


def _startup():
    try:
        _remove_login_launcher()
    except Exception:  # noqa: BLE001 - leftover cleanup must never block the entry
        logging.exception('Could not remove the retired OCV MCP logon launcher')
    try:
        settings = _settings()
        if settings['auto_start'] and local_auth_enabled() and not _listening(settings['port']):
            # Give the OCV backend a moment to bind 8010; the entry connects lazily anyway.
            threading.Timer(3.0, lambda: _start_quiet(settings)).start()
    except Exception:  # noqa: BLE001 - never block OCV startup
        logging.exception('OCV MCP entry auto-start skipped')


router = APIRouter(prefix='/api/ocv-mcp-endpoint', on_startup=[_startup])


class _SavedSettings(BaseModel):
    """Keep saved paths visible for revocation even when a drive is offline."""
    model_config = ConfigDict(extra='forbid')
    auto_start: bool = False
    port: int = Field(default=8021, ge=1024, le=65535)
    allow_generation: bool = False
    upload_roots: list[str] = Field(default_factory=list, max_length=8)


class Settings(_SavedSettings):
    # Validate folders when saving. MCP independently checks each grant at use time.
    @field_validator('upload_roots')
    @classmethod
    def _roots(cls, values):
        clean = []
        home = Path.home().resolve()
        for raw in values:
            text = str(raw).strip().strip('"')
            if not text:
                continue
            path = Path(text)
            if not path.is_absolute():
                raise ValueError(f'上传目录必须是完整路径：{text}')
            resolved = path.resolve()
            if resolved.parent == resolved or resolved == home or resolved == ROOT.resolve():
                raise ValueError(f'不能授权整个盘符、用户目录或 OCV 根目录：{text}')
            if not resolved.is_dir():
                raise ValueError(f'上传目录不存在：{text}')
            if str(resolved) not in clean:
                clean.append(str(resolved))
        return clean


# Earlier builds could install a logon launcher; it is no longer offered. Remove a leftover copy.
STARTUP_NAME = 'OCV AI 连接入口.vbs'


def _remove_login_launcher():
    profile = os.environ.get('USERPROFILE')  # APPDATA is redirected inside OCV's own processes
    if os.name == 'nt' and profile:
        (Path(profile) / 'AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup' / STARTUP_NAME).unlink(missing_ok=True)


def local_client_config() -> dict:
    """For AI tools that launch MCP servers themselves (Claude Code, Codex, Cursor…): nothing runs in the background."""
    args = [str(SERVER), '--use-app-settings']
    quoted = ' '.join(f'"{a}"' for a in [str(PYTHON), *args])
    toml_args = ', '.join(json.dumps(a, ensure_ascii=False) for a in args)
    return {
        'command': str(PYTHON), 'args': args,
        'claude_code': f'claude mcp add --scope user ocv -- {quoted}',
        'codex': f'[mcp_servers.ocv]\ncommand = {json.dumps(str(PYTHON), ensure_ascii=False)}\nargs = [{toml_args}]\nstartup_timeout_sec = 30\n',
        'json': json.dumps({'mcpServers': {'ocv': {'command': str(PYTHON), 'args': args}}}, ensure_ascii=False, indent=2),
    }


def _settings() -> dict:
    try:
        data = json.loads(SETTINGS.read_text(encoding='utf-8'))
        if not isinstance(data, dict):  # null / [] / a bare value: fall back to safe defaults
            return Settings().model_dump()
        data.pop('start_at_login', None)  # retired option
        return _SavedSettings.model_validate(data, strict=True).model_dump()
    except (OSError, ValueError, RecursionError):
        return Settings().model_dump()


def _save(data: dict):
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    tmp.replace(SETTINGS)


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(('127.0.0.1', port)) == 0


def _ours(proc, port=None) -> bool:
    try:
        cmd = [str(c) for c in proc.cmdline()]
    except Exception:  # noqa: BLE001 - access denied / exited
        return False
    text = ' '.join(cmd)
    if 'mcp_server.py' not in text or '--transport' not in cmd or 'http' not in cmd:
        return False
    if port is None:
        return True
    if '--http-port' in cmd:
        i = cmd.index('--http-port')
        return i + 1 < len(cmd) and cmd[i + 1] == str(port)
    return port == 8021


def _entries() -> list[dict]:
    """All running OCV MCP HTTP entries on this computer (started here or by the script)."""
    import psutil
    rows = {}
    for conn in psutil.net_connections(kind='tcp'):
        if conn.status != psutil.CONN_LISTEN or not conn.pid or conn.laddr.ip not in ('127.0.0.1', '::1'):
            continue
        try:
            proc = psutil.Process(conn.pid)
        except psutil.Error:
            continue
        if _ours(proc):
            cmd = proc.cmdline()
            rows[conn.laddr.port] = {'port': conn.laddr.port, 'pid': conn.pid,
                                     'allow_generation': '--allow-generation' in cmd,
                                     'live_uploads': '--use-app-uploads' in cmd}
    return [rows[p] for p in sorted(rows)]


def _ensure_token():
    if TOKEN.is_file() and len(TOKEN.read_text(encoding='ascii').strip()) >= 32:
        return
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    TOKEN.write_text(base64.b64encode(secrets.token_bytes(32)).decode('ascii'), encoding='ascii')


def _start(settings: dict) -> int:
    if not PYTHON.is_file():
        raise RuntimeError('还没有安装 MCP 运行环境：请在 OCV 根目录运行 tools/setup_ocv_mcp.ps1 后再开启。')
    if not SERVER.is_file():
        raise RuntimeError('找不到 plugins/codex_bridge/mcp_server.py，请检查 OCV 文件是否完整。')
    port = settings['port']
    if _listening(port):
        if any(e['port'] == port for e in _entries()):
            return port
        raise RuntimeError(f'端口 {port} 已被其他程序占用，请换一个端口。')
    _ensure_token()
    args = [str(PYTHON), str(SERVER), '--transport', 'http', '--http-port', str(port),
            '--http-token-file', str(TOKEN), '--state-dir', str(MCP_DIR / f'http-state-{port}'), '--exit-with-ocv']
    if settings['allow_generation']:
        args.append('--allow-generation')
    # Do not pin saved folders as CLI grants: a running HTTP entry must see revocations.
    # Generation is still an explicit startup permission, not changed by a folder save.
    args.append('--use-app-uploads')
    log = open(MCP_DIR / f'entry-{port}.log', 'ab')  # noqa: SIM115 - handed to the child
    flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
    try:  # The entry watches OCV and closes itself when OCV stops (--exit-with-ocv).
        subprocess.Popen(args, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=flags, close_fds=True, start_new_session=os.name != 'nt')
    finally:
        log.close()
    for _ in range(40):
        if _listening(port):
            return port
        time.sleep(0.25)
    raise RuntimeError(f'入口没有在 10 秒内启动，请查看 runtime/ocv_mcp/entry-{port}.log')


def _start_quiet(settings):
    try:
        with _lock:
            _start(settings)
    except Exception:  # noqa: BLE001
        logging.exception('OCV MCP entry auto-start failed')


def _status():
    settings = _settings()
    entries = []
    error = ''
    try:
        entries = _entries()
    except Exception as exc:  # noqa: BLE001
        error = f'无法读取入口状态：{exc}'
    return {'settings': settings, 'entries': entries, 'local_mode': local_auth_enabled(),
            'installed': PYTHON.is_file(), 'token_ready': TOKEN.is_file(),
            'running': any(e['port'] == settings['port'] for e in entries), 'error': error,
            'local_client': local_client_config()}


def _guard(request: Request):
    user = require_user(request)
    if not local_auth_enabled():
        raise HTTPException(409, '账号模式下不提供 MCP 入口：入口会以本机用户身份操作 OCV，只能在本机免登录模式使用。')
    return user


# User-selected copies only. The optional MCP runtime is a separate environment;
# keep these suffixes in sync with ocv_mcp.adapter.UPLOAD_EXTENSIONS.
_IMPORT_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.wav', '.mp3', '.m4a', '.aac',
                      '.flac', '.ogg', '.mp4', '.mov', '.webm', '.mkv', '.avi', '.m4v',
                      '.srt', '.ass', '.vtt'}
_IMPORT_LIMIT = 100 * 1024 * 1024
_IMPORT_URI = 'ocv://imports/'
_import_lock = threading.Lock()


def _import_owner(request: Request, response: Response) -> str:
    user = _guard(request)
    # local_request_boundary rejects non-local origins. A cross-origin HTML form
    # cannot set this header, including a form posted by another localhost app.
    if request.method == 'POST' and request.headers.get('x-ocv-import') != '1':
        raise HTTPException(403, '请从本机 AI 助手页面操作。')
    owner = str(user['id'])
    if not re.fullmatch('[0-9]+', owner):
        raise HTTPException(403, '无法确认当前用户。')
    response.headers['Cache-Control'] = 'no-store'
    return owner


@contextmanager
def _import_folder(owner: str, *, create=False):
    # Only the desktop backend writes this store. Serialize publish/dedup/revoke
    # independently of MCP process management, never while receiving the request.
    with _import_lock:
        try:
            base = MCP_DIR / 'imports'
            for folder in (MCP_DIR, base, base / owner):
                if folder.resolve() != folder:
                    raise OSError
                if create:
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                if folder.exists():
                    info = folder.lstat()
                    if (not stat.S_ISDIR(info.st_mode)
                            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        raise OSError
            yield base / owner
        except (OSError, RuntimeError):
            raise HTTPException(409, '无法访问本机素材副本，请检查存储空间及文件占用情况。') from None


def _import_suffix(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 255
            or re.search(r'[<>:"/\\|?*\x00-\x1f\x7f\ud800-\udfff]', name)):
        return None
    suffix = Path(name).suffix.lower()
    return suffix if suffix in _IMPORT_EXTENSIONS else None


def _copy_size(path: Path) -> int:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError
    return info.st_size


def _import_records(folder: Path):
    for metadata in folder.glob('*.json'):
        if not re.fullmatch('[0-9a-f]{32}', metadata.stem):
            continue
        try:
            if not 0 < _copy_size(metadata) <= 4096:
                continue
            record = json.loads(metadata.read_text(encoding='utf-8'))
            suffix = _import_suffix(record['name'])
            if (not suffix or not re.fullmatch('[0-9a-f]{64}', record['sha256'])
                    or type(record['bytes']) is not int or not 0 < record['bytes'] <= _IMPORT_LIMIT):
                continue
            media = metadata.with_suffix(suffix)
            item = {'name': record['name'], 'uri': _IMPORT_URI + metadata.stem, 'bytes': record['bytes']}
            try:
                stale = _copy_size(media) != record['bytes']
            except FileNotFoundError:
                stale = True
            if stale:
                item['stale'] = True  # keep the grant visible so it can be revoked
            yield item, media, record['sha256']
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue  # Neither a broken pair nor unrelated files confer access.


def _import_digest(source, destination=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > _IMPORT_LIMIT:
            raise HTTPException(413, '单个素材不能超过 100 MiB。')
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    if not size:
        raise HTTPException(400, '不能导入空文件。')
    return digest.hexdigest(), size


def _save_import(owner, file):
    suffix = _import_suffix(file.filename)
    if not suffix:
        raise HTTPException(400, '请选择支持的图片、音频、视频或字幕文件。')
    with _import_folder(owner, create=True) as folder:
        ident = secrets.token_hex(16)
        media = folder / (ident + suffix)
        metadata = media.with_suffix('.json')
        pending = media.with_suffix('.tmp')
        if os.path.lexists(metadata) or os.path.lexists(pending):
            raise OSError
        # The JSON sidecar is the commit marker, published last in one rename.
        output = media.open('xb')
        published = False
        try:
            with output:
                digest, size = _import_digest(file.file, output)
            for item, existing, sha in _import_records(folder):
                if not item.get('stale') and sha == digest and existing.suffix == suffix:
                    with existing.open('rb') as previous:
                        if _import_digest(previous) == (digest, size):
                            return item
            record = {'name': file.filename, 'bytes': size, 'sha256': digest}
            with pending.open('x', encoding='utf-8') as handle:
                json.dump(record, handle, ensure_ascii=False)
            pending.replace(metadata)
            published = True
            return {'name': file.filename, 'uri': _IMPORT_URI + ident, 'bytes': size}
        finally:
            if not published:
                media.unlink(missing_ok=True)
                pending.unlink(missing_ok=True)


class _ImportTooLarge(MultiPartException):
    pass


async def _import_stream(request: Request):
    # Bound the multipart spool even without Content-Length. Starlette's
    # max_part_size is for non-file fields; the exact file cap is checked on copy.
    remaining = _IMPORT_LIMIT + 64 * 1024
    async for chunk in request.stream():
        remaining -= len(chunk)
        if remaining < 0:
            raise _ImportTooLarge('单个素材不能超过 100 MiB。')
        yield chunk


@router.post('/imports', include_in_schema=False)
async def add_import(request: Request, response: Response):
    owner = _import_owner(request, response)
    if request.headers.get('content-type', '').partition(';')[0].lower() != 'multipart/form-data':
        raise HTTPException(400, '请一次选择一个素材文件。')
    try:
        form = await MultiPartParser(request.headers, _import_stream(request), max_files=1, max_fields=0).parse()
    except _ImportTooLarge as exc:
        raise HTTPException(413, exc.message) from None
    except (MultiPartException, OSError, ValueError, TypeError):
        raise HTTPException(400, '读取素材失败，请一次选择一个素材文件。') from None
    try:
        file = form.get('file')
        if not file:
            raise HTTPException(400, '请一次选择一个素材文件。')
        return await run_in_threadpool(_save_import, owner, file)
    finally:
        await form.close()


@router.get('/imports', include_in_schema=False)
def list_imports(request: Request, response: Response):
    with _import_folder(_import_owner(request, response)) as folder:
        return {'items': [item for item, _, _ in _import_records(folder)]}


@router.post('/imports/revoke', include_in_schema=False)
def revoke_import(request: Request, response: Response, data: object = Body(None)):
    owner = _import_owner(request, response)
    uri = data['uri'] if isinstance(data, dict) and set(data) == {'uri'} else None
    if not isinstance(uri, str) or not re.fullmatch(_IMPORT_URI + '[0-9a-f]{32}', uri):
        raise HTTPException(400, '无效的素材引用。')
    with _import_folder(owner) as folder:
        result = {'items': []}
        removed = False
        for item, media, digest in _import_records(folder):
            if item['uri'] != uri:
                result['items'].append(item)
                continue
            unchanged = False
            if not item.get('stale'):
                with media.open('rb') as handle:
                    unchanged = _import_digest(handle) == (digest, item['bytes'])
            # Revoke a stale reference too, without deleting replacement bytes.
            if unchanged:
                media.unlink()
            elif item.get('stale'):
                result['warning'] = '引用已撤销。副本已丢失或大小有变，未删除其他文件。'
            else:
                result['warning'] = '引用已撤销。副本内容有变，已保留变更后的文件。'
            media.with_suffix('.json').unlink()
            removed = True
        if not removed:
            raise HTTPException(404, '找不到当前用户的素材副本。')
        return result


def _readiness_flag(read):
    # Failed inspection is not evidence of a missing API. Never return an
    # exception (it could contain an endpoint or part of a secret).
    try:
        flag = read()
    except Exception:
        return None
    return flag if isinstance(flag, bool) else None


def _personal_services():
    """Presence only: no provider requests, no activation of stored presets."""
    from . import gemini_client, image_profiles, video_model_config
    from .config import ENV_PATH, _parse_env_lines

    try:
        values = {**_parse_env_lines(ENV_PATH), **os.environ}
    except (OSError, ValueError):
        return dict.fromkeys(('language', 'images', 'video', 'tts'))

    def language():
        # Presets reference the same provider credentials as the editor.
        # An inactive provider or a keyless local endpoint can still be used.
        providers = gemini_client.LANGUAGE_PROVIDER_OPTIONS
        return any(not provider.get('disabled') and gemini_client.language_provider_configured(name, values)
                   for name, provider in providers.items())

    def images():
        if image_profiles._legacy_keys(values):
            return True
        if any(profile['configured'] for profile in image_profiles.list_profiles()):
            return True
        # The profile reader tolerates invalid documents by returning [].
        # Do not ask for the same credential again if its profile is unreadable.
        if any(k.startswith('OCV_IMAGE_PROFILE_KEYS_') and v.strip() for k, v in values.items()):
            return None
        return False

    return {
        'language': _readiness_flag(language),
        'images': _readiness_flag(images),
        # "image_compatible" alone is not consent to reuse an image credential.
        'video': _readiness_flag(lambda: video_model_config.load_config()['has_api_key']),
        'tts': bool(values.get('DASHSCOPE_API_KEY', '').strip()),
    }


@router.get('/service-readiness')
def service_readiness(request: Request, response: Response):
    """Local settings hints, not key validation or permission to submit."""
    from .cloud_client import cloud_client_for

    user = _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return {
        'cloud_authenticated': _readiness_flag(
            lambda: cloud_client_for(int(user['id'])).session_snapshot()['authenticated']),
        'configured': _personal_services(),
    }


@router.get('')
def status(request: Request):
    require_user(request)
    return _status()


@router.put('')
def save(data: Settings, request: Request):
    _guard(request)
    with _lock:
        _save(data.model_dump())
    return _status()


@router.post('/start')
def start(request: Request):
    _guard(request)
    with _lock:
        try:
            _start(_settings())
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from None
    return _status()


@router.post('/stop')
def stop(request: Request):
    _guard(request)
    import psutil
    port = _settings()['port']
    stopped = 0
    with _lock:
        for entry in _entries():
            if entry['port'] != port:
                continue
            try:
                proc = psutil.Process(entry['pid'])
                if _ours(proc, port):
                    for child in proc.children(recursive=True):
                        child.kill()
                    proc.kill()
                    stopped += 1
            except psutil.Error:
                continue
    return {**_status(), 'stopped': stopped}


def _client_config_command(*args: str, timeout: int, check: bool) -> dict:
    if not PYTHON.is_file():
        raise HTTPException(409, '还没有安装 MCP 运行环境：请在 OCV 根目录运行 tools/setup_ocv_mcp.ps1。')
    if not SERVER.is_file():
        raise HTTPException(409, '找不到 MCP 连接脚本，请检查 OCV 文件是否完整。')
    # Registration and a single-client upgrade can target the same config.
    with _client_config_lock:
        done = subprocess.run([str(PYTHON), str(SERVER), *args], cwd=str(ROOT), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=timeout, check=check, env={**os.environ, 'PYTHONUTF8': '1'},
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    return json.loads(done.stdout.decode('utf-8'))


@router.post('/register-clients')
def register_clients(request: Request):
    """Explicit user action: add OCV to the AI tools installed on this computer (same as setup's last step)."""
    _guard(request)
    try:
        # A nonzero exit may contain a valid per-client report with partial failures.
        return _client_config_command('--register', '--json', timeout=150, check=False)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise HTTPException(409, f'登记没有完成：{exc}') from None


_UPLOAD_CLIENTS = {'codex': 'Codex', 'workbuddy': 'WorkBuddy', 'cursor': 'Cursor', 'claude-desktop': 'Claude 桌面版'}


@router.post('/upgrade-uploads', include_in_schema=False)
def upgrade_uploads(request: Request, response: Response, data: object = Body(None)):
    """Only the local AI settings page may opt an existing connection in to saved material grants."""
    _guard(request)
    # local_request_boundary enforces loopback peer, host and origin. Also reject
    # another localhost page, forwarded requests and simple HTML form posts.
    if (request.headers.get('x-ocv-upgrade') != '1'
            or request.headers.get('sec-fetch-site', 'same-origin') != 'same-origin'
            or any(key in request.headers for key in ('forwarded', 'x-forwarded-for', 'x-forwarded-host', 'x-real-ip'))):
        raise HTTPException(403, '请从本机 AI 助手页面操作。')
    if (request.query_params or not isinstance(data, dict) or set(data) != {'client', 'dry_run'}
            or not isinstance(data['client'], str) or data['client'] not in _UPLOAD_CLIENTS
            or not isinstance(data['dry_run'], bool)):
        raise HTTPException(400, '请选择一个支持的本机 AI 工具，并明确是检查还是升级。')
    client, dry_run = data['client'], data['dry_run']
    args = ['--upgrade-uploads', client, '--json']
    if dry_run:
        args.append('--dry-run')
    response.headers['Cache-Control'] = 'no-store'
    try:
        result = _client_config_command(*args, timeout=30, check=True)
        if (not isinstance(result, dict) or result.get('client') != _UPLOAD_CLIENTS[client]
                or result.get('status') not in ('already_live', 'skipped', 'would_upgrade' if dry_run else 'upgraded')
                or not isinstance(result.get('reason'), str)):
            raise ValueError
        # Do not forward the connector's raw configuration, arguments or diagnostics.
        reply = {key: result[key] for key in ('client', 'status', 'reason')}
        if result['status'] == 'upgraded' and isinstance(result.get('backup'), str):
            reply['backup'] = result['backup']
        return reply
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        raise HTTPException(409, '无法确认素材授权升级结果，请重新检查所选 AI 工具的连接配置。') from None


@router.post('/connection-info')
def connection_info(request: Request):
    """Explicit user action (copy button): returns the URL and the local token for pasting into Cindy."""
    _guard(request)
    _ensure_token()
    port = _settings()['port']
    token = TOKEN.read_text(encoding='ascii').strip()
    return {'url': f'http://127.0.0.1:{port}/mcp', 'header': 'Authorization', 'value': 'Bearer ' + token}
