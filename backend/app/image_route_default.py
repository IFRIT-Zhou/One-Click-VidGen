"""Default image route for new projects (接口与服务 · 默认出图方式).

mode 'ask'     — every project chooses its own image route the first time it generates (old behaviour).
mode 'default' — a project that has not chosen yet uses the saved selection automatically.
Only the preference is stored here; applying it goes through the normal per-project route save.
"""
from __future__ import annotations

import json
from pathlib import Path
import threading
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import require_user
from .cloud_image_channel import DEFAULT_IMAGE_SIZE, apizn_canvas

router = APIRouter(prefix='/api/image-route-default')
PATH = Path(__file__).resolve().parents[2] / 'workspace' / 'settings' / 'image_route_default.json'
_lock = threading.Lock()


class Selection(BaseModel):
    model_config = ConfigDict(extra='ignore')
    channel: Literal['apizn', 'running', 'personal']
    image_profile_id: str = Field(default='', max_length=100)
    image_resolution: Literal['1k', '2k', '4k'] = '2k'
    size: str = Field(default=DEFAULT_IMAGE_SIZE, pattern=r'^\d{3,5}x\d{3,5}$')

    @model_validator(mode='after')
    def check_image_canvas(self):
        if self.channel == 'apizn':
            apizn_canvas('16:9', self.size,
                         self.image_resolution if 'image_resolution' in self.model_fields_set else None)
            self.image_resolution = '1k'
        return self


class Preference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['ask', 'default'] = 'ask'
    selection: Selection | None = None


def _all():
    try:
        data = json.loads(PATH.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def read(user_id) -> dict:
    row = _all().get(str(user_id)) or {}
    try:
        return Preference.model_validate(row).model_dump()
    except ValueError:
        return Preference().model_dump()


@router.get('')
def get_default(request: Request):
    return read(require_user(request)['id'])


@router.put('')
def put_default(data: Preference, request: Request):
    user = str(require_user(request)['id'])
    if data.mode == 'default':
        if data.selection is None:
            raise HTTPException(400, '请先选择默认出图方式')
        if data.selection.channel == 'personal':
            from .image_profiles import profile_snapshot
            try:
                profile_snapshot(data.selection.image_profile_id, data.selection.image_resolution)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
    with _lock:
        rows = _all()
        rows[user] = data.model_dump()
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix('.tmp')
        tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding='utf-8')
        tmp.replace(PATH)
    return read(user)
