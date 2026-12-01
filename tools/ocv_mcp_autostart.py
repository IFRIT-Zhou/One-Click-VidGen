"""Start the OCV MCP entry at Windows logon, without starting OCV itself.

Run by a small launcher in the user's Startup folder (created from「AI 助手」when
「开机自动开启 AI 连接」is on). Reads workspace/settings/ocv_mcp_endpoint.json for the port,
generation permission and upload folders. Does nothing if the port is already in use.
The AI can then call ocv_start_app to bring OCV up when it needs it.
"""
import base64
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
MCP_DIR = ROOT / 'runtime' / 'ocv_mcp'
SETTINGS = ROOT / 'workspace' / 'settings' / 'ocv_mcp_endpoint.json'
TOKEN = MCP_DIR / 'http-token.txt'


def main():
    try:
        settings = json.loads(SETTINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        settings = {}
    port = int(settings.get('port') or 8021)
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(('127.0.0.1', port)) == 0:
            return 0  # already running (started by OCV or by hand)
    python = MCP_DIR / 'Scripts' / ('pythonw.exe' if (MCP_DIR / 'Scripts' / 'pythonw.exe').is_file() else 'python.exe')
    if not python.is_file():
        return 1
    if not TOKEN.is_file():
        TOKEN.write_text(base64.b64encode(secrets.token_bytes(32)).decode('ascii'), encoding='ascii')
    args = [str(python), str(ROOT / 'plugins' / 'codex_bridge' / 'mcp_server.py'), '--transport', 'http',
            '--http-port', str(port), '--http-token-file', str(TOKEN), '--state-dir', str(MCP_DIR / f'http-state-{port}')]
    if settings.get('allow_generation'):
        args.append('--allow-generation')
    for root in settings.get('upload_roots') or []:
        if Path(root).is_dir():
            args += ['--allow-upload-root', root]
    log = open(MCP_DIR / f'entry-{port}.log', 'ab')  # noqa: SIM115 - handed to the child
    flags = 0x08000000 | 0x00000200 if os.name == 'nt' else 0
    subprocess.Popen(args, cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags, close_fds=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
