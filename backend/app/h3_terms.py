"""Local human acknowledgement. No IP lookup, access tokens or project data."""
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / 'workspace' / 'h3-terms'
EXCLUDED = set('AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI ES SE EU GB UK KR US'.split())
REQUIRED = '请先在 OCV「AI 助手 → MiniMax H3 使用条件」由本人确认地区和许可。本次未提交生成任务。'


def _texts():
    try:
        terms = (ROOT / 'docs/h3/TERMS.txt').read_text(encoding='utf-8')
        upstream = (ROOT / 'docs/MiniMax-H3-LICENSE.txt').read_bytes()
    except OSError as exc:
        raise HTTPException(503, 'H3 许可文件缺失，请检查更新包。') from exc
    if not terms.strip() or hashlib.sha256(upstream).hexdigest() != '59b99642b95ea21630e311198ddbfffbfe05aadba0c2f5d884cbdf4efcc90f44':
        raise HTTPException(503, 'H3 许可文件不完整，请检查更新包。')
    return terms, upstream.decode('utf-8')


def _identity(user):
    from .cloud_client import cloud_sessions
    session = cloud_sessions.get(int(user))
    profile = session.user if session else {}
    account = profile.get('id') or profile.get('email')
    if session and not account:
        raise HTTPException(409, '无法识别当前云端账号，请重新登录后确认 H3 许可。')
    return hashlib.sha256(json.dumps([int(user), account]).encode()).hexdigest()


def _status(owner):
    terms, license_text = _texts()
    revision = hashlib.sha256((terms + license_text).encode()).hexdigest()
    binding = hashlib.sha256((owner + revision).encode()).hexdigest()
    try:
        receipt = json.loads((STORE / (owner + '.json')).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        receipt = None
    blocked = os.getenv('OCV_H3_COUNTRY', '').strip().upper() in EXCLUDED
    accepted = bool(not blocked and isinstance(receipt, dict) and receipt.get('binding') == binding
                    and receipt.get('permitted_region') is True and receipt.get('accepted') is True)
    return dict(binding=binding, accepted=accepted, blocked=blocked, terms=terms, license=license_text)


def status(user):
    return _status(_identity(user))


def confirm(user, binding, permitted_region, accepted):
    owner = _identity(user)
    current = _status(owner)
    if current['binding'] != binding:
        raise HTTPException(409, '账号或许可已变化，请重新查看。')
    if current['blocked'] or permitted_region is not True or accepted is not True:
        raise HTTPException(403, '仅授权地区且同意许可后可使用 MiniMax H3。')
    data = dict(binding=binding, permitted_region=True, accepted=True, time=int(time.time()))
    temp = STORE / (uuid.uuid4().hex + '.tmp')
    try:
        STORE.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps(data), encoding='utf-8')
        temp.replace(STORE / (owner + '.json'))
    except OSError as exc:
        raise HTTPException(503, '未能保存 H3 确认记录，请检查工作区写入权限。') from exc
    return {'accepted': True}


def require(user):
    current = status(user)
    if current['blocked']:
        raise HTTPException(403, '当前地区不在 MiniMax H3 社区授权范围内。请改用其他模型。')
    if not current['accepted']:
        raise HTTPException(428, REQUIRED)
