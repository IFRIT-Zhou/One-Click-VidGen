"""Per-shot decisions for confirmed failures. The reviewed plan always stays immutable."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tempfile
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_BYTES = 20 * 1024 * 1024
SLOT = re.compile(r"poster_[0-9]{1,7}")
PART = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}")
NOTICE = "有图片未通过内容审核或生成失败，请打开「处理失败图片」修改或替换后再续跑。"


def _write(path: Path, content: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        tmp = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _identity(macro):
    return _digest([macro.get(key) for key in (
        'macro_scene_id', 'includes_slides', 'image_prompt', 'reference_image_paths',
        'reference_image_ids', 'character_ids',
    )])


def _path(checkpoint, slot):
    if not SLOT.fullmatch(slot):
        raise ValueError("分镜编号不正确")
    return checkpoint / 'poster_rescue' / (slot + '.json')


def _save(path, row):
    row['revision'] = os.urandom(16).hex()
    _write(path, json.dumps(row, ensure_ascii=False).encode())


def _read(path):
    row = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(row, dict) or row.get('id') != path.stem
            or row.get('part') != path.parent.parent.name
            or row.get('state') not in {'blocked', 'edited', 'local', 'done'}):
        raise ValueError("单图补救记录异常，未提交图片")
    return row


def record_failure(checkpoint, macro, *, moderation):
    """Never call for pending orders or ambiguous network failures."""
    slot = macro['macro_scene_id']
    row = _load(checkpoint, macro)
    if row is None:
        scene = macro.get('scene_reference') or {}
        references = [
            f"参考图 {i}（场景）" if i == scene.get('input_number') else f"参考图 {i}"
            for i in range(1, len(macro.get('reference_image_paths') or []) + 1)
        ]
        row = dict(id=slot, part=checkpoint.name, base=_identity(macro),
                   prompt=macro['image_prompt'], references=references, keep=list(range(len(references))))
    row.update(state='blocked', reason=(
        '内容安全审核未通过，请核对这张图的提示词和参考图。' if moderation else
        '图像服务已确认生成失败，已停止自动重试。'
    ))
    _save(_path(checkpoint, slot), row)


def items(root):
    result = []
    for path in sorted(root.glob("*/poster_rescue/poster_*.json")):
        if path.resolve().parent.parent.parent != root.resolve() or not SLOT.fullmatch(path.stem):
            raise ValueError("单图补救记录位置异常")
        row = _read(path)
        if row['state'] == 'done':
            continue
        result.append({k: row[k] for k in (
            'id', 'part', 'revision', 'reason', 'prompt', 'references', 'keep'
        )} | {'resolved': row['state'] != 'blocked'})
    return result


def check_ready(root):
    if any(not item['resolved'] for item in items(root)):
        raise ValueError(NOTICE)


def normalize_image(data):
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("替换图片必须非空且不超过 20 MiB")
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as image:
            if image.width * image.height > 32_000_000 or getattr(image, 'is_animated', False):
                raise ValueError("请使用不超过 3200 万像素的静态图片")
            image = ImageOps.exif_transpose(image)
            result = io.BytesIO()
            image.convert('RGB').save(result, format='JPEG', quality=95)
            return result.getvalue()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("请上传有效的 JPG、PNG 或 WebP 图片") from exc


def _check_keep(keep, size):
    if (not isinstance(keep, list) or any(type(i) is not int or i < 0 or i >= size for i in keep)
            or len(keep) != len(set(keep))):
        raise ValueError("参考图选择无效，请重新核对")
    return sorted(keep)


def _load(checkpoint, macro):
    path = _path(checkpoint, macro['macro_scene_id'])
    if not path.is_file():
        return None
    row = _read(path)
    if row.get('base') != _identity(macro):
        raise ValueError("单图补救与当前分镜不匹配，未重新生成")
    return row


def decide(root, part, slot, revision, *, jpeg=None, prompt=None, keep=None):
    if not PART.fullmatch(part):
        raise ValueError("无效的分段")
    path = _path(root / part, slot)
    if not path.is_file() or path.resolve().parent.parent.parent != root.resolve():
        raise ValueError("未找到本项目的失败分镜")
    row = _read(path)
    if row['revision'] != revision or row['state'] != 'blocked':
        raise ValueError("该镜头已处理或状态已变化，请重新打开")
    if jpeg is not None:
        if prompt is not None or keep is not None:
            raise ValueError("替换图片和修改提示词只能选择其一")
        tag = hashlib.sha256(jpeg).hexdigest()
        _write(path.with_name(f'{slot}_{tag}.jpg'), jpeg)
        row.update(state='local', sha256=tag)
    else:
        prompt = (prompt or '').strip()
        if not prompt or len(prompt) > 12000:
            raise ValueError("请填写 1 至 12000 字的图片提示词")
        keep = _check_keep(keep, len(row['references']))
        if prompt == row['prompt'].strip() and keep == row['keep']:
            raise ValueError("请修改提示词或参考图，不能原样重复提交")
        row.update(state='edited', prompt=prompt, keep=keep)
    _save(path, row)


def _local_bytes(checkpoint, row):
    tag = row['sha256']
    if not re.fullmatch('[0-9a-f]{64}', tag):
        raise ValueError("替换图片记录异常")
    source = checkpoint / 'poster_rescue' / f"{row['id']}_{tag}.jpg"
    try:
        data = source.read_bytes()
    except FileNotFoundError:
        data = b''
    if not data or hashlib.sha256(data).hexdigest() != tag:
        row.pop('sha256')
        row.update(state='blocked', reason='本地替换图缺失或已损坏，请重新上传。')
        _save(_path(checkpoint, row['id']), row)
        raise ValueError(NOTICE)
    return data


def validate_part(checkpoint, mapping):
    """Check every repair before other workers can send a paid request."""
    by_id = {m['macro_scene_id']: m for m in mapping}
    for path in (checkpoint / 'poster_rescue').glob('poster_*.json'):
        if path.stem not in by_id:
            raise ValueError("已保存的单图补救与当前分段不匹配，未生成图片")
        row = _load(checkpoint, by_id[path.stem])
        if row['state'] == 'blocked':
            raise ValueError(NOTICE)
        if 'sha256' in row:
            _local_bytes(checkpoint, row)


def prepare(checkpoint, macro, assets):
    """Return an isolated provider input and, for local replacements, a ready file."""
    if checkpoint is None or not SLOT.fullmatch(str(macro.get('macro_scene_id', ''))):
        return macro, None
    row = _load(checkpoint, macro)
    if row is None:
        return macro, None
    if row['state'] == 'blocked':
        raise ValueError(NOTICE)
    if 'sha256' in row:
        tag = row['sha256']
        if assets is None:
            return macro, None
        data = _local_bytes(checkpoint, row)
        out = assets / f"{row['id']}_local_{tag[:16]}.jpg"
        _write(out, data)
        return macro, out

    paths = list(macro.get('reference_image_paths') or [])
    keep = _check_keep(row['keep'], len(paths))
    # No implicit protagonist fallback if the user deselected all references.
    updated = dict(macro, image_prompt=row['prompt'], reference_binding_version=1,
                   reference_image_paths=[paths[i] for i in keep])
    if 'reference_materials' in macro:
        updated['reference_materials'] = [
            dict(r, input_number=keep.index(r['input_number'] - 1) + 1)
            for r in macro['reference_materials'] if r['input_number'] - 1 in keep
        ]
    if 'reference_image_ids' in macro:
        updated['reference_image_ids'] = [
            label for i, label in enumerate(macro['reference_image_ids']) if i in keep
        ]
    if 'scene_reference' in macro:
        scene = updated.pop('scene_reference')
        i = scene['input_number'] - 1
        if i in keep:
            updated['scene_reference'] = dict(scene, input_number=keep.index(i) + 1)
    return updated, None


def mark_done(checkpoint, macro):
    if checkpoint is not None and SLOT.fullmatch(str(macro.get('macro_scene_id', ''))):
        row = _load(checkpoint, macro)
        if row and row['state'] != 'done':
            row['state'] = 'done'
            _save(_path(checkpoint, row['id']), row)
