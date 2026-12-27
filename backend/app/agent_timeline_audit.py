"""按已登记剪辑区间对账；不读取媒体、不核实来源真伪，也不判定动作是否拍对。"""
from __future__ import annotations

import math


_BASES = ('gen', 'lip', 'png', 'code', 'real', 'hold', 'static')


def _span(start, end) -> bool:
    return type(start) is int and type(end) is int and 0 <= start < end


def _add_interval(ranges: list[tuple[int, int]], start: int, end: int) -> int:
    """将 [start,end) 合并进有序不相交区间，返回本次新增的覆盖帧数。"""
    if not ranges or ranges[-1][1] < start:
        ranges.append((start, end))
        return end - start
    first = len(ranges)
    while first and ranges[first - 1][1] >= start:
        first -= 1
    last, old = first, 0
    while last < len(ranges) and ranges[last][0] <= end:
        left, right = ranges[last]
        old += right - left
        start, end = min(start, left), max(end, right)
        last += 1
    ranges[first:last] = [(start, end)]
    return end - start - old


def _reused_frames(main: list[dict], warnings: list[str]) -> int:
    """只拆主画面 gen 的放映时长；变速镜头按源区间重叠比例折算到输出帧。"""
    seen: dict[str, list[tuple[int, int]]] = {}
    unspecified = set()
    reused = 0
    for shot in main:
        if shot['base'] != 'gen':
            continue
        source = shot['source'].strip()
        start, end = shot.get('source_start'), shot.get('source_end')
        n = shot['end'] - shot['start']
        previous = source in seen
        ranges = seen.setdefault(source, [])
        if start is None:
            unspecified.add(source)
        else:
            added = _add_interval(ranges, start, end)
        if shot.get('reuse'):
            reused += n
        elif previous and source in unspecified:
            warnings.append(f"{shot['id']}：同源片段缺少源入出点，暂按复用统计。")
            reused += n
        elif start is not None:
            span = end - start
            reused += ((span - added) * n + span // 2) // span
    return reused


def audit_timeline(shots: list[dict], total_frames: int, fps: float) -> dict:
    """verified 仅表示登记足以统计。各类帧数按主画面互斥，参与率另含生成视频叠层。"""
    warnings: list[str] = []
    result = dict(verified=False, warnings=warnings, frames=dict.fromkeys(_BASES, 0),
                  generated_ratio=None, lip_ratio=None, participation_ratio=None,
                  reused_gen_frames=0, new_gen_frames=0)
    if not _span(0, total_frames) or type(fps) not in (int, float) or not math.isfinite(fps) or fps <= 0:
        warnings.append('未核验：请提供正整数总帧数和有效的正帧率。')
        return result
    if not isinstance(shots, list) or not shots:
        warnings.append('未核验：缺少实际剪辑时间线。')
        return result

    main, gen_intervals, seen_ids = [], [], set()
    for index, shot in enumerate(shots, 1):
        if not isinstance(shot, dict) or not isinstance(shot.get('id'), str) or not shot['id'].strip():
            warnings.append(f'未核验：第 {index} 条剪辑记录缺少有效编号。')
            continue
        sid, base, role = shot['id'].strip(), shot.get('base'), shot.get('role', 'main')
        if sid in seen_ids:
            warnings.append(f'未核验：剪辑记录编号 {sid} 重复。')
            continue
        seen_ids.add(sid)
        start, end = shot.get('start'), shot.get('end')
        a, b = shot.get('source_start'), shot.get('source_end')
        if not _span(start, end) or end > total_frames:
            warnings.append(f'未核验：{sid} 输出帧区间无效或越界。')
        elif (a is not None or b is not None) and not _span(a, b):
            warnings.append(f'未核验：{sid} 需要成对且有效的源入出点。')
        elif base not in _BASES or role not in ('main', 'overlay') or type(shot.get('reuse', False)) is not bool:
            warnings.append(f'未核验：{sid} 画面类型、图层或复用标记无效。')
        elif base not in ('code', 'hold') and not (isinstance(shot.get('source'), str) and shot['source'].strip()):
            warnings.append(f'未核验：{sid} 缺少素材来源。')
        else:
            if role == 'main':
                main.append(shot)
            if base == 'gen':
                gen_intervals.append((start, end))
    if warnings:
        return result

    main.sort(key=lambda shot: shot['start'])
    cursor = 0
    for shot in main:
        start = shot['start']
        if start != cursor:
            issue = '缺口' if start > cursor else '重叠'
            warnings.append(f"未核验：{shot['id']} 主画面{issue}，预期从第 {cursor} 帧开始，实际为 {start}。")
            return result
        cursor = shot['end']
    if cursor != total_frames:
        warnings.append(f'未核验：主画面缺口 [{cursor}, {total_frames})。')
        return result

    frames = result['frames']
    for shot in main:
        frames[shot['base']] += shot['end'] - shot['start']
    coverage = []
    participating = sum(_add_interval(coverage, a, b) for a, b in sorted(gen_intervals))
    reused = _reused_frames(main, warnings)
    result.update(verified=True, generated_ratio=frames['gen'] / total_frames,
                  lip_ratio=frames['lip'] / total_frames, participation_ratio=participating / total_frames,
                  reused_gen_frames=reused, new_gen_frames=frames['gen'] - reused)
    return result
