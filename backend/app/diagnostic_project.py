"""Collect only job-owned directories and specifically referenced local uploads."""
import json
import os
import re
import stat
import hashlib
import subprocess
import tempfile
from pathlib import Path


def clean(value):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if re.search(r'api.?key|token|password|secret|authorization|cookie', k, re.I)
                    else clean(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def write_project(archive, root, job, clip_second=None):
    owner, jid = str(job.user_id), str(job.id)
    if not owner.isdigit() or not re.fullmatch(r'[A-Za-z0-9_-]+', jid):
        raise ValueError('无法确定项目归属')
    request = job.request or {}
    skipped = []
    media, duplicates, hashes, sources = {}, {}, {}, {}
    estimated = 0
    clip_report = []
    export_status = '未发现可核验的动态导出目录'
    exporting = archive is not None
    def store(name, content):
        nonlocal estimated
        estimated += len(content)
        if exporting:
            digest = hashlib.sha256(content).hexdigest()
            if digest in hashes:
                duplicates[name] = hashes[digest]
            else:
                hashes[digest] = name
                archive.writestr(name, content)

    def safe(path):
        if not path.is_relative_to(root) or '..' in path.parts:
            return False
        for p in (path, *path.parents):
            if p == root:
                break
            if not p.exists() or p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
        return True

    def add(path, reference=False):
        nonlocal estimated
        rel = path.relative_to(root).as_posix()
        if (not safe(path) or not path.is_file() or path.stat().st_nlink > 1 or path.name.startswith('.')
                or path.suffix.lower() in {'.pem','.key','.pfx','.env','.db','.sqlite','.safetensors','.pth','.ckpt'}):
            skipped.append(rel)
            return
        name = '项目资料/' + rel
        ext = path.suffix.lower()
        if ext in {'.mp4','.mov','.webm','.avi','.mkv','.m4v','.wav','.mp3','.flac','.ogg','.aac','.m4a'}:
            if rel in media:
                return
            entry = media[rel] = {'bytes':path.stat().st_size}
            if exporting:
                from .pipeline import ffprobe_binary
                try:
                    proc = subprocess.run([ffprobe_binary(), '-v','error','-protocol_whitelist','file',
                        '-format_whitelist','mov,matroska,webm,avi,wav,mp3,flac,ogg,aac',
                        '-show_entries','format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels,duration',
                        '-of','json',str(path)],capture_output=True,timeout=5,check=True)
                    entry.update(json.loads(proc.stdout))
                except (ValueError,OSError,subprocess.SubprocessError):
                    entry['error'] = '无法读取媒体参数'
            return
        if not (ext in {'.json','.txt','.srt','.ass','.vtt','.log'} or reference):
            return
        if path.stat().st_size > 16*1024**2:
            skipped.append(rel)
            return
        if not exporting:
            estimated += path.stat().st_size
            return
        if ext == '.json':
            try:
                value = json.loads(path.read_text(encoding='utf-8-sig'))
            except (ValueError, UnicodeError):
                skipped.append(rel)
                return
            store(name, json.dumps(clean(value), ensure_ascii=False).encode())
        else:
            store(name, path.read_bytes())

    def tree(folder):
        if safe(folder) and folder.is_dir():
            for parent, dirs, files in os.walk(folder):
                base = Path(parent)
                dirs[:] = [d for d in dirs if not d.startswith('.') and safe(base / d)]
                for file in files:
                    add(base / file)

    store('项目资料/项目请求.json', json.dumps(clean(request), ensure_ascii=False).encode())
    for sub in ('jobs', 'temp_chunks'):
        tree(root / 'workspace' / sub / jid)
    def record(path):
        if safe(path) and path.is_file():
            try:
                data = json.loads(path.read_text(encoding='utf-8-sig'))
                return data if isinstance(data, dict) else {}
            except (ValueError, UnicodeError):
                pass
        return {}
    dynamic = root / 'workspace/video_studio' / owner
    if safe(dynamic):
        for folder in dynamic.iterdir():
            data = record(folder / 'record.json')
            if (data.get('source_project') or {}).get('id') == jid or (
                    data.get('id') and data['id'] == request.get('_dynamic_video_project_id') == folder.name):
                tree(folder)
                for ref in data.get('references') or []:
                    if not isinstance(ref, dict) or not isinstance(ref.get('file'),str):
                        continue
                    path = folder/ref['file']
                    if folder in path.parents and path.suffix.lower() in {'.png','.jpg','.jpeg','.webp'}:
                        add(path, reference=True)
                scenes = data.get('shots') or []
                export = data.get('export') or {}
                directory = Path(str(export.get('directory') or ''))
                if directory.parent == root/'output' and safe(directory):
                    plan = directory/'动态分镜方案.json'
                    if safe(plan) and plan.is_file():
                        try:
                            exported_shots = json.loads(plan.read_text(encoding='utf-8-sig'))
                            ids = [s['id'] for s in exported_shots]
                        except (ValueError, TypeError, KeyError):
                            ids = []
                        if ids and ids == [s.get('id') for s in scenes]:
                            tree(directory)
                            export_status = '已收录最终方案，音视频仅收参数'
                            if clip_second is not None:
                                from .final_narration import visual_playback_range
                                final = directory/'最终视频_字幕版.mp4'
                                duration = media.get(final.relative_to(root).as_posix(), {}).get('format',{}).get('duration')
                                for index,s in enumerate(exported_shots):
                                    span = visual_playback_range(exported_shots,index,duration)
                                    start,end = span['start'],span['end']
                                    if start <= clip_second < end:
                                        sources['成片'] = (final, max(0,clip_second-2))
                                        source = folder/str(s.get('video') or '')
                                        if folder in source.parents and source.suffix.lower()=='.mp4':
                                            src_duration = media.get(source.relative_to(root).as_posix(),{}).get('format',{}).get('duration')
                                            rate = min(1,float(src_duration)/span['duration']) if src_duration else 1
                                            sources['源镜头'] = (source,max(0,(clip_second-start)*rate-2))
                                        break
    output = root / 'output'
    if safe(output):
        for folder in output.iterdir():
            if any(record(folder / 'other' / f).get('job_id') == jid for f in
                   ('step_workflow_state_v2.json', '画面修改清单.json')):
                tree(folder)
    subtitle = output / jid / '最终字幕.srt'
    if safe(subtitle) and (not exporting or '项目资料/' + subtitle.relative_to(root).as_posix() not in archive.NameToInfo):
        add(subtitle)
    tts = root / 'TTS_Output'
    if safe(tts):
        for folder in tts.iterdir():
            if record(folder / '任务信息.json').get('job_id') == jid:
                tree(folder)
    uploads = root / 'workspace/editor' / ('user_' + owner) / 'uploads'
    ids = [*(request.get('reference_image_ids') or []), request.get('protagonist_reference_image_id'),
           request.get('source_audio_id'), *(t.get('asset_id') for t in (request.get('bgm_tracks') or []) if isinstance(t, dict))]
    voice = str(request.get('tts_voice_id') or '')
    if voice.startswith('upload:'):
        ids.append(voice[7:])
    for name in dict.fromkeys(v for v in ids if isinstance(v, str) and v):
        if Path(name).name == name and ':' not in name and Path(name).suffix.lower() in {
                '.jpg','.jpeg','.png','.webp','.mp3','.wav','.m4a','.aac','.flac','.ogg','.mp4','.mov','.mkv','.webm','.avi','.m4v'}:
            add(uploads / name, reference=True)
    if not exporting:
        return estimated
    if clip_second is not None:
        from .pipeline import ffmpeg_binary
        for label,(path,offset) in sources.items():
            if not safe(path) or not path.is_file() or path.stat().st_nlink > 1:
                continue
            with tempfile.TemporaryDirectory() as tmp:
                clip = Path(tmp)/'sample.mp4'
                try:
                    subprocess.run([ffmpeg_binary(),'-nostdin','-loglevel','error','-protocol_whitelist','file','-f','mov',
                        '-ss',str(offset),'-i',str(path),'-t','5','-map','0:v:0','-map','0:a:0?',
                        '-vf','scale=-2:min(480\\,ih)','-c:v','libx264','-preset','veryfast','-b:v','900k','-c:a','aac',
                        '-fs','2097152',str(clip)],check=True,timeout=30,capture_output=True)
                    archive.write(clip,'问题片段/'+label+'.mp4')
                    clip_report.append(label+'已收录')
                except (OSError,subprocess.SubprocessError):
                    clip_report.append(label+'截取失败')
        if not clip_report:
            clip_report.append('未找到时间对应的可验证本地动态成片')
    archive.writestr('项目资料/媒体摘要.json',json.dumps(media, ensure_ascii=False))
    archive.writestr('项目资料/收集说明.json', json.dumps({'动态成片目录':export_status,'问题时间（秒）':clip_second,'未收集文件': skipped,'相同内容见':duplicates,'问题片段':clip_report,
        '范围':'仅收集可确认属于本项目的本地目录与引用上传素材；不下载外部资源。'}, ensure_ascii=False))
