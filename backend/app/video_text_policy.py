"""Expression policy for dynamic-video directors, not a text-content filter.

Missing settings retain the original text-assisted prompts. This module only
selects instructions; it never rewrites source narration, attribution or plans.
"""
from __future__ import annotations

import re
from typing import Any

from .video_director_contracts import TEXT_CONTRACT
from .video_medical_director import MEDICAL_PAPER, medical_contract


TEXT_ASSISTED = 'text_assisted'
VISUAL_FIRST = 'visual_first'


def normalize_text_mode(value: Any) -> str:
    """Read legacy/optional settings without silently switching their behavior."""
    return value if isinstance(value, str) and value in (TEXT_ASSISTED, VISUAL_FIRST, MEDICAL_PAPER) else TEXT_ASSISTED


def dynamic_text_mode(context: dict[str, Any]) -> str:
    direction = context.get('video_direction')
    return normalize_text_mode(direction.get('dynamic_text_mode')) if isinstance(direction, dict) else TEXT_ASSISTED


VISUAL_FIRST_CONTRACT = """【动态视频表达模式：画面优先·少字表达（visual_first）】
首先用可见动作、人物表情、姿态互动、具体物体与景物及空间/状态变化表达原文关系，
让观众通过画面理解，而不是读画中对白或口播解释。依据整段语义设计，不用关键词套固定隐喻。
这是少字模式，不是零字模式。先判断动作和图案能否清楚表达；能表达就不再叠加解释文字。
若一个简短反应词、关键评价或必要标注比纯图案更直接准确，可以主动选用，不需要等用户逐字授权；
但短句并不自动必要，保留的字应承担画面难以替代的信息，而不是重复观众已经看懂的动作。
不把完整口播、长篇对白或整段旁白解释排进对话气泡、想象气泡、说明框或标题中；
配音已经承担完整句子的解释；画面只补充可见信息。转述、比较、反问和评价优先用对应主体的
动作、表情、具体物体或图案关系表达，不将引语原句写进气泡。图案须具体可绘制，不能仅写
“抽象内容/报道剪影/思考图案”让下游猜测；例如媒体转述可用无字报纸版式、麦克风与报道对象
的示意图，质疑可用人物对照观察和问号图形，不必再叠加完整提问。
反应词通常2～4字即可；更长时先检查能否改为图案。不要机械截短原句造成歧义，也不要把
长中文改成英文、拼音或多个短气泡。图案内的报纸、屏幕等只用无字线条和图形，除非原文
或用户确实需要可读标签；菜单、店招等必要场景文字仍按下文规则保留。
不要把同一段口播拆成多个短字气泡绕过这个要求，也不把带字气泡当默认表达工具。
按当前语义选择尽量少、尽量简短且准确的文字，不按固定字数、固定气泡数或关键词模板机械裁切。
若想象确实有助于表达，可以用少量有归属的图案气泡，内部写清实际要画的景观、场景或物体，
例如旅行想象画具体景物，不以目的地名称或整句旅行提问代替景物。也可以完全不用气泡；
无字、留白的气泡仅在有表达作用时可选，不强制预留空气泡。图案内容写在 visual_description、
reference_visual 或 beat.action 中，不能把景物说明文字当成图案内要显示的字。
保留 semantic.speech_turns 的 speaker、addressee 与 spoken/thought/quoted 等关系：
谁提问、谁回应、谁想象须通过人物动作、视线、表情或气泡指向保持清楚，不把别人的想法转给旁白主角。
speech_turns.source_text、source_subtitles、intent 和导演说明都是内部语义依据，不是画中文字指令；
其中的引号也不意味着要把原文逐字画出来。主观想象与引用仍是对应主体的观点，不伪装成现实事实。
画面优先不等于全面禁字。菜单项目、店招/路牌、物体标签、必要数字等，若确实属于当前场景且
对理解有用，可以放在合理的真实载体上，保持简短准确；不要为了禁字删去合理场景信息，
也不要为显示原文另造招牌或标签。用户明确要求的必要文字仍须尊重。
texts 与 reference_texts 只登记经过上述选择、实际需要显示的文字及 owner、container；无字填[]。
无字图案气泡不登记到 texts，内容与归属由画面/动作描述承接。需要显示的文字才用引号标明。
定稿与局部修订延续同一模式：保持主体、事件顺序、发言归属和已选图案，
保留已选短反应词、关键评价与必要场景文字的精确原文、owner 和 container，不能以少字为由自行删掉。
不重新添加未选用的带字对白或解释，不输出与已选文字冲突的“全面禁止文字”。修复格式或漏项也不得退回原文复制。
"""


def text_mode_contract(context: dict[str, Any]) -> str:
    """Return the original contract verbatim unless visual-first is selected."""
    if dynamic_text_mode(context) == MEDICAL_PAPER:
        return medical_contract(context, 'text')
    return VISUAL_FIRST_CONTRACT if dynamic_text_mode(context) == VISUAL_FIRST else TEXT_CONTRACT


def approved_visible_texts(plan: Any, *, include_reference: bool = True, medium: str = 'video') -> list[str]:
    """Return the exact visible strings selected by the structured director.

    Narration and subtitle text deliberately do not enter this list.  It is the
    small, authoritative handoff used by finalizers and model adapters.
    """
    if not isinstance(plan, dict):
        return []
    entries = []
    if medium == 'image':
        # A core still is not the union of every phase in the video.
        if 'reference_texts' in plan:
            entries.extend(plan.get('reference_texts') or [])
        else:
            beats = plan.get('beats') or []
            index = int(plan.get('reference_beat') or 1) - 1
            if 0 <= index < len(beats) and isinstance(beats[index], dict):
                entries.extend(beats[index].get('texts') or [])
    else:
        for beat in plan.get('beats') or []:
            if isinstance(beat, dict):
                entries.extend(beat.get('texts') or [])
    if medium != 'image' and include_reference:
        entries.extend(plan.get('reference_texts') or [])
    result = []
    for entry in entries:
        text = str(entry.get('text') or '').strip() if isinstance(entry, dict) else ''
        if text and text not in result:
            result.append(text)
    return result


def visual_first_plan_issues(plan: Any, *, inspect_reference: bool = True) -> list[str]:
    """Flag potentially crowded text for review, not for automatic rejection."""
    if not isinstance(plan, dict):
        return []
    issues = []
    beats = plan.get('beats') or []
    all_texts = []
    for index, beat in enumerate(beats, 1):
        texts = beat.get('texts') or [] if isinstance(beat, dict) else []
        if len(texts) > 1:
            issues.append(f'第{index}阶段同时出现{len(texts)}处文字；若影响阅读，可只突出当前重点')
        all_texts.extend(texts)
    reference = plan.get('reference_texts') or []
    if inspect_reference and len(reference) > 2:
        issues.append(f'核心参考图有{len(reference)}处文字；请核对是否都需要同时可见')
    if inspect_reference:
        all_texts.extend(reference)
    distinct = []
    for entry in all_texts:
        text = str(entry.get('text') or '').strip() if isinstance(entry, dict) else ''
        if not text:
            continue
        compact = re.sub(r'\s+', '', text)
        if len(compact) > 10 or (len(compact) > 5 and re.search(r'[，。！？；：,.!?;:]', compact)):
            issues.append(f'可见文字“{text}”较长；可保留必要原文，或用更短的文字配合画面')
        if text not in distinct:
            distinct.append(text)
    if len(distinct) > 2:
        issues.append(f'本镜有{len(distinct)}组不同文字；请核对观众是否有时间看清')
    return list(dict.fromkeys(issues))


_VISIBLE_TEXT_INSTRUCTION = re.compile(
    # Never cross another quoted string while searching for the displayed
    # text. Otherwise a closing quote can become the opening delimiter and
    # turn layout prose between two labels into invented visible text.
    r'(?P<context>[^“”「」『』"\n]{0,28}(?:对话气泡|想象气泡|文字气泡|标签气泡|标注|标签|说明框|标题|字幕条|画面文字|'
    r'speech bubble|thought bubble|text bubble|callout|caption|subtitle|title|label|footer|heading)'
    r'[^“”「」『』"\n]{0,18}(?:显示|写着|写有|出现|浮现|变为|内容为|shows?|displays?|reads?|contains?)?\s*)'
    r'[“「『\"](?P<text>[^”」』\"\n]{1,120})[”」』\"]'
, re.I)
_NEGATIVE_VISIBLE_TEXT = re.compile(
    r'不|无|禁止|避免|移除|消失|删去|清除|不要|不得|\b(?:no|not|without|remove|omit|avoid|disappear)\b', re.I)

_QUOTED_TEXT = re.compile(r'[“「『\"](?P<text>[^”」』\"\n]{1,120})[”」』\"]')
_DISPLAY_VERB = re.compile(r'(?:显示|写着|写有|浮现|呈现|出现|标有|标为|变为|内容为)\s*$')
_DISPLAY_SUFFIX = re.compile(r'^\s*(?:(?:[一二三四五六七八九十两\d]+个?)?(?:大字|文字|字样)|几个字|标题|标签)')


def explicit_visible_texts(prompt: str) -> list[str]:
    """Read explicit display instructions, never all quoted source narration.

    Also cover a list of labels after a single display verb and floating words
    such as 浮现“先用药”三个大字. Negative/removal clauses are not additions.
    """
    result = []
    prompt = str(prompt or '')
    for clause in re.split(r'[。；;\n]', prompt):
        previous_end = 0
        previous_display = False
        for match in _QUOTED_TEXT.finditer(clause):
            prefix = clause[previous_end:match.start()]
            # Don't let an earlier disappearance suppress a later appearance.
            local = re.split(r'[，,]', prefix)[-1]
            negative = bool(_NEGATIVE_VISIBLE_TEXT.search(local))
            continued = previous_display and bool(re.fullmatch(r'\s*[、和及与,，]\s*', prefix))
            # A suffix on the preceding quote (…“研究”标题，下方出现“人群”的图标)
            # must not turn the next, unrelated illustration into literal text.
            labelled = bool(_VISIBLE_TEXT_INSTRUCTION.search(local + match.group(0)))
            explicit = (labelled or continued or
                        bool(_DISPLAY_VERB.search(local) and
                             _DISPLAY_SUFFIX.match(clause[match.end():])))
            previous_display = explicit and not negative
            if previous_display and match.group('text').strip() not in result:
                result.append(match.group('text').strip())
            previous_end = match.end()
    return result


def motion_text_handoff_issues(plan: Any) -> list[str]:
    """Ask the director to reconcile display prose with its own registry.

    Do not promote subtitles/intent to approved text or guess an owner/container.
    """
    if not isinstance(plan, dict):
        return []
    issues = []
    scopes = [(f'第{index}阶段', beat.get('action', ''), beat.get('texts') or [])
              for index, beat in enumerate(plan.get('beats') or [], 1) if isinstance(beat, dict)]
    if plan.get('version') == 2:
        scopes.append(('核心图', plan.get('reference_visual', ''), plan.get('reference_texts') or []))
    for label, prose, entries in scopes:
        allowed = {_visible_text_key(str(row.get('text') or '')) for row in entries if isinstance(row, dict)}
        for text in explicit_visible_texts(prose):
            if _visible_text_key(text) not in allowed:
                issues.append(f'{label}描述要求显示“{text}”，但对应文字清单漏登；'
                              '若确需显示，请补齐本阶段的 text、owner、container；'
                              '否则将该处改为具体动作或图案，不要把后续阶段文字加入核心图')
    return issues


def stage_display_issues(plan, paragraphs=None):
    """Check individual display states, not the union of all approved captions.

    A board can stay in place after its labels change. Only treat explicit
    retention of a unique label/container as a request to retain its text.
    """
    issues = []
    previous = []
    for index, beat in enumerate(plan['beats']):
        prose = paragraphs[index] if paragraphs is not None else beat['action']
        current = beat['texts']
        visible = {_visible_text_key(t['text']) for t in current}
        label = f'第{index + 1}阶段'
        # Quoted numbers after a display verb, including a list with a shared
        # verb. Do not interpret quoted narration or removal as new labels.
        for part in re.split(r'[。；;，,\n]', prose):
            for quote in _QUOTED_TEXT.finditer(part):
                if (_visible_text_key(quote['text']) in visible
                        and re.match(r'\s*(?:不再显示|已消失|已移除|已撤去)', part[quote.end():])):
                    issues.append(f"{label}的 texts 仍有“{quote['text']}”，但正文说它已消失。")
            if re.search(r'不再|移除|消失|撤去|清除|不显示|禁止|不要|淡出', part):
                continue
            for match in re.finditer(
                    r'(?:出现|显示|亮出|浮现|写着|标有|写有|标注为|写上|呈现)\s*'
                    r'((?:[“「『"][^”」』"]{1,80}[”」』"]\s*[、和及与]?\s*)+)', part):
                for quote in _QUOTED_TEXT.finditer(match[1]):
                    text = quote['text']
                    if re.search(r'\d', text) and _visible_text_key(text) not in visible:
                        issues.append(f'{label}显示“{text}”却未登记在本阶段 texts，不能用其他阶段代替。')
            for match in re.finditer(r'带(?:有)?[“「『"]([^”」』"]{1,80})[”」』"](?:短)?标签', part):
                if _visible_text_key(match[1]) not in visible:
                    issues.append(f'{label}要求标签“{match[1]}”，请在本阶段 texts 登记或去掉这个标签要求。')
        for old in previous:
            container = old['container']
            if (len(container) < 3 or not container.endswith(('标注', '标签', '气泡', '标题', '注释'))
                    or any(item['container'] == container for item in current)
                    or sum(t['container'] == container for t in previous) != 1):
                continue
            for clause in re.split(r'[。；;，,\n]', prose):
                if (container not in clause or re.search(r'不再|不保留|先保留.*再|随后消失', clause)):
                    continue
                keep = r'(?:保留|继续显示|保持可见|仍然可见)'
                if (re.search(re.escape(container) + r'(?:同时|继续|仍然|仍)?' + keep, clause)
                        or re.search(keep + r'.{0,12}' + re.escape(container), clause)):
                    issues.append(f'{label}要求保留{container}，但本阶段 texts 已移除它。'
                                  '若已移除，请明确消失，不可同时保留。')
                    break
        previous = current
    return list(dict.fromkeys(issues))


def _visible_text_key(text: str) -> str:
    # Only normalize punctuation width, not words, numbers, units or operators.
    return text.strip().translate(str.maketrans('？，！：；（）', '?,!:;()'))


def visual_first_prompt_issues(prompt: str, plan: Any, *, medium: str = 'video') -> list[str]:
    """Find finalizers that reintroduced narration as visible dialogue."""
    allowed = {_visible_text_key(text) for text in approved_visible_texts(plan, medium=medium)}
    issues = []
    for text in explicit_visible_texts(prompt):
        if _visible_text_key(text) in allowed:
            continue
        issues.append(f'擅自新增未入选的画中文字“{text}”；应改用动作、表情或具体图案')
    return list(dict.fromkeys(issues))


def remove_unapproved_visible_text(prompt: str, plan: Any) -> str:
    """On finalizer retry, turn invented displayed words into a non-text visual."""
    allowed = {_visible_text_key(text) for text in approved_visible_texts(plan)}

    def replace(match: re.Match[str]) -> str:
        text = match.group('text').strip()
        if _visible_text_key(text) in allowed or _NEGATIVE_VISIBLE_TEXT.search(match.group('context')):
            return match.group(0)
        return match.group('context') + '无字图案'

    return _VISIBLE_TEXT_INSTRUCTION.sub(replace, str(prompt or ''))


def visual_first_long_text_issues(prompt: str) -> list[str]:
    """Check explicit visible prose even before a motion plan exists."""
    issues = []
    for match in _VISIBLE_TEXT_INSTRUCTION.finditer(str(prompt or '')):
        if _NEGATIVE_VISIBLE_TEXT.search(match.group('context')):
            continue
        text = match.group('text').strip()
        compact = re.sub(r'\s+', '', text)
        if len(compact) > 10 or (len(compact) > 5 and re.search(r'[，。！？；：,.!?;:]', compact)):
            issues.append(f'画中长句“{text}”建议改为具体无字图案、动作或必要短词；完整解释交给配音')
    return list(dict.fromkeys(issues))
