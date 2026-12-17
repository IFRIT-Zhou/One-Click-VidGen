"""Local receipts for project image-pool orders (never tokens, prompts or signed URLs)."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path


class CloudImagePaused(RuntimeError):
    """Do not create a new order or fill this slot with a neighboring picture."""


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def legacy_resume_warning(logs: list[str]) -> str:
    """Use old logs only to warn, never as proof of identity or matching inputs."""
    outstanding = set()
    for line in logs:
        if '海报任务已提交:' in line:
            match = re.search(r'海报任务已提交:\s*((?:poster_|scene_ref_)[\w.-]+).*\(img_[\w-]+\)', line)
            if match:
                if '[原单已保存]' in line:
                    outstanding.discard(match[1])
                else:
                    outstanding.add(match[1])
        elif '海报已生成:' in line or '复用已生成海报:' in line:
            outstanding = {slot for slot in outstanding if f'{slot}_' not in line and f'{slot} ' not in line}
    if not outstanding:
        return ''
    return ('旧版号池任务有已提交的图片，但没有可核对的完整原单记录。'
            '尤其是带参考图的画面，继续可能重新生成并再次扣积分。'
            '建议先取消，联系维护者核对原单和账单。确认需要重新生成未完成的图片后再继续。')


@dataclass(frozen=True)
class ImageReceipt:
    path: Path
    client_id: str
    owner: str
    media_prefix: str
    reference_count: int

    def _decode(self, data: dict) -> tuple[str, list[str]]:
        if not isinstance(data, dict) or data.get('client_id') != self.client_id:
            raise CloudImagePaused('图片原单记录不匹配，已停止提交，请核对原任务。')
        if data.get('owner') != self.owner:
            raise CloudImagePaused('云端账号或服务地址已改变，请切回原账号和地址后续跑；未重新提交。')
        ids = data.get('media_ids')
        task = data.get('task_id')
        if (not isinstance(ids, list) or len(ids) != self.reference_count
                or not all(isinstance(i, str) and re.fullmatch(r'[\w-]{1,160}', i) for i in ids)
                or not isinstance(task, str) or not re.fullmatch(r'[\w.-]{0,160}', task)):
            raise CloudImagePaused('图片原单记录不完整，已停止提交，请核对原任务。')
        return task, [self.media_prefix + i for i in ids]

    def read(self) -> tuple[str, list[str]] | None:
        try:
            return self._decode(json.loads(self.path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CloudImagePaused('图片原单记录无法读取，已停止提交，请核对原任务。') from exc

    def save(self, urls: list[str], task_id: str = '') -> tuple[str, list[str]]:
        """Claim before POST; after ACK atomically replace the claim with the task ID.

        A competing worker must replay the winner's exact media IDs. A torn first
        write blocks submission rather than looking like a missing receipt.
        """
        ids = [url.removeprefix(self.media_prefix) for url in urls]
        data = dict(client_id=self.client_id, owner=self.owner, media_ids=ids, task_id=task_id)
        if self._decode(data)[1] != urls:
            raise CloudImagePaused('无法安全保存云端参考图编号，已停止提交，请核对上传结果。')
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if task_id:
                stream = tempfile.NamedTemporaryFile(
                    mode='w', encoding='utf-8', dir=self.path.parent, delete=False)
                temporary = Path(stream.name)
            else:
                try:
                    stream = self.path.open('x', encoding='utf-8')
                except FileExistsError:
                    existing = self.read()
                    if existing is None:
                        raise CloudImagePaused('图片原单记录已改变，请核对后再续跑。')
                    return existing
            with stream:
                json.dump(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            if temporary is not None:
                os.replace(temporary, self.path)
        except OSError as exc:
            detail = f'云端已接单（{task_id}），请勿重绘' if task_id else '未提交生成'
            raise CloudImagePaused(f'无法保存图片原单记录，{detail}。请检查磁盘空间和写入权限。') from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return task_id, urls
