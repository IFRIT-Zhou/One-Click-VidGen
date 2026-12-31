"""Allowlisted facts from Tela, never a copy of its potentially private console output."""
from __future__ import annotations

import re

from .realita_media import C_LONG_RENDER_FRAMES, C_MAX_SECONDS, C_MAX_SOURCE_SECONDS

# Expected build, not proof of the installed files. engine_verified records the hash check.
ENGINE_BUILD = 'Tela-C-SM89:35c7edff4339:bc5ac8e8be32'
DUAL_ENGINE_BUILD = 'Tela-C-SM89+SM120:c95c9dc2d86b:e0eb77b41923'
LONG_ENGINE_BUILD = 'Tela-C-Long-SM89+SM120:3310fd2f140a:6c224c0a35ad'
MAX_PARTS = 30
_MAX_CHUNKS = (C_LONG_RENDER_FRAMES - 5) // 17 + 1
_STAGES = {
    'launch': '启动引擎',
    'model': '解析模型配置',
    'dit_load': '加载 DiT 权重',
    'schedule': '配置采样计划',
    'text_encode': '准备文本编码',
    'encode': '检查素材编码缓存',
    'audio': '准备原声参考',
    'window_plan': '规划采样窗口',
    'dit_plan': '规划 DiT 显存分配',
    'dit_ready': '已配置 DiT 分块加载',
    'sampling': '分窗采样',
    'upscale': '放大画面',
    'handoff': '高清接力',
    'stream': '高清细化',
    'decode': '解码画面',
    'clip': '写出视频',
}
_ERRORS = {
    'desktop_preflight': '本机显卡或 WSL 状态复核未通过，尚未启动引擎',
    'launch': '未能启动本地引擎进程',
    'tokenizer': '数字人分词器缺失或无法读取，请检查本地 Tela 的 runtime/tela/assets/qwen2-tokenizer 目录',
    'cuda_arch': 'CUDA 内核与当前显卡架构不匹配',
    'cuda_driver': 'CUDA 驱动或运行库不兼容',
    'cuda_oom': '引擎报告 GPU 显存不足（CUDA OOM）',
    'host_oom': '引擎报告系统内存分配失败',
    'oom': '引擎报告内存或显存不足（OOM）',
    'cuda_access': 'CUDA 设备内存访问异常',
    'cuda_device': '引擎未检测到可用的 CUDA 设备',
    'cuda_launch': 'CUDA 内核执行失败',
    'cuda_timeout': 'CUDA 内核运行超时',
    'cuda_hardware': 'CUDA 报告设备纠错或互连异常',
    'cuda_runtime': 'CUDA 运行时报告错误',
    'cuda_libraries': 'CUDA 计算库调用失败',
    'cublas_no_algorithm': 'cuBLASLt 未找到适用的矩阵计算算法',
    'win_virtual_alloc': 'Windows 分配虚拟内存失败',
    'stream_attention': '高清流式阶段无法使用预期的注意力计算路径',
    'stream_plan': '高清流式阶段的计算计划与输入不匹配',
    'disk_full': '引擎报告磁盘空间不足',
    'win_dependency': 'Windows 无法加载引擎依赖库或入口点',
    'win_access': 'Windows 报告引擎进程内存访问冲突',
    'win_instruction': 'Windows 报告引擎进程非法指令',
    'win_crash': 'Windows 报告引擎进程异常终止',
    'ledger_mismatch': '引擎已退出，但生成记录未通过校验',
    'unknown_exit': '引擎异常退出，尚不能确定原因',
}
_WINDOWS_CODES = {
    0xC0000005: 'win_access', 0xC000001D: 'win_instruction',
    0xC0000017: 'host_oom', 0xC000012D: 'host_oom',
    0xC0000135: 'win_dependency', 0xC0000139: 'win_dependency',
    0xC0000374: 'win_crash', 0xC0000409: 'win_crash',
}
_SIGNATURES = (
    ('tokenizer', r'\btokenizer not found\b|\btokenizer: (?:cannot open|failed reading|malformed|empty vocab)\b'),
    ('cuda_arch', r'no kernel image is available|invalid device function|cudaErrorNoKernelImageForDevice|'
                  r'CUDA_ERROR_NO_BINARY_FOR_GPU|cudaErrorInvalidDeviceFunction|CUBLAS_STATUS_ARCH_MISMATCH|'
                  r'requires a build with Blackwell sm_120/sm_121 support|'
                  r'(?:not |un)supported on compute capability'),
    ('cuda_driver', r'CUDA driver version is insufficient|cudaErrorInsufficientDriver|'
                    r'cudaErrorSystemDriverMismatch|CUDA_ERROR_SYSTEM_DRIVER_MISMATCH|'
                    r'CUDA_ERROR_(?:UNSUPPORTED_PTX_VERSION|JIT_COMPILER_NOT_FOUND|COMPAT_NOT_SUPPORTED_ON_DEVICE)|'
                    r'cudaError(?:JitCompilerNotFound|CompatNotSupportedOnDevice)|'
                    r'forward compatibility was attempted on non supported HW|'
                    r'Heap: (?:cannot load (?:nvcuda|libcuda)|missing CUDA driver symbol)|'
                    r'PTX was compiled with an unsupported toolchain|cudaErrorUnsupportedPtxVersion'),
    ('cuda_device', r'no CUDA-capable device|cudaErrorNoDevice|CUDA_ERROR_NO_DEVICE|invalid device ordinal'),
    ('cuda_access', r'an illegal memory access was encountered|cudaErrorIllegalAddress|CUDA_ERROR_ILLEGAL_ADDRESS|'
                    r'CUDA_ERROR_MISALIGNED_ADDRESS|cudaErrorMisalignedAddress'),
    ('cuda_timeout', r'launch timed out and was terminated|CUDA_ERROR_LAUNCH_TIMEOUT|cudaErrorLaunchTimeout'),
    ('cuda_hardware', r'uncorrectable ECC error|cudaError(?:ECC|Nvlink)Uncorrectable|'
                      r'CUDA_ERROR_(?:ECC|NVLINK)_UNCORRECTABLE'),
    ('cuda_oom', r'cudaErrorMemoryAllocation|CUDA_ERROR_OUT_OF_MEMORY|CUDA(?: error)?:? out of memory|'
                 r'\bGPU \d{1,3}(?: \([^\r\n]{1,128}\))? out of memory'),
    ('host_oom', r'std::bad_alloc|paging file is too small|out of host memory|insufficient pinned host memory'),
    ('oom', r'out of memory'),
    ('cuda_launch', r'unspecified launch failure|cudaErrorLaunchFailure|cudaErrorLaunchOutOfResources|'
                    r'too many resources requested for launch|CUDA_ERROR_LAUNCH_(?:FAILED|OUT_OF_RESOURCES)'),
    ('cublas_no_algorithm', r'cuBLASLt has no algorithm for\b'),
    ('cuda_libraries', r'\b(?:CUBLAS|CUDNN)_STATUS_(?:ALLOC_FAILED|EXECUTION_FAILED|NOT_SUPPORTED|INTERNAL_ERROR)'),
    ('stream_attention', r'FP8 path unavailable|stream lab: missed attention dispatch|H3 history: invalid attention workspace'),
    ('stream_plan', r'stream lab: (?:incompatible execution plan|unexpected prefix lengths|chunk exceeds capacity)|'
                    r'H3 history exceeds bridge context|stream (?:reference size|grid) mismatch|'
                    r'invalid H3 latent grid or prompt boundaries'),
    ('disk_full', r'no space left on device|not enough space on the disk'),
    ('cuda_runtime', r'\bCUDA_ERROR_[A-Z_]+\b|\bcudaError[A-Z][a-zA-Z]+\b|\bCUDA error:\s*invalid argument|'
                     r'device kernel image is invalid|the provided PTX was invalid'),
)

# Tela emits numeric rather than symbolic statuses for its cuBLASLt wrapper.
_BLAS_STATUS = re.compile(
    r'\b(?:cublasLt(?:Create|Matmul(?:PreferenceCreate|DescCreate)?|MatrixLayoutCreate)|'
    r'PREF_WORKSPACE|PREF_ALIGNMENT|TRANSA|TRANSB|FAST_ACCUM|EPILOGUE|BIAS_DATA_TYPE|'
    r'BIAS_POINTER|BATCH_COUNT|BATCH_OFFSET) failed with status ([1-9][0-9]{0,2})\b', re.I)
_VIRTUAL_ALLOC = re.compile(
    r'\bVirtualAlloc of ([0-9]{1,19}) bytes failed \(win32 error ([0-9]{1,10}), avail_commit=([0-9]{1,19})\)', re.I)

# Attribute an unclassified terminal error to a subsystem only when the text
# identifies it. Never retain exception text or user paths.
_SOURCES = {
    'tokenizer': ('数字人分词器', r'\btokenizer(?: not found\b|:)'),
    'cuda': ('CUDA', r'\b(?:CUDA_ERROR_[A-Z_]+|cudaError[A-Za-z]+|cuda[A-Za-z]+\(|CUDA error:|Heap: )'),
    'blas': ('cuBLASLt', r'\b(?:cuBLASLt|dense_gemm:|CUBLAS_STATUS_)'),
    'host': ('系统内存', r'\b(?:alloc_host(?:_huge)?:|VirtualAlloc of )'),
    'text': ('文本编码', r'\b(?:text_encoder|qwen3vl|text_weights)(?::|\.cpp:)'),
    'attention': ('注意力计算', r'\b(?:attend|dense attention|Spark|H3 history):'),
    'sampler': ('采样器', r'\b(?:sampler|step_sampler|pack_windows|dit_sampler\.cpp|dit_windowed\.cpp):'),
    'stream': ('高清流式计算', r'\b(?:stream lab|latent-upscaler|latent_upscaler\.cpp):'),
    'media': ('音视频编解码', r'\b(?:ffmpeg|ffprobe|audio_vae|video_vae)(?: failed|\.cpp:|:)'),
    'input': ('输入检查', r'\b(?:inputs|geometry\.cpp):'),
}


def stage_label(stage):
    return _STAGES.get(stage, '') if isinstance(stage, str) else ''


def error_label(code):
    return _ERRORS.get(code, '') if isinstance(code, str) else ''


def source_label(source):
    return _SOURCES[source][0] if isinstance(source, str) and source in _SOURCES else ''


# Tela check.cpp formats CUDA failures as <build path>:<line>: <expr>: <message>.
# Keep only known source basenames, never arbitrary file names or the expression.
_UNITS = (
    'arena.cpp', 'heap.cpp', 'check.cpp', 'pipeline.cpp', 'encode.cpp', 'pack.cpp',
    'dit.cpp', 'dit_sampler.cpp', 'dit_windowed.cpp', 'dit_weights.cpp', 'dit_branch.cpp',
    'dit_graph.cpp', 'dit_embed.cu', 'video_vae.cpp', 'video_vae_encode.cpp', 'audio_vae.cpp',
    'linear.cpp', 'int8.cu', 'int8_groupwise.cu', 'dense.cu', 'dense.cpp', 'spark.cpp',
)
_LOCATION = re.compile(r'(?:^|[\\/])([a-z0-9_]{1,32}\.(?:cpp|cu)):([1-9][0-9]{0,4}): ')
_FLAGS = ('components_verified', 'engine_verified', 'engine_started', 'engine_killed',
          'trial16', 'low_vram', 'ledger_verified', 'log_readable', 'log_empty', 'has_tela_error', 'dit_tight_vram')
_NUMBERS = {
    # Selection and delivery cover the whole job; native counters cover just one render.
    'start_ms': C_MAX_SOURCE_SECONDS * 1000 - 1, 'duration_ms': C_MAX_SECONDS * 1000,
    'target_frames': C_MAX_SECONDS * 24, 'frames': C_LONG_RENDER_FRAMES, 'gpu_free_mib': 1048576,
    'gpu_utilization_pct': 100,
    'gpu_min_free_mib': 2**21, 'ram_min_available_mib': 2**26, 'commit_min_available_mib': 2**26,
    'resource_samples': 86400, 'native_line': 99999,
    'engine_elapsed_ms': 86400000, 'winerror': 0xFFFFFFFF, 'windows': 100, 'window_step': 4,
    'chunks': _MAX_CHUNKS, 'chunks_total': _MAX_CHUNKS, 'oom_free_mib': 1048576, 'oom_total_mib': 1048576,
    'cublas_status': 999, 'alloc_winerror': 0xFFFFFFFF, 'alloc_request_mib': 16777216, 'avail_commit_mib': 16777216,
    'dit_budget_mib': 1048576, 'dit_resident': 256, 'dit_blocks': 256, 'planned_windows': 100,
}
_ENUMS = {'engine_build': (ENGINE_BUILD, DUAL_ENGINE_BUILD, LONG_ENGINE_BUILD), 'engine_stage': _STAGES, 'engine_error': _ERRORS,
          'vram_budget': ('8gb', '10gb', '12gb', '16gb'), 'last_error_source': _SOURCES, 'native_unit': _UNITS}


def safe_fields(mapping):
    """Filter again on read, including when a local diagnostic was manually edited."""
    if not isinstance(mapping, dict):
        return {}
    facts = {k: mapping[k] for k in _FLAGS if type(mapping.get(k)) is bool}
    for k, limit in _NUMBERS.items():
        value = mapping.get(k)
        if type(value) is int and 0 <= value <= limit:
            facts[k] = value
    count, index = mapping.get('part_count'), mapping.get('part_index')
    if type(count) is int and 1 <= count <= MAX_PARTS:
        facts['part_count'] = count
    # The renderer may emit the index separately, after the full selection.
    if type(index) is int and 1 <= index <= facts.get('part_count', MAX_PARTS):
        facts['part_index'] = index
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


def _pre_sampling(lines, facts):
    # A second DiT configuration may be logged after the handoff. Keep the
    # first-pass configuration; a planned window is not a completed step.
    for line in lines:
        if line.startswith(('window_step ', 'latent_upscaler src=', 'native_handoff ', 'native_chunk ')):
            break
        if line.startswith('model checkpoint='):
            facts['engine_stage'] = 'model'
        elif line.startswith('dit_load budget_mib='):
            facts['engine_stage'] = 'dit_load'
            budget = re.match(r'dit_load budget_mib=([0-9]{1,7})\b', line)
            if budget:
                facts['dit_budget_mib'] = int(budget[1])
        elif line.startswith('schedule source='):
            facts['engine_stage'] = 'schedule'
        elif line.startswith(('text_encoder prefix=', 'text_encoder prompt_cache=', 'text_weights host=')):
            facts['engine_stage'] = 'text_encode'
        elif line.startswith('cache prompt='):
            facts['engine_stage'] = 'encode'
        elif line.startswith('audio_refs count='):
            facts['engine_stage'] = 'audio'
        elif line.startswith('context_window mode='):
            facts['engine_stage'] = 'window_plan'
            windows = re.search(r'\bwindows=([1-9][0-9]{0,2})\b', line)
            if windows:
                facts['planned_windows'] = int(windows[1])
        elif line.startswith('dit_stream warning: tight VRAM even at resident=0'):
            facts.update(engine_stage='dit_plan', dit_tight_vram=True)
        elif line.startswith('dit_stream resident='):
            facts['engine_stage'] = 'dit_ready'
        else:
            continue
        if line.startswith(('dit_load ', 'dit_stream resident=')):
            blocks = re.search(r'\bresident=([0-9]{1,3})/([0-9]{1,3})\b', line)
            if blocks:
                resident, count = map(int, blocks.groups())
                if 0 < count <= 256 and resident <= count:
                    facts.update(dit_resident=resident, dit_blocks=count)


def _failure(lines, facts):
    # The renderer's final "tela:" exception takes priority over earlier
    # warnings and recovered failures. Legacy runs may lack that prefix.
    terminal = next((s for s in reversed(lines) if s.startswith('tela: ')), None)
    if terminal is not None:
        facts['has_tela_error'] = True
        message = terminal.removeprefix('tela: ')
        location = _LOCATION.search(message)
        if location and location[1] in _UNITS:
            facts.update(native_unit=location[1], native_line=int(location[2]))
            message = message[location.end():]
        for name, (_, pattern) in _SOURCES.items():
            if re.search(pattern, message, re.I):
                facts['last_error_source'] = name
                break
    else:
        message = '\n'.join(s for s in lines if not re.match(
            r'(?:model |prompt[:= ]|warning:|dit_stream warning:|\[tela:perf\])', s, re.I))
    status = _BLAS_STATUS.search(message)
    if status:
        facts.update(last_error_source='blas', cublas_status=int(status[1]))
        return 'cuda_libraries'
    alloc = _VIRTUAL_ALLOC.search(message)
    if alloc:
        size, winerror, available = map(int, alloc.groups())
        facts.update(last_error_source='host', alloc_request_mib=(size + 1048575) >> 20,
                     alloc_winerror=winerror, avail_commit_mib=available >> 20)
        return 'win_virtual_alloc'
    for key, pattern in _SIGNATURES:
        if re.search(pattern, message, re.I):
            if key == 'cuda_oom':
                match = re.search(r'out of memory: ([0-9]{1,3}\.[0-9]) / ([0-9]{1,3}\.[0-9]) GiB free', message, re.I)
                if match:
                    free, total = map(float, match.groups())
                    if 0 <= free <= total:
                        facts.update(oom_free_mib=round(free * 1024), oom_total_mib=round(total * 1024))
            return key
    facts.update(log_empty=not any(s.strip() for s in lines), has_tela_error=terminal is not None)
    return 'unknown_exit'


def summarize(trace, code, *, killed=False):
    """Use only fixed stage markers, bounded counters and known error signatures."""
    trace = trace if isinstance(trace, str) else ''
    facts = dict(engine_exit_code=code, engine_killed=killed, engine_stage='launch')
    lines = trace.splitlines()
    _pre_sampling(lines, facts)
    steps = re.findall(r'^window_step phase=joint step=([1-4])/4 windows=([1-9][0-9]{0,2})\b', trace, re.M)
    if steps:
        step, windows = steps[-1]
        facts.update(engine_stage='sampling', window_step=int(step), windows=int(windows))
    if re.search(r'^latent_upscaler src=', trace, re.M):
        facts.update(engine_stage='upscale')
    if re.search(r'^native_handoff low_windows=', trace, re.M):
        facts.update(engine_stage='handoff')
    chunks = re.findall(r'^native_chunk ([1-9][0-9]{0,2})/([1-9][0-9]{0,2})\b', trace, re.M)
    if chunks:
        i, total = map(int, chunks[-1])
        if i <= total <= _NUMBERS['chunks_total']:
            facts.update(engine_stage='stream', chunks=i, chunks_total=total)
    if re.search(r'^(?:native_stream mode=|decode video_vae:)', trace, re.M):
        facts.update(engine_stage='decode')
    if re.search(r'^(?:clip [^\r\n]* )?out=raw\.mp4 hit=0\b', trace, re.M):
        facts.update(engine_stage='clip')
    # An intentional kill (cancellation, timeout or lease recall) is not an engine crash.
    if not killed and type(code) is int and code:
        facts['engine_error'] = _WINDOWS_CODES.get(code & 0xFFFFFFFF) or _failure(lines, facts)
    return safe_fields(facts)
