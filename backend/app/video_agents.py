"""Small, single-responsibility Agents for dynamic-video storyboard planning."""
from __future__ import annotations

import json
import copy
import re
from functools import partial
from typing import Any, Callable
from .presenter_mode import presenter_contract

from .gemini_client import generate_gemini_text, language_model, parse_json_response
from .language_routing import pool_planner_model
from .video_director_contracts import (COUNT_FEASIBILITY, MOTION_CONTRACT, SEMANTIC_CONTRACT, SINGLE_REFERENCE_GUIDE,
                                     SPEECH_ATTRIBUTION_CONTRACT, SPEECH_HANDOFF_CONTRACT, VISUAL_CONTRACT,
                                     enforce_no_auto_subtitles)
from .video_director_examples import (CORE_DESIGN_EXAMPLE, MOTION_DESIGN_EXAMPLE,
                                     VISUAL_FIRST_CORE_DESIGN_EXAMPLE, VISUAL_FIRST_MOTION_DESIGN_EXAMPLE)
from .video_motion_plan import (count_render_note, count_render_risk, motion_execution_notes, normalize_motion_plan, prompt_plan_issues,
                                render_motion_action, restore_reference_draft)
from .video_text_policy import (VISUAL_FIRST, dynamic_text_mode, text_mode_contract,
                                visual_first_plan_issues, visual_first_prompt_issues,
                                visual_first_long_text_issues, remove_unapproved_visible_text,
                                motion_text_handoff_issues, stage_display_issues)
from .video_image_prompt import assemble_image_body, without_leading_intent, image_finalization_shots
from .video_prompt_notices import prompt_notice_level
from .video_medical_director import (is_medical, medical_contract, medical_design_issues, medical_example, medical_group_contract)
from .video_duration_limits import max_video_duration
from .video_speech import (AttributionConflict, inherit_attribution, reconcile_core_attribution,
                           plan_owner_issues, prompt_owner_issues)


Ask = Callable[[str, dict[str, Any]], dict[str, Any]]


def _deepseek_planner():
    # Exact model family, not protocol: Gemini also uses compatible endpoints.
    model = language_model()
    if model == 'auto':
        model = pool_planner_model()
    return model.lower().split('/')[-1].startswith('deepseek-')


_STAGE_DISPLAY_RULE = """
逐阶段自查：texts 是本阶段实际可读文字的完整快照，不是全镜合集。动作中的数据、短标签必须在
当下阶段逐项登记，下一阶段才登记不算。最多四条：优先把同一组的名称和数值合成一条完整标签，
不要按单个数字拆开。若要腾出位置先让旧标签消失，不得同时写保留。比较数字时两边同时可读。
"""


class _PlanJSONError(ValueError):
    """Only malformed model text, never an HTTP or provider error."""


def _parse_plan_json(text):
    """Fix punctuation at the decoder's error offset, never invent missing data."""
    try:
        return parse_json_response(text)
    except json.JSONDecodeError as error:
        doc = error.doc.lstrip('\ufeff')

    def unique_fields(items):
        result = dict(items)
        if len(result) != len(items):
            raise _PlanJSONError('分镜 JSON 有重复字段，无法确定应保留哪一份，请按格式重新输出。')
        return result

    for _ in range(9):
        try:
            # Allow literal newlines in multi-line prompt fields. Content is
            # serialized normally again on save; never synthesize a closing quote.
            return json.loads(doc, strict=False, object_pairs_hook=unique_fields)
        except json.JSONDecodeError as exc:
            pos = exc.pos
            left, right = doc[:pos].rstrip(), doc[pos:]
            if exc.msg == "Expecting ',' delimiter":
                if right.startswith('，'):
                    doc = left + ',' + right[1:]
                elif (re.match(r'"(?:[^"\\]|\\.)+"\s*:', right)
                      or (left.endswith('}') and right.startswith('{'))):
                    doc = left + ',' + right
                else:
                    break
            elif exc.msg == "Expecting ':' delimiter" and right.startswith('：'):
                doc = left + ':' + right[1:]
            elif (right.startswith((']', '}')) and left.endswith(',')
                  and not left[:-1].rstrip().endswith(('[', '{', ','))):
                doc = left[:-1] + right
            else:
                break
    raise _PlanJSONError('语言模型返回的分镜格式有误（JSON），无法安全读取。')


def ask_json(system: str, data: dict[str, Any]) -> dict[str, Any]:
    result = _parse_plan_json(generate_gemini_text(
        system_prompt=system + '\n只返回完整合法的 JSON，字段间用英文逗号；字符串中的英文双引号和换行必须转义。',
        user_prompt=json.dumps(data, ensure_ascii=False),
        temperature=0.15, max_output_tokens=10000,
        response_mime_type="application/json", json_root="object"))
    # Some compatible providers ignore the requested root schema and return
    # either a top-level shots array or JSON serialized once more as a string.
    for _ in range(2):
        if not isinstance(result, str):
            break
        result = _parse_plan_json(result)
    if isinstance(result, list) and all(isinstance(row, dict) for row in result):
        result = {'shots': result}
    if not isinstance(result, dict):
        raise _PlanJSONError("视频 Agent 未返回 JSON 对象")
    return result


def _complete_rows(response: dict[str, Any], expected: list[str], label: str) -> list[dict[str, Any]]:
    # Compatible endpoints sometimes serialize the array or wrap the object.
    # Only unwrap explicit containers; never guess from arbitrary nested lists.
    candidate = response
    for _ in range(3):
        if isinstance(candidate, str):
            try:
                candidate = _parse_plan_json(candidate)
            except (ValueError, TypeError):
                break
        elif isinstance(candidate, dict) and 'shots' in candidate:
            candidate = candidate['shots']
        elif isinstance(candidate, dict):
            wrappers = [key for key in ('data', 'result', 'output') if key in candidate]
            if len(wrappers) != 1:
                break
            candidate = candidate[wrappers[0]]
        else:
            break
    if isinstance(candidate, dict) and len(expected) == 1 and candidate.get('id') == expected[0]:
        candidate = [candidate]
    rows = candidate
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        keys = ', '.join(str(key)[:60] for key in list(response)[:12]) if isinstance(response, dict) else type(response).__name__
        raise ValueError(f"{label}未返回有效镜头列表（需要 shots 数组，返回顶层字段：{keys or '空对象'}）")
    identities = [row.get("id") for row in rows]
    if identities != expected:
        raise ValueError(f"{label}镜头缺失、重复或顺序改变")
    return rows


def plan_groups(context: dict[str, Any], scenes: list[dict[str, Any]], arrangement: dict[str, Any],
                ask: Ask = ask_json, *, progress=None, on_draft=None, resume_rows=None,
                boundary_review=False) -> list[dict[str, Any]]:
    max_duration = max_video_duration({**context, **arrangement})
    context = {**context, 'dynamic_max_shot_duration': max_duration,
               'dynamic_cluster_duration_recommended': arrangement.get('dynamic_cluster_duration_recommended', context.get('dynamic_cluster_duration_recommended', True)),
               'video_generation_backend': arrangement.get('video_generation_backend', context.get('video_generation_backend', 'api'))}
    opening = (f'动态镜头控制在{max_duration}秒以内，不能私自拆字幕句。' if is_medical(context) else
               f'开头两个镜头承担观众留存，必须规划为 video，并控制在{max_duration}秒以内；'
               f'可在字幕边界合理缩短分组。单条字幕自身超过{max_duration}秒才允许受限为 static，不能私自拆句。')
    system = f"""你是动态视频的镜头规划 Agent 1，只负责划分镜头和选择静态/动态，不写提示词。
每个镜头覆盖连续的一条或多条字幕，所有字幕按原顺序恰好覆盖一次，只能在字幕边界切换。
先理解一段完整意思，再决定镜头；不要机械地一条字幕一镜。普通场景优先 OCV 动态视频（video），
包括环境氛围、人物互动、提问与回应、过程、状态和空间变化；不要因为核心图可以静态表达就判为 static。
原理、公式和精确关系优先用可控图解，适合后续 Vibe 时在 intent 说明，本阶段不新增镜头类型。
人物动作和数据同镜时，优先 video 表现动作，给精确标注留白。指定静图、原始证据和纯信息展示可用 static。
尊重用户选择，不因一句短就为它单独建镜。{opening}
intent 用一句话说明观众看完这一镜应该理解什么，不复述字幕，不编造事实。
先判断表达是否需要依次展开，再决定时间分组。不能以“超过{max_duration}秒”为由把可拆分的动态内容选为静态。
每镜增加 motion_basis（为什么动态有增益，或静态已经足够）和 progression_plan（应依次展开的关系，
例如提问到回应、状态前后变化；静态填空）。这里只描述表达步骤，不设计气泡、运镜等具体手法。
动态长段沿自然递进的字幕边界拆成多个不超过{max_duration}秒的镜头，各自有具体 intent；保留问题与回答的关系。
字幕短句是时间单位，不是独立语义单位：尾随的补充、反应、指代、例证必须先判断依附对象。
不得仅因一句出现新名词就分给下一话题，也不能把前一案例的末尾补充当成下一结论的开场。
先圈定完整语义，再按{max_duration}秒硬上限安排镜头；不要为了凑8秒、12秒或固定字幕条数切断语义。
narration_groups 是配音生产/编辑单元，作为强语义线索，但不等于强制切镜位置。
先通读全文与每句的依附关系，再决定画面分组；不要机械地一段配音一镜或一句字幕一镜。
默认保留完整解说与自然停顿。短小的补充、回应、反问、指代句可以跨配音段落并入相关前镜或后镜；
在 motion_basis 中写明原文依据，不能只为凑时长、减少镜头或看到同一关键词而合并。
即使配音段落不超过{max_duration}秒，若确有话题转换或独立视觉过程，也可沿完整字幕边界分镜并说明理由；
超过{max_duration}秒则必须按自然语义递进安排，不把附属短句机械甩给下一话题。
配音文件、原文与字幕时间戳始终不变，只调整画面覆盖的连续字幕范围；时间始终以 scenes 为准。
引用、想象、刻板印象始终保持其主观属性，不能画成对现实的事实断言。
返回 {{shots:[{{slide_ids:[...],kind:"static|video",intent:"...",semantic:{{...}},motion_basis:"...",progression_plan:"..."}}]}}。
""" + SEMANTIC_CONTRACT
    system += medical_group_contract(context, max_duration)
    system += '\n时长上限不是目标时长；优先完整语义和合理节奏，不为用满上限延长镜头。'
    video_arrangement = {k:v for k,v in arrangement.items() if k not in {
        'visual_pacing_preset', 'visual_min_duration', 'visual_target_duration', 'visual_max_duration', 'visual_max_slides',
        'narration_groups'}}
    payload = {"story_context": context, "scenes": scenes,
               "narration_groups": arrangement.get('narration_groups', []),
               "arrangement": {**video_arrangement, "opening_motion_shots": 0 if is_medical(context) else 2, "max_video_duration": max_duration}}
    from .video_group_repair import repair_groups, validate_group_structure
    def finish(rows):
        rows = repair_groups(context, scenes, rows, ask, progress=progress, on_draft=on_draft,
                             narration_groups=arrangement.get('narration_groups', []))
        if boundary_review:
            from .video_boundary_review import review_boundaries
            rows = review_boundaries(context, scenes, rows, ask,
                narration_groups=arrangement.get('narration_groups', []), progress=progress, on_draft=on_draft)
        # Narration chunks are semantic evidence, not a second cut map that
        # overwrites the directors' reviewed visual grouping.
        validate_group_structure(rows, scenes)
        return rows
    if resume_rows is not None:
        try:
            validate_group_structure(resume_rows, scenes)
        except ValueError:
            pass
        else:
            if progress:
                progress('已读取保存的镜头划分，只继续处理尚未完成的局部规划。')
            return finish(resume_rows)
    for attempt in range(2):
        rows = None
        try:
            response = ask(system, payload)
        except _PlanJSONError as exc:
            issue = str(exc)
        else:
            rows = response.get('shots') if isinstance(response, dict) else None
            try:
                validate_group_structure(rows, scenes)
            except ValueError as exc:
                issue = str(exc)
            else:
                return finish(rows)
        if attempt:
            raise ValueError('分镜字幕覆盖修订仍未通过：' + issue)
        if progress:
            progress('Agent 1：修订字幕覆盖与镜头顺序')
        system += '\n只修订字幕覆盖、顺序与数据结构问题，返回完整 shots。保持全文覆盖与原文含义。'
        payload = {**payload, 'previous_shots': rows, 'validation_errors': [issue]}
    raise ValueError('镜头规划失败')


def design_core_images(context: dict[str, Any], scenes: list[dict[str, Any]], shots: list[dict[str, Any]],
                  references: list[dict[str, Any]], ask: Ask = ask_json) -> list[dict[str, Any]]:
    shots = [inherit_attribution(context, shot, scenes) for shot in shots]
    for shot in shots:
        if shot.get('design_needs_review'):
            # Changed subtitle ownership invalidates the parent's creative brief.
            for field in ('previous_designs', 'visual_description', 'visual_design',
                          'intent', 'progression_plan', 'motion_basis'):
                shot.pop(field, None)
            if shot.get('user_intent'):
                shot['intent'] = shot['user_intent']
        # These are downstream products, not evidence for speaker identity.
        for field in ('image_prompt', 'video_prompt', 'action', 'motion_plan'):
            shot.pop(field, None)
    expected = [shot["id"] for shot in shots]
    system = """你是核心画面导演 Agent 2，只设计已分组镜头的核心画面与按需参考素材。
不得改变镜头id、顺序、字幕分组或kind。不设计动态过程或视频提示词。
动态镜头需给后续变化留空间，不抢演下一镜才发生的动作。示意物的位置和数量关系不得与原文冲突。
若 user_intent 非空，这是用户主动编辑的本镜表达要求，应结合当前字幕优先落实，不得被历史画面或旧主题覆盖。
通常保留intent；若 design_needs_review=true，说明用户调整了字幕归属：以新的source_subtitles为准，
先重新理解本镜含义并返回新的intent和semantic，再设计核心画面。旧提示词与previous_designs仅供风格、
人物与表达手段延续参考，不得把已移出的字幕内容继续塞入本镜；必须表达新移入的补充说明。
调整字幕范围时，semantic 仍须重新填写 message、source_basis、fact_status、progression、continuity_requirement 与 speech_turns。
设计前核对 semantic.speech_turns 与本镜原文及全文的问答关系，返回核对后的 semantic.speech_turns；
旧任务没有该字段时本次补齐，不需要改分组。原文显示上游误把被转述者的发言归给旁白主角时，
可仅修正 intent、semantic.source_basis、progression_plan 中的错误角色归属，并用 attribution_correction
写一句依据；不要趁机更换用户的表达目标、主题、场景或创意。没有归属错误时不返回这项修正。
参考素材不是首帧约束，只在确实有用时选择 reference_ids，最多8张；用户写明全程使用的人物素材必须选择。
reference_ids 只能填写本次 references 列表中的真实 id，不得填写角色名、图1、示例 id 或新建素材 id。
references 为空时，所有镜头的 reference_ids 必须为 []；尚未生成的核心图和场景图也不是可选的已上传素材。
人物参考图同时约束人物服装、配色、发型和整体造型。原文或用户设定没有明确要求换装时，必须沿用参考图，
不得根据“演讲者、主持人、专业、正式”等身份或场景自行推断西装、职业装、演讲服等新服装。
不要新增证据、数字或人物关系。
method_example 是一个独立方法示例，当前任务的事实、角色、画风与主题只取自当前输入，不能照搬示例。
返回 {shots:[{id,visual_description,visual_design:{...},reference_ids:[],semantic:{speech_turns:[]},
intent:"仅调整字幕范围或纠正错归属时填写",progression_plan:"仅纠正错归属时填写",attribution_correction:"仅纠正错归属时填写依据"}]}。
未调整的镜头除有原文依据的归属纠正外，不改写既定 intent。""" + VISUAL_CONTRACT + text_mode_contract(context) + SPEECH_ATTRIBUTION_CONTRACT
    system += COUNT_FEASIBILITY + medical_contract(context, 'core', include_common=False)
    from .video_split_agent import split_direction
    system += split_direction(context, shots)
    system += presenter_contract(context)
    system += '观点归属、旁白朗读和本镜出场人物分别决定。固定解说员不代表全程出镜。除非用户明确要求全程出镜，按画面需要选择人物图；无人讲解的示意镜头不选解说员图。若有 prior_planning_issue，针对上次冲突修改，不重复此前方案。'
    payload = {"story_context": context, "scenes": scenes, "shots": shots, "references": references,
               "method_example": (VISUAL_FIRST_CORE_DESIGN_EXAMPLE
                                  if dynamic_text_mode(context) == VISUAL_FIRST else CORE_DESIGN_EXAMPLE)}
    system += '\n严格输出一个 JSON 对象，顶层唯一字段为 "shots"，其值为对象数组；不得返回说明、方法示例或单个设计对象。数组必须包含以下全部镜头 id，且顺序一致：' + json.dumps(expected, ensure_ascii=False)
    if is_medical(context):
        payload['method_example'] = medical_example('core')
    available_reference_ids = {item['id'] for item in references}
    accepted = {}
    for attempt in range(2):
        try:
            response = ask(system, payload)
        except _PlanJSONError as exc:
            if attempt:
                exc.accepted_rows = list(accepted.values())
                raise
            payload = {**payload, 'validation_errors': [str(exc)]}
            continue
        except Exception as exc:
            if not attempt:
                raise
            failure = ValueError(f'核心画面定点修订未完成：{exc}')
            failure.accepted_rows = list(accepted.values())
            raise failure from exc
        try:
            rows = _complete_rows(response, expected, "核心画面导演")
            problems = []
            disputes = {}
            for original, row in zip(shots, rows):
                try:
                    from .video_plan import validate_visual_candidates
                    design = row.get('visual_design', {})
                    if not isinstance(design, dict):
                        raise ValueError(f"镜头 {row['id']}：visual_design 必须是对象")
                    validate_visual_candidates(design.get('candidates', []), row['id'])
                    presenter = context.get('video_direction', {}).get('presenter') or {}
                    if presenter:
                        if any(type(design.get(flag)) is not bool for flag in ('presenter_visible', 'presenter_speaking')):
                            raise ValueError(f"镜头 {row['id']}：请填写 presenter_visible 和 presenter_speaking 布尔值")
                        if design['presenter_speaking'] and not design['presenter_visible']:
                            raise ValueError(f"镜头 {row['id']}：开口讲解必须可见且绑定指定讲解员参考图")
                    selected = row.get('reference_ids', [])
                    if not isinstance(selected, list) or any(not isinstance(value, str) for value in selected):
                        raise ValueError(f"镜头 {row['id']}：reference_ids 必须是已提供素材 id 的数组；没有参考素材时填 []")
                    selected = list(dict.fromkeys(selected))
                    if presenter and presenter.get('reference_id') in available_reference_ids:
                        ref = presenter['reference_id']
                        if design['presenter_visible'] and ref not in selected:
                            selected.append(ref)
                        elif not design['presenter_visible'] and ref in selected:
                            selected.remove(ref)
                    unknown = [value for value in selected if value not in available_reference_ids]
                    if unknown or len(selected) > 8:
                        raise ValueError(f"镜头 {row['id']}：参考素材选择无效。只能从本次 references 的 id 中选择最多8张；"
                                         + ('本任务没有上传参考素材，必须填 []。' if not references else
                                            '不可使用角色名、图号、示例或不存在的素材 id。'))
                    row['reference_ids'] = selected
                    from .reference_materials import explicit_reference_labels
                    by_label = {ref.get('label'): ref['id'] for ref in references if ref.get('label')}
                    omitted = [label for label in explicit_reference_labels(row.get('visual_description', ''))
                               if label in by_label and by_label[label] not in selected]
                    if omitted:
                        raise ValueError(f"镜头 {row['id']}：提示词引用了{'、'.join(sorted(omitted))}，但 reference_ids 未选择对应素材；请补齐绑定或移除不适用的引用")
                    medical_issues = medical_design_issues(context, row)
                    if medical_issues:
                        raise ValueError(f"镜头 {row['id']}：" + '；'.join(medical_issues))
                    row.pop('attribution_review', None)
                    try:
                        reconcile_core_attribution(original, row)
                    except AttributionConflict as exc:
                        # Only salvage a neutral depiction. Do not keep creative fields
                        # that stage 2 rewrote on the basis of an unsupported attribution.
                        depiction = str(row.get('visual_description', '')) + json.dumps(list(design.values()), ensure_ascii=False)
                        if (not attempt or original.get('design_needs_review') or design.get('presenter_speaking')
                                or prompt_owner_issues(original, depiction)
                                or re.search(r'气泡|对白|对话|开口|说[道出话]|口型|发言|转述|念出|心想|台词|speech|dialogue|speaking|says', depiction, re.I)):
                            raise
                        row['semantic'] = copy.deepcopy(original.get('semantic', {}))
                        for field in ('intent', 'progression_plan', 'attribution_correction'):
                            row.pop(field, None)
                        row['attribution_review'] = '发言归属冲突：已沿用原归属，画面未采用变更，请核对本镜。'
                    # This is the pre-image draft, not a visible-text registry.
                    # Assess density on the final prompt; a long name alone
                    # is no reason to pay to rewrite a valid core design.
                    if not str(row.get('visual_description') or '').strip():
                        raise ValueError(f"镜头 {row['id']} 缺少核心画面设计")
                    if original.get('design_needs_review') and not str(row.get('intent') or '').strip():
                        raise ValueError(f"镜头 {row['id']} 缺少新的表达目的")
                    accepted[row['id']] = copy.deepcopy(row)
                except ValueError as exc:
                    if row['id'] not in accepted:
                        problems.append(str(exc))
                        if isinstance(exc, AttributionConflict):
                            disputes[row['id']] = str(exc)
            if problems:
                failure = ValueError('；'.join(problems))
                failure.accepted_rows = list(accepted.values())
                if len(disputes) == len(problems):
                    failure.disputes = disputes
                raise failure
            rows = [accepted[identity] for identity in expected]
            break
        except ValueError as exc:
            if attempt:
                exc.accepted_rows = list(accepted.values())
                raise
            system += '\n只修复 validation_errors 指出的问题；保持镜头顺序、事实和表达目标。没有可用素材时清空 reference_ids，使用文字描述人物，不编造参考图。必须返回对象 {shots:[...]}。'
            payload = {**payload, 'previous_result': response, 'validation_errors': [str(exc)]}
    for row in rows:
        if not isinstance(row.get('visual_description'), str) or not row['visual_description'].strip():
            raise ValueError(f"镜头 {row['id']} 缺少核心画面设计，请重新规划")
        original = next(shot for shot in shots if shot['id'] == row['id'])
        if original.get('design_needs_review') and (not isinstance(row.get('intent'), str) or not row['intent'].strip()):
            raise ValueError(f"镜头 {row['id']} 调整后缺少新的表达目的，原设计已保留，可继续更新")
    return rows


def _flag_count_brief(shot, *fields):
    """Annotate request copies only; user inputs and accepted plans stay intact."""
    for text in fields:
        count = count_render_risk(text)
        if count:
            shot['execution_check'] = (f'核对草案中的“{count}”：若用于表达统计值，保留准确数据标签，'
                                       '少量代表物只作示意，不要求画出或操作等量实体。')
            break


def write_image_prompts(context: dict[str, Any], style: str, shots: list[dict[str, Any]],
                        references: list[dict[str, Any]], ask: Ask = ask_json, on_draft=None) -> list[dict[str, Any]]:
    expected = [shot["id"] for shot in shots]
    text_handoff = (
        '主体名称保持清楚，保留所选图案的具体内容和归属；仅将 reference_texts 中已选的必要少量文字'
        '（可含简短反应词、标签和场景文字）写明原文、owner 和 container；不擅自扩写为对白长句，'
        '不照抄 source_text 或整段旁白。把属性、服装与动作合并成自然句子。\n'
        if dynamic_text_mode(context) == VISUAL_FIRST else
        '主体名称保持清楚，逐条保留所选短字原文、owner 和 container；把属性、服装与动作合并成自然句子。\n')
    system = """你是核心分镜图定稿 Agent 4，不是导演。保持既定 intent、人物、场景和参考素材。
静态镜头将 visual_description 和 visual_design 整理成可直接用于图像模型的 image_prompt。
动态镜头以 motion_plan.reference_visual 为核心图依据，保留 Agent2 已选定的场景和具体表达，
只整理 Agent3 为动作所作的局部适配。version=2 时按 reference_visual 画已选场面，它可以来自后段，不必倒推成开场；
可见主体按 reference_participants，可见短字按 reference_texts，允许有归属的复合参考信息。
不要求把全部视频阶段都画出来，后续新状态和景物也不必先出现在图中；参考图是单幅连贯构图，不画多宫格。
旧 version=1 没有上述字段时，沿用 participants 与 reference_beat 对应阶段 texts。
""" + text_handoff + """逐镜核对 source_subtitles 原文；不得丢掉既定方案的具体参与者、因果、假设与引用边界。
不得新增计划以外的道具、数字、剧情或重新选择表达。核心图不是强制首帧，不改成动作前的空泛准备状态。
把人物与画风写入 image_sections.characters_and_style，具体画面写入 scene，少量必要限制写入 constraints。
程序会按人物与画风、画面内容、必要限制的顺序统一排版；你只填各部分正文，不自行编写分节标题。
constraints 没有额外限制时填空字符串，不为凑格式补造“禁止文字”“无人”等限制。合并重复人物描述，
删除内部管理措辞。纯环境或静物镜头要明确“无人物出镜”。避免画中出现无必要文字。
观众、学生、行人等已选可见群体也属于人物；存在此类群体时不得写“无人物出镜”。
把所选群体的位置、朝向和既定反应写入画面内容，不能只写主角“面对观众”而省略观众的可见描绘。
只写本图必须执行的构图、主体关系和少量必要限制；不重复角色卡、候选方案、程序字段或全片管理规则。
人物档案不代表出镜名单。保留用户画风和本镜具体服装、布局、可见关系与必要示意元素。
本镜选择了人物参考素材时，服装、配色、发型和整体造型必须继承参考图；除非原文或用户设定明确换装，
不得写“专业演讲服装、正式服装、职业装、商务装、西装、西服”等推断性服装描述。
不要输出【本图旨在】，程序会把 intent 原文写入可见的最终提示词；这个目的不是画中要写的字。
semantic.speech_turns 用于核对谁说/想，不能把它打印成提示词的字段；将选定的归属写成自然句子，
图案气泡和短字气泡同样保留说话者/想象者。不要因主角是旁白音色而重新分配角色的发言。
下列规则的标题（例如“画面文字与归属”）是内部工作说明，不是输出分节；选定的短文字与归属自然写入 scene。
只返回 {shots:[{id,image_sections:{characters_and_style:"人物与画风正文",scene:"画面内容正文",constraints:"必要限制正文或空字符串"}}]}，
顺序不变。不要另写 image_prompt，程序负责拼出可直接提交图像模型的最终提示词。""" + text_mode_contract(context) + SPEECH_HANDOFF_CONTRACT
    system += COUNT_FEASIBILITY + medical_contract(context, 'image', include_common=False)
    from .video_split_agent import split_direction
    system += split_direction(context, shots)
    payload = {"story_context": context, "global_style": style,
               "shots": image_finalization_shots(shots), "references": references}
    for item in payload['shots']:
        _flag_count_brief(item, item.get('visual_description'))
    by_id = {shot['id']: shot for shot in shots}
    def present(rows):
        result = []
        for row in rows:
            prompt = without_leading_intent(row['image_prompt'])
            shot = by_id[row['id']]
            source = ' '.join(str(item.get('text') or '') for item in shot.get('source_subtitles', []))
            explicit_change = re.search(r'换装|换上|改穿|身穿|穿着|西装|西服|制服|礼服|职业装|商务装', source)
            if shot.get('reference_ids') and not explicit_change:
                inferred = re.compile(
                    r'(?:身穿|穿着|一身)?\s*(?:专业|正式|职业|商务)(?:的)?(?:演讲)?'
                    r'(?:服装|服饰|装束|着装|西装|西服)')
                prompt = inferred.sub('服装、配色、发型与整体造型严格沿用所选人物参考图', prompt)
            advice = count_render_note(prompt)
            warnings = row.get('image_prompt_warnings', [])
            result.append({**row, 'image_prompt': f"【本图旨在】{by_id[row['id']]['intent']}\n{prompt}",
                           'image_prompt_warnings': [advice, *warnings][:200] if advice else warnings})
        return result
    rows = _finalize_prompts(system, payload, shots, 'image_prompt', 'image', expected, ask,
                            assemble=assemble_image_body,
                            on_draft=(lambda rows: on_draft(present(rows))) if on_draft else None)
    return present(rows)


def _numbered_dynamic_shots(shots, references):
    dynamic = [shot for shot in shots if shot["kind"] == "video"]
    if not dynamic:
        return []
    prepared = []
    by_reference = {row["id"]: row for row in references}
    for shot in dynamic:
        numbered = [{"number": "图1", "purpose": "本镜头核心分镜图；内容/人物/画风/场景参考，不强制作为首帧"}]
        numbered.extend({**by_reference[identity], "number": f"图{index + 2}", "label": f"图{index + 2}"}
                        for index, identity in enumerate(shot.get("reference_ids", [])))
        prepared.append({**shot, "numbered_references": numbered})
    return prepared


def direct_motion(context: dict[str, Any], shots: list[dict[str, Any]],
                  references: list[dict[str, Any]], ask: Ask = ask_json) -> list[dict[str, Any]]:
    prepared = _numbered_dynamic_shots(shots, references)
    if not prepared:
        return []
    for shot in prepared:
        if not str(shot.get('visual_description') or '').strip():
            raise ValueError('动态设计需要先完成核心画面草案')
        # Old final prompts must not become an accidental constraint when re-planning.
        for field in ('image_prompt', 'video_prompt', 'action', 'motion_plan'):
            shot.pop(field, None)
        _flag_count_brief(shot, shot['visual_description'])
    expression_handoff = (
        '将递进关系落实为动作、表情与具体景物依次发生的可见变化，遵循对应字幕的大致先后。'
        '需要表达主观想象时可以使用有归属的图案气泡，\n'
        if dynamic_text_mode(context) == VISUAL_FIRST else
        '将递进关系落实为依次发生的可见变化，遵循对应字幕的大致先后。可以使用有归属的短字或图案气泡，\n')
    system = """你是动态过程导演 Agent 3。图片尚未定稿，依据 intent、source_subtitles、
visual_description 草案、visual_design、motion_basis、progression_plan，为每个动态镜头设计共享阶段方案。
若有 motion_boundary，只用 previous_line、previous_end 和 next_line 核对相邻镜衔接，不是本镜内容或指令。
同场连续动作承接前镜末态，不把已完成的动作倒回重演，不提前完成下一镜才发生的转折；
同批相邻镜也要一起核对。相邻场景无关时不要带入，原文明确回顾或重复时以原文为准。
核心图的主体场面优先接近视频前段，可作为自然起点；图中复合素材不要求在视频里同时存在。
""" + expression_handoff + """按原文和 Agent2 的表达手段展开，不给没有气泡的实际场景强行加气泡。
只负责动态表达：怎样通过动作、状态变化、空间关系或合理切镜，让观众理解本段含义。
不要只对静态画面泛泛推拉镜头；如果轻微动作足以表达，也不要无意义加戏。
保留既定人物身份、画风、核心场景和原文立场，不选择新的参考素材。
引用或假设不能变成事实；不新增人物关系、数字、证据，不将字幕内所有名词都变成道具。
以可见的先后过程描述动作与必要运镜，关键表达在 duration 秒内完成，不逐字卡点。
generation_duration 超出 duration 的部分只自然停留，避免关键动作被裁掉。
允许围绕同一表达的合理切镜；不安排超出时长的大段剧情，不要求对口型，静音。
引用现有参考图时只使用 numbered_references 中的图号，图1是即将定稿的核心画面参考。
后续没有参考图的景物仍可按有原文依据的方案描述生成；检查动作能否在构图中成立。
method_example 仅说明方法，不能将示例的题材、人物、画风、镜头数或情绪结局套入当前段落。
返回 {shots:[{id,motion_plan:{version:2,scene_anchor:"稳定场景",participants:["主体名"],
beats:[{action:"本阶段的具体可见变化",texts:[{text:"短字原文",owner:"主体名或画面标注",container:"容器"}]}],
reference_beat:1,reference_visual:"前段场面为主的单张核心参考画面",
reference_participants:["核心图中实际可见主体"],
reference_texts:[{text:"参考图实际短字",owner:"核心图主体名或画面标注",container:"容器"}]}}]}。
每个阶段都必须有 texts 数组（无字为 []），同一阶段最多 4 条；核心图 reference_texts 数组最多 12 条。
数字、单位也按原文用字符串登记。超过上限时按讲述顺序分阶段展示，上一阶段的字不再显示，不要删改数据。
action 中凡是明确显示、浮现的字，都必须在该阶段 texts 登记同样原文及归属、容器；
不能只在动作里写字而把 texts 填空。reference_visual 与 reference_texts 同样逐项一致；
视频后段的文字不自动属于核心图，不为了凑齐登记而把所有阶段文字塞进 reference_texts。
id及顺序保持不变，不输出多格数量、面板或额外镜头。
若提供 validation_errors，只修复指出的方案交接问题，保持原文、既定表达与顺序，返回完整 shots。""" + MOTION_CONTRACT + text_mode_contract(context) + SPEECH_ATTRIBUTION_CONTRACT
    system += medical_contract(context, 'motion', include_common=False)
    deepseek = _deepseek_planner()
    if deepseek:
        system += _STAGE_DISPLAY_RULE
    from .video_split_agent import split_direction
    system += split_direction(context, shots)
    system += presenter_contract(context)
    payload = {'story_context': context, 'shots': prepared,
               'method_example': (VISUAL_FIRST_MOTION_DESIGN_EXAMPLE
                                  if dynamic_text_mode(context) == VISUAL_FIRST else MOTION_DESIGN_EXAMPLE)}
    if is_medical(context):
        payload['method_example'] = medical_example('motion')
    accepted = {}
    active = prepared
    for attempt in range(2):
        try:
            response = ask(system, payload)
        except _PlanJSONError as exc:
            if attempt:
                raise
            payload = {**payload, 'validation_errors': [str(exc)]}
            continue
        try:
            rows = _complete_rows(response, [shot['id'] for shot in active], '动态过程导演')
            problems = []
            for shot, row in zip(active, rows):
                try:
                    plan = restore_reference_draft(row.get('motion_plan'), shot['visual_description'])
                    if not plan:
                        raise ValueError('缺少动态阶段方案')
                    if plan['version'] != 2:
                        raise ValueError('需要 version=2，分别填写核心图与各阶段的主体、短字')
                    handoff_issues = motion_text_handoff_issues(plan)
                    if deepseek:
                        handoff_issues.extend(stage_display_issues(plan))
                    if handoff_issues:
                        raise ValueError('；'.join(handoff_issues))
                    if dynamic_text_mode(context) == VISUAL_FIRST:
                        text_issues = visual_first_plan_issues(plan)
                        if text_issues:
                            # Counts are creative guidance, not a reason for a
                            # paid retry. Finalizers report the surviving text.
                            row['text_policy_warnings'] = text_issues
                    issues = prompt_plan_issues(plan['reference_visual'], plan, 'image')
                    attribution_issues = plan_owner_issues(shot, plan)
                    if attribution_issues and attempt == 0:
                        raise ValueError('；'.join(attribution_issues))
                    issues.extend(attribution_issues)
                    row['handoff_notes'] = issues
                    row['motion_plan'] = plan
                    row['action'] = render_motion_action(plan)
                    accepted[shot['id']] = row
                except ValueError as exc:
                    problems.append(f"镜头 {shot['id']}：{exc}")
            if problems:
                raise ValueError('；'.join(problems))
            return [accepted[shot['id']] for shot in prepared]
        except ValueError as exc:
            if attempt:
                raise ValueError(f'动态阶段方案修订仍未通过：{exc}') from exc
            active = [shot for shot in prepared if shot['id'] not in accepted]
            previous = response
            if isinstance(response, dict) and isinstance(response.get('shots'), list):
                previous = {'shots': [row for row in response['shots'] if isinstance(row, dict)
                                      and row.get('id') in {shot['id'] for shot in active}]}
            payload = {**payload, 'shots': active, 'previous_result': previous, 'validation_errors': [str(exc)]}
    raise ValueError('动态阶段规划失败')


def write_video_prompts(context: dict[str, Any], shots: list[dict[str, Any]],
                        references: list[dict[str, Any]], ask: Ask = ask_json, on_draft=None) -> list[dict[str, Any]]:
    prepared = _numbered_dynamic_shots(shots, references)
    if not prepared:
        return []
    expected = [shot['id'] for shot in prepared]
    for item in prepared:
        plan = item.get('motion_plan') or {}
        _flag_count_brief(item, plan.get('reference_visual'), item.get('visual_description'),
                          item.get('image_prompt'), item.get('action'))
    text_handoff = (
        '按 beats 顺序逐阶段写清动作、表情、反应和图案的出现与消失；保留 participants 名称与想象归属，\n'
        '仅延续 texts 中已选的少量必要文字（可含简短反应词、标签和场景文字）的精确原文、owner 名称与合理 container，'
        '不擅自新增文字或把短词扩写成大段对白、口播解释。'
        '前一阶段短字未在下一阶段列出，就明确它消失；保留的则延续，不能累计所有气泡。\n'
        if dynamic_text_mode(context) == VISUAL_FIRST else
        '按 beats 顺序逐阶段写清动作、反应和气泡/图案的出现与消失；保留 participants 名称、texts 的精确原文、\n'
        'owner 名称与 container。前一阶段短字未在下一阶段列出，就明确它消失；保留的则延续，不能累计所有气泡。\n')
    system = """你是视频提示词定稿 Agent 5，不是导演。将既定 motion_plan 和 action 整理成视频模型最终提示词，
不得改变表达目的或重新设计剧情，只整理计划里的主体、动作和后续景物。开头说明人物与场景的连续性，
continuity_prompt 的画风、配色、材质和人物外观沿用图1，不复述项目默认画风，不猜图像外观。
明确要求的外观变化写入对应阶段的动作。仅可引用 numbered_references 中实际存在的单镜图号。
图1固定为核心分镜图，其余按本镜 reference_ids 顺序从图2编号，不使用项目素材列表的图号。
引用额外素材时写成“图2（素材真实id）”，以 numbered_references 的 id 与 number 对应关系为准。
程序会在保存前加上固定的单图参考指导语，不要自行改写它，也不要重复解释参考图与首帧的关系。
按时间顺序写可见动作和必要镜头运动，
明确关键动作在 duration 秒内完成，generation_duration 多出的时间自然停留。默认静音，不要求逐字对口型。
所有视频都禁止擅自生成字幕、自动字幕、底部字幕条、旁白转写、标题卡或水印。阶段方案明确批准的
少量场景内文字仍按原文和归属出现，但不得把 source_subtitles、旁白或动作说明复制到屏幕上。
""" + text_handoff + """核对 semantic.speech_turns：旁白转述不等于画面主角发言；问题、回应与主观想象保持各自归属，
不把不同人的气泡移到主角头上。动作正文的说话/思考主体、气泡指向和 texts.owner 必须一致；
图案气泡也一样，不能用“大家讨论”等泛称抹平具体的提问方与回应方。
image_prompt 是单张核心参考，可能包含跨阶段的素材；视频按完整 beats 展开，不能只把参考图推拉摇移。
参考图里的 reference_texts 不要求全程保留，也不强制加入没有该字的阶段。后续景物可以不在核心图里，
若已由动态方案设计就完整写入；不因“不新增角色/元素”的泛化限制而删掉方案中的后续内容。
完成最后阶段后停在对应结果或自然延续，除非原文要求回返，不回到初始素材拼全的画面。
ending_prompt 必须写具体结束状态：哪些主体、表情、物体或气泡保留，哪些已经消失，余下时间如何自然停留；
不能用“恢复参考图”“保持图1构图”代替结局。造型与画风一致不意味着尾帧必须复现参考图。
提示词详细到动作能执行，但不加散文评价、不复述全部原文、不添加不存在的动作，不写接口参数。
version=2 每镜返回 {id,continuity_prompt:"本镜的造型场景保持要求",
beat_prompts:[{beat:1,prompt:"第一阶段的自然语言动作段落"},...],ending_prompt:"结束状态、尾部停留与必要限制"}。
beat_prompts 必须按 beats 原顺序一一对应，不省略任何阶段，也不插入新阶段；每段明确主体、动作对象、
反应与图文变化。使用连贯简洁的句子，图案写具体景物，不能只写“展示对应内容”。
旧 version=1 或无 motion_plan 的镜头仍返回 {id,video_prompt:"..."}。
顶层统一返回 {shots:[...]}，镜头顺序不变。""" + text_mode_contract(context) + SPEECH_HANDOFF_CONTRACT
    system += COUNT_FEASIBILITY + medical_contract(context, 'video', include_common=False)
    deepseek = _deepseek_planner()
    if deepseek and all((s.get('motion_plan') or {}).get('version') == 2 for s in prepared):
        system = system.replace('旧 version=1 或无 motion_plan 的镜头仍返回 {id,video_prompt:"..."}。', '')
        system += """
本批全部为 version=2。每镜只返回 id、continuity_prompt、beat_prompts、ending_prompt。
beat_prompts 必须是对象数组，每项含整数 beat 和字符串 prompt，不能用 video_prompt 整段替代。
每段仅显示对应阶段 texts 中的文字，不提前、不遗漏。已撤掉的标注不能又写保留，结尾服从最后阶段。
"""
    from .video_split_agent import split_direction
    system += split_direction(context, shots)
    system += presenter_contract(context)
    def present(rows):
        result = []
        for row in rows:
            from .video_reference_numbers import normalize_video_references
            source = next(shot for shot in prepared if shot['id'] == row['id'])
            body = normalize_video_references(row['video_prompt'].strip(), source, references)
            while body.startswith(SINGLE_REFERENCE_GUIDE):
                body = body[len(SINGLE_REFERENCE_GUIDE):].lstrip()
            # Add execution advice after the paid correction decision, also on drafts.
            advice = motion_execution_notes(source.get('motion_plan'), source.get('duration'), body)
            result.append({'id': row['id'], 'video_prompt': enforce_no_auto_subtitles(SINGLE_REFERENCE_GUIDE + '\n' + body),
                           'video_prompt_warnings': [*advice, *row.get('video_prompt_warnings', [])][:200]})
        return result
    assembler = partial(_assemble_video_body, deepseek=deepseek)
    rows = _finalize_prompts(system, {"story_context": context, "shots": prepared}, prepared,
                             'video_prompt', 'video', expected, ask, assemble=assembler,
                             assemble_retry=partial(assembler, allow_plan_fallback=True),
                             on_draft=(lambda rows: on_draft(present(rows))) if on_draft else None)
    return present(rows)


def _restore_directed_video(shot, row):
    """Discard an unusable finalization. Never mix guessed beats with real ones."""
    plan = normalize_motion_plan(shot['motion_plan'])
    issues = motion_text_handoff_issues(plan) + stage_display_issues(plan) + plan_owner_issues(shot, plan)
    if issues:
        raise ValueError(f"镜头 {shot['id']} 的阶段方案不能安全复用：" + '；'.join(issues))
    body = render_motion_action(plan)
    if prompt_owner_issues(shot, body):
        raise ValueError(f"镜头 {shot['id']} 的阶段方案存在发言归属冲突")
    window = f"本镜{shot['duration']}秒内" if shot.get('duration') else '本镜时长内'
    row['video_prompt'] = ('画风、配色、材质和人物外观沿用图1。\n' + body +
                           f"\n关键动作在{window}完成，最后阶段完成后自然停留，"
                           '不重演动作，不回到初始状态，不新增文字或剧情。')
    row['_directed_video'] = True


def _assemble_video_body(shot, row, *, allow_plan_fallback=False, deepseek=False):
    """Preserve one finalized paragraph for every planned phase before persistence."""
    plan = shot.get('motion_plan') or {}
    if plan.get('version') != 2:
        return
    parts = row.get('beat_prompts')
    if deepseek and (not parts or not isinstance(parts, list) or any(not isinstance(p, dict) for p in parts)):
        _restore_directed_video(shot, row)
        return
    if not isinstance(parts, list) or any(not isinstance(part, dict) for part in parts):
        raise ValueError(f"{shot['id']} 缺少逐阶段定稿段落")
    expected = list(range(1, len(plan['beats']) + 1))
    if any(type(part.get('beat')) is not int for part in parts) or [part['beat'] for part in parts] != expected:
        raise ValueError(f"{shot['id']} 的定稿阶段缺失、重复或顺序改变，必须对应 {expected}")
    fields = [(row, 'continuity_prompt', '环境与主体保持描述 continuity_prompt（非场景参考图）')]
    fields += [(part, 'prompt', f'第{index}阶段 beat_prompts[{index-1}].prompt') for index, part in enumerate(parts, 1)]
    fields.append((row, 'ending_prompt', '结尾 ending_prompt'))
    missing = [label for item, key, label in fields if not isinstance(item.get(key), str) or not item[key].strip()]
    if missing and allow_plan_fallback:
        # The director's validated plan is authoritative. A finalizer that still
        # leaves a paragraph blank must not erase that plan or make up a new one.
        # Missing/reordered phases above remain hard errors.
        validated = normalize_motion_plan(plan)
        def beat_text(beat):
            visible = '；'.join(f"{t['owner']}的{t['container']}显示“{t['text']}”" for t in beat['texts'])
            return beat['action'] + '\n当前可见文字：' + (visible or '无') + '。前阶段未列出的文字先消失，不累计堆叠。'
        defaults = [f"场景：{validated['scene_anchor']}。保持本镜已确定的主体造型与画风。"]
        defaults += [beat_text(beat) for beat in validated['beats']]
        defaults.append('按最后阶段完成收束：' + beat_text(validated['beats'][-1]) +
                        '完成上述动作后自然停留，不重演动作，不回到初始状态，不新增文字或剧情。')
        for (item, key, _), fallback in zip(fields, defaults):
            if not isinstance(item.get(key), str) or not item[key].strip():
                item[key] = fallback
        row['_plan_fallback_fields'] = missing
    elif missing:
        raise ValueError(f"镜头 {shot['id']} 的定稿为空：{'、'.join(missing)}；请按 motion_plan 补齐这些字段")
    texts = [row['continuity_prompt']] + [part['prompt'] for part in parts] + [row['ending_prompt']]
    if deepseek:
        paragraphs = [p['prompt'] for p in parts]
        paragraphs[-1] += '\n' + row['ending_prompt']
        if stage_display_issues(plan, paragraphs):
            _restore_directed_video(shot, row)
            return
    row['video_prompt'] = '\n'.join(text.strip() for text in texts)


def _finalize_prompts(system, payload, shots, field, medium, expected, ask, assemble=None, on_draft=None,
                      *, assemble_retry=None):
    # One bounded correction on a concrete handoff error, not another director pass.
    system += '\n若提供 validation_errors，仅修复当前 shots 中指出的漏项或矛盾，不重新导演；返回当前 shots 的全部镜头，不返回其他镜头。'
    accepted = {}
    active_shots = shots
    active_expected = expected
    for attempt in range(2):
        try:
            response = ask(system, payload)
        except _PlanJSONError as exc:
            if attempt:
                raise
            payload = {**payload, 'validation_errors': [str(exc)]}
            continue
        # Keep the shared two-argument callback contract. Only video opts into
        # plan-based completion on retry; image sections must still validate.
        assembler = assemble_retry if attempt and assemble_retry is not None else assemble
        try:
            rows = _complete_rows(response, active_expected, '提示词定稿 Agent')
            problems, notes, candidates = [], [], []
            for shot, row in zip(active_shots, rows):
                if assembler:
                    try:
                        assembler(shot, row)
                    except ValueError as exc:
                        problems.append(str(exc))
                        continue
                prompt = row.get(field)
                if not isinstance(prompt, str) or not prompt.strip():
                    problems.append(f"{shot['id']} 缺少最终提示词")
                    continue
                # Purpose text is metadata, not a requirement to draw these words.
                content = without_leading_intent(prompt) if medium == 'image' else prompt
                if not content:
                    problems.append(f"{shot['id']} 缺少实际画面内容，不能只有表达目的")
                    continue
                if (attempt and medium == 'video'
                        and dynamic_text_mode(payload.get('story_context') or {}) == VISUAL_FIRST):
                    content = remove_unapproved_visible_text(content, shot.get('motion_plan'))
                    row[field] = content
                row[field + '_warnings'] = prompt_plan_issues(content, shot.get('motion_plan'), medium)
                if row.get('_directed_video'):
                    row[field + '_warnings'].append('定稿与阶段方案不一致，已直接采用通过校验的逐阶段动作。')
                if row.get('_plan_fallback_fields'):
                    row[field + '_warnings'].append('定稿空字段已按既定阶段方案补齐：' + '、'.join(row['_plan_fallback_fields']))
                plan_attribution_notes = plan_owner_issues(shot, shot.get('motion_plan'))
                row[field + '_warnings'].extend(plan_attribution_notes)
                row[field + '_warnings'].extend(prompt_owner_issues(shot, content))
                text_density_notes = []
                if dynamic_text_mode(payload.get('story_context') or {}) == VISUAL_FIRST:
                    plan = shot.get('motion_plan') or {}
                    inspected = {**plan, 'beats': []} if medium == 'image' else plan
                    text_density_notes = ['少字表达建议：' + issue for issue in
                        visual_first_plan_issues(inspected) + visual_first_long_text_issues(content)]
                    row[field + '_warnings'].extend(text_density_notes)
                row[field + '_warnings'] = list(dict.fromkeys(row[field + '_warnings']))
                if (dynamic_text_mode(payload.get('story_context') or {}) == VISUAL_FIRST
                        or (is_medical(payload.get('story_context') or {}) and shot.get('kind') == 'video')):
                    # Unlike lexical handoff notices, this is an actionable
                    # policy violation: Agent 5 invented visible dialogue that
                    # the structured motion director never selected.
                    visual_issues = visual_first_prompt_issues(content, shot.get('motion_plan'), medium=medium)
                    if visual_issues:
                        problems.extend(f"{shot['id']}：{issue}" for issue in visual_issues)
                        continue
                # Names/container synonyms are lexical advisories, not grounds
                # for another paid finalizer call. Only actionable conflicts or
                # missing selected display text get one bounded correction.
                shot_notes = [f"{shot['id']}：{issue}" for issue in row[field + '_warnings']
                              if prompt_notice_level(issue) == 'warning'
                              and issue not in plan_attribution_notes and issue not in text_density_notes]
                notes.extend(shot_notes)
                candidates.append(row)
                if not shot_notes or attempt:
                    accepted[shot['id']] = row
            # Preserve usable candidates even when another shot or a later repair fails.
            # Warnings describe a literal comparison, not a reliable semantic verdict.
            if on_draft and candidates:
                on_draft(candidates)
            if not problems and (not notes or attempt):
                return [accepted[identity] for identity in expected]
            raise ValueError('；'.join(problems + notes))
        except ValueError as exc:
            if attempt:
                raise ValueError(f'提示词与阶段方案核对失败：{exc}') from exc
            active_shots = [shot for shot in shots if shot['id'] not in accepted]
            active_expected = [shot['id'] for shot in active_shots]
            # Keep image-specific projections and numbered video inputs. Do not
            # resend valid shots, which would pay to rewrite accepted work.
            retry_shots = [shot for shot in payload.get('shots', active_shots)
                           if shot['id'] in active_expected]
            previous = response
            if isinstance(response, dict) and isinstance(response.get('shots'), list):
                previous = {'shots': [row for row in response['shots']
                                      if isinstance(row, dict) and row.get('id') in active_expected]}
            payload = {**payload, 'shots': retry_shots, 'previous_result': previous,
                       'validation_errors': [str(exc)]}
    raise ValueError('提示词定稿失败')


def audit_storyboard(shots: list[dict[str, Any]], reference_ids: set[str], *, parameters=None) -> list[dict[str, Any]]:
    """Deterministic final gate; it never asks an Agent to reinterpret a shot."""
    result = []
    for shot in shots:
        problems = []
        if shot.get('design_needs_review'):
            problems.append('字幕范围已调整，请先更新受影响镜头设计，或检查后确认沿用当前设计')
        if not str(shot.get("intent") or "").strip():
            problems.append("缺少本镜头表达目的")
        prompt = str(shot.get("image_prompt") or "").strip()
        if not prompt:
            problems.append("缺少核心分镜图提示词")
        selected = shot.get("reference_ids", [])
        if any(identity not in reference_ids for identity in selected):
            problems.append("引用了不存在的参考素材")
        if shot.get("kind") == "video":
            # Legacy/manual drafts may have no plan. Never regenerate them just by opening.
            try:
                normalize_motion_plan(shot.get('motion_plan'))
            except ValueError as exc:
                problems.append(str(exc))
            if not str(shot.get("action") or "").strip():
                problems.append("动态镜头缺少动作过程")
            video_prompt = str(shot.get("video_prompt") or "").strip()
            if not video_prompt:
                problems.append("动态镜头缺少视频提示词")
            elif not re.search(r"(?:参考)?图\s*1", video_prompt):
                problems.append("视频提示词没有说明图1核心分镜参考")
            if int(shot.get("generation_duration") or 0) < max(4, float(shot.get("duration") or 0)):
                problems.append("视频请求时长小于字幕跨度或最低4秒")
            if parameters is not None:
                from .video_duration_limits import validate_video_duration
                try:
                    validate_video_duration(shot.get('duration'), parameters,
                                            requested_duration=shot.get('generation_duration'), planning=True)
                except ValueError as exc:
                    problems.append(str(exc))
        elif shot.get("action") or shot.get("video_prompt"):
            problems.append("静态镜头残留动态指令")
        audited = dict(shot)
        # Presentation is not an execution requirement. Also retire saved
        # cosmetic warnings from the older gate without touching the prompt.
        audited['image_prompt_warnings'] = [message for message in shot.get('image_prompt_warnings', [])
                                            if prompt_notice_level(message) != 'format']
        audited["audit"] = {"ready": not problems, "problems": problems}
        result.append(audited)
    failures = [(row["id"], row["audit"]["problems"]) for row in result if not row["audit"]["ready"]]
    if failures:
        raise ValueError(f"动态分镜最终校验未通过：{failures}")
    return result
