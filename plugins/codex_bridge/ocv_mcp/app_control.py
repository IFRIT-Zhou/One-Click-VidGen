"""Let an AI start OCV when it is not running. Never stops, restarts or replaces a running OCV.

OCV is launched exactly like the user's own start script (start_windows.bat), but without a window,
so the AI can bring it up after a reboot. Starting is idempotent: if the backend already answers,
nothing is launched.
"""
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[3]
START_SCRIPT = ROOT / 'start_windows.bat'
LOG = ROOT / 'runtime_logs' / 'ai_start.log'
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


def status(base_url='http://127.0.0.1:8010'):
    port = int(base_url.rsplit(':', 1)[-1].split('/')[0]) if base_url.count(':') >= 2 else 8010
    health = _health(base_url)
    return {'ocv_running': bool(health), 'backend_port_open': _listening(port), 'frontend_open': _listening(5173),
            'health': health, 'ui_url': 'http://127.0.0.1:5173'}


def start(base_url='http://127.0.0.1:8010', wait_seconds=150):
    """Start OCV if it is not running and wait until the backend answers."""
    if os.name != 'nt' or not START_SCRIPT.is_file():
        return {**status(base_url), 'started': False,
                'message': '这台电脑上找不到 OCV 的 Windows 启动脚本，请用户手动启动 OCV。'}
    with _lock:
        current = status(base_url)
        if current['ocv_running']:
            return {**current, 'started': False, 'message': 'OCV 已在运行，未做任何操作。'}
        if current['backend_port_open']:
            # Something holds the port but does not answer yet (starting, or busy): never launch a second copy.
            deadline = time.time() + 60
            while time.time() < deadline:
                time.sleep(2)
                current = status(base_url)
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
                    subprocess.Popen(['cmd.exe', '/c', str(START_SCRIPT)], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=log, creationflags=flags | extra, close_fds=True)
                    break
                except OSError:
                    if not extra:
                        raise
        started = time.time()
        while time.time() - started < wait_seconds:
            time.sleep(2)
            current = status(base_url)
            if current['ocv_running']:
                return {**current, 'started': True, 'seconds': round(time.time() - started),
                        'message': 'OCV 已启动（后台运行、无窗口）。用户可在浏览器打开 ui_url 查看界面；'
                                   '关闭请用 OCV 启动器或 stop_dev.bat。'}
        return {**status(base_url), 'started': True, 'seconds': wait_seconds,
                'message': f'已发出启动，但 {wait_seconds} 秒内后台还没有响应；稍后用 ocv_connection 再查，'
                           f'不要重复启动。启动日志：{LOG}'}
