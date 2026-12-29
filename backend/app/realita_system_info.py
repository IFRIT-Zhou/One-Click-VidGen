"""Small, best-effort local Realita environment snapshot. Never used for GPU admission."""
from __future__ import annotations

import ctypes
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading


ROOT = Path(__file__).resolve().parents[2]
_MIB = 1024 ** 2
_RELEASE = r'20[0-9]{2}\.[01][0-9]\.[0-3][0-9]\.[0-9]{1,3}'
_PATTERNS = {
    'release_id': _RELEASE,
    'last_overlay_release_id': _RELEASE,
    'trial16_code': r'builtin|legacy_v1|mixed|none|unknown',
    # Do not copy arbitrary free text from a driver, file or persisted record.
    'gpu_name': (r'NVIDIA (?:GeForce |Quadro )?(?:RTX |GTX |Tesla )?(?:PRO )?'
                 r'[A-Z]{0,2}[0-9]{2,4}[A-Z]?(?: Ti)?(?: SUPER)?'
                 r'(?: Laptop GPU| Ada Generation| Blackwell(?: Workstation Edition)?)?'),
    'compute_cap': r'[0-9]{1,2}\.[0-9]',
    'driver_version': r'[0-9]{2,4}\.[0-9]{1,4}(?:\.[0-9]{1,4})?',
}
_LIMITS = {
    'gpu_count': 64, 'gpu_total_mib': 2**21, 'gpu_free_mib': 2**21,
    'gpu_utilization_pct': 100, 'ram_total_mib': 2**26, 'ram_available_mib': 2**26,
    'commit_available_mib': 2**26,
    'temp_free_mib': 2**34, 'release_order': 9999999999,
}


def safe_fields(mapping) -> dict:
    """Use the same strict allowlist at capture and when reopening a diagnostic."""
    if not isinstance(mapping, dict):
        return {}
    result = {}
    for key, pattern in _PATTERNS.items():
        value = mapping.get(key)
        if type(value) is str and len(value) <= 80 and re.fullmatch(pattern, value):
            result[key] = value
    for key, limit in _LIMITS.items():
        value = mapping.get(key)
        if type(value) is int and 0 <= value <= limit:
            result[key] = value
    if type(mapping.get('legacy_patch_file_present')) is bool:
        result['legacy_patch_file_present'] = mapping['legacy_patch_file_present']
    return result


def _read(relative, limit, *, tail=False):
    path = ROOT / relative
    if not path.is_file() or path.resolve(strict=True) != path:
        return ''
    with path.open('rb') as stream:
        if tail:
            stream.seek(max(0, stream.seek(0, 2) - limit))
        data = stream.read(limit + 1)
    return data.decode('utf-8-sig', 'replace') if len(data) <= limit else ''


def _release():
    channel = json.loads(_read('launcher/update-channel.json', 32768))
    return {key: channel.get(key) for key in ('release_id', 'release_order')}


def _last_overlay():
    text = _read('runtime_logs/launcher_update.log', 65536, tail=True)
    # A completed overlay is only a historical clue. It does not verify current files.
    matches = re.findall(r'(?m)^\[[0-9: -]{19}\] Portable protected overlay completed: ('
                         + _RELEASE + r')\r?$', text)
    return {'last_overlay_release_id': matches[-1]} if matches else {}


def _patch():
    # The v1 patch edited files in place, without a permanent backup marker.
    # A leftover installer is not evidence that the old edits are still active.
    info = {'legacy_patch_file_present': (ROOT / 'OCV-16G/patch16.py').is_file(),
            'trial16_code': 'unknown'}
    lab = _read('backend/app/realita_lab.py', 128 * 1024)
    runner = _read('backend/app/realita_c.py', 128 * 1024)
    if lab and runner:
        old = ('def _check_16g(' in lab, 'command_line.index("--vram-budget")' in runner)
        new = ('def _trial16_preflight(' in lab, any(
            f"'12gb' if {flag} else '16gb'" in runner for flag in ('trial16', 'low_vram')))
        if all(new) and not any(old):
            info['trial16_code'] = 'builtin'
        elif all(old) and not any(new):
            info['trial16_code'] = 'legacy_v1'
        else:
            info['trial16_code'] = 'mixed' if any(old + new) else 'none'
    return info


def _memory():
    class MemoryStatus(ctypes.Structure):
        _fields_ = [('length', ctypes.c_uint32), ('load', ctypes.c_uint32),
                    ('total', ctypes.c_uint64), ('available', ctypes.c_uint64),
                    ('commit_limit', ctypes.c_uint64), ('commit_available', ctypes.c_uint64),
                    ('unused', ctypes.c_uint64 * 3)]

    status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return {}
    return {'ram_total_mib': status.total // _MIB, 'ram_available_mib': status.available // _MIB,
            'commit_available_mib': status.commit_available // _MIB}


def _system_dir():
    path = ctypes.create_unicode_buffer(1024)
    n = ctypes.windll.kernel32.GetSystemDirectoryW(path, len(path))
    if not 0 < n < len(path) or not Path(path.value).is_absolute():
        raise OSError()
    return Path(path.value)


def _gpu():
    # Query only non-identifying fields from the Windows system binary, never PATH.
    system = _system_dir()
    raw = subprocess.check_output(
        [system / 'nvidia-smi.exe',
         '--query-gpu=name,compute_cap,driver_version,memory.total,memory.free,utilization.gpu',
         '--format=csv,noheader,nounits'], cwd=system, stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=2, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if not raw or len(raw) > 8192:
        return {}
    rows = raw.decode('ascii', errors='replace').strip().splitlines()
    if len(rows) != 1:
        return {'gpu_count': len(rows)} if rows else {}
    values = [part.strip() for part in rows[0].split(',')]
    if len(values) != 6:
        return {}
    info = dict(gpu_count=1, gpu_name=values[0], compute_cap=values[1], driver_version=values[2])
    for key, value in zip(('gpu_total_mib', 'gpu_free_mib', 'gpu_utilization_pct'), values[3:]):
        if re.fullmatch(r'[0-9]{1,7}', value):
            info[key] = int(value)
    return info


def _disk():
    return {'temp_free_mib': shutil.disk_usage(ROOT / 'runtime/temp').free // _MIB}


class ResourceSamples:
    """Device-wide observations, not a claim about Tela's exact peak or an admission check."""
    def __init__(self):
        self._done = threading.Event()
        self._latest = {}
        self._worker = None

    def _sample(self):
        values = {}
        for probe in (_memory, _gpu):
            try:
                values.update(safe_fields(probe()))
            except Exception:
                continue
        row = dict(self._latest)
        sampled = False
        for key, field in (('gpu_free_mib', 'gpu_min_free_mib'),
                           ('ram_available_mib', 'ram_min_available_mib'),
                           ('commit_available_mib', 'commit_min_available_mib')):
            if key in values:
                sampled = True
                value = values[key]
                row[field] = min(row.get(field, value), value)
        if sampled:
            row['resource_samples'] = row.get('resource_samples', 0) + 1
            self._latest = row

    def _observe(self):
        while not self._done.is_set():
            self._sample()
            if self._done.wait(3):
                return

    def start(self):
        # Never run nvidia-smi on the engine's cancellation / node recall polling thread.
        try:
            self._worker = threading.Thread(target=self._observe, name='realita-resources', daemon=True)
            self._worker.start()
        except RuntimeError:
            self._worker = None

    def finish(self):
        self._done.set()
        return dict(self._latest)


def snapshot() -> dict:
    """Call once at job start or on explicit export, not on a progress poll."""
    result = {}
    probes = (_release, _last_overlay, _patch, _disk)
    if sys.platform == 'win32':
        probes += (_memory, _gpu)
    for probe in probes:
        try:
            result.update(safe_fields(probe()))
        except (OSError, ValueError, AttributeError, ctypes.ArgumentError, RuntimeError, subprocess.SubprocessError):
            # A missing driver, malformed local file or timeout is not a job failure.
            continue
    return result
