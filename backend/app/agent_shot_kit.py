"""AI 自己做动效：镜头制作包、本机工具清单、AI 成片上传与验收。

强 AI（Claude、GPT 等）不需要 OCV 代为生成动效：OCV 把本镜素材整理进一个专用工作文件夹，
告诉 AI 本机有哪些工具，AI 自己做完后把成片传回；OCV 验收（时长、比例、黑帧、画面冻结）后放进镜头，
原片进入历史，可在「成片采用」或历史中切回。

- POST /api/video-studio/{id}/shots/{shot}/agent-kit：生成制作包（只写工作文件夹，不改项目）。
- GET  /api/agent/toolbox：本机工具清单（只读）。
- POST /api/video-studio/{id}/shots/{shot}/agent-clip：上传 AI 成片（multipart），验收通过才写入项目。
工作文件夹：workspace/agent_work/<用户>/<项目>/<镜头>/，MCP 入口默认允许从这里上传，无需另行授权。
"""
from __future__ import annotations

import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import threading
from types import SimpleNamespace

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, ConfigDict, Field

from . import video_studio as studio
from .image_layer_packs import owned_project
from .pipeline import ffmpeg_binary, ffprobe_binary

router = APIRouter(prefix='/api/video-studio')
toolbox_router = APIRouter(prefix='/api/agent')
PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORK_ROOT = PROJECT_ROOT / 'workspace' / 'agent_work'
FPS = 30
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
_SAFE = re.compile(r'^[A-Za-z0-9_-]{1,120}$')

RULES = [
    '输出无声 MP4（H.264，yuv420p，30fps），不要带音轨，配音由 OCV 在导出时统一加入。',
    '时长与本镜一致（target.duration 秒，误差不超过 0.3 秒）；更长会被裁掉，更短会被减速。',
    '画面比例与项目一致（target.width × target.height）；建议直接用这个分辨率输出。',
    '开头 1 秒内画面就要有内容，不要黑屏或空白等旁白念到才出现。',
    '不加背景音乐；字幕由 OCV 叠加，画面里不要再烧录本镜字幕。',
    '文字、数字和标识以核心分镜图为准，不要编造或改动数据；最后一帧回到核心分镜图的完整画面。',
    '要动的元素底下必须是真实背景：先用 ocv_video_agent_clean_background 让图像模型删除并补全，或抠出主体后重铺简单背景；'
    '都做不到就让该元素保持静止。禁止用模糊、涂抹、inpaint 或色块抹掉元素再让它出现。',
    '精致但不画蛇添足：不加原图没有的元素、不改构图、镜头默认固定、同时动的东西不超过 2–3 个、动作柔和。',
    '上传前逐帧自检（开头、元素出现前后、结尾），不能有模糊块、色块、残影、错位或文字发糊。详细要求见说明书「动效质量要求」。',
    '做好的文件放进 output/ 文件夹，再用 ocv_video_agent_clip_upload 上传；上传时 OCV 会自动验收。',
]


def _run(args, timeout=120):
    return subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace',
                          timeout=timeout, creationflags=_NO_WINDOW)


def _target_size(record):
    portrait = str((record.get('settings') or {}).get('ratio') or '16:9') == '9:16'
    return (1080, 1920) if portrait else (1920, 1080)


def _work_dir(user_id, identity, shot_id) -> Path:
    if not (_SAFE.fullmatch(str(identity)) and _SAFE.fullmatch(str(shot_id))):
        raise HTTPException(400, '项目或镜头编号无效')
    return WORK_ROOT / str(int(user_id)) / identity / shot_id


def _record(project):
    with studio.LOCK:
        return studio.read(project)


def _frame(src: Path, dest: Path, at_end=False):
    args = [ffmpeg_binary(), '-v', 'error', '-y']
    args += (['-sseof', '-0.1'] if at_end else ['-ss', '0']) + ['-i', str(src), '-frames:v', '1', str(dest)]
    return _run(args, 60).returncode == 0 and dest.is_file()


def _neighbor(project, record, index, offset, dest):
    """Continuity reference: the previous shot's last frame / the next shot's first frame."""
    shots = record.get('shots') or []
    j = index + offset
    if not 0 <= j < len(shots):
        return None
    shot = shots[j]
    clip = project / str(shot.get('video') or '') if shot.get('video') else None
    if shot.get('kind') == 'video' and clip and clip.is_file() and _frame(clip, dest, at_end=offset < 0):
        return {'file': dest.name, 'source': 'video', 'shot_id': shot.get('id')}
    try:
        image = studio._storyboard_image_path(project, shot)
    except Exception:  # noqa: BLE001
        image = None
    if image and Path(image).is_file():
        shutil.copyfile(image, dest.with_suffix(Path(image).suffix.lower()))
        return {'file': dest.with_suffix(Path(image).suffix.lower()).name, 'source': 'storyboard_image', 'shot_id': shot.get('id')}
    return None


@router.post('/{identity}/shots/{shot_id}/agent-kit')
def make_kit(identity: str, shot_id: str, request: Request):
    """Collect everything an AI needs to animate this shot itself. Writes only the work folder."""
    project = owned_project(request, identity)
    user = int(studio.require_user(request)['id'])
    record = _record(project)
    shots = record.get('shots') or []
    index = next((i for i, s in enumerate(shots) if s.get('id') == shot_id), None)
    if index is None:
        raise HTTPException(404, '分镜不存在')
    shot = shots[index]
    try:
        image = Path(studio._storyboard_image_path(project, shot))
    except Exception:  # noqa: BLE001
        image = None
    if not image or not image.is_file():
        raise HTTPException(409, '本镜还没有核心分镜图，请先出图')
    start, end = float(shot.get('start') or 0), float(shot.get('end') or 0)
    if end <= start:
        raise HTTPException(409, '本镜起止时间无效')
    audio = project / str(record.get('audio') or '')
    if not record.get('audio') or not audio.is_file():
        raise HTTPException(409, '项目还没有配音，无法生成制作包')
    folder = _work_dir(user, identity, shot_id)
    inputs, output = folder / 'inputs', folder / 'output'
    if inputs.exists():
        shutil.rmtree(inputs)
    inputs.mkdir(parents=True)
    output.mkdir(exist_ok=True)
    core = inputs / ('core' + image.suffix.lower())
    shutil.copyfile(image, core)
    # Exact slice of the final narration; padded with silence if the audio ends before the shot does.
    cut = _run([ffmpeg_binary(), '-v', 'error', '-y', '-ss', f'{start:.3f}', '-i', str(audio), '-af', 'apad',
                '-t', f'{end - start:.3f}', '-c:a', 'pcm_s16le', str(inputs / 'narration.wav')], 120)
    if cut.returncode != 0:
        raise HTTPException(500, '配音切片失败：' + (cut.stderr or '')[-300:])
    scenes = {s.get('slide_id'): s for s in record.get('scenes') or []}
    cues = []
    for sid in shot.get('slide_ids') or []:
        scene = scenes.get(sid) or {}
        if scene:
            cues.append({'id': sid, 'text': scene.get('text', ''),
                         'start': round(max(0.0, float(scene.get('start', start)) - start), 3),
                         'end': round(min(end, float(scene.get('end', end))) - start, 3)})
    previous = _neighbor(project, record, index, -1, inputs / 'previous_last.png')
    following = _neighbor(project, record, index, 1, inputs / 'next_first.png')
    try:
        from PIL import Image
        with Image.open(core) as im:
            image_size = list(im.size)
    except Exception:  # noqa: BLE001
        image_size = None
    width, height = _target_size(record)
    duration = round(end - start, 3)
    kit = {
        'kit_version': 1, 'created_at': time.time(), 'revision': record.get('revision'),
        'project': {'id': identity, 'name': (record.get('settings') or {}).get('name', ''),
                    'ratio': (record.get('settings') or {}).get('ratio', '16:9'), 'style': (record.get('settings') or {}).get('style', '')},
        'shot': {'id': shot_id, 'index': index + 1, 'count': len(shots), 'kind': shot.get('kind'),
                 'intent': shot.get('intent', ''), 'action': shot.get('action', ''),
                 'image_prompt': shot.get('image_prompt', ''), 'video_prompt': shot.get('video_prompt', ''),
                 'current_video': shot.get('video_status') == 'completed' and bool(shot.get('video'))},
        'target': {'width': width, 'height': height, 'fps': FPS, 'duration': duration,
                   'format': 'mp4 / H.264 / yuv420p / 无音轨'},
        'subtitles': cues,
        'files': {'folder': str(folder), 'core_image': str(core), 'core_image_size': image_size,
                  'narration': str(inputs / 'narration.wav'),
                  'previous_shot_last_frame': str(inputs / previous['file']) if previous else None,
                  'next_shot_first_frame': str(inputs / following['file']) if following else None,
                  'output_folder': str(output), 'suggested_output': str(output / 'clip.mp4')},
        'rules': RULES,
        'upload': {'operation': 'ocv_video_agent_clip_upload', 'local_path': str(output / 'clip.mp4'),
                   'form': {'revision': record.get('revision'), 'agent': '你的名字，如 Claude / GPT', 'method': '一句话说明做法'},
                   'note': '上传后 OCV 验收；不合格会退回原因，项目不变。'},
        'toolbox': 'ocv_agent_toolbox（本机 FFmpeg、Python 库、Remotion、字体，以及 OCV 锚定动效渲染器的用法）',
    }
    (folder / 'kit.json').write_text(json.dumps(kit, ensure_ascii=False, indent=1), encoding='utf-8')
    (folder / 'README.txt').write_text('本文件夹是 OCV 为本镜准备的 AI 制作包。\n说明见 kit.json；成片放进 output/，再用 '
                                       'ocv_video_agent_clip_upload 上传。\n\n要求：\n' + '\n'.join('- ' + r for r in RULES) + '\n',
                                       encoding='utf-8')
    return kit


# ---------------------------------------------------------------- toolbox

def _version(name):
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


@toolbox_router.get('/toolbox')
def toolbox(request: Request):
    """What this computer offers for making animation locally. Read-only."""
    studio.require_user(request)
    ffmpeg, ffprobe = ffmpeg_binary(), ffprobe_binary()
    python = PROJECT_ROOT / 'runtime' / 'python' / ('python.exe' if os.name == 'nt' else 'bin/python3')
    libraries = {name: _version(dist) for name, dist in (
        ('numpy', 'numpy'), ('opencv', 'opencv-python'), ('opencv_headless', 'opencv-python-headless'),
        ('pillow', 'Pillow'), ('imageio', 'imageio'), ('moviepy', 'moviepy'), ('scipy', 'scipy'))}
    remotion = PROJECT_ROOT / 'tools' / 'vibe_remotion'
    node = shutil.which('node')
    fonts_dir = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    cjk = [n for n in ('msyh.ttc', 'msyhbd.ttc', 'simhei.ttf', 'simsun.ttc', 'NotoSansSC-Regular.otf', 'SourceHanSansSC-Regular.otf')
           if (fonts_dir / n).is_file()]
    gpu = None
    smi = shutil.which('nvidia-smi')
    if smi:
        try:
            out = _run([smi, '--query-gpu=name,memory.total', '--format=csv,noheader'], 10)
            gpu = out.stdout.strip().splitlines()[:2] if out.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            gpu = None
    return {
        'ffmpeg': ffmpeg, 'ffprobe': ffprobe,
        'python': {'path': str(python) if python.is_file() else None, 'libraries': {k: v for k, v in libraries.items() if v},
                   'note': '这是 OCV 自带的 Python，可以直接用来写渲染脚本；不要往里安装或升级包。'},
        'node': node, 'remotion': {'path': str(remotion) if (remotion / 'package.json').is_file() else None,
                                   'ready': (remotion / 'node_modules').is_dir()},
        'fonts': {'folder': str(fonts_dir), 'cjk': cjk}, 'gpu': gpu,
        'anchored_renderer': {
            'what': 'OCV 的锚定原图动效渲染器：本机识别画面元素后逐步搭建、图表生长、数字滚动、随旁白高亮正在讲的内容（镜头固定不动），末帧与原图一致。',
            'usage': [f'"{python}" -m backend.app.vibe_anchored.cli analyze "<制作包文件夹>"',
                      f'"{python}" -m backend.app.vibe_anchored.cli cutout "<制作包文件夹>" [--box 名字:左,上,右,下 ...]   # 本机 RMBG 抠图，免费',
                      f'"{python}" -m backend.app.vibe_anchored.cli plan "<制作包文件夹>"   # 生成可编辑的 work/plan.json',
                      f'"{python}" -m backend.app.vibe_anchored.cli render "<制作包文件夹>" [--camera-only] [--camera still|push|follow]'],
            'cwd': str(PROJECT_ROOT),
            'note': '在 OCV 根目录运行；输出 output/anchored.mp4（无声）。你可以直接修改 work/plan.json（哪个元素在哪句字幕出现、'
                    'mentioned 表示旁白是否讲到）再渲染，相当于你亲自当导演；也可以完全不用它，自己写动画。镜头默认固定（扁平海报最合适）；push 缓慢推近，follow 跟随旁白看向讲到的内容（动得较多，只在用户想要时用）。',
        },
        'matting': [
            {'tool': '本机 RMBG（BiRefNet）', 'how': 'cli cutout <制作包> [--box 名字:左,上,右,下]', 'cost': '免费', 'best_for': '人物、按钮、图标、插画物件；按元素抠更准'},
            {'tool': '图层包', 'how': 'ocv_video_layer_pack_create', 'cost': '免费', 'best_for': '矩形/椭圆的卡片、按钮、面板，原像素裁出并给出去掉选区的底板'},
            {'tool': '辅助分割（ICAN Image 2.5）', 'how': 'ocv_image_studio_layer_matte', 'cost': '收费，需用户同意', 'best_for': '头发、半透明、边缘复杂的主体'},
            {'tool': '底板修补', 'how': 'ocv_image_studio_layer_plate_refine', 'cost': '收费，需用户同意', 'best_for': '图层包底板交给模型补全'},
            {'tool': '干净背景', 'how': 'ocv_video_agent_clean_background', 'cost': '1 张出图，需用户同意', 'best_for': '一次删掉多个要重建的元素并补全整张背景'},
        ],
        'work_root': str(WORK_ROOT),
    }


# ---------------------------------------------------------------- upload & acceptance

def _probe(path: Path) -> dict:
    out = _run([ffprobe_binary(), '-v', 'error', '-print_format', 'json', '-show_streams', '-show_format', str(path)], 60)
    if out.returncode != 0:
        raise HTTPException(422, {'code': 'AGENT_CLIP_REJECTED', 'reasons': ['无法读取视频文件，可能不是有效的 MP4']})
    return json.loads(out.stdout or '{}')


def _check_frames(path: Path, duration: float) -> tuple[list[str], list[str]]:
    """Black and frozen picture checks. Returns (problems, warnings)."""
    problems, warnings = [], []
    out = _run([ffmpeg_binary(), '-v', 'info', '-hide_banner', '-i', str(path), '-vf',
                'blackdetect=d=0.5:pix_th=0.08,freezedetect=n=0.003:d=2', '-an', '-f', 'null', '-'], 240)
    log = out.stderr or ''
    black = [(float(a), float(b)) for a, b in re.findall(r'black_start:([\d.]+) black_end:([\d.]+)', log)]
    black_total = sum(b - a for a, b in black)
    if duration and black_total > 0.5 * duration:
        problems.append(f'黑屏共 {black_total:.1f} 秒，超过一半时长')
    elif any(a < 0.05 and b > 1.0 for a, b in black):
        problems.append('开头超过 1 秒是黑屏，开头必须马上有画面')
    elif black_total > 0.5:
        warnings.append(f'有 {black_total:.1f} 秒黑屏')
    starts = [float(x) for x in re.findall(r'freeze_start: ([\d.]+)', log)]
    ends = [float(x) for x in re.findall(r'freeze_end: ([\d.]+)', log)]
    frozen = sum(max(0.0, (ends[i] if i < len(ends) else duration) - s) for i, s in enumerate(starts))
    if duration and frozen > 0.9 * duration:
        problems.append('几乎全程画面静止，不像动态片段（如果就是想要静态，请把本镜设为静态画面）')
    elif frozen > 3:
        warnings.append(f'有约 {frozen:.1f} 秒画面完全静止')
    return problems, warnings


def accept_clip(path: Path, record: dict, shot: dict) -> dict:
    """Acceptance report for an uploaded AI clip. Raises 422 with all reasons when it does not pass."""
    info = _probe(path)
    video = next((s for s in info.get('streams', []) if s.get('codec_type') == 'video'), None)
    problems, warnings = [], []
    if not video:
        raise HTTPException(422, {'code': 'AGENT_CLIP_REJECTED', 'reasons': ['文件里没有视频画面']})
    width, height = int(video.get('width') or 0), int(video.get('height') or 0)
    duration = float(info.get('format', {}).get('duration') or video.get('duration') or 0)
    target = float(shot.get('end', 0)) - float(shot.get('start', 0))
    want_w, want_h = _target_size(record)
    if not width or not height:
        problems.append('读不到画面尺寸')
    elif abs(width / height - want_w / want_h) > 0.02:
        problems.append(f'画面比例 {width}×{height} 与项目 {want_w}×{want_h} 不一致')
    elif height < want_h * 0.66:
        warnings.append(f'分辨率 {width}×{height} 偏低，建议 {want_w}×{want_h}')
    if duration <= 0:
        problems.append('读不到视频时长')
    elif duration < target - 0.3:
        problems.append(f'时长 {duration:.2f} 秒，比本镜 {target:.2f} 秒短太多（导出时会被减速）')
    elif duration > target + 3:
        problems.append(f'时长 {duration:.2f} 秒，比本镜 {target:.2f} 秒长太多')
    elif duration > target + 0.3:
        warnings.append(f'时长 {duration:.2f} 秒比本镜长，导出时会裁掉末尾 {duration - target:.2f} 秒')
    if video.get('codec_name') not in {'h264', 'hevc'}:
        warnings.append(f'视频编码为 {video.get("codec_name")}，建议 H.264')
    if any(s.get('codec_type') == 'audio' for s in info.get('streams', [])):
        warnings.append('片段带音轨；导出默认只用 OCV 配音，请勿依赖片段里的声音')
    if not problems:
        p, w = _check_frames(path, duration)
        problems += p
        warnings += w
    report = {'width': width, 'height': height, 'duration': round(duration, 3), 'target_duration': round(target, 3),
              'codec': video.get('codec_name'), 'warnings': warnings}
    if problems:
        raise HTTPException(422, {'code': 'AGENT_CLIP_REJECTED', 'reasons': problems, 'report': report,
                                  'message': 'AI 成片未通过验收，项目未改变：' + '；'.join(problems)})
    return report


@router.post('/{identity}/shots/{shot_id}/agent-clip')
async def upload_agent_clip(identity: str, shot_id: str, request: Request, revision: int = Form(...),
                            agent: str = Form(default='', max_length=60), method: str = Form(default='', max_length=300),
                            file: UploadFile = File(...)):
    """Put an AI-made clip into this shot after acceptance. The current clip goes to history."""
    from . import video_generation as video
    project = owned_project(request, identity)
    if Path(file.filename or '').suffix.lower() != '.mp4':
        raise HTTPException(400, '只接受 MP4 视频')
    with studio.LOCK:
        record = studio.read(project)
        studio.editable(record, revision)
        if record.get('status') not in video.VIDEO_GENERATION_ENTRY_STAGES:
            raise HTTPException(409, '请在核心分镜图确认后（动态镜头检查或成片阶段）再上传 AI 成片')
        shot = studio._find_shot(record, shot_id)
        attempts = [int(shot.get('video_attempt') or 0)] + [int(h.get('video_attempt') or 0)
                                                           for h in shot.get('video_history') or [] if isinstance(h, dict)]
        attempt = max(attempts, default=0) + 1
        target_dir = video._asset(project, f'assets/videos/{shot_id}/attempt_{attempt:03d}')
        target_dir.mkdir(parents=True, exist_ok=False)
    temporary = target_dir / '.uploading.mp4'
    try:
        size = 0
        with temporary.open('wb') as stream:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > 1024 * 1024 * 1024:
                    raise HTTPException(413, '成片不能超过 1GB')
                stream.write(chunk)
        report = accept_clip(temporary, record, shot)
        output = target_dir / 'clip.mp4'
        temporary.replace(output)
        with studio.LOCK:
            latest = studio.read(project)
            studio.editable(latest, revision)
            live = studio._find_shot(latest, shot_id)
            previous_kind = live.get('kind')
            video._archive_current_video(project, live, 'AI 成片上传前保留的当前版本')
            name = (agent or 'AI').strip()[:60]
            live.update(kind='video', video_attempt=attempt, video_backend='agent', video_task_id='', video_state_file='',
                        video_request={'backend': 'agent', 'agent': name, 'method': method.strip()[:300],
                                       'filename': Path(file.filename or 'clip.mp4').name, 'duration': report['duration'],
                                       'use_duration': live.get('duration'), 'width': report['width'], 'height': report['height'],
                                       'previous_kind': previous_kind, 'acceptance': report},
                        video=str(output.relative_to(project.resolve())).replace('\\', '/'), video_status='completed',
                        video_error='', video_version=video._video_version(output), video_terminal=True,
                        video_resume_available=False, video_not_submitted=False, video_execution_started=True,
                        generation_duration=max(4, math.ceil(report['duration'])))
            if previous_kind != 'video':
                live['kind_adjustment'] = f'已采用 {name} 制作的动态片段（原为静态画面，可在「成片采用」切回）'
            live.pop('vibe_reserved', None)
            video._invalidate_export_after_video_choice(
                latest, f'{shot_id}：已放入 {name} 制作的动态片段（验收通过{("，提示：" + "；".join(report["warnings"])) if report["warnings"] else ""}）；原片已保留。')
            latest['revision'] += 1
            studio.save(project, latest)
            return {'ok': True, 'revision': latest['revision'], 'shot_id': shot_id, 'acceptance': report,
                    'video': live['video'], 'previous_kind': previous_kind}
    except BaseException:
        shutil.rmtree(target_dir, ignore_errors=True)
        raise
    finally:
        await file.close()


# ---------------------------------------------------------------- clean background (image model)

class Region(BaseModel):
    model_config = ConfigDict(extra='forbid')
    description: str = Field(min_length=1, max_length=200)
    box: list[float] = Field(min_length=4, max_length=4, description='归一化 [左,上,右,下]，0–1')
    text: str = Field(default='', max_length=200, description='若是文字，原样写出要删的文字')


class CleanBackgroundRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    remove: list[Region] = Field(min_length=1, max_length=24, description='要从画面里删掉、之后由你用动画重建的元素')
    keep: list[Region] = Field(default_factory=list, max_length=12, description='必须留在底图里的主体（人物、器官、插画等）')
    notes: str = Field(default='', max_length=500)
    confirm_cost: bool = False
    image_route_key: str | None = Field(default=None, max_length=200)


_clean_jobs: dict = {}
_clean_lock = threading.Lock()


def _box_ok(box):
    return all(0 <= v <= 1 for v in box) and box[0] < box[2] and box[1] < box[3]


def _clean_state(folder: Path) -> dict:
    try:
        return json.loads((folder / 'inputs' / 'clean_background.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'status': 'none'}


def _write_state(folder: Path, **state):
    (folder / 'inputs' / 'clean_background.json').write_text(json.dumps({**state, 'updated_at': time.time()},
                                                                         ensure_ascii=False), encoding='utf-8')


def _clean_worker(folder: Path, user: int, recipe: dict, config, route, core: Path):
    key = str(folder)
    try:
        from . import image_studio
        from .vibe_materials import generate_asset
        # The image pipeline only reads/writes inside the user's OCV media roots: stage the reference there.
        base = image_studio.ROOT.resolve() / str(user) / 'agent_kit_backgrounds'
        base.mkdir(parents=True, exist_ok=True)
        name = f'{folder.parent.name}_{folder.name}_{int(time.time())}'
        reference = base / (name + '_source.png')
        from PIL import Image as _Image
        with _Image.open(core) as im:
            im.convert('RGB').save(reference)
        core = reference
        out = base
        submitted = {}

        def on_submitted(identity):
            submitted['id'] = identity
            _write_state(folder, status='running', image_task=identity, message='图像模型处理中（通常 1–3 分钟）')
        from PIL import Image
        with Image.open(core) as im:
            canvas = list(im.size)
        result = generate_asset(user, recipe['prompt'], [core], out, name, None, background_canvas=canvas,
                                image_config=config, image_route=route, timeout=900, on_submitted=on_submitted)
        dest = folder / 'inputs' / 'clean_background.png'
        shutil.copyfile(result['path'], dest)
        _write_state(folder, status='completed', file=str(dest), image_task=result.get('studio_task_id') or submitted.get('id'),
                     message='干净背景已就绪；锚定渲染器会自动使用它，也可以在你自己的动画里当底图')
    except Exception as exc:  # noqa: BLE001 - reported to the agent, never touches the project
        _write_state(folder, status='failed', message=str(getattr(exc, 'detail', exc))[:500])
    finally:
        with _clean_lock:
            _clean_jobs.pop(key, None)


@router.post('/{identity}/shots/{shot_id}/agent-kit/clean-background', status_code=202)
def clean_background(identity: str, shot_id: str, data: CleanBackgroundRequest, request: Request):
    """Ask the project's image model to remove the listed elements from the core image and repaint behind them
    (OCV's stable deletion recipe), so the AI can rebuild those elements as animation without smears.
    One paid image request; result goes to the kit's inputs/clean_background.png."""
    project = owned_project(request, identity)
    user = int(studio.require_user(request)['id'])
    folder = _work_dir(user, identity, shot_id)
    if not (folder / 'kit.json').is_file():
        raise HTTPException(409, '请先用 agent-kit 生成本镜制作包')
    if not data.confirm_cost:
        raise HTTPException(409, '提取干净背景会调用 1 次本项目图像模型（可能计费），请征得用户同意后传 confirm_cost=true')
    for row in [*data.remove, *data.keep]:
        if not _box_ok(row.box):
            raise HTTPException(422, f'坐标无效：{row.description}（需为 0–1 的 [左,上,右,下]）')
    from .vibe_image_route import resolve
    try:
        config, route = resolve(project, user)
    except (ValueError, RuntimeError, KeyError) as exc:
        raise HTTPException(409, str(exc)) from None
    if data.image_route_key and data.image_route_key != route['key']:
        raise HTTPException(409, '本项目图像模型已改变，请重新确认后提交；未出图')
    spec = json.loads((folder / 'kit.json').read_text(encoding='utf-8'))
    core = Path(spec['files']['core_image'])
    from .vibe_layered import _background_recipe
    labels = [SimpleNamespace(text=r.text.strip(), box=[round(v, 4) for v in r.box]) for r in data.remove if r.text.strip()]
    retained = [{'name': r.description, 'source_box': [round(v, 4) for v in r.box], 'content_kind': 'illustration'} for r in data.keep]
    design = SimpleNamespace(subjects=[], labels=labels, background_retained=retained,
                             background_notes=(data.notes.strip() + '；' if data.notes.strip() else '') +
                             '保留原背景的底色、渐变、纹理、光效、粒子与未列出的装饰；保持原构图和色调，不重新设计背景。')
    edit = {'prompt': '同时移除下列将由动画重建的元素，按周围原背景自然补全，不留色块、模糊或残影。',
            'remove_regions': [{'description': r.description, 'region': [round(v, 4) for v in r.box]} for r in data.remove],
            'preserve_details': [r.description for r in data.keep]}
    recipe = _background_recipe(design, {'subjects': [], 'decorations': []}, advanced_subject_separation=False, edit_request=edit)
    key = str(folder)
    with _clean_lock:
        if key in _clean_jobs:
            raise HTTPException(409, '本镜干净背景正在生成，请等待完成，不要重复提交')
        _clean_jobs[key] = True
    (folder / 'clean_background_recipe.json').write_text(json.dumps(recipe, ensure_ascii=False, indent=1), encoding='utf-8')
    _write_state(folder, status='queued', route=route.get('label'), message='已提交给本项目图像模型')
    threading.Thread(target=_clean_worker, args=(folder, user, recipe, config, route, core), daemon=True).start()
    return {**_clean_state(folder), 'check_with': 'ocv_video_agent_clean_background_status'}


@router.get('/{identity}/shots/{shot_id}/agent-kit/clean-background')
def clean_background_status(identity: str, shot_id: str, request: Request):
    owned_project(request, identity)
    user = int(studio.require_user(request)['id'])
    folder = _work_dir(user, identity, shot_id)
    state = _clean_state(folder)
    with _clean_lock:
        running = str(folder) in _clean_jobs
    if state.get('status') in {'queued', 'running'} and not running:
        state = {**state, 'status': 'stopped', 'message': '应用重启后中断；已提交的图片可能仍在图片工作室里完成，不会自动重发'}
    return state
