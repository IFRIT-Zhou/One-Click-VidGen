"""Local, advisory film reviews. No provider calls, approvals or media writes."""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .agent_timeline_audit import audit_timeline
from .visual_intent import visual_intent

SETTINGS = 'supervision.json'


class Setting(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool


class Shot(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=80)
    plan_id: str = Field(default='', max_length=80, description='拆镜时填原计划镜号，否则沿用 id')
    anchor: str = Field(default='', max_length=500, description='定稿里的连续原文，不用自拟标题')
    action: str = Field(min_length=1, max_length=500, description='实际应看见的变化，含主体与动作')
    route: str = Field(default='', max_length=240, description='用什么素材、通过什么工具、如何验收')
    base: Literal['gen', 'lip', 'real', 'static', 'code', 'png', 'hold']
    role: Literal['main', 'overlay'] = 'main'
    start: int = Field(ge=0, description='输出起帧（含）')
    end: int = Field(gt=0, description='输出结束帧（不含）')
    source: str = Field(default='', max_length=240, description='素材或任务编号，不要写密钥、原始地址')
    source_start: int | None = Field(default=None, ge=0)
    source_end: int | None = Field(default=None, gt=0)
    reuse: bool = False
    reason: str = Field(default='', max_length=400, description='改动理由及新验收标准')
    approved: bool = Field(default=False, description='仅用户明确认可此替代方案时登记，不授予任何权限')


class Review(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    phase: Literal['plan', 'progress', 'delivery']
    id: str = Field(default='', pattern=r'^(?:[a-f0-9]{12})?$', description='续作时填制作编号，首版省略')
    revision: int = Field(default=0, ge=0, description='续作时传上一版的 revision')
    title: str = Field(default='', max_length=120)
    script: str = Field(default='', max_length=60000, description='开工必填完整定稿；换稿另开制作单')
    preference: Literal['by_scene', 'more_video', 'diagram', 'zero'] = Field(
        default='more_video', description='默认普通场景优先 OCV 动态视频，原理和精确关系用 Vibe。用户另有要求时按其选择。')
    fps: float = Field(default=24, gt=0, le=240, allow_inf_nan=False)
    total_frames: int = Field(default=0, ge=0, le=100000000)
    shots: list[Shot] = Field(default_factory=list, max_length=1000)


def enabled(root: Path) -> bool:
    try:
        return Setting.model_validate_json((root / SETTINGS).read_bytes()).enabled
    except FileNotFoundError:
        return True
    except (OSError, ValueError) as exc:
        raise HTTPException(500, '制作监督设置读取失败，请检查本机设置文件') from exc


# An independent second look at the *script*, including when the plan is empty.
# Recognition is advisory. Text similarity cannot prove an action was filmed.
_CUES = (
    (re.compile(r'犹豫|伸手|收回|停在|按下|点开|转身|走进|拿起|放下|递给|松了?口气|皱眉|回头|对视|追赶|取消.{0,6}预约|取消.{0,4}检查'),
     '人物反应', '优先 OCV 动态视频或已有实拍，精确界面后叠；看清前后反应'),
    (re.compile(r'抽血|采血|插入|注射|拆开|翻开|装入|放入|拧开|拔出|打开.{0,5}(?:盒|门|抽屉)|进入.{0,5}检查室'),
     '操作过程', '优先 OCV 连续动作镜头或已有实拍，核对操作前后状态'),
    (re.compile(r'解体|凋亡|破裂|分裂|散开|融化|汇入|脱落|混入|混进|流入|扩散|坍缩|碰撞|变形|(?:掉|进|流)进血|细胞.{0,6}死掉'),
     '状态变化', 'OCV 动态底片配 Vibe 标注，跟住同一对象看清变化'),
)
_RELATION = re.compile(r'原理|公式|坐标|分母|百分比|阈值|同为.{0,6}分|同样.{0,6}分')
_DYNAMIC = {'gen', 'real'}


def _key(text):
    return re.sub(r'[\W_]+', '', text.casefold())


def _candidates(script):
    for clause in re.split(r'[，。！？；\n,;!?]+', script):
        clause = clause.strip()
        if not clause:
            continue
        for pattern, kind, suggestion in _CUES:
            match = pattern.search(clause)
            if match:
                start = max(0, match.start() - 35)
                choice = visual_intent(clause)
                if choice == 'diagram':
                    kind, suggestion = '精确关系', '优先用 Vibe 可控图解，核对数值和对应关系'
                elif choice in ('still', 'evidence'):
                    break
                yield {'anchor': clause[start:start + 90], 'cue': match.group(), 'kind': kind,
                       'suggestion': suggestion}
                break
        else:
            if match := _RELATION.search(clause):
                start = max(0, match.start() - 35)
                yield {'anchor': clause[start:start + 90], 'cue': match.group(), 'kind': '精确关系',
                       'suggestion': '优先用 Vibe 可控图解，核对数值和对应关系'}


def _plan(data: Review, warnings: list):
    if not data.script:
        raise HTTPException(422, '开工请提供完整定稿，不能只交智能体自己选出的重点镜头')
    script = _key(data.script)
    if not script:
        raise HTTPException(422, '定稿没有可检查的文字')
    by_scene = data.preference in ('by_scene', 'more_video')
    anchors = []
    for shot in data.shots:
        anchor = _key(shot.anchor)
        if not anchor or anchor not in script:
            warnings.append(f'{shot.id}：缺少能在定稿定位的原文，需核对。')
        else:
            anchors.append((anchor, shot))
        if not shot.route:
            warnings.append(f'{shot.id}：请补充怎么拍、怎样验收。')
    candidates = []
    for c in _candidates(data.script):
        sentence = _key(c['anchor'])
        linked = [s for key, s in anchors if _key(c['cue']) in key and (sentence in key or key in sentence)]
        c['shot_ids'] = [s.id for s in linked]
        candidates.append(c)
        if not linked:
            warnings.append(f"原稿「{c['anchor']}」未找到对应镜头，请说明如何表现。")
        elif (by_scene and c['kind'] != '精确关系'
              and not any(s.base in _DYNAMIC or s.reason for s in linked)):
            warnings.append(f"「{c['anchor']}」只有口型或非动作底片：{c['suggestion']}；若选图解请注明原因。")
        if len(candidates) == 300:
            warnings.append('原稿候选过多，仅检查前 300 项，请分章复核后段。')
            break
    return candidates


def _overlap_text(a, b):
    a, b = _key(a), _key(b)
    if not a or not b:
        return False
    grams = {a[i:i + 2] for i in range(len(a) - 1)}
    return a in b or b in a or any(b[i:i + 2] in grams for i in range(len(b) - 1))


def _compare(plan, previous, data, warnings):
    # Only a *declared* approved alternative changes the reference. It never
    # changes spending, upload permissions or the original, immutable plan.
    alternatives = dict(previous.get('alternatives', {}))
    grouped = {}
    for shot in data.shots:
        grouped.setdefault(shot.plan_id or shot.id, []).append(shot)
    for original in plan['shots']:
        key = original['id']
        target = alternatives.get(key, original)
        linked = grouped.get(key, [])
        if not linked:
            warnings.append(f"{key}「{target['action']}」未登记。核对是否漏剪；先查已有素材，不自动重跑。")
            continue
        accepted = [s for s in linked if s.approved and s.reason and s.role == target['role']]
        if len(accepted) == 1:
            s = accepted[0]
            alternatives[key] = dict(action=s.action, base=s.base, role=s.role, reason=s.reason)
            continue
        matching = [s for s in linked if s.role == target['role'] and s.base == target['base']]
        if not matching:
            reason = next((s.reason for s in linked if s.reason), '未说明原因')
            warnings.append(f"{key}「{target['action']}」的底片或主次位置已变，{reason}。请核对替代效果。")
            continue
        if not any(_overlap_text(target['action'], s.action) for s in matching):
            warnings.append(f"{key} 动作描述与「{target['action']}」不一致，请抽看实际片段。")
        elif any(s.role == target['role'] and s.base != target['base'] for s in linked):
            warnings.append(f"{key} 部分底片已更换，请复核「{target['action']}」是否完整。")
    for c in plan['candidates']:
        # Missing candidates remain visible even when every *listed* shot survived.
        if not c['shot_ids']:
            additions = [s for s in data.shots if c['cue'] in s.anchor
                         and _overlap_text(s.anchor, c['anchor'])]
            if not additions:
                warnings.append(f"原稿「{c['anchor']}」仍未对应到镜头。")
        elif (plan['preference'] in ('by_scene', 'more_video') and c['kind'] != '精确关系'
              and not any(k in alternatives or any(s.base in _DYNAMIC or s.reason
                          for s in grouped.get(k, [])) for k in c['shot_ids'])):
            warnings.append(f"「{c['anchor']}」尚未说明动作如何呈现。")
    return alternatives


def _review_non_motion(shots, candidates, originals, alternatives, warnings):
    """Catch ordinary scenes with no action verb. Advisory, never a generation quota."""
    checked = {key for candidate in candidates for key in candidate['shot_ids']}
    planned = {row['id']: row for row in originals}
    unclear = []
    for shot in shots:
        if shot.role != 'main' or shot.base not in ('static', 'png', 'hold', 'code') or shot.reason:
            continue
        key = shot.plan_id or shot.id
        original = planned.get(key, {})
        if key in checked or key in alternatives:
            continue  # covered by action/relationship review or an approved alternative
        if original and (original['base'] != shot.base or original.get('reason')):
            continue  # changes already reported by _compare; reuse intentional choices
        anchor = shot.anchor or original.get('anchor', '')
        if visual_intent(anchor, shot.action) in ('scene', 'mixed'):
            unclear.append(shot.id)
    if unclear:
        labels = '、'.join(unclear[:6])
        more = f'等 {len(unclear)} 镜' if len(unclear) > 6 else ''
        warnings.append(f'{labels}{more}：主画面为静帧或图层。普通场景优先 OCV 动态视频；'
                        '如需精确图解、保留原图或受预算限制，请注明理由。不要自动重做。')


def _summary(phase, audit, fps, preference, warnings):
    intro = {'plan': '预计分工', 'progress': '进度登记', 'delivery': '剪辑登记'}[phase]
    if audit['verified']:
        frames = audit['frames']
        facts = (f"主画面非口型生成视频 {frames['gen'] / fps:.1f} 秒（{audit['generated_ratio']:.2%}），"
                 f"口型 {frames['lip'] / fps:.1f} 秒（{audit['lip_ratio']:.2%}），"
                 f"非口型生成视频含小窗参与 {audit['participation_ratio']:.2%}。")
    else:
        facts = '时间线未核验，无法计算占比。'
    note = ('预算与外发另行核对，方案不代表授权。' if phase == 'plan'
            else '仅核对登记，不证明实际画面或素材来源。')
    return f'{intro}：{facts}待复核 {len(warnings)} 项。{note}'


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError as exc:
        raise HTTPException(404, '未找到对应的制作记录') from exc
    except (OSError, ValueError) as exc:
        raise HTTPException(500, '无法读取制作记录，请保留原文件') from exc


def _latest(folder: Path, ident: str):
    if not re.fullmatch(r'[a-f0-9]{12}', ident):
        raise HTTPException(422, '制作编号无效')
    files = sorted(folder.glob(f'{ident}.*.json'))
    if not files:
        raise HTTPException(404, '未找到对应的制作记录')
    return _load(files[-1])


def read(root: Path, ident='', revision=0):
    folder = root / 'supervision'
    if not 0 <= revision <= 99999999 or (revision and not ident):
        raise HTTPException(422, '请提供制作编号和有效版本')
    if ident:
        latest = _latest(folder, ident)
        reports = [_load(folder / f'{ident}.{revision:08d}.json') if revision else latest]
    else:
        latest_files = {}
        for path in folder.glob('*.json'):
            if re.fullmatch(r'[0-9a-f]{12}\.\d{8}\.json', path.name):
                key = path.name[:12]
                if key not in latest_files or latest_files[key].name < path.name:
                    latest_files[key] = path
        recent = sorted(latest_files.values(), key=lambda p: p.stat().st_mtime_ns, reverse=True)[:5]
        reports = [_load(p) for p in recent]
    return {'enabled': enabled(root), 'reports': reports}


def record(root: Path, data: Review, write_json):
    """Called under the account settings lock so a concurrent opt-out wins before new writes."""
    if not enabled(root):
        raise HTTPException(409, '制作监督已由用户关闭；跳过本次登记，不影响原有工具。')
    folder = root / 'supervision'
    warnings = []
    rows = [s.model_dump(exclude_defaults=True) for s in data.shots]
    for row in rows:
        row.setdefault('role', 'main')
    if len({s.id for s in data.shots}) != len(rows):
        raise HTTPException(422, '镜头编号请保持唯一，拆镜时用 plan_id 关联原镜')
    if any(s.approved and not s.reason for s in data.shots):
        raise HTTPException(422, '登记用户认可的替代方案时，需记录原因和新的验收标准')
    script_hash = hashlib.sha256(data.script.encode()).hexdigest()
    is_plan = data.phase == 'plan'
    if is_plan:
        if data.id or data.revision or any(s.plan_id or s.approved for s in data.shots):
            raise HTTPException(422, '开工时不要填旧编号、版本或替代标记')
        ident = uuid.uuid4().hex[:12]
        preference, title = data.preference, data.title or '未命名制作'
        candidates = _plan(data, warnings)
        alternatives = {}
        if not data.shots:
            warnings.append('尚未安排分镜，请先展示全片方案，再批量取材。')
        # Plans have no original assets yet. Never use placeholders for actuals.
        timeline = [{**s, 'source': s['id']} for s in rows]
    else:
        previous = _latest(folder, data.id)
        if previous['revision'] != data.revision:
            raise HTTPException(409, '制作记录已更新，请重新读取后再登记')
        plan = _load(folder / f'{data.id}.00000001.json')
        if data.script and script_hash != plan['script_hash']:
            raise HTTPException(409, '定稿已变，请另建方案，不沿用旧时码')
        ident, preference, title = data.id, plan['preference'], plan['title']
        script_hash, candidates = plan['script_hash'], plan['candidates']
        alternatives = _compare(plan, previous, data, warnings)
        timeline = rows
    if preference == 'more_video':
        _review_non_motion(data.shots, candidates, [] if is_plan else plan['shots'], alternatives, warnings)
    if preference == 'zero' and any(s.base in ('gen', 'lip') and not s.reuse for s in data.shots):
        warnings.append('用户选择零生成，请先核对新生成的镜头或登记已有素材复用。')
    audit = audit_timeline(timeline, data.total_frames, data.fps)
    warnings = audit.pop('warnings') + warnings
    rev = data.revision + 1
    report = dict(supervision_review=True, id=ident, title=title, revision=rev, phase=data.phase,
                  time=time.time(), script_hash=script_hash, preference=preference, candidates=candidates,
                  alternatives=alternatives, shots=rows, fps=data.fps, total_frames=data.total_frames,
                  timeline=audit, warnings=warnings,
                  summary=_summary(data.phase, audit, data.fps, preference, warnings))
    folder.mkdir(exist_ok=True)
    write_json(folder / f'{ident}.{rev:08d}.json', report)
    return report
