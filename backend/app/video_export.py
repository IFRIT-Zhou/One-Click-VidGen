"""Local final assembly for dynamic-video projects."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import tempfile
import base64
from contextvars import ContextVar
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from .subtitle_layout import normalize as normalize_layout, write_ass, ass_filter, font_file

from . import video_studio as studio
from .pipeline import (ffmpeg_binary, ffprobe_binary, probe_media_duration, _subtitle_filter_path,
                       persist_step_workflow_state, register_job_asset, store)

router = APIRouter(prefix='/api/video-studio')
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ExportRequest(BaseModel):
    intro_video_id: str | None = Field(default=None, max_length=180)
    outro_video_id: str | None = Field(default=None, max_length=180)
    revision: int
    use_video_audio: bool = True
    subtitle_layouts: dict | None = None


class LayoutPreviewRequest(BaseModel):
    subtitle_layouts: dict
    shot_id: str
    text: str = '从一段文字开始，让每个想法被看见。'
    video_render_variant: str = 'both'


def presentation(record, layouts=None, *, user_id=None):
    params = record.get('creation_parameters') or {}
    layout = normalize_layout(dict(
        video_orientation='portrait' if record.get('settings', {}).get('ratio') == '9:16' else 'landscape',
        subtitle_layouts=layouts if layouts is not None else params.get('subtitle_layouts', {})), user_id=user_id)
    width, height = _size(record)
    scale = height / layout['height']
    layout.update(width=width, height=height,
                  size=layout['size'] * scale, outline=layout['outline'] * scale)
    return layout


def frame_filter(layout):
    w, h, scale = layout['width'], layout['height'], layout['frame_scale']
    sw, sh = max(2, round(w*scale/2)*2), max(2, round(h*scale/2)*2)
    return (f'setpts=PTS-STARTPTS,scale={sw}:{sh}:force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1[placed];'
            f'color=c=black:s={w}x{h}:r=30[canvas];'
            f'[canvas][placed]overlay=x={w*layout["frame_x"]/100:.3f}-overlay_w/2:'
            f'y={h*layout["frame_y"]/100:.3f}-overlay_h/2:shortest=1,fps=30,format=yuv420p')


def _video_duration(source):
    """Use the video track, since container duration may belong to longer audio."""
    result = subprocess.run([ffprobe_binary(), '-v', 'error', '-select_streams', 'v:0',
                             '-show_entries', 'stream=duration', '-of', 'json', str(source)],
                            capture_output=True, text=True, check=True)
    streams = json.loads(result.stdout).get('streams', [])
    if not streams:
        raise ValueError(f'动态素材没有视频轨：{source.name}')
    try:
        duration = float(streams[0].get('duration', ''))
        if duration > 0:
            return duration
    except (TypeError, ValueError):
        pass
    # Some containers (notably MKV) omit stream duration. Packet timestamps
    # remain authoritative; do not silently revert to the audio/container.
    result = subprocess.run([ffprobe_binary(), '-v', 'error', '-select_streams', 'v:0',
                             '-show_packets', '-show_entries', 'packet=pts_time,duration_time',
                             '-of', 'json', str(source)], capture_output=True, text=True, check=True)
    spans = [(float(p['pts_time']), float(p.get('duration_time') or 0))
             for p in json.loads(result.stdout).get('packets', []) if 'pts_time' in p]
    if not spans:
        raise ValueError(f'无法读取动态素材的视频时长：{source.name}')
    duration = max(start + length for start, length in spans) - min(start for start, _ in spans)
    if duration <= 0:
        raise ValueError(f'动态素材视频时长无效：{source.name}')
    return duration


@router.post('/{identity}/layout-preview')
def layout_preview(identity: str, data: LayoutPreviewRequest, request: Request):
    user_id = int(studio.require_user(request)['id'])
    path = studio.directory(user_id, identity)
    record = studio.read(path)
    shot = next((s for s in record.get('shots', []) if s['id'] == data.shot_id), None)
    if not shot:
        raise HTTPException(404, '预览镜头不存在')
    try:
        source = _asset(path, shot.get('image') or shot.get('video'))
    except ValueError as exc:
        raise HTTPException(409, '此镜头尚无可用于预览的素材，请先生成或替换图片。') from exc
    layout = presentation(record, data.subtitle_layouts, user_id=user_id)
    with tempfile.TemporaryDirectory(prefix='ocv-layout-preview-') as folder:
        root = Path(folder)
        srt = root / 'preview.srt'
        srt.write_text('1\n00:00:00,000 --> 00:00:05,000\n'+data.text[:160]+'\n', encoding='utf-8')
        vf = frame_filter(layout)
        if data.video_render_variant != 'raw':
            try:
                ass = write_ass(srt, root / 'preview.ass', layout)
                vf += ',' + ass_filter(ass, layout, _subtitle_filter_path)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        output = root / 'frame.png'
        image_input = ['-loop', '1'] if shot.get('image') else []
        try:
            _run([ffmpeg_binary(), '-y', *image_input, '-i', str(source), '-vf', vf, '-frames:v', '1', str(output)], '布局预览', timeout=30)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(422, '本地布局预览未能完成，请检查素材或稍后重试；布局设置仍然保留。') from exc
        return dict(image='data:image/png;base64,'+base64.b64encode(output.read_bytes()).decode(),
                    engine='动态视频 / FFmpeg', width=layout['width'], height=layout['height'])


_export_trace = ContextVar('ocv_dynamic_export_trace', default=None)


def _run(command, label, timeout=None):
    completed = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', errors='replace',
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0, check=False, timeout=timeout)
    trace = _export_trace.get()
    if trace:
        from .diagnostics import redact_text
        warnings = [line for line in (completed.stderr or '').splitlines()
                    if re.search('warning|error|non.monoton|deprecated|invalid', line, re.I)]
        try:
            with trace.open('a', encoding='utf-8') as log:
                log.write(json.dumps(dict(stage=label, argv=[redact_text(s) for s in command],
                    exit_code=completed.returncode, warnings=[redact_text(s[:500]) for s in warnings[-8:]]),
                    ensure_ascii=False)+'\n')
        except OSError:
            pass  # Support evidence must not make an otherwise valid export fail.
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or 'unknown error').strip()[-3000:]
        raise RuntimeError(f'{label}失败：{detail}')


def _size(record):
    portrait = record.get('settings', {}).get('ratio') == '9:16'
    for shot in record.get('shots', []):
        frozen = shot.get('video_request') or {}
        if (shot.get('kind') == 'video' and shot.get('video_status') == 'completed'
                and shot.get('video') and frozen.get('backend') == 'cloud_h3'
                and (frozen.get('width'), frozen.get('height')) in {(2048, 1152), (1152, 2048)}):
            return (1152, 2048) if portrait else (2048, 1152)
    return (1080, 1920) if portrait else (1920, 1080)


def _safe_name(value):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', '_', str(value or '动态视频')).strip(' .')
    return value[:80] or '动态视频'


def _asset(path: Path, relative: str) -> Path:
    result = (path / str(relative)).resolve()
    if path.resolve() not in result.parents:
        raise ValueError('动态视频资产路径无效')
    if not result.is_file() or result.stat().st_size <= 0:
        raise ValueError(f'动态视频资产不存在：{relative}')
    return result


def _source(path, shot):
    dependency=(shot.get('video_request') or {}).get('transition_source')
    if shot.get('kind')=='video' and dependency is not None:
        from .vibe_transition_source import validate
        validate(path,shot['id'],dependency)
    relative = shot.get('video') if shot.get('kind') == 'video' else shot.get('image')
    if not relative:
        raise ValueError(f'镜头 {shot.get("id")} 缺少{"视频" if shot.get("kind") == "video" else "图片"}资产')
    return _asset(path, relative)


def _has_audio_stream(path: Path) -> bool:
    completed = subprocess.run(
        [ffprobe_binary(), '-v', 'error', '-select_streams', 'a:0',
         '-show_entries', 'stream=index', '-of', 'csv=p=0', str(path)],
        capture_output=True, text=True, encoding='utf-8', errors='replace', check=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    return completed.returncode == 0 and bool((completed.stdout or '').strip())


def _ass_colour(value, default):
    match = re.fullmatch(r'#?([0-9a-fA-F]{6})', str(value or ''))
    if not match:
        return default
    rgb = match.group(1)
    return '&H00' + rgb[4:6] + rgb[2:4] + rgb[0:2]


def _subtitle_style(record, height):
    params = record.get('creation_parameters') or {}
    orientation = 'portrait' if record.get('settings', {}).get('ratio') == '9:16' else 'landscape'
    defaults = dict(font='Microsoft YaHei', size=56 if orientation == 'portrait' else 36,
                    position=75 if orientation == 'portrait' else 95, color='#ffffff',
                    outline_color='#000000', outline=2, background=True, opacity=.75)
    defaults.update((params.get('subtitle_layouts') or {}).get(orientation) or {})
    font = str(defaults['font']).replace("'", '') or 'Microsoft YaHei'
    margin = max(10, round(height * max(0, 100-float(defaults['position'])) / 100))
    primary = _ass_colour(defaults['color'], '&H00FFFFFF')
    outline = _ass_colour(defaults['outline_color'], '&H00000000')
    border = 3 if defaults.get('background') else 1
    return (f"FontName={font},FontSize={float(defaults['size']):g},Bold=1,Alignment=2,MarginV={margin},"
            f"PrimaryColour={primary},OutlineColour={outline},BorderStyle={border},"
            f"Outline={float(defaults['outline']):g},Shadow=0")


def _vibe_export_issue(record):
    for index, shot in enumerate(record.get('shots', ()), 1):
        if shot.get('vibe_reserved'):
            return f'第 {index:02d} 镜已预留 Vibe 动效，请先预览并采用，或取消预留；不会按静图导出'
        if studio.has_vibe_output(shot) and (shot.get('audio_timing_adjustment') or {}).get('needs_review'):
            return f'第 {index:02d} 镜的配音或字幕时间轴已变，请先试看并确认沿用，或重新预览并采用 Vibe 动效'
    return None


def _render(path, record, *, user_id=None):
    trace = path / 'last_export_trace.log'
    try:
        trace.write_text('', encoding='utf-8')
    except OSError:
        trace = None
    token = _export_trace.set(trace)
    try:
        return _render_project(path, record, user_id=user_id)
    finally:
        _export_trace.reset(token)


def _render_project(path, record, *, user_id=None):
    if issue := _vibe_export_issue(record):
        raise ValueError(issue)
    path = path.resolve()
    output_root = PROJECT_ROOT / 'output' / (_safe_name(record['settings'].get('name')) + '_动态视频')
    work = path / 'export_work'
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    output_root.mkdir(parents=True, exist_ok=True)
    clips = []
    use_video_audio = bool((record.get('export_settings') or {}).get('use_video_audio', True))
    has_kept_audio = False
    layout = presentation(record, user_id=user_id)
    base_vf = frame_filter(layout)
    from .final_narration import visual_playback_range
    narration_duration = probe_media_duration(_asset(path, record['audio']))
    for index, shot in enumerate(record['shots'], 1):
        source = _source(path, shot)
        duration = visual_playback_range(record['shots'], index-1, narration_duration)['duration']
        clip = work / f'{index:04d}.mp4'
        command = [ffmpeg_binary(), '-y']
        if shot['kind'] == 'static':
            command += ['-loop', '1', '-i', str(source)]
        else:
            if shot.get('video_status') != 'completed':
                raise ValueError(f'第 {index} 镜动态片段尚未完成')
            command += ['-i', str(source)]
        vf = base_vf
        source_duration = duration
        if shot['kind'] == 'video':
            source_duration = _video_duration(source)
            # Preserve natural speed when the source is long enough: -t below
            # simply cuts at the new narration boundary.  If the narration is
            # longer than the generated clip, uniformly slow the clip instead
            # of freezing its last frame or forcing the user to regenerate it.
            if duration > source_duration + 0.03:
                stretch = duration / source_duration
                vf = f'setpts={stretch:.9f}*PTS,{base_vf}'
        from .presenter_mode import presenter_requested
        request = shot.get('video_request') or {}
        cloud_with_reference_audio = request.get('backend') == 'cloud_h3' and bool(request.get('reference_audio_file'))
        keep_source_audio = bool(use_video_audio and shot['kind'] == 'video' and not studio.has_vibe_output(shot)
                                 and not cloud_with_reference_audio
                                 and not presenter_requested(record.get('creation_parameters', {}), shot, record.get('references', []))
                                 and _has_audio_stream(source))
        if keep_source_audio:
            has_kept_audio = True
            audio_filter = 'aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo'
            if duration > source_duration + 0.03:
                tempo = source_duration / duration
                factors = []
                while tempo < 0.5:
                    factors.append(0.5)
                    tempo /= 0.5
                factors.append(tempo)
                audio_filter += ',' + ','.join(f'atempo={value:.9f}' for value in factors)
            command += ['-map', '0:v:0', '-map', '0:a:0', '-af', audio_filter + ',apad']
        else:
            command += ['-f', 'lavfi', '-t', f'{duration:.3f}', '-i', 'anullsrc=r=48000:cl=stereo',
                        '-map', '0:v:0', '-map', '1:a:0']
        # overlay/fps can drop the final decoded image at EOF (e.g. 29 out
        # of 30 frames for an exact 1 s clip). Pad just the boundary then trim.
        command += ['-t', f'{duration:.3f}', '-vf', vf + ',tpad=stop_mode=clone:stop_duration=0.1', '-c:v', 'libx264', '-preset', 'fast',
                    '-crf', '18', '-pix_fmt', 'yuv420p', '-r', '30', '-c:a', 'aac', '-b:a', '192k', str(clip)]
        _run(command, f'第 {index} 镜标准化')
        clips.append(clip)
    concat = work / 'concat.txt'
    concat.write_text('\n'.join("file '" + clip.as_posix().replace("'", "'\\''") + "'" for clip in clips), encoding='utf-8')
    assembled = work / 'assembled.mp4'
    concat_streams = [] if has_kept_audio else ['-map','0:v:0']
    _run([ffmpeg_binary(), '-y', '-f', 'concat', '-safe', '0', '-i', str(concat), *concat_streams, '-c', 'copy', str(assembled)], '镜头拼接')
    audio = _asset(path, record['audio'])
    raw = output_root / '最终视频_纯净版.mp4'
    # Normalizing two amix inputs attenuates narration even when the first
    # input is pure, synthetic silence. Vibe and stills use the actual master.
    if has_kept_audio:
        mix = ('[0:a:0]volume=0.65[effects];[1:a:0]volume=1.0[narration];'
               '[effects][narration]amix=inputs=2:duration=first:dropout_transition=0,'
               'alimiter=limit=0.95[mixed]')
        audio_args = ['-filter_complex', mix, '-map', '0:v:0', '-map', '[mixed]']
    else:
        audio_args = ['-map', '0:v:0', '-map', '1:a:0']
    end_args = ['-shortest'] if has_kept_audio else ['-t',f'{narration_duration:.6f}']
    _run([ffmpeg_binary(), '-y', '-i', str(assembled), '-i', str(audio), *audio_args,
          '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', *end_args, '-movflags', '+faststart', str(raw)], '配音与音效合成')
    srt = _asset(path, record.get('subtitles', 'assets/subtitles.srt'))
    shutil.copy2(srt, output_root / '最终字幕.srt')
    subtitled = output_root / '最终视频_字幕版.mp4'
    ass = write_ass(srt, work / 'subtitles.ass', layout)
    subtitle_filter = ass_filter(ass, layout, _subtitle_filter_path)
    _run([ffmpeg_binary(), '-y', '-i', str(raw), '-vf', subtitle_filter, '-c:v', 'libx264', '-preset', 'fast',
          '-crf', '18', '-pix_fmt', 'yuv420p', '-c:a', 'copy', '-movflags', '+faststart', str(subtitled)], '字幕版合成')
    shutil.copy2(audio, output_root / '配音.wav')
    (output_root / '动态分镜方案.json').write_text(json.dumps(record['shots'], ensure_ascii=False, indent=2), encoding='utf-8')
    expected = narration_duration
    actual = probe_media_duration(raw)
    if abs(actual - expected) > max(1.0, expected * .01):
        raise RuntimeError(f'成片时长校验失败：预期 {expected:.2f} 秒，实际 {actual:.2f} 秒')
    from .video_bookends import apply_bookends
    for target in (raw, subtitled):
        apply_bookends(target, path.parent.name, record.get('creation_parameters') or {})
    return output_root, raw, subtitled


def reconcile_source_job(record, user_id: int) -> bool:
    """Close the original guided task after its dynamic-video child is exported.

    Dynamic video has an independent editable project, but users still see the
    original guided task in the project list. Both records must converge on the
    same terminal state. This helper is idempotent and also repairs projects
    exported by builds from before the lifecycle bridge existed.
    """
    source_id = str((record.get('source_project') or {}).get('id') or '').strip()
    exported = record.get('export') if isinstance(record.get('export'), dict) else {}
    if record.get('status') != 'completed' or not source_id or not exported:
        return False
    job = store.get(source_id)
    if job is None or job.user_id != int(user_id) or not job.request.get('dynamic_video'):
        return False
    raw = Path(str(exported.get('raw') or '')).resolve()
    subtitled = Path(str(exported.get('subtitles') or '')).resolve()
    output_root = Path(str(exported.get('directory') or '')).resolve()
    if not raw.is_file() or not subtitled.is_file() or not output_root.is_dir():
        return False
    project_id = str(record.get('id') or '')
    artifacts = dict(job.artifacts or {})
    artifacts.update(
        video_with_subtitles=f'/api/video-studio/{project_id}/export/subtitles',
        video_raw=f'/api/video-studio/{project_id}/export/raw',
    )
    job.request['_dynamic_video_project_id'] = project_id
    # Keep the guided task's narration workspace stable.  Replacing this with
    # the final-video folder made later sentence-level TTS edits write into an
    # export directory that has no editable subtitle timeline.
    job.request['_dynamic_video_output_dir'] = output_root.name
    job.request['_step_mode_stage'] = 'completed'
    already_synced = (
        job.status == 'completed'
        and str(job.request.get('_step_mode_stage') or '') == 'completed'
        and job.artifacts.get('video_raw') == artifacts['video_raw']
        and job.artifacts.get('video_with_subtitles') == artifacts['video_with_subtitles']
    )
    if not already_synced:
        store.update(job, request=job.request, status='completed', step='completed', progress=100,
                     message='动态视频已完成，可预览、下载或继续精修', error=None,
                     artifacts=artifacts)
        persist_step_workflow_state(job, 'completed', message=job.message)
        store.update(job, request=job.request)
        store.log(job, f'动态视频项目 {project_id} 已完成，字幕版与纯净版已归入本任务。')
        # Register actual files for project history and support diagnostics.
        register_job_asset(job, subtitled, 'project_output',
                           {'dynamic_video': True, 'variant': 'subtitles', 'project_id': project_id})
        register_job_asset(job, raw, 'project_output',
                           {'dynamic_video': True, 'variant': 'raw', 'project_id': project_id})
    return True


def reconcile_completed_projects() -> int:
    """Repair lifecycle links for exports produced by older OCV builds."""
    repaired = 0
    if not studio.ROOT.is_dir():
        return repaired
    for user_dir in studio.ROOT.iterdir():
        if not user_dir.is_dir() or not user_dir.name.isdigit():
            continue
        for record_path in user_dir.glob('*/record.json'):
            try:
                record = json.loads(record_path.read_text(encoding='utf-8'))
                if reconcile_source_job(record, int(user_dir.name)):
                    repaired += 1
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                continue
    return repaired


def _worker(path, user_id):
    try:
        with studio.LOCK:
            record = studio.read(path)
        output_root, raw, subtitled = _render(path, record, user_id=user_id)
        with studio.LOCK:
            current = studio.read(path)
            current.update(status='completed', error='', revision=current['revision']+1,
                           export=dict(directory=str(output_root), raw=str(raw), subtitles=str(subtitled)))
            current['logs'].append('动态视频合成完成：已输出字幕版、纯净版、SRT、配音与分镜方案。')
            studio.save(path, current)
            finished = current.copy()
        try:
            reconcile_source_job(finished, user_id)
        except Exception as exc:
            # The dynamic result is valid even if bookkeeping is temporarily
            # unavailable. A later project GET/list call retries idempotently.
            with studio.LOCK:
                current = studio.read(path)
                current['logs'].append('来源任务状态暂未同步，将在下次打开项目时自动重试：' + str(exc)[:1200])
                studio.save(path, current)
    except Exception as exc:
        with studio.LOCK:
            current = studio.read(path)
            current.update(status='export_failed', error=str(exc)[:3000], revision=current['revision']+1)
            current['logs'].append('动态视频合成失败：' + current['error'])
            studio.save(path, current)
    finally:
        studio.ACTIVE.discard(str(path))


@router.post('/{identity}/export')
def start_export(identity: str, data: ExportRequest, request: Request):
    with studio.LOCK:
        user_id = int(studio.require_user(request)['id'])
        path = studio.directory(user_id, identity)
        record = studio.read(path)
        studio.editable(record, data.revision)
        try:
            font_file(presentation(record, data.subtitle_layouts, user_id=user_id))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        if record.get('video_waiting_queue') or any(shot.get('video_queued') or shot.get('video_waiting')
                                                   for shot in record.get('shots', [])):
            raise HTTPException(409, '请先完成或取消生成队列，再合成成片')
        # Switching an unfinished motion shot to static can leave this stage
        # unchanged even when every remaining motion clip is already complete.
        # Validate each shot's current kind/assets instead of requiring an
        # all-static project to escape the generation-ready stage.
        if record['status'] not in {'video_generation_ready', 'video_review', 'export_failed', 'completed'}:
            raise HTTPException(409, '请先完成全部动态镜头')
        if not record.get('shots'):
            raise HTTPException(409, '项目没有可合成的镜头')
        if issue := _vibe_export_issue(record):
            raise HTTPException(409, issue)
        missing = [shot['id'] for shot in record['shots'] if shot['kind']=='video' and shot.get('video_status')!='completed']
        if missing:
            raise HTTPException(409, f'仍有 {len(missing)} 个动态镜头未完成')
        for index, shot in enumerate(record['shots'], 1):
            if shot.get('design_needs_review'):
                raise HTTPException(409, f'第 {index:02d} 镜的设计修改尚未确认，请先核对')
            if shot.get('kind') == 'static' and shot.get('image_status') != 'completed':
                raise HTTPException(409, f'第 {index:02d} 镜的静态画面尚未完成')
            try:
                _source(path, shot)
            except ValueError as exc:
                raise HTTPException(409, f'第 {index:02d} 镜的素材不可用：{exc}') from exc
        if str(path) in studio.ACTIVE:
            raise HTTPException(409, '此任务正在处理')
        from .video_bookends import resolve_clips
        parameters = dict(record.get('creation_parameters') or {})
        for key in ('intro_video_id', 'outro_video_id'):
            if getattr(data, key) is not None:
                parameters[key] = getattr(data, key)
        try:
            resolve_clips(user_id, parameters)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, '片头片尾素材不可用，请重新上传') from exc
        record['creation_parameters'] = parameters
        studio.ACTIVE.add(str(path))
        if data.subtitle_layouts is not None:
            record.setdefault('creation_parameters', {})['subtitle_layouts'] = data.subtitle_layouts
        record.update(status='exporting', error='', revision=record['revision']+1,
                      export_settings={'use_video_audio': data.use_video_audio})
        record['logs'].append('开始合成动态视频：按字幕时长裁切动态片段并补齐静态镜头；' +
                              ('保留动态片段音效并与 TTS 配音混合。' if data.use_video_audio else '忽略动态片段原声，仅使用 TTS 配音。'))
        studio.save(path, record)
        threading.Thread(target=_worker, args=(path, user_id), daemon=True).start()
        return record


@router.get('/{identity}/export/{variant}')
def download(identity: str, variant: str, request: Request):
    path = studio.directory(studio.require_user(request)['id'], identity)
    record = studio.read(path)
    if variant not in {'raw', 'subtitles'} or not isinstance(record.get('export'), dict):
        raise HTTPException(404, '成片尚未生成')
    file = Path(record['export'][variant]).resolve()
    root = (PROJECT_ROOT / 'output').resolve()
    if root not in file.parents or not file.is_file():
        raise HTTPException(404, '成片文件不存在')
    return FileResponse(file, media_type='video/mp4', filename=file.name, content_disposition_type='inline')


@router.post('/{identity}/export/open')
def open_folder(identity: str, request: Request):
    path = studio.directory(studio.require_user(request)['id'], identity)
    record = studio.read(path)
    folder = Path((record.get('export') or {}).get('directory', '')).resolve()
    root = (PROJECT_ROOT / 'output').resolve()
    if root not in folder.parents or not folder.is_dir():
        raise HTTPException(404, '输出目录尚未生成')
    if os.name == 'nt':
        os.startfile(folder)  # type: ignore[attr-defined]
    return {'ok': True}
