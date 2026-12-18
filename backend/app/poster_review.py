# SPDX-License-Identifier: AGPL-3.0-only
"""Job-private, immutable text plans for optional illustrated prompt review."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def capture(checkpoint: Path, scenes, fine_path: Path):
    def read(name):
        return json.loads((checkpoint / name).read_text(encoding='utf-8'))

    plan = read('visual_prompt_plan.json')
    if not plan.get('mapping') or plan['mapping'] != read('poster_mapping.json'):
        raise ValueError('画面方案不完整，未提交图片。请继续当前阶段。')
    return {
        'label': checkpoint.name,
        'scene_count': len(scenes),
        'scene_hash': fingerprint(scenes),
        'fine': json.loads(fine_path.read_text(encoding='utf-8')),
        'story': read('story_plan.json'),
        'plan': plan,
    }


def items(parts, updates=None):
    """Only prompt bodies cross the editing boundary. Never accept a new file path or binding."""
    updates = {} if updates is None else updates
    if not isinstance(updates, dict):
        raise ValueError('请按画面编号提交提示词修改')
    rows = {}
    for index, part in enumerate(parts, 1):
        captions = {s['slide_id']: str(s.get('text_content') or s.get('text') or '')
                    for s in part['fine']}
        for pos, shot in enumerate(part['plan']['mapping'], 1):
            ref = shot.get('scene_reference')
            if ref:
                key = f"{index}:scene:{ref['scene_id']}"
                if key in rows and rows[key]['prompt'] != ref['prompt']:
                    raise ValueError('同一场景的提示词不一致，已停止出图')
                rows[key] = dict(id=key, part=index, kind='scene', text=ref.get('name') or '共用场景参考',
                                 prompt=ref['prompt'])
            key = f'{index}:poster:{pos}'
            text = ' '.join(captions[s] for s in shot['includes_slides'])
            rows[key] = dict(id=key, part=index, kind='poster', text=text, prompt=shot['image_prompt'])
    if not rows or updates.keys() - rows.keys():
        raise ValueError('提示词列表已变化，请刷新后重新核对')
    for key, prompt in updates.items():
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 12000:
            raise ValueError('修改后的提示词不能为空，且不能超过 12000 字')
        rows[key]['prompt'] = prompt.strip()
    if updates:
        for index, part in enumerate(parts, 1):
            for pos, shot in enumerate(part['plan']['mapping'], 1):
                shot['image_prompt'] = rows[f'{index}:poster:{pos}']['prompt']
                ref = shot.get('scene_reference')
                if ref:
                    ref['prompt'] = rows[f"{index}:scene:{ref['scene_id']}"]['prompt']
    return list(rows.values())


def save(job, parts, audio_revision):
    from .pipeline import JOBS_DIR, _write_json_atomic
    document = dict(job_id=job.id, audio_revision=audio_revision, parts=parts)
    revision = fingerprint(document)
    _write_json_atomic(JOBS_DIR / job.id / 'artifacts' / 'prompt_review' / (revision + '.json'), document)
    return revision


def load(job, audio_revision=None):
    from .pipeline import JOBS_DIR
    revision = job.request.get('_step_prompt_revision', '')
    if not re.fullmatch('[0-9a-f]{64}', revision):
        raise ValueError('缺少已保存的提示词版本，未提交图片')
    path = JOBS_DIR / job.id / 'artifacts' / 'prompt_review' / (revision + '.json')
    if not path.is_file():
        raise ValueError('未找到本项目的提示词方案，未提交图片')
    document = json.loads(path.read_text(encoding='utf-8'))
    if fingerprint(document) != revision or document['job_id'] != job.id:
        raise ValueError('提示词方案已变化，未提交图片')
    if audio_revision is not None and document['audio_revision'] != audio_revision:
        raise ValueError('配音或字幕已变化，当前提示词已失效，未提交图片')
    return document['parts']
