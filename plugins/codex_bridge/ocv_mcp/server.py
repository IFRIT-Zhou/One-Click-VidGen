"""Official-SDK stdio server with lazy operation discovery and durable submits."""
import argparse
import asyncio
import base64
import json
import logging

import httpx
import hmac
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from urllib.request import urlopen
from pathlib import Path

from mcp.server.lowlevel import Server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.stdio import stdio_server
from mcp import types

from . import VERSION
from .adapter import Adapter, clean
from .contracts import object_schema, OperationError, SETTINGS_SERVICES
from .guidance import BOOTSTRAP, TOPICS, read_guide

# Keep the legacy resource/constant while initialization stays deliberately small.
GUIDE = BOOTSTRAP


def tool(name, description, properties=None, required=None, *, read=True, destructive=False):
    return types.Tool(name=name, description=description,
                      inputSchema=object_schema(properties, required),
                      annotations=types.ToolAnnotations(readOnlyHint=read,
                          destructiveHint=destructive, idempotentHint=read, openWorldHint=True))


STRING = {'type': 'string', 'minLength': 1, 'maxLength': 200}
ARGUMENTS = {'type': 'object', 'description': '严格遵循 ocv_describe 的 input_schema。'}
TOOLS = [
    tool('ocv_guide', 'OCV 视频制作与独立素材：按文字设计音色、试听复用、配音、出图、透明 PNG、图生视频、原声对口型、Realita 数字人，无需建项目。先读 start 并实际调用 ocv_connection，读指南不代表已连接。口播先区分人物出镜和画外音；选镜、验收读 creation，单项调用读 assets，动效、卡点和接缝读 motion；缺接口、想用号池或集群读 capabilities，不要索取密钥。离线只读，正文在 content 文本。',
         {'topic': {'type': 'string', 'enum': [*TOPICS, 'all'], 'default': 'start'}}),
    tool('ocv_connection', '只读检查连接、权限、入口与 service_readiness。不要在连接时弹窗或推介服务。connected=true 只证明已连接，不能据此声称已用 OCV 制作。已保存配置不证明接口有效，entry_points 不代表模型已就绪。先读 ocv_guide；ocv_running=false 时可用 ocv_start_app。'),
    tool('ocv_open_settings', '仅当本次确需个人 API、对应配置明确缺失且未登录云端时，调用此工具在 OCV 电脑的默认浏览器打开相应设置页，让用户自行填写。'
         '已配置、已登录、状态不明时跳过。只读检查、本地生成、无关接口都不要调用；不替用户填密钥、登录、切换或提交。',
         {'service': {'type': 'string', 'enum': list(SETTINGS_SERVICES),
                      'description': 'language 语言，images 图像，video 视频，tts 个人 Qwen 配音'}}, ['service'], read=False),
    tool('ocv_start_app', 'OCV 没有运行时把它启动起来（后台运行、无窗口，与用户的启动脚本相同），等待后台就绪后返回；'
         'OCV 已在运行时什么也不做。不会停止、重启或替换正在运行的 OCV，也不会触发任何生成或收费。', read=False),
    tool('ocv_upload_preflight', '独立 MCP 工具，直接调用，不是 operation。检查本地文件或本人 ocv://imports/、ocv://assets/ 引用的授权、类型和大小，不上传也不创建计划。',
         {'local_path': {'type': 'string', 'minLength': 1, 'maxLength': 4096}}, ['local_path']),
    tool('ocv_operations', '按 group 查操作：agent_voice_design_ 文字设计音色、试听与复用，agent_tts_ 独立配音，image_studio_ 出图、抠图，realita_ 本地数字人长口播和演唱，agent_video_ 图生视频、单镜对口型（无独显查 cloud_h3 实时能力），agent_music_ 音乐卡点分析，agent_seam_ 转场接缝检查，agent_assets 找回素材；job_、visual_、video_ 用于项目。',
         {'group': {'type': 'string', 'maxLength': 80}, 'offset': {'type': 'integer', 'minimum': 0},
          'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}),
    tool('ocv_describe', '取得 ocv_operations 列出操作的实时参数 JSON Schema、含义及权限。独立工具（如 ocv_upload_preflight）请直接调用，不传作 operation。', {'operation': STRING}, ['operation']),
    tool('ocv_read', '查询音色、图片渠道、视频预设和既有素材，或执行只读预检。operation 和 arguments 按 ocv_describe 填写。素材下载写入 MCP 缓存，不改项目。',
         {'operation': STRING, 'arguments': ARGUMENTS}, ['operation', 'arguments']),
    tool('ocv_prepare', '预览并保存待执行计划，不提交制作操作；同一意图重试必须沿用 request_id。',
         {'operation': STRING, 'arguments': ARGUMENTS,
          'request_id': {'type': 'string', 'pattern': '^[A-Za-z0-9_-]{8,100}$'}},
         ['operation', 'arguments', 'request_id'], read=False),
    tool('ocv_commit', '提交已审核计划；生成/删除需用户明确授权后 confirmed=true。立刻返回，请用 receipt 查结果。',
         {'plan_id': STRING, 'confirmed': {'type': 'boolean', 'default': False}}, ['plan_id'],
         read=False, destructive=True),
    tool('ocv_receipt', '查询同一计划的持久回执，不重复提交；之后查询原生任务进度。', {'plan_id': STRING}, ['plan_id']),
    tool('ocv_discard', '丢弃尚未提交计划；不是停止正在运行的制作任务。', {'plan_id': STRING}, ['plan_id'], read=False),
    tool('ocv_result', '按 JSON pointer 读取大结果；列表按 offset/limit 分页，不丢弃最终文案与时间轴。',
         {'result_id': STRING, 'pointer': {'type': 'string', 'maxLength': 1000},
          'offset': {'type': 'integer', 'minimum': 0}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}}, ['result_id']),
    tool('ocv_preview_asset', '内联读取已下载的图片/音频（最多 8 MB）。更大的文件：同机用下载回执的 path；HTTP 连接用回执的 http_download（同一 Bearer 令牌）取回完整文件。',
         {'asset_id': STRING}, ['asset_id']),
]


def create_server(adapter, *, minimal_tools=False):
    server = Server('ocv-production', version=VERSION, instructions=GUIDE)

    @server.list_tools()
    async def list_tools():
        if minimal_tools:
            return [types.Tool(name='ocv_connection', description='Check OCV connection (read only).',
                               inputSchema={'type': 'object', 'properties': {}})]
        return TOOLS

    @server.call_tool()
    async def call_tool(name, arguments):
        try:
            if name == 'ocv_guide':
                result = await asyncio.to_thread(read_guide, arguments.get('topic', 'start'))
                # Some clients display both channels. Keep the full Markdown in
                # exactly one text block, not duplicated inside JSON metadata.
                metadata = {key: value for key, value in result.items() if key != 'content'}
                metadata['content_location'] = 'content[0].text'
                return types.CallToolResult(content=[types.TextContent(type='text', text=result['content'])],
                                            structuredContent=metadata)
            if name == 'ocv_preview_asset':
                path, mime = await asyncio.to_thread(adapter.asset, arguments['asset_id'])
                data = base64.b64encode(path.read_bytes()).decode('ascii')
                if mime.startswith('image/'):
                    return types.CallToolResult(content=[types.ImageContent(type='image', data=data, mimeType=mime)])
                if mime.startswith('audio/'):
                    return types.CallToolResult(content=[types.AudioContent(type='audio', data=data, mimeType=mime)])
                return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(
                    {'path': str(path), 'mime_type': mime, 'note': '请使用本地播放器预览'}, ensure_ascii=False))])
            if name == 'ocv_start_app':
                result = await asyncio.to_thread(app_start, adapter.base_url)
                return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))],
                                            structuredContent=result)
            if name == 'ocv_open_settings':
                if minimal_tools:
                    raise ValueError('仅检查连接的入口不能打开设置')
                result = await asyncio.to_thread(adapter.open_settings, **arguments)
                return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))],
                                            structuredContent=result)
            method = {'ocv_connection': adapter.status, 'ocv_operations': adapter.operations,
                      'ocv_upload_preflight': adapter.upload_preflight,
                      'ocv_describe': adapter.describe, 'ocv_read': adapter.read,
                      'ocv_prepare': adapter.prepare, 'ocv_commit': adapter.commit,
                      'ocv_receipt': adapter.receipt, 'ocv_discard': adapter.discard,
                      'ocv_result': adapter.result}.get(name)
            if method is None:
                raise ValueError('未知工具')
            result = await asyncio.to_thread(method, **arguments)
            return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(result, ensure_ascii=False))],
                                        structuredContent=result)
        except OperationError as exc:
            return types.CallToolResult(content=[types.TextContent(type='text', text=clean(str(exc)))],
                                        structuredContent={'error': clean(exc.detail)}, isError=True)
        except Exception as exc:
            error = clean(str(exc))
            offline = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or 'actively refused' in error \
                or '由于目标计算机积极拒绝' in error or 'Connection refused' in error
            if name != 'ocv_start_app' and offline:
                state = await asyncio.to_thread(app_status, adapter.base_url)
                if not state['ocv_running']:
                    hint = {'error': error, 'ocv_running': False,
                            'next_action': 'OCV 当前没有运行：调用 ocv_start_app 启动后再重试（不需要用户手动打开）。'}
                    return types.CallToolResult(content=[types.TextContent(type='text', text=json.dumps(hint, ensure_ascii=False))],
                                                structuredContent=hint, isError=True)
            return types.CallToolResult(content=[types.TextContent(type='text', text=error)], isError=True)

    @server.list_resources()
    async def list_resources():
        chapters = read_guide()['topics']
        return [types.Resource(uri='ocv://guide/workflow', name='OCV 制作流程指南（兼容入口）', mimeType='text/plain'),
                *[types.Resource(uri=item['uri'], name='OCV AI：' + item['title'], mimeType='text/markdown')
                  for item in chapters]]

    @server.read_resource()
    async def read_resource(uri):
        value = str(uri)
        if value == 'ocv://guide/workflow':
            return [ReadResourceContents(content=read_guide('all')['content'], mime_type='text/plain')]
        if value.startswith('ocv://guide/'):
            return [ReadResourceContents(content=read_guide(value.removeprefix('ocv://guide/'))['content'],
                                         mime_type='text/markdown')]
        if value.startswith('ocv://assets/'):
            path, mime = await asyncio.to_thread(adapter.asset, value.removeprefix('ocv://assets/'))
            return [ReadResourceContents(content=path.read_bytes(), mime_type=mime)]
        raise ValueError('未知资源')

    return server


# ======================================================================
# The sections below were separate modules (app_control, register, http_transport).
# They live in this file because Launcher updaters before 2026.12.04 copy only a fixed list of
# ocv_mcp files (server.py among them); new files there would silently be skipped on update.
# ======================================================================

# ---------------------------------------------------------------- start OCV for the AI
OCV_ROOT = Path(__file__).resolve().parents[3]
START_SCRIPT = OCV_ROOT / 'start_windows.bat'
LOG = OCV_ROOT / 'runtime_logs' / 'ai_start.log'
_lock = threading.Lock()


def _listening(port, host='127.0.0.1'):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _health(base_url):
    try:
        with urlopen(base_url.rstrip('/') + '/api/health', timeout=3) as resp:
            data = json.loads(resp.read().decode('utf-8') or '{}')
            release = data.get('release') if isinstance(data.get('release'), dict) else {}
            return {'ok': bool(data.get('ok', True)), 'version': release.get('label') or release.get('release_id')}
    except Exception:  # noqa: BLE001 - not up yet
        return None


def app_status(base_url='http://127.0.0.1:8010'):
    port = int(base_url.rsplit(':', 1)[-1].split('/')[0]) if base_url.count(':') >= 2 else 8010
    health = _health(base_url)
    return {'ocv_running': bool(health), 'backend_port_open': _listening(port), 'frontend_open': _listening(5173),
            'health': health, 'ui_url': 'http://127.0.0.1:5173'}


def app_start(base_url='http://127.0.0.1:8010', wait_seconds=150):
    """Start OCV if it is not running and wait until the backend answers."""
    if os.name != 'nt' or not START_SCRIPT.is_file():
        return {**app_status(base_url), 'started': False,
                'message': '这台电脑上找不到 OCV 的 Windows 启动脚本，请用户手动启动 OCV。'}
    with _lock:
        current = app_status(base_url)
        if current['ocv_running']:
            return {**current, 'started': False, 'message': 'OCV 已在运行，未做任何操作。'}
        if current['backend_port_open']:
            # Something holds the port but does not answer yet (starting, or busy): never launch a second copy.
            deadline = time.time() + 60
            while time.time() < deadline:
                time.sleep(2)
                current = app_status(base_url)
                if current['ocv_running']:
                    return {**current, 'started': False, 'message': 'OCV 正在启动或刚完成启动，未重复启动。'}
            return {**current, 'started': False,
                    'message': '8010 端口被占用但 OCV 没有响应；未启动第二个实例，请用户检查后再试。'}
        LOG.parent.mkdir(parents=True, exist_ok=True)
        flags = 0x08000000 | 0x00000200  # CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
        with LOG.open('ab') as log:
            log.write(f'\n[{time.strftime("%Y-%m-%d %H:%M:%S")}] AI 通过 MCP 启动 OCV\n'.encode('utf-8'))
            for extra in (0x01000000, 0):  # prefer CREATE_BREAKAWAY_FROM_JOB so OCV outlives this entry
                try:
                    subprocess.Popen(['cmd.exe', '/c', str(START_SCRIPT)], cwd=str(OCV_ROOT), stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=log, creationflags=flags | extra, close_fds=True)
                    break
                except OSError:
                    if not extra:
                        raise
        started = time.time()
        while time.time() - started < wait_seconds:
            time.sleep(2)
            current = app_status(base_url)
            if current['ocv_running']:
                return {**current, 'started': True, 'seconds': round(time.time() - started),
                        'message': 'OCV 已启动（后台运行、无窗口）。用户可在浏览器打开 ui_url 查看界面；'
                                   '关闭请用 OCV 启动器或 stop_dev.bat。'}
        return {**app_status(base_url), 'started': True, 'seconds': wait_seconds,
                'message': f'已发出启动，但 {wait_seconds} 秒内后台还没有响应；稍后用 ocv_connection 再查，'
                           f'不要重复启动。启动日志：{LOG}'}


# ---------------------------------------------------------------- register with local AI tools
def _load_toml():
    """tomllib (3.11+), installed tomli, or the copy vendored in backend/vendor (Launcher updates never
    reinstall runtime/ocv_mcp packages, so upgraded installs may lack tomli)."""
    try:
        import tomllib
        return tomllib
    except ImportError:
        pass
    try:
        import tomli
        return tomli
    except ImportError:
        pass
    import importlib.util
    import sys
    vendor = Path(__file__).resolve().parents[3] / 'backend' / 'vendor' / 'tomli' / '__init__.py'
    if not vendor.is_file():
        return None
    spec = importlib.util.spec_from_file_location('tomli', vendor, submodule_search_locations=[str(vendor.parent)])
    module = importlib.util.module_from_spec(spec)
    sys.modules['tomli'] = module
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001 - a broken copy just disables Codex registration
        sys.modules.pop('tomli', None)
        return None
    return module


_toml = _load_toml()

REGISTER_NAME = 'ocv'


def server_command(root: Path = OCV_ROOT, extra_args: list[str] | None = None) -> tuple[str, list[str]]:
    """extra_args: the permission flags chosen at setup (e.g. --read-only); registration must keep them."""
    scripts = 'Scripts' if os.name == 'nt' else 'bin'
    python = root / 'runtime' / 'ocv_mcp' / scripts / ('python.exe' if os.name == 'nt' else 'python')
    extra = extra_args or []
    defaults = [] if '--use-app-uploads' in extra else ['--use-app-settings']
    return str(python), [str(root / 'plugins' / 'codex_bridge' / 'mcp_server.py'), *defaults, *extra]


def _permissions(args) -> list[tuple[str, str]]:
    """Every option with its value (e.g. --allow-upload-root D:/x), order-independent, paths normalised."""
    items, current = [], None
    for raw in [str(a) for a in args]:
        if raw.startswith('--'):
            if current:
                items.append((current, ''))
            current = raw
        elif current:
            value = raw.replace('\\', '/').rstrip('/')
            items.append((current, value.casefold() if os.name == 'nt' else value))
            current = None
    if current:
        items.append((current, ''))
    return sorted(items)


DIFFERS = '已有的 ocv 登记权限与本次不同，未改动，旧权限仍然有效。'
UNVERIFIED = '已有 ocv 登记，但无法读取其权限参数：原权限未核实，本次设置未应用；请在客户端核对。'


def _existing(row: dict, existing_args: list[str] | None, args: list[str]) -> dict:
    """An existing entry is never rewritten; report whether its permissions match this setup."""
    if existing_args is None:
        return {**row, 'status': 'already_registered', 'unverified': True, 'reason': UNVERIFIED}
    if _permissions(existing_args) != _permissions(args):
        live = '--use-app-settings' in existing_args or '--use-app-uploads' in existing_args
        hint = ('已含跟随页面素材授权的参数；请重连后核对实际权限。' if live else
                '固定模式不会读取页面授权；可在「AI 助手 → 本机直连」检查旧连接。')
        return {**row, 'status': 'already_registered', 'differs': True, 'reason': DIFFERS + hint}
    return {**row, 'status': 'already_registered'}


def _home() -> Path:
    return Path(os.environ.get('USERPROFILE') or Path.home())


def _appdata() -> Path:
    # Inside OCV's own processes APPDATA can be redirected; the real profile folder is reliable.
    return _home() / 'AppData' / 'Roaming' if os.name == 'nt' else _home() / '.config'


def _backup(path: Path) -> str:
    prefix = f'{path.name}.ocv-backup-{time.strftime("%Y%m%d-%H%M%S")}-'
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as target:
        with path.open('rb') as source:
            shutil.copyfileobj(source, target)
    return target.name


def _codex_home() -> Path:
    return Path(os.environ['CODEX_HOME']) if os.environ.get('CODEX_HOME') else _home() / '.codex'


# Opt-in only. Registration itself must never grant an old connection new access.
UPLOAD_CLIENTS = {
    'codex': ('Codex', lambda: _codex_home() / 'config.toml'),
    'cursor': ('Cursor', lambda: _home() / '.cursor' / 'mcp.json'),
    'workbuddy': ('WorkBuddy', lambda: _home() / '.workbuddy' / 'mcp.json'),
    'claude-desktop': ('Claude 桌面版', lambda: _appdata() / 'Claude' / 'claude_desktop_config.json'),
}


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('duplicate JSON key')
    return result


def _local_upload_entry(entry, root):
    """Only accept this installation's unambiguous local stdio invocation."""
    if not isinstance(entry, dict) or entry.get('disabled', False) is not False or entry.get('enabled', True) is not True:
        return False
    if (entry.get('type', 'stdio') != 'stdio' or entry.get('transport', 'stdio') != 'stdio'
            or any(k in entry for k in ('url', 'serverUrl', 'env', 'env_vars', 'headers', 'bearer_token_env_var'))):
        return False
    command, expected = server_command(root)
    args = entry.get('args')
    if (not isinstance(args, list) or not args or not all(isinstance(v, str) for v in args)
            or not isinstance(entry.get('command'), str) or not root.is_absolute()
            or Path(entry['command']) != Path(command) or Path(args[0]) != Path(expected[0])):
        return False
    flags = iter(args[1:])
    for flag in flags:
        if flag in ('--allow-upload-file', '--allow-upload-root'):
            if not Path(next(flags, '')).is_absolute():
                return False
        elif flag not in ('--allow-generation', '--allow-delete', '--use-app-uploads', '--use-app-settings'):
            return False  # includes read-only, custom URL, cookie and HTTP modes
    return True


def _insert_upload_flag(text, data, args, parse):
    # Only insert after the first string. Re-parse the WHOLE document to prove
    # that it's the right args array, not a comment, string or another server.
    script = args[0]
    args.insert(1, '--use-app-uploads')
    start = r'''(?:^\s*args\s*=|"args"\s*:)\s*\[(?:\s|#[^\r\n]*)*("(?:\\.|[^"\\\r\n])*"|'[^'\r\n]*')'''
    for match in re.finditer(start, text, re.MULTILINE):
        literal = match[1]
        try:
            if (literal[1:-1] if literal.startswith("'") else json.loads(literal)) != script:
                continue
            changed = text[:match.end()] + ', "--use-app-uploads"' + text[match.end():]
            if parse(changed) == data:
                return changed
        except ValueError:
            continue
    return None


def _regular_config(path):
    info = path.lstat()
    if not path.is_absolute() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
    return True


def upgrade_uploads(client: str, root: Path = OCV_ROOT, *, dry_run: bool) -> dict:
    label, config = UPLOAD_CLIENTS[client]

    def result(reason, status='skipped', **fields):
        return {'client': label, 'status': status, 'reason': reason, **fields}

    path = config()
    codex = client == 'codex'
    if codex and _toml is None:
        return result('缺少 TOML 解析组件，请修复连接组件后再试。')
    try:
        if not path.is_file():
            return result('未找到该工具的用户配置。请先核对安装位置和登记状态。')
        if not _regular_config(path):
            return result('配置不是普通独立文件或路径包含链接，请在客户端手动核对。')
        raw = path.read_bytes()
        text = raw.decode('utf-8-sig')
        parse = _toml.loads if codex else lambda s: json.loads(s, object_pairs_hook=_unique_keys)
        data = parse(text)
        servers = data.get('mcp_servers' if codex else 'mcpServers') if isinstance(data, dict) else None
        if not isinstance(servers, dict) or REGISTER_NAME not in servers:
            return result('此工具未找到 ocv 连接。请先登记并检查连接。')
        entry = servers[REGISTER_NAME]
        if not _local_upload_entry(entry, root):
            return result('非本安装的标准直连、只读、已停用或自定义配置，未修改。请在客户端核对。')
        args = entry['args']
        if '--use-app-uploads' in args or '--use-app-settings' in args:
            return result('已配置跟随素材授权；若尚未生效，请完全重启 AI 工具并检查当前连接与目录。', 'already_live')
        changed = _insert_upload_flag(text, data, args, parse)
        if not changed:
            return result('无法安全定位启动参数。请手动在 ocv 的 args 中追加 --use-app-uploads。')
        if dry_run:
            return result('可升级为跟随 OCV 已保存的素材目录与手选导入。保留旧固定授权及生成、删除设置。', 'would_upgrade')
        updated = changed.encode('utf-8-sig' if raw.startswith(b'\xef\xbb\xbf') else 'utf-8')
        temp = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.ocv-', delete=False)
        tmp = Path(temp.name)
        try:
            with temp:
                temp.write(updated)
            backup = _backup(path)
            if not _regular_config(path) or Path(backup).read_bytes() != raw or path.read_bytes() != raw:
                return result('配置已变化，未覆盖。请重新检查。')
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return result('素材授权已升级。请完全重启 AI 工具，在新对话检查连接。', 'upgraded', backup=backup)
    except (OSError, ValueError, RecursionError):
        return result('无法安全读写或解析配置，请核对文件权限与格式后重试。')


def _json_client(label: str, path: Path, present: bool, command: str, args: list[str], dry_run: bool) -> dict:
    row = {'client': label, 'config': str(path)}
    if not present:
        return {**row, 'status': 'not_installed'}
    for item in (path.parent, path):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return {**row, 'status': 'skipped', 'reason': '配置目录或文件是链接，请在客户端手动添加'}
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig') or '{}')
        except ValueError:
            return {**row, 'status': 'skipped', 'reason': '配置文件不是有效 JSON，未修改'}
        if not isinstance(data, dict) or not isinstance(data.get('mcpServers', {}), dict):
            return {**row, 'status': 'skipped', 'reason': '配置文件结构无法识别，未修改'}
    if REGISTER_NAME in data.get('mcpServers', {}):
        entry = data['mcpServers'][REGISTER_NAME]
        listed = entry.get('args') if isinstance(entry, dict) else None
        checked = _existing(row, listed if isinstance(listed, list) else None, args)
        if not checked.get('unverified') and not checked.get('differs') and (
                entry.get('command') != command or listed[:1] != args[:1] or entry.get('disabled')
                or entry.get('type', 'stdio') != 'stdio' or entry.get('url')):
            checked.update(unverified=True, reason='已有 ocv 的启动路径、类型或启用状态与本次不符，未覆盖。请在客户端核对。')
        return checked
    if dry_run:
        return {**row, 'status': 'would_register'}
    backup = _backup(path) if path.is_file() else None
    data.setdefault('mcpServers', {})[REGISTER_NAME] = {'command': command, 'args': args}
    path.parent.mkdir(parents=True, exist_ok=True)
    contents = json.dumps(data, ensure_ascii=False, indent=2)
    temp = tempfile.NamedTemporaryFile('w', dir=path.parent, prefix='.ocv-', encoding='utf-8', delete=False)
    tmp = Path(temp.name)
    try:
        with temp as f:
            f.write(contents)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return {**row, 'status': 'registered', 'backup': backup}


def _codex(command: str, args: list[str], dry_run: bool) -> dict:
    home = _codex_home()
    path = home / 'config.toml'
    row = {'client': 'Codex', 'config': str(path)}
    if not home.is_dir() and not shutil.which('codex'):
        return {**row, 'status': 'not_installed'}
    text = path.read_text(encoding='utf-8-sig') if path.is_file() else ''
    if _toml is None:
        return {**row, 'status': 'skipped', 'reason': '缺少 TOML 解析组件，未修改；请重新运行 tools/setup_ocv_mcp.ps1'}
    try:  # decide with a real TOML parser: [mcp_servers.ocv], [mcp_servers.'ocv'], dotted keys, inline tables…
        data = _toml.loads(text)
    except _toml.TOMLDecodeError:
        return {**row, 'status': 'skipped', 'reason': '配置文件无法解析，未修改'}
    servers = data.get('mcp_servers')
    if isinstance(servers, dict) and REGISTER_NAME in servers:
        entry = servers[REGISTER_NAME]
        listed = entry.get('args') if isinstance(entry, dict) else None
        return _existing(row, listed if isinstance(listed, list) and all(isinstance(a, str) for a in listed) else None, args)
    if servers is not None and not isinstance(servers, dict):
        return {**row, 'status': 'skipped', 'reason': 'mcp_servers 的写法无法识别，未修改'}
    section = (f'\n[mcp_servers.{REGISTER_NAME}]\ncommand = {json.dumps(command, ensure_ascii=False)}\n'
               f'args = [{", ".join(json.dumps(a, ensure_ascii=False) for a in args)}]\nstartup_timeout_sec = 30\n')
    updated = text + ('\n' if text and not text.endswith('\n') else '') + section
    try:  # never write a file the next reader cannot parse (e.g. mcp_servers declared as an inline table)
        check = _toml.loads(updated)['mcp_servers'][REGISTER_NAME]
        if check.get('args') != args or check.get('command') != command:
            raise ValueError
    except (_toml.TOMLDecodeError, KeyError, TypeError, ValueError):
        return {**row, 'status': 'skipped', 'reason': '按现有写法追加会破坏配置文件，未修改；请在 AI 助手页面复制配置手动添加'}
    if dry_run:
        return {**row, 'status': 'would_register'}
    backup = _backup(path) if path.is_file() else None
    home.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.ocv-tmp')
    tmp.write_text(updated, encoding='utf-8')
    tmp.replace(path)
    return {**row, 'status': 'registered', 'backup': backup}


def _claude_code(command: str, args: list[str], dry_run: bool) -> dict:
    row = {'client': 'Claude Code', 'config': 'claude mcp（用户级）'}
    exe = shutil.which('claude')
    if not exe:
        return {**row, 'status': 'not_installed'}
    run = lambda *a: subprocess.run([exe, 'mcp', *a], capture_output=True, text=True, encoding='utf-8',
                                    errors='replace', timeout=60, stdin=subprocess.DEVNULL)
    try:
        found = run('get', REGISTER_NAME)
        if found.returncode == 0:
            # `claude mcp get` prints a human-readable summary; paths with spaces make its args ambiguous.
            return _existing(row, None, args)
        if dry_run:
            return {**row, 'status': 'would_register'}
        result = run('add', '--scope', 'user', REGISTER_NAME, '--', command, *args)
    except (OSError, subprocess.SubprocessError) as exc:
        return {**row, 'status': 'failed', 'reason': str(exc)[:300]}
    if result.returncode != 0:
        return {**row, 'status': 'failed', 'reason': (result.stderr or result.stdout).strip()[:300]}
    return {**row, 'status': 'registered'}


def register_clients(root: Path = OCV_ROOT, dry_run: bool = False, extra_args: list[str] | None = None) -> dict:
    command, args = server_command(root, extra_args)
    rows = []
    for fn in (lambda: _claude_code(command, args, dry_run),
               lambda: _codex(command, args, dry_run),
               lambda: _json_client('Cursor', _home() / '.cursor' / 'mcp.json',
                                    (_home() / '.cursor').is_dir(), command, args, dry_run),
               lambda: _json_client('WorkBuddy', _home() / '.workbuddy' / 'mcp.json',
                                    (_home() / '.workbuddy').is_dir(), command, args, dry_run),
               lambda: _json_client('Claude 桌面版', _appdata() / 'Claude' / 'claude_desktop_config.json',
                                    (_appdata() / 'Claude').is_dir(), command, args, dry_run)):
        try:
            rows.append(fn())
        except OSError as exc:  # one client failing must not stop the others
            rows.append({'client': '?', 'status': 'failed', 'reason': str(exc)[:300]})
    done = [r['client'] for r in rows if r['status'] in {'registered', 'already_registered', 'would_register'}
            and not r.get('differs') and not r.get('unverified')]
    return {
        'command': command, 'args': args, 'dry_run': dry_run, 'clients': rows,
        'next_step': (f'演练：将登记到 {"、".join(done)}，未修改任何文件。' if dry_run and done else
                      f'已登记到：{"、".join(done)}。登记不等于连通。请在目标 AI 工具新开对话，'
                      '发送 OCV「AI 助手」页的检查指令，用 ocv_connection 验证。' if done else
                      '本次没有新的登记生效，请看下方“需要注意”。' if any(r.get('differs') or r.get('unverified') for r in rows) else
                      '没有检测到可自动登记的 AI 工具（Claude Code、Codex、Cursor、WorkBuddy、Claude 桌面版）。'
                      '可在 OCV「AI 助手」页面复制配置手动添加。'),
        'attention': [f'{r["client"]}：{r["reason"]}' for r in rows if r.get('differs') or r.get('unverified')],
        'not_covered': 'Cindy 只支持在其设置界面填写网址与令牌，需在 OCV「AI 助手」页面复制后手动添加。',
    }


def register_summary(result: dict) -> str:
    names = {'registered': '已登记', 'already_registered': '已存在，保持不变', 'would_register': '将登记（演练）',
             'not_installed': '未安装', 'skipped': '跳过', 'failed': '失败'}
    lines = ['OCV MCP 登记结果：']
    for row in result['clients']:
        extra = row.get('reason') or (f'备份：{row["backup"]}' if row.get('backup') else '')
        lines.append(f'  - {row["client"]}：{names.get(row["status"], row["status"])}' + (f'（{extra}）' if extra else ''))
    lines += [result['next_step'], *(['需要注意：', *result.get('attention', [])] if result.get('attention') else []),
              result['not_covered']]
    return '\n'.join(lines)


# ---------------------------------------------------------------- authenticated loopback HTTP
def create_http_app(server, token, adapter=None):
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.responses import Response
    from starlette.routing import Route
    if len(token) < 32 or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError('HTTP token must be at least 32 ASCII characters without whitespace')
    manager = StreamableHTTPSessionManager(server, stateless=True, json_response=True)

    class Endpoint:
        async def __call__(self, scope, receive, send):
            headers = dict(scope.get('headers', []))
            # Not a browser API: reject cross-origin requests even with a token.
            if b'origin' in headers:
                await Response(status_code=403)(scope, receive, send)
                return
            if not hmac.compare_digest(headers.get(b'authorization', b''),
                                       ('Bearer ' + token).encode('ascii')):
                await Response(status_code=401, headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
                return
            # Log protocol names only, never headers, IDs, arguments or responses.
            started = time.monotonic()
            method = 'unknown'
            status = None
            body = bytearray()
            known = {'initialize', 'notifications/initialized', 'tools/list', 'tools/call',
                     'resources/list', 'resources/read', 'resources/templates/list',
                     'prompts/list', 'ping', 'notifications/cancelled'}
            async def receive_logged():
                nonlocal method
                message = await receive()
                if message['type'] == 'http.request':
                    if len(body) <= 65536:
                        body.extend(message.get('body', b''))
                    if not message.get('more_body', False):
                        try:
                            value = json.loads(body)
                            candidate = value.get('method') if isinstance(value, dict) else None
                            method = candidate if candidate in known else 'other'
                        except (ValueError, UnicodeError):
                            method = 'unparsed'
                        body.clear()
                        logging.warning('MCP HTTP received method=%s', method)
                return message
            async def send_logged(message):
                nonlocal status
                if message['type'] == 'http.response.start':
                    status = message['status']
                await send(message)
            try:
                await manager.handle_request(scope, receive_logged, send_logged)
            finally:
                logging.warning('MCP HTTP completed method=%s status=%s elapsed=%.3fs',
                                method, status, time.monotonic() - started)

    async def asset_download(request):
        """Full-size download of the caller's own cached asset (the 8 MB inline limit does not apply)."""
        from starlette.responses import FileResponse
        if 'origin' in request.headers:
            return Response(status_code=403)
        if not hmac.compare_digest(request.headers.get('authorization', '').encode('utf-8'),
                                   ('Bearer ' + token).encode('ascii')):
            return Response(status_code=401, headers={'WWW-Authenticate': 'Bearer'})
        if adapter is None:
            return Response(status_code=404)
        try:
            path, mime = await asyncio.to_thread(adapter.asset_file, request.path_params['asset_id'])
        except Exception:  # noqa: BLE001 - unknown, foreign or expired asset
            return Response(status_code=404)
        logging.warning('MCP HTTP asset download bytes=%s', path.stat().st_size)
        return FileResponse(path, media_type=mime, filename=path.name)

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    return Starlette(routes=[Route('/mcp', Endpoint(), methods=['POST', 'GET', 'DELETE']),
                             Route('/assets/{asset_id}', asset_download, methods=['GET'])],
                     lifespan=lifespan)



async def serve(adapter):
    server = create_server(adapter)
    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())


def watch_ocv(base_url, interval=2.0, misses_allowed=5):
    """The OCV-started HTTP entry closes together with OCV (Launcher / stop_dev.bat / crash)."""
    import os
    import threading
    import time
    from urllib.parse import urlparse
    port = urlparse(base_url).port or 8010

    def loop():
        misses = 0
        while True:
            time.sleep(interval)
            misses = 0 if _listening(port) else misses + 1
            if misses >= misses_allowed:
                logging.warning('OCV backend stopped; closing the MCP HTTP entry')
                os._exit(0)
    threading.Thread(target=loop, name='ocv-watch', daemon=True).start()


def app_settings(root: Path) -> dict:
    """Permissions the user saved in OCV (AI 助手 page). Missing/broken file means nothing extra is allowed."""
    try:
        data = json.loads((root / 'workspace/settings/ocv_mcp_endpoint.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    # Same boundaries as the OCV settings page: specific existing folders only, never a whole drive,
    # the user's home folder or the OCV root. Anything else is dropped (never widened).
    blocked = {Path.home().resolve(), root.resolve()}
    roots = []
    raw = data.get('upload_roots')
    for text in (raw if isinstance(raw, list) else [])[:8]:
        if not isinstance(text, str) or not text.strip():
            continue
        path = Path(text.strip().strip('"'))
        if not path.is_absolute():
            continue
        try:
            resolved = path.resolve(strict=True)
            # OCV stores canonical paths. Short DOS names also resolve to long
            # names; accept that spelling, not a redirected folder/junction.
            if resolved != path and any(
                p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                for p in (path, *path.parents)
            ):
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.parent == resolved or resolved in blocked or not resolved.is_dir() or resolved in roots:
            continue
        roots.append(resolved)
    return {'allow_generation': data.get('allow_generation') is True, 'upload_roots': roots}


def main():
    root = Path(__file__).resolve().parents[3]
    parser = argparse.ArgumentParser(description='OCV local production MCP (stdio)')
    parser.add_argument('--base-url', default='http://127.0.0.1:8010')
    parser.add_argument('--transport', choices=['stdio', 'http'], default='stdio')
    parser.add_argument('--http-minimal-tools', action='store_true',
                        help='Read-only diagnostic: expose only the connection tool')
    parser.add_argument('--http-port', type=int, default=8021)
    parser.add_argument('--http-token-file', type=Path,
                        help='Dedicated bearer token file; HTTP listens only on loopback')
    parser.add_argument('--cookie-file', type=Path)
    parser.add_argument('--state-dir', type=Path, default=root / 'workspace/codex_bridge/mcp')
    parser.add_argument('--allow-upload-root', type=Path, action='append', default=[])
    parser.add_argument('--allow-upload-file', type=Path, action='append', default=[],
                        help='Authorize one user-selected attachment, not its containing directory')
    parser.add_argument('--read-only', action='store_true')
    parser.add_argument('--allow-generation', action='store_true')
    parser.add_argument('--allow-delete', action='store_true')
    parser.add_argument('--check', action='store_true', help='Read-only connectivity check, not stdio service')
    parser.add_argument('--use-app-settings', action='store_true',
                        help='Also apply the generation permission and upload folders saved on OCV\'s AI 助手 page')
    parser.add_argument('--use-app-uploads', action='store_true',
                        help='Follow local upload permissions only; do not enable generation')
    parser.add_argument('--exit-with-ocv', action='store_true',
                        help='HTTP only: stop this entry once the OCV backend has been gone for ~10 seconds')
    parser.add_argument('--register', action='store_true',
                        help='Register this MCP server with the AI tools installed here (Claude Code, Codex, Cursor, WorkBuddy, Claude Desktop) and exit')
    parser.add_argument('--upgrade-uploads', choices=tuple(UPLOAD_CLIENTS),
                        help='Opt in one existing local connection to OCV upload settings without changing other permissions')
    parser.add_argument('--dry-run', action='store_true', help='With registration or upload upgrade: only report changes')
    parser.add_argument('--json', action='store_true', help='With registration or upload upgrade: print JSON')
    parser.add_argument('--start-app', action='store_true',
                        help='Start OCV hidden if it is not running (same as the ocv_start_app tool), print JSON and exit')
    args = parser.parse_args()
    if args.upgrade_uploads:
        if args.register or args.start_app or args.check or args.transport != 'stdio' or args.read_only:
            parser.error('--upgrade-uploads must be run separately')
        result = upgrade_uploads(args.upgrade_uploads, root, dry_run=args.dry_run)
        print(json.dumps(result, ensure_ascii=False) if args.json else result['reason'])
        return
    if args.register:
        extra = [*(['--read-only'] if args.read_only else []), *(['--allow-generation'] if args.allow_generation else []),
                 *(['--allow-delete'] if args.allow_delete else [])]
        if args.use_app_uploads and not args.use_app_settings:
            extra.append('--use-app-uploads')
        for folder in args.allow_upload_root:
            extra += ['--allow-upload-root', str(folder)]
        for file in args.allow_upload_file:
            extra += ['--allow-upload-file', str(file)]
        if args.cookie_file:
            extra += ['--cookie-file', str(args.cookie_file)]
        result = register_clients(dry_run=args.dry_run, extra_args=extra)
        print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else register_summary(result))
        raise SystemExit(1 if any(r['status'] == 'failed' for r in result['clients']) else 0)
    if args.start_app:
        result = app_start(args.base_url)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result.get('ocv_running') else 1)
    if args.use_app_settings:
        saved = app_settings(root)
        args.allow_generation = args.allow_generation or saved['allow_generation']
    live_uploads = args.use_app_settings or args.use_app_uploads
    logging.basicConfig(level=logging.WARNING)  # stderr only; stdout belongs to MCP.
    adapter = Adapter(args.base_url, args.state_dir, cookie_file=args.cookie_file,
                      app_uploads=(lambda: app_settings(root)['upload_roots']) if live_uploads else None,
                      upload_roots=args.allow_upload_root, upload_files=args.allow_upload_file, read_only=args.read_only or args.http_minimal_tools,
                      allow_generation=args.allow_generation, allow_delete=args.allow_delete)
    if args.check:
        try:
            result = adapter.status()
        except Exception as exc:
            print(json.dumps({'connected': False, 'error': clean(str(exc)),
                              'advice': '请先启动 OCV 并启用制作桥；账号模式还需指定有效 cookie-file。'},
                             ensure_ascii=False, indent=2))
            raise SystemExit(1)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.transport == 'http':
        if not args.http_token_file or not 1 <= args.http_port <= 65535:
            parser.error('HTTP requires --http-token-file and a valid --http-port')
        import uvicorn
        token = args.http_token_file.read_text(encoding='utf-8-sig').strip()
        app = create_http_app(create_server(adapter, minimal_tools=args.http_minimal_tools), token, adapter)
        if args.exit_with_ocv:
            watch_ocv(args.base_url)
        uvicorn.run(app, host='127.0.0.1', port=args.http_port,
                    access_log=False, proxy_headers=False)
    else:
        asyncio.run(serve(adapter))


if __name__ == '__main__':
    main()
