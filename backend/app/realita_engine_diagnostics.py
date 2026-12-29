"""Allowlisted facts from Tela, never a copy of its potentially private console output."""
from __future__ import annotations

import re

# Expected build, not proof of the installed files. engine_verified records the hash check.
ENGINE_BUILD = 'Tela-C-SM89:35c7edff4339:bc5ac8e8be32'
_STAGES = {
    'launch': '启动引擎',
    'sampling': '分窗采样',
    'upscale': '放大画面',
    'handoff': '高清接力',
    'stream': '高清细化',
    'decode': '解码画面',
    'clip': '写出视频',
}
_ERRORS = {
    'launch': '未能启动本地引擎进程',
    'cuda_arch': 'CUDA 内核与当前显卡架构不匹配',
    'cuda_driver': 'CUDA 驱动或运行库不兼容',
    'cuda_oom': '引擎报告 GPU 显存不足',
    'host_oom': '引擎报告系统内存分配失败',
    'oom': '引擎报告内存或显存不足',
    'cuda_access': 'CUDA 设备内存访问异常',
    'cuda_device': '引擎未检测到可用的 CUDA 设备',
    'cuda_launch': 'CUDA 内核执行失败',
    'cuda_libraries': 'CUDA 计算库调用失败',
    'stream_attention': '高清流式阶段无法使用预期的注意力计算路径',
    'stream_plan': '高清流式阶段的计算计划与输入不匹配',
    'disk_full': '引擎报告磁盘空间不足',
    'win_dependency': 'Windows 无法加载引擎依赖库或入口点',
    'win_access': 'Windows 报告引擎进程内存访问冲突',
    'win_instruction': 'Windows 报告引擎进程非法指令',
    'win_crash': 'Windows 报告引擎进程异常终止',
    'ledger_mismatch': '引擎已退出，但流式生成记录未通过校验',
    'unknown_exit': '引擎异常退出，尚不能确定原因',
}
_WINDOWS_CODES = {
    0xC0000005: 'win_access', 0xC000001D: 'win_instruction',
    0xC0000017: 'host_oom', 0xC000012D: 'host_oom',
    0xC0000135: 'win_dependency', 0xC0000139: 'win_dependency',
    0xC0000374: 'win_crash', 0xC0000409: 'win_crash',
}
_SIGNATURES = (
    ('cuda_arch', r'no kernel image is available|invalid device function|cudaErrorNoKernelImageForDevice|'
                  r'CUDA_ERROR_NO_BINARY_FOR_GPU|cudaErrorInvalidDeviceFunction|CUBLAS_STATUS_ARCH_MISMATCH|'
                  r'(?:not |un)supported on compute capability'),
    ('cuda_driver', r'CUDA driver version is insufficient|cudaErrorInsufficientDriver|'
                    r'cudaErrorSystemDriverMismatch|CUDA_ERROR_SYSTEM_DRIVER_MISMATCH|'
                    r'PTX was compiled with an unsupported toolchain|cudaErrorUnsupportedPtxVersion'),
    ('cuda_device', r'no CUDA-capable device|cudaErrorNoDevice|CUDA_ERROR_NO_DEVICE'),
    ('cuda_access', r'an illegal memory access was encountered|cudaErrorIllegalAddress|CUDA_ERROR_ILLEGAL_ADDRESS'),
    ('cuda_oom', r'cudaErrorMemoryAllocation|CUDA_ERROR_OUT_OF_MEMORY|CUDA(?: error)?:? out of memory|'
                 r'\bGPU \d{1,3}(?: \([^\r\n]{1,128}\))? out of memory'),
    ('host_oom', r'std::bad_alloc|paging file is too small|out of host memory|insufficient pinned host memory'),
    ('oom', r'out of memory'),
    ('cuda_launch', r'unspecified launch failure|cudaErrorLaunchFailure|cudaErrorLaunchOutOfResources'),
    ('cuda_libraries', r'\b(?:CUBLAS|CUDNN)_STATUS_(?:ALLOC_FAILED|EXECUTION_FAILED|NOT_SUPPORTED|INTERNAL_ERROR)'),
    ('stream_attention', r'FP8 path unavailable|stream lab: missed attention dispatch|H3 history: invalid attention workspace'),
    ('stream_plan', r'stream lab: (?:incompatible execution plan|unexpected prefix lengths|chunk exceeds capacity)|'
                    r'H3 history exceeds bridge context|stream (?:reference size|grid) mismatch'),
    ('disk_full', r'no space left on device|not enough space on the disk'),
)


def stage_label(stage):
    return _STAGES.get(stage, '') if isinstance(stage, str) else ''


def error_label(code):
    return _ERRORS.get(code, '') if isinstance(code, str) else ''


_FLAGS = ('components_verified', 'engine_verified', 'engine_started', 'engine_killed',
          'trial16', 'low_vram', 'ledger_verified', 'log_readable')
_NUMBERS = {
    'frames': 1450, 'target_frames': 1440, 'duration_ms': 60000, 'gpu_free_mib': 1048576,
    'engine_elapsed_ms': 86400000, 'winerror': 0xFFFFFFFF, 'windows': 100, 'window_step': 4,
    'chunks': 100, 'chunks_total': 100, 'oom_free_mib': 1048576, 'oom_total_mib': 1048576,
}
_ENUMS = {'engine_build': (ENGINE_BUILD,), 'engine_stage': _STAGES, 'engine_error': _ERRORS,
          'vram_budget': ('12gb', '16gb')}


def safe_fields(mapping):
    """Filter again on read, including when a local diagnostic was manually edited."""
    if not isinstance(mapping, dict):
        return {}
    facts = {k: mapping[k] for k in _FLAGS if type(mapping.get(k)) is bool}
    for k, limit in _NUMBERS.items():
        value = mapping.get(k)
        if type(value) is int and 0 <= value <= limit:
            facts[k] = value
    code = mapping.get('engine_exit_code')
    if type(code) is int and -(1 << 31) <= code <= 0xFFFFFFFF:
        facts['engine_exit_code'] = code
    for k, choices in _ENUMS.items():
        if type(mapping.get(k)) is str and mapping[k] in choices:
            facts[k] = mapping[k]
    return facts


def emit(callback, **fields):
    if callback is not None:
        try:
            callback(**safe_fields(fields))
        except Exception:
            pass  # Saving optional diagnostics must never interrupt model execution.


def summarize(trace, code, *, killed=False):
    """Use only fixed stage markers, bounded counters and known error signatures."""
    facts = dict(engine_exit_code=code, engine_killed=killed, engine_stage='launch')
    steps = re.findall(r'^window_step phase=joint step=([1-4])/4 windows=([0-9]{1,2})\b', trace, re.M)
    if steps:
        step, windows = steps[-1]
        facts.update(engine_stage='sampling', window_step=int(step), windows=int(windows))
    if 'latent_upscaler src=' in trace:
        facts.update(engine_stage='upscale')
    if 'native_handoff low_windows=' in trace:
        facts.update(engine_stage='handoff')
    chunks = re.findall(r'^native_chunk ([0-9]{1,2})/([0-9]{1,2})\b', trace, re.M)
    if chunks:
        i, total = map(int, chunks[-1])
        if 1 <= i <= total:
            facts.update(engine_stage='stream', chunks=i, chunks_total=total)
    if 'native_stream mode=' in trace:
        facts.update(engine_stage='decode')
    if 'out=raw.mp4 hit=0' in trace:
        facts.update(engine_stage='clip')
    # An intentional kill (cancellation, timeout or lease recall) is not an engine crash.
    if not killed and type(code) is int and code:
        error = _WINDOWS_CODES.get(code & 0xFFFFFFFF)
        if not error:
            error = next((key for key, pattern in _SIGNATURES if re.search(pattern, trace, re.I)), 'unknown_exit')
        facts['engine_error'] = error
        if error == 'cuda_oom':
            match = re.search(r'out of memory: ([0-9]{1,3}\.[0-9]) / ([0-9]{1,3}\.[0-9]) GiB free', trace, re.I)
            if match:
                free, total = map(float, match.groups())
                if 0 <= free <= total:
                    facts.update(oom_free_mib=round(free * 1024), oom_total_mib=round(total * 1024))
    return safe_fields(facts)
