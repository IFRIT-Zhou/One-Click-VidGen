"""OCV MCP 本机入口（给 Cindy 等只支持网址连接的 AI 客户端用；Claude Code/Codex 等直接运行 mcp_server.py，见 local_client_config）。

只负责开关现有的 plugins/codex_bridge/mcp_server.py --transport http 进程，不改它的协议或权限逻辑：
- 只绑定 127.0.0.1，Bearer 令牌鉴权（令牌在 runtime/ocv_mcp/http-token.txt）；
- 「随 OCV 启动」打开时，后端启动后自动拉起入口；OCV 关闭（Launcher、stop_dev.bat 或异常退出）约 10 秒后入口自行关闭；
- 停止只结束命令行确认为本入口（mcp_server.py + http + 该端口）的进程；
- 仅本机免登录模式开放：入口以本地用户身份操作 OCV，账号模式不能共享给他人。
"""
from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import threading
import time

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .auth import local_auth_enabled, require_user

ROOT = Path(__file__).resolve().parents[2]
MCP_DIR = ROOT / 'runtime' / 'ocv_mcp'
PYTHON = MCP_DIR / 'Scripts' / ('python.exe' if os.name == 'nt' else 'python')
SERVER = ROOT / 'plugins' / 'codex_bridge' / 'mcp_server.py'
TOKEN = MCP_DIR / 'http-token.txt'
SETTINGS = ROOT / 'workspace' / 'settings' / 'ocv_mcp_endpoint.json'
_lock = threading.Lock()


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


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    auto_start: bool = False
    port: int = Field(default=8021, ge=1024, le=65535)
    allow_generation: bool = False
    # Folders the AI may upload from (reference images, audio). Each must be a specific, existing folder.
    upload_roots: list[str] = Field(default_factory=list, max_length=8)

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
        return Settings.model_validate(data).model_dump()
    except (OSError, ValueError):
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
            rows[conn.laddr.port] = {'port': conn.laddr.port, 'pid': conn.pid,
                                     'allow_generation': '--allow-generation' in proc.cmdline()}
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
    for root in settings.get('upload_roots') or []:
        if Path(root).is_dir():
            args += ['--allow-upload-root', root]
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


@router.post('/register-clients')
def register_clients(request: Request):
    """Explicit user action: add OCV to the AI tools installed on this computer (same as setup's last step)."""
    _guard(request)
    if not PYTHON.is_file():
        raise HTTPException(409, '还没有安装 MCP 运行环境：请在 OCV 根目录运行 tools/setup_ocv_mcp.ps1。')
    try:
        done = subprocess.run([str(PYTHON), str(SERVER), '--register', '--json'], cwd=str(ROOT), capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=150, env={**os.environ, 'PYTHONUTF8': '1'},
                              creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        return json.loads(done.stdout.decode('utf-8'))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise HTTPException(409, f'登记没有完成：{exc}') from None


@router.post('/connection-info')
def connection_info(request: Request):
    """Explicit user action (copy button): returns the URL and the local token for pasting into Cindy."""
    _guard(request)
    _ensure_token()
    port = _settings()['port']
    token = TOKEN.read_text(encoding='ascii').strip()
    return {'url': f'http://127.0.0.1:{port}/mcp', 'header': 'Authorization', 'value': 'Bearer ' + token}
