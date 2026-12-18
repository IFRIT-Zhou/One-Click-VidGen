"""Read-only confirmation of an OCV export, not of the origin of its inputs."""
from __future__ import annotations

import json
from pathlib import Path
import re
import stat
import time


def _produced(path: Path, start: float, end: float) -> bool:
    # Only paths built from trusted roots, validated IDs and known filenames.
    # Reject replaced outputs, redirected folders and zero-byte placeholders.
    if path.resolve(strict=True) != path:
        return False
    info = path.stat()
    return stat.S_ISREG(info.st_mode) and info.st_size > 0 and start <= info.st_mtime <= end


def _dynamic(request, user_id, ref, revision, submitted_at):
    from . import image_layer_packs, video_export

    if type(revision) is not int or revision < 1 or not re.fullmatch('[0-9a-f]{32}', ref):
        return False
    project = image_layer_packs.owned_project(request, ref)
    if project.parent.name != str(user_id):
        return False
    # studio.read() can perform interrupted-task recovery and write back.
    record = json.loads((project / 'record.json').read_text(encoding='utf-8'))
    # start_export returns the exporting revision. Its worker increments it once.
    if (record['id'] != ref or record['status'] != 'completed'
            or record['revision'] != revision + 1 or not submitted_at <= record['updated_at'] <= time.time()):
        return False
    name = video_export._safe_name(record['settings'].get('name')) + '_动态视频'
    directory = video_export.PROJECT_ROOT.resolve() / 'output' / name
    export = record['export']
    if Path(export['directory']) != directory:
        return False
    for key, filename in (('raw', '最终视频_纯净版.mp4'), ('subtitles', '最终视频_字幕版.mp4')):
        target = directory / filename
        if Path(export[key]) != target or not _produced(target, submitted_at, record['updated_at']):
            return False
    return True


def _job(request, user_id, operation, ref, submitted_at):
    from . import auth, editor, pipeline

    if not re.fullmatch('[0-9a-f]{12}', ref) or int(auth.require_user(request)['id']) != user_id:
        return False
    editing = operation == 'ocv_editor_create'
    job = (editor.edit_store if editing else pipeline.store).get(ref)
    if (not job or job.user_id != user_id or job.id != ref or job.status != 'completed'
            or not submitted_at <= job.created_at <= job.updated_at <= time.time()):
        return False
    if editing:
        target = editor.EDITOR_DIR.resolve() / f'user_{user_id}' / 'renders' / ref / 'edited_video.mp4'
        return (job.artifacts.get('video') == f'/api/editor/jobs/{ref}/artifacts/{target.name}'
                and _produced(target, job.created_at, job.updated_at))
    # An audio-only or subtitle-only job can also be completed. Require the
    # original full output URL; rerenders have their own versioned references.
    if job.step != 'completed' or any(job.request.get(k) for k in ('dynamic_video', 'module1_only', 'subtitle_only')):
        return False
    folder = pipeline.JOBS_DIR.resolve() / ref / 'artifacts'
    outputs = (('video_raw', 'final_raw_presentation.mp4'), ('video_with_subtitles', 'final_with_subtitles.mp4'))
    return any(job.artifacts.get(key) == f'/api/jobs/{ref}/artifacts/{filename}'
               and _produced(folder / filename, job.created_at, job.updated_at) for key, filename in outputs)


def completed_export(request, user_id: int, operation: str, ref: str, revision: int | None,
                     submitted_at: float) -> bool:
    """Only confirm the requested operation with current, owned, matching output."""
    try:
        if not 0 < submitted_at <= time.time():
            return False
        if operation == 'ocv_video_export':
            return _dynamic(request, user_id, ref, revision, submitted_at)
        if operation in {'ocv_job_create', 'ocv_editor_create'}:
            return _job(request, user_id, operation, ref, submitted_at)
    except Exception:
        # Deleted/invalid records, unavailable stores, or an expired session
        # must neither break receipt viewing nor disclose private paths.
        return False
    return False
