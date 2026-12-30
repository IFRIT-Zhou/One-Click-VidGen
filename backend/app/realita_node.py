"""Optional desktop interlock for the owner's existing, scheduler-managed GPU.

No installation, daemon, RPC, or power controls. Only the launcher's local
account on the pinned node can borrow an idle phase. The caller must own the
desktop locks, monitor the gate and reap Tela BEFORE leaving lease().
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time

from . import realita_lab as lab
from .auth import local_auth_enabled, local_user
from .cloud_client import DEFAULT_CLOUD_API_BASE_URL, cloud_client_for


class NodeError(ValueError):
    """Only fixed, user-visible messages. No logs, paths or upstream responses."""


_CONFIG = lab.ROOT / 'runtime/realita/node.json'
_HIDDEN = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_SUMMARY = '/admin/cluster/summary'
_CAPS = '/cloud/video/capabilities'
_DENIED = '检测到 WSL，未获本机节点协调授权，不能保证显卡独占。'
_LOST = '节点租约失效或集群正在请求显卡，已停止本地数字人任务。'
_BUSY = '集群不空闲或未能确认调度状态，未获显卡使用权。'
_UNKNOWN = '无法核实本机节点，请检查本机授权、WSL 和集群管理员登录状态。'
_RESTORE = '显卡协调结束，未能确认节点恢复接单，请检查集群状态。'
_UPGRADE = '固定节点尚未提供视频队列与借卡确认，请先升级集群调度器和管理接口。未启动本地推理。'


class CoordinationUnavailable(NodeError):
    """Waiting for an empty queue cannot fix a missing server capability."""


class _AwaitingProbe(NodeError):
    """The scheduler heartbeat may precede the independent node probe."""


def _enabled(user):
    try:
        if (sys.platform != 'win32' or type(user) is not int or not local_auth_enabled()
                or local_user()['id'] != user or not _CONFIG.is_file()
                or _CONFIG.is_symlink() or _CONFIG.resolve(strict=True) != _CONFIG
                or _CONFIG.stat().st_size > 512):
            return False
        # Also reject duplicate keys, 1 in place of true, optional commands, etc.
        pairs = json.loads(_CONFIG.read_text(encoding='utf-8-sig'), object_pairs_hook=tuple)
        if type(pairs) is not tuple or len(pairs) != 2:
            return False
        config = dict(pairs)
        return (config.get('rayworker_idle_yield') is True and type(config.get('schema')) is int
                and config['schema'] == 1)
    except (OSError, ValueError, TypeError, RuntimeError, KeyError):
        return False


def _system(name):
    return Path(os.environ['SystemRoot']) / 'System32' / name


def _running(timeout=3):
    """List only. Never launch a distro in order to check whether it's running."""
    if sys.platform != 'win32':
        raise NodeError(_DENIED)
    wsl = _system('wsl.exe')
    if not wsl.exists():
        return False
    raw = subprocess.check_output([wsl, '--list', '--running', '--quiet'], timeout=timeout,
                                  stderr=subprocess.DEVNULL, creationflags=_HIDDEN)
    names = raw.replace(b'\0', b'').strip()
    if names and names != b'RayWorker':
        raise NodeError(_DENIED)
    return bool(names)


def _idle():
    sample = subprocess.check_output(
        [_system('nvidia-smi.exe'), '--query-gpu=memory.free,utilization.gpu',
         '--format=csv,noheader,nounits'], timeout=5, stderr=subprocess.DEVNULL, creationflags=_HIDDEN)
    free, use = map(int, sample.strip().split(b','))
    if free < 20000 or not 0 <= use <= 12:
        raise NodeError('显卡繁忙，需单卡空闲至少 20000 MiB、利用率不超过 12%。')
    return free


def preflight(user: int) -> dict:
    """Observation only. No worker login, cloud call, phase lock or permission grant."""
    if not _enabled(user):
        return lab._gpu_preflight(c_trial=True)
    try:
        if not _running():
            return lab._gpu_preflight(c_trial=True)
        return dict(available=True, free_mib=_idle(), exclusive=False, coordinated=True)
    except Exception as exc:
        return dict(available=False, exclusive=False, coordinated=True,
                    reason=str(exc) if isinstance(exc, NodeError) else _UNKNOWN)


# Fixed program passed directly to isolated /usr/bin/python3, never a shell.
# Arguments are our own idle Windows PID and the verified scheduler mode. No client input,
# job data, environment secrets or model paths cross the WSL boundary.
_HOLDER = r"""
import hashlib, http.client, json, os, select, signal, socket, stat, sys, time
from pathlib import Path

ROOT = Path('/opt/ocv-h3')
LOCK = Path('/run/lock/ocv-gpu-phase.lock')
PINS = {
    'node3_agent.py': '893e9d40c5b9a221cc8fa8355e52bc21772f1732c9c44841aa3957c2ad0229fb',
    'tela42_router.py': '72e914abd11b50144c75521d6beff346dd0bfe1a67cb295d21d232454974ca21',
    'tela42_node.py': '6ea0a3cf9441775d748389e2898df7309ca0bc55a0b19d628a202e25bdda3d5c',
    'tela42_attempt.py': 'd4a65132797ff937aa2af62384421ba0d37cc7f62d21d9fa64e0db2ae9774134',
    'tela42_result.py': '2886f0ca3504c99b1f40c5b8fcf96206d6a5a5cc53607f1f46d7c0b5902632a6',
    'tela42_plan.py': '35fe8fac620454d2172ac427f88b6452d950251bb2670a21f181d97581c8d538',
}

def require(value):
    if not value:
        raise RuntimeError()

def trusted(path, folder=False):
    st = path.lstat()
    require(st.st_uid == 0 and not (st.st_mode & 0o022))
    require(stat.S_ISDIR(st.st_mode) if folder else stat.S_ISREG(st.st_mode))
    return st.st_dev, st.st_ino

def waiting():
    # Health probes use the same script but never open the dispatch lock.
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            cmd = path.read_bytes().split(b'\0')
            if any(s.endswith(b'/h3-phase.py') for s in cmd):
                return True
            if any(s.endswith(b'/node3_agent.py') for s in cmd):
                for fd in (path.parent / 'fd').glob('[0-9]*'):
                    try:
                        if fd.samefile(LOCK):
                            return True
                    except (ProcessLookupError, FileNotFoundError):
                        continue
        except (ProcessLookupError, FileNotFoundError):
            continue
    return False

def stopped(name):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(1)
        sock.connect('/var/run/docker.sock')
        sock.sendall(('GET /containers/' + name + '/json HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n').encode('ascii'))
        with http.client.HTTPResponse(sock) as response:
            response.begin()
            require(response.status == 200)
            row = json.load(response)
            require(row['Name'] == '/' + name and row['State']['Running'] is False and row['Id'])
            return row['Id']

def check_idle(agent, dedicated):
    health = agent.service_health()
    desktop = health['local_h3']
    require(desktop['known'] is True and desktop['blocked'] is True and desktop['busy'] is False)
    require([row['pid'] for row in desktop['processes']] == [int(sys.argv[1])])
    require(all(health[k] is True for k in ('control_ready', 'exclusive', 'tela42_installed')))
    require(all(health[k] is False for k in ('h3_busy','tts_running','tela42_busy','tela42_ready')))
    # The pinned router reports a current-boot cold reservation as running.
    # Both actual Docker containers must still be stopped, in either mode.
    require(health['h3_running'] is dedicated)
    if dedicated:
        require(health['h3_ready'] is True)
    require(not agent.unfinished() and not (ROOT / 'model-cache-copy.active').exists())
    journal = ROOT / 'tela42/state'
    require(journal.is_dir() and journal.resolve(strict=True) == journal)
    for name in os.listdir(journal):
        if name.startswith('h3job_') and name.endswith('.json'):
            fd = os.open(journal / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as source:
                st = os.fstat(fd)
                require(stat.S_ISREG(st.st_mode) and st.st_size < 65537)
                require(json.loads(source.read(65537))['status'] in ('failed','cancelled','succeeded'))

def main():
    signal.alarm(25)
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    require(os.getuid() == 0 and ROOT.resolve(strict=True) == ROOT)
    trusted(ROOT, True)
    for name, sha in PINS.items():
        trusted(ROOT / name)
        require(hashlib.sha256((ROOT / name).read_bytes()).hexdigest() == sha)
    sys.path.append(str(ROOT))
    import node3_agent as agent
    require(agent.ROOT == ROOT and agent.scheduler_owns_gpu())
    identity = trusted(LOCK)
    with agent.phase_lock(timeout=2):
        require(trusted(LOCK) == identity and not waiting())
        require(sys.argv[2] in ('sleeping', 'dedicated'))
        dedicated = sys.argv[2] == 'dedicated'
        check_idle(agent, dedicated)
        containers = {n: stopped(n) for n in (agent.H3, agent.TTS)}
        if dedicated:
            router = agent._tela_router()
            phase = trusted(router.phase)
            require(router._reserved())
        signal.alarm(0)
        render_seconds = int(sys.argv[3])
        require(1800 <= render_seconds <= 86400)
        deadline = time.monotonic() + render_seconds + 90  # handshake/cleanup margin
        try:
            while True:
                require(time.monotonic() < deadline and trusted(LOCK) == identity)
                require(not waiting() and agent.scheduler_owns_gpu())
                if dedicated:
                    require(trusted(router.phase) == phase and router._reserved())
                require(all(stopped(n) == cid for n, cid in containers.items()))
                print('LOCKED', flush=True)
                if select.select([sys.stdin], [], [], .6)[0]:
                    return
        except Exception:
            # Stay locked while the desktop kills and reaps its own process.
            print('YIELD', flush=True)
            select.select([sys.stdin], [], [], 12)

try:
    main()
except Exception:
    print('REFUSED', flush=True)
    sys.exit(1)
"""


def _cancel(cancelled):
    if cancelled and cancelled():
        raise NodeError('已取消等待本机节点。')


def _client(user):
    client = cloud_client_for(user)
    if client.config.base_url != DEFAULT_CLOUD_API_BASE_URL:
        raise NodeError(_UNKNOWN)
    # Keep lock ownership bounded even if the configured retry budget is long.
    client.config = replace(client.config, connect_timeout=3, read_timeout=5, retry_count=0)
    return client


def _get(client, path):
    kwargs = {'params': {'tela_protocol': 'ocv-h3/1'}} if path == _CAPS else {}
    return client._json_request('GET', path, timeout=(3, 5), allow_redirects=False, **kwargs)


def _require_idle(client, *, held=None):
    """Match the same topology before/after locking. Never equate ready with idle."""
    row = _get(client, _SUMMARY)
    runtime, dispatcher = row['runtime'], row['ray']['dispatcher']
    if not all(runtime.get(k) is True for k in ('heartbeat_fresh', 'scheduler_ready')):
        raise NodeError(_BUSY)
    if runtime.get('mode') != 'dedicated':
        if (held not in (None, 'sleeping') or runtime.get('state') != 'sleeping'
                or runtime.get('mode') not in (None, 'off', 'idle') or runtime.get('healthy') is not True
                or runtime.get('h3_pending', False) is not False
                or not all(type(dispatcher.get(k)) is int and dispatcher[k] == 0
                           for k in ('active_jobs', 'queue_depth'))):
            raise NodeError(_BUSY)
        return 'sleeping'

    if held not in (None, 'dedicated') or runtime.get('policy') != 'dedicated':
        raise NodeError(_BUSY)
    if runtime.get('desktop_yield_v1') is not True:
        raise CoordinationUnavailable(_UPGRADE)
    tts, video = row['services']['tts'], row['services']['h3']
    # Ray's queue belongs to the independent primary, not to the borrowed GPU.
    if (runtime.get('tts_node') != '10.250.0.20' or tts.get('node_ip') != runtime['tts_node']
            or runtime.get('tts_state') != 'ready' or tts.get('state') != 'ready'
            or not all(tts.get(k) is True for k in ('probe_fresh', 'ready', 'healthy'))
            or not all(runtime.get(k) is True for k in ('on_demand', 'model_ready', 'audio_ready'))
            or runtime['tts_blocked_reason'] is not None or runtime['blocked_reason'] is not None
            or runtime.get('h3_pending') is not False or video.get('node_ip') != '10.250.0.3'
            or video.get('probe_fresh') is not True or video.get('container_running') is not True):
        raise NodeError(_BUSY)
    # The admin API marks the whole cluster unhealthy while our own marker
    # blocks video submissions. Only accept that exact transition under lock.
    if held and runtime.get('h3_state') == 'local' and video.get('desktop_hold') is False:
        raise _AwaitingProbe(_BUSY)
    ready = held is None
    if (runtime.get('h3_state') not in (('ready',) if ready else ('ready', 'local'))
            or runtime.get('state') != ('ready' if ready else 'error')
            or runtime.get('healthy') is not ready
            or video.get('state') != ('ready' if ready else 'blocked')
            or video.get('desktop_hold') is not (not ready)
            or not all(video.get(k) is ready for k in ('ready', 'healthy'))):
        raise NodeError(_BUSY)
    return 'dedicated'


def _available(client, expected):
    caps = _get(client, _CAPS)
    if (caps.get('protocol') != 'ocv-h3/1' or caps.get('engine') != 'tela'
            or any(type(caps.get(k)) is not bool for k in ('node_ready', 'accepting_jobs'))):
        raise NodeError(_UNKNOWN)
    return caps['node_ready'] is expected and caps['accepting_jobs'] is expected


def _candidate(client):
    mode = _require_idle(client)
    if not _available(client, True):
        raise NodeError(_BUSY)
    return mode


def idle_mode(user):
    """Read-only hint for a local wait queue. lease() always repeats admission."""
    if not _enabled(user) or not _running():
        raise NodeError(_DENIED)
    _idle()
    return _candidate(_client(user))


def _spawn(command):
    # The child is only a liveness marker or the fixed local interlock above.
    env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR', 'LOCALAPPDATA', 'USERPROFILE', 'TEMP', 'TMP')
           if k in os.environ}
    return subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, creationflags=_HIDDEN, cwd=_system('.'))


def _close(process):
    if process is None:
        return
    try:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            process.wait(timeout=6)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise NodeError(_RESTORE) from None
    finally:
        process.stdout.close()


class _Gate:
    def __init__(self, user, cancelled, mode='sleeping', render_seconds=1800):
        self.user = user
        self.cancelled = cancelled
        self.mode = mode
        self.render_seconds = render_seconds
        self.stop = threading.Event()
        self.cloud_last = None
        self.marker = self.holder = None
        self.first = threading.Event()
        self.lost = threading.Event()
        self.last = 0.0

    def start(self, job_id):
        python = lab.ROOT / 'runtime/python/python.exe'
        if not python.is_file() or python.resolve(strict=True) != python:
            raise NodeError(_UNKNOWN)
        # The existing Windows process probe recognizes an h3- job. Do not
        # label the backend itself: that would block the node permanently.
        self.marker = _spawn([python, '-I', '-S', '-B', '-c', 'import sys; sys.stdin.buffer.read(1)',
                              'h3-' + job_id])
        if not _running() or not _enabled(self.user):
            raise NodeError(_DENIED)
        self.holder = _spawn([_system('wsl.exe'), '-d', 'RayWorker', '-u', 'root', '--exec',
                              '/usr/bin/python3', '-I', '-B', '-S', '-X', 'pycache_prefix=/dev/null',
                              '-c', _HOLDER, str(self.marker.pid), self.mode, str(self.render_seconds)])
        threading.Thread(target=self._observe, daemon=True, name='realita-phase').start()
        deadline = time.monotonic() + 26
        while not self.first.wait(.15):
            _cancel(self.cancelled)
            if time.monotonic() >= deadline or self.marker.poll() is not None:
                raise NodeError(_BUSY)
        if not self.last:
            raise NodeError('节点拒绝了空闲租约，请核对节点版本、集群队列和其他显卡进程。')
        self.check()

    def _observe(self):
        try:
            for line in self.holder.stdout:
                if line.strip() != b'LOCKED':
                    break
                self.last = time.monotonic()
                self.first.set()
        except (OSError, ValueError):
            pass
        finally:
            self.lost.set()
            self.first.set()

    def monitor(self, client):
        # The phase lock reacts to actual dispatch immediately. Independently
        # catch queue demand, failover or a lost scheduler even before an RPC.
        self.cloud_last = time.monotonic()

        def observe():
            try:
                while not self.stop.wait(5):
                    _require_idle(client, held=self.mode)
                    self.cloud_last = time.monotonic()
            except Exception:
                self.lost.set()
        threading.Thread(target=observe, daemon=True, name='realita-demand').start()

    def check_live(self):
        _cancel(self.cancelled)
        if (self.lost.is_set() or self.marker.poll() is not None or self.holder.poll() is not None
                or (self.cloud_last is not None and time.monotonic() - self.cloud_last >= 15)
                or not self.last or time.monotonic() - self.last >= 4):
            raise NodeError(_LOST)

    def check(self, *, timeout=3):
        self.check_live()
        try:
            if not _enabled(self.user) or not _running(timeout=min(3, timeout)):
                raise NodeError(_LOST)
        except Exception:
            raise NodeError(_LOST) from None
        self.check_live()

    def close(self):
        # Only after the caller reaps Tela. Remove the marker first so a
        # waiting dispatch will not see our old marker after taking the lock.
        self.stop.set()
        try:
            _close(self.marker)
        finally:
            _close(self.holder)


def _admit(client, gate):
    """Bound cloud propagation. Always service recalls during slow HTTP calls."""
    done = threading.Event()
    errors = []

    def observe():
        try:
            for _ in range(10):
                if done.is_set():
                    return
                if _available(client, False):
                    try:
                        _require_idle(client, held=gate.mode)
                        return
                    except _AwaitingProbe:
                        pass
                if done.wait(2):
                    return
            errors.append(_BUSY)
        except NodeError as exc:
            errors.append(str(exc))
        except Exception:
            errors.append(_UNKNOWN)
        finally:
            done.set()

    deadline = time.monotonic() + 28
    threading.Thread(target=observe, daemon=True, name='realita-cloud-check').start()
    try:
        while not done.wait(.15):
            gate.check_live()
            if time.monotonic() >= deadline:
                raise NodeError(_BUSY)
        if errors:
            raise NodeError(errors[0])
        gate.check()
    finally:
        done.set()


def _restored(client):
    for _ in range(12):
        if _available(client, True):
            return
        time.sleep(2)
    raise NodeError(_RESTORE)


@contextmanager
def lease(user: int, job_id: str, cancelled=None, *, render_seconds=1800):
    """Yield None only if no WSL is running; the caller still runs lab._gpu_check."""
    try:
        _cancel(cancelled)
        if type(render_seconds) is not int or not 1800 <= render_seconds <= 86400:
            raise NodeError(_DENIED)
        if not isinstance(job_id, str) or not re.fullmatch('[0-9a-f]{32}', job_id):
            raise NodeError(_DENIED)
        coordinated = _running()
        if coordinated:
            if not _enabled(user):
                raise NodeError(_DENIED)
            _idle()
            client = _client(user)
            mode = _candidate(client)
            _cancel(cancelled)
    except NodeError:
        raise
    except Exception:
        raise NodeError(_UNKNOWN) from None
    if not coordinated:
        yield None
        return

    gate = _Gate(user, cancelled, mode, render_seconds)
    completed = False
    try:
        try:
            gate.start(job_id)
            _admit(client, gate)
            if mode == 'dedicated':
                gate.monitor(client)
            _idle()
            gate.check()
        except NodeError:
            raise
        except Exception:
            raise NodeError(_UNKNOWN) from None
        yield gate
        gate.check_live()
        completed = True
    finally:
        try:
            gate.close()
            if gate.last:
                _restored(client)
        except Exception:
            # Do not mask a recall or the original engine error.
            if completed:
                raise NodeError(_RESTORE) from None
