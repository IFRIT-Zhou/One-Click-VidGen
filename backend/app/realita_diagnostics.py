"""Private, bounded diagnostics for local Realita jobs. Never archive raw subprocess output."""
from __future__ import annotations

import io
import json
import os
import re
import stat
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

from . import realita_engine_diagnostics as engine, realita_system_info as system
from .realita_c import MAX_SEED
from .realita_media import canvas

LIMIT = 20
_MAX_BYTES = 48 * 1024
_ID = re.compile('[a-f0-9]{32}')
_STEP = re.compile(
    r'(?:第 ([1-9][0-9]?)/([1-9][0-9]?) 段 · )?'
    r'(?:准备生成|检查素材与原声|校验本机数字人组件与权重|等待本机显卡|确认显卡独占与节点状态|'
    r'复核本机显卡状态|正在加载数字人模型与原声|正在分窗采样|分窗采样 · 已完成 [1-4]/4 步|正在放大至 [0-9]{2,4} × [0-9]{2,4}|'
    r'高清细化 · 第 [0-9]{1,4}/[0-9]{1,4} 块|正在解码画面|合成原声并校验成片|正在生成|正在取消)'
)
_RESULTS = {'running': '运行中', 'completed': '已完成', 'failed': '生成失败', 'canceled': '已取消'}
RENDER_TIMEOUTS = {
    'render_stalled': '数字人引擎长时间未报告新进度，已停止。请释放显存和内存，或改用较短选段。',
    'render_limit': '数字人生成达到最长运行时限，已停止。请缩短选段或降低生成分辨率。',
}
_REASONS = {
    **RENDER_TIMEOUTS,
    'interrupted': '上次任务中断，未收到完成记录。',
    'elapsed': '显卡繁忙或生成超时。',
    'node': '节点协调或显卡独占检查未通过。',
    'terms': 'H3 使用条件已变化。',
    'publish': '成片保存失败。',
    'missing': '已交付的成片文件已移除。',
    'invalid': '组件、素材、资源检查或结果校验未通过。',
    'unexpected': '本机数字人任务异常结束。',
    'engine': '数字人引擎异常退出。',
}


def snapshot():
    try:
        return system.safe_fields(system.snapshot())
    except Exception:
        return {}  # A failed probe must never prevent rendering or exporting.


def _regular(path: Path, *, directory=False):
    try:
        info = path.lstat()
        mode = stat.S_ISDIR if directory else stat.S_ISREG
        return mode(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return False


def _folder(home: Path, *, create=False):
    directory = home / 'diagnostics'
    if not all(_regular(p, directory=True) for p in (home.parent, home)):
        raise OSError('invalid local job directory')
    if create:
        directory.mkdir(exist_ok=True)
    if not _regular(directory, directory=True):
        raise OSError('invalid diagnostic directory')
    return directory


def recent(home):
    try:
        paths = (p for p in _folder(home).glob('*.json') if _ID.fullmatch(p.stem) and _regular(p))
        return sorted(paths, key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        return []


def _bounded(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _valid_step(text):
    match = _STEP.fullmatch(text) if isinstance(text, str) else None
    return bool(match and (not match[1] or int(match[1]) <= int(match[2]) <= engine.MAX_PARTS))


def _validated(data, key):
    # Validate again on disk reads. Whitelist typed data only; no arbitrary log text.
    if (not isinstance(data, dict) or data.get('schema') != 1 or data.get('id') != key
            or not _ID.fullmatch(key) or not isinstance(data.get('size_id'), str)
            or data.get('status') not in _RESULTS
            or not isinstance(data.get('created_at'), str)
            or not isinstance(data.get('events'), list)):
        raise ValueError()
    created = datetime.fromisoformat(data['created_at']).isoformat(timespec='seconds')
    events = []
    for event in data['events'][:128]:
        if not isinstance(event, list) or len(event) != 3:
            continue
        ms, progress, text = event
        if _bounded(ms, 86400000) and _bounded(progress, 100) and _valid_step(text):
            events.append([ms, progress, text])
    size = canvas(data['size_id'])
    report = dict(schema=1, id=key, created_at=created, size_id=size.id,
                  width=size.width, height=size.height, status=data['status'],
                  native_width=size.native_width, native_height=size.native_height,
                  events=events, elapsed_ms=data['elapsed_ms'] if _bounded(data.get('elapsed_ms'), 86400000) else 0,
                  reason=data['reason'] if data.get('reason') in _REASONS else '',
                  system=system.safe_fields(data.get('system', {})), engine=engine.safe_fields(data.get('engine', {})))
    # Older tasks have no recorded seed. Do not infer one from current defaults.
    if (_bounded(data.get('seed'), MAX_SEED) and data['seed'] > 0
            and type(data.get('seed_locked')) is bool):
        report.update(seed=data['seed'], seed_locked=data['seed_locked'])
    return report


def restore(home, key, *, clip_path=None):
    """A persisted record is evidence of a past run, never authority to resume one."""
    if not _ID.fullmatch(key):
        return None
    try:
        path = _folder(home) / (key + '.json')
        if not _regular(path):
            return None
        with path.open('rb') as f:
            raw = f.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return None
        data = _validated(json.loads(raw), key)
        has_clip = _regular(clip_path if clip_path is not None else home / (key + '.mp4'))
        if data['status'] == 'running':
            if has_clip:
                data.update(status='completed', reason='')
            else:
                data.update(status='failed', reason='interrupted')
        elif data['status'] == 'completed' and not has_clip:
            data.update(status='failed', reason='missing')
        return data
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        return None


class Journal:
    def __init__(self, home, key, size_id, *, seed=None, seed_locked=None):
        self.home = home
        self.start = time.monotonic()
        self.data = dict(schema=1, id=key, size_id=size_id, status='running',
                         seed=seed, seed_locked=seed_locked,
                         created_at=datetime.now().astimezone().isoformat(timespec='seconds'),
                         engine={}, system={}, events=[[0, 0, '准备生成']], elapsed_ms=0, reason='')
        self.persisted = False

    def update(self, *, event=None, environment=None, result=None, metrics=None):
        data = self.data
        ms = int((time.monotonic() - self.start) * 1000)
        if event:
            text, progress = event
            if not _valid_step(text) or data['events'][-1][1:] == [progress, text]:
                return
            data['events'].append([ms, progress, text])
            if len(data['events']) > 128:
                del data['events'][1]
        if environment is not None:
            data['system'] = environment
        if metrics:
            fields = engine.safe_fields(metrics)
            previous = data['engine']
            if 'part_index' in fields and 'part_index' in previous and previous['part_index'] != fields['part_index']:
                # Do not report a previous render's successful exit or sampling counters for a failed launch.
                shared = ('start_ms', 'duration_ms', 'target_frames', 'part_count',
                          'components_verified', 'engine_verified', 'engine_build')
                data['engine'] = {k: previous[k] for k in shared if k in previous}
            data['engine'].update(fields)
        if result:
            data['status'], data['reason'] = result
        data['elapsed_ms'] = ms
        key = data['id']
        try:
            folder = _folder(self.home, create=True)
            payload = json.dumps(_validated(data, key), ensure_ascii=False).encode()
            path = folder / (key + '.json')
            # A transient replacement failure must not block later (especially final) snapshots.
            out = tempfile.NamedTemporaryFile(dir=folder, suffix='.tmp', delete=False)
            pending = Path(out.name)
            try:
                with out:
                    out.write(payload)
                os.replace(pending, path)
            finally:
                pending.unlink(missing_ok=True)
            self.persisted = True
            if result:
                for old in recent(self.home)[LIMIT:]:
                    old.unlink(missing_ok=True)
        except (OSError, TypeError, ValueError, AttributeError):
            self.persisted = False  # Keep the active session's in-memory report.

    def report(self):
        return _validated(self.data, self.data['id'])


def problem(data):
    label = engine.error_label(data['engine'].get('engine_error'))
    reason = data['reason']
    if reason in RENDER_TIMEOUTS or reason in {'interrupted', 'missing', 'node', 'publish', 'elapsed'}:
        return _REASONS[reason]
    return label or _REASONS.get(reason, '本机数字人任务未完成，请查看日志。')


def summary(data):
    item = {k: data[k] for k in ('id', 'status', 'size_id', 'width', 'height', 'created_at',
                                 'native_width', 'native_height')}
    item.update(diagnostics_available=True, stage=_RESULTS[data['status']])
    for field in ('start_ms', 'part_count', 'part_index'):
        if field in data['engine']:
            item[field] = data['engine'][field]
    if 'seed' in data:
        item.update(seed=data['seed'], seed_locked=data['seed_locked'])
    if data['events']:
        item['last_stage'] = data['events'][-1][2]
    if data['status'] == 'failed':
        item['error'] = problem(data)
    elif data['status'] == 'completed' and data['engine'].get('duration_ms'):
        item['duration'] = data['engine']['duration_ms'] / 1000
    return item


def lines(data):
    env, fields = data['system'], data['engine']
    version = env.get('release_id', '未知')
    result = [
        f"{data['created_at']} · OCV {version} · {data['width']}×{data['height']}",
        f"显卡：{env.get('gpu_name', '未获取')} · 驱动：{env.get('driver_version', '未获取')}",
    ]
    if 'gpu_free_mib' in env:
        result.append(f"任务开始时显存空闲 {env['gpu_free_mib']} MiB（非峰值）")
    size = canvas(data['size_id'])
    result.append(('四步单采 · 不做二次精修' if size.single_pass else 'Streaming 4+2') +
                  f' · {size.tier}')
    if 'seed' in data:
        result.append(f"Seed：{data['seed']}（{'锁定' if data['seed_locked'] else '随机'}）")
    if 'start_ms' in fields:
        selection = f"原声选段：从 {fields['start_ms'] / 1000:.3f} 秒开始"
        if 'duration_ms' in fields:
            selection += f"，时长 {fields['duration_ms'] / 1000:.3f} 秒"
        result.append(selection)
    if fields.get('part_count', 0) > 1:
        if 'part_index' in fields:
            result.append(f"分段生成：第 {fields['part_index']}/{fields['part_count']} 段（引擎数据仅对应本段）")
        else:
            result.append(f"分段生成：共 {fields['part_count']} 段")
    if (data['native_width'], data['native_height']) != (data['width'], data['height']):
        result.append(f"引擎画面：{data['native_width']}×{data['native_height']}，居中取景后等比缩放输出")
    if 'trial16' in fields:
        mode = '低显存模式' if fields.get('low_vram', fields['trial16']) else '常规模式'
        result.append(('单采模式' if size.single_pass else mode) +
                      ' · 引擎显存预算 ' + fields.get('vram_budget', '未知') + '（不是整卡占用上限）')
    if 'planned_windows' in fields:
        result.append(f"引擎计划窗口数：{fields['planned_windows']}")
    if fields.get('dit_tight_vram'):
        result.append('引擎报告显存紧张，模型常驻层数降至 0 仍有压力')
    if 'gpu_free_mib' in fields:
        result.append(f"引擎启动前空闲显存 {fields['gpu_free_mib']} MiB")
    if 'gpu_utilization_pct' in fields:
        result.append(f"引擎启动前 GPU 利用率 {fields['gpu_utilization_pct']}%（仅供参考）")
    minima = [f"{name} {fields[key]} MiB" for name, key in (
        ('空闲显存', 'gpu_min_free_mib'), ('可用内存', 'ram_min_available_mib'),
        ('可用提交额度', 'commit_min_available_mib')) if key in fields]
    if minima:
        result.append('运行期间整机采样最低值（非精确峰值）：' + '，'.join(minima))
    for ms, progress, name in data['events']:
        result.append(f'+{ms/1000:.1f} 秒 · {progress}% · {name}')
    stage = engine.stage_label(fields.get('engine_stage'))
    if stage:
        result.append('引擎最后阶段：' + stage)
    source = engine.source_label(fields.get('last_error_source'))
    if source:
        result.append('错误线索：' + source)
    if 'native_unit' in fields and 'native_line' in fields:
        result.append(f"引擎报错位置：{fields['native_unit']}:{fields['native_line']}")
    if 'cublas_status' in fields:
        result.append(f"cuBLAS 状态码：{fields['cublas_status']}")
    if 'alloc_winerror' in fields:
        result.append(f"Windows 分配错误码：{fields['alloc_winerror']}")
    if 'alloc_request_mib' in fields and 'avail_commit_mib' in fields:
        result.append(f"请求分配 {fields['alloc_request_mib']} MiB，可用提交额度 {fields['avail_commit_mib']} MiB")
    if fields.get('log_readable') is False:
        result.append('未能读取引擎日志')
    elif fields.get('log_empty'):
        result.append('引擎日志为空')
    if 'engine_exit_code' in fields:
        code = fields['engine_exit_code']
        result.append(f'引擎退出码：{code} (0x{code & 0xffffffff:08X})')
    result.append(f"+{data['elapsed_ms']/1000:.1f} 秒 · {_RESULTS[data['status']]}")
    if data['status'] == 'failed':
        result.append(problem(data))
    return result


def package(data):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('任务日志.txt', '\n'.join(lines(data)))
        z.writestr('任务诊断.json', json.dumps(data, ensure_ascii=False, indent=2))
        z.writestr('导出时环境.json', json.dumps(snapshot(), ensure_ascii=False, indent=2))
        z.writestr('说明.txt',
                   'OCV 数字人工作室 · 本机诊断\n'
                   '任务诊断.json 的 system 记录任务初期，engine 记录实际引擎参数与识别出的错误。'
                   '导出时环境是另一次快照，空闲显存不代表峰值；未获取的项目可能缺失。\n'
                   'trial16_code：builtin 内置，legacy_v1 旧补丁，mixed 混合，none 未检出，unknown 未知。'
                   '旧脚本存在或启动器上次更新版本不同，并不能单独证明降级。\n'
                   '包内不含原始引擎日志、素材、提示词或登录信息。请检查后自行分享。')
    return out.getvalue()
