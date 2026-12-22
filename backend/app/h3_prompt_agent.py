"""Convert OCV's model-neutral motion prompt into MiniMax H3 Ref2VA format.

The conversion and validated cache belong to the shot, not the rendering engine.
"""
from __future__ import annotations

import hashlib
import base64
import io
import json
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .gemini_client import generate_gemini_text, parse_json_response
from .video_text_policy import approved_visible_texts, visual_first_prompt_issues


H3_SKILL_SOURCE = "MiniMax-AI/MiniMax-H3 h3-prompt-writing + OCV community Ref2V refinements"
_CONTRACT_REVISION = 17
_SECTIONS = (
    "subject_definitions",
    "summary",
    "retention_analysis",
    "detailed_description",
    "overall_soundscape",
    "non_diegetic_music",
)
_TIME_RANGE = re.compile(
    r"\[\s*(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*[-–—~至]\s*"
    r"(\d{1,2}):(\d{1,2}(?:\.\d+)?)\s*\]"
)
_SUBTITLE_POLICY = (
    "Do not generate subtitles, automatic captions, lower thirds, narration transcription, title "
    "cards, explanatory overlays, or watermarks. Only exact approved short in-scene text may appear "
    "inside its assigned object or bubble; never turn it into subtitles."
)
_PICTURE_APPEARANCE_ANCHOR = (
    "<Picture 1> supplies the appearance of its depicted elements when they appear in the described sequence."
)
# A v16 repair could add this even to a shot with no visual action. Never emit
# it again or count it as an action when validating previously generated text.
_LEGACY_OPENING_ANCHOR = (
    "<Picture 1> anchors the opening composition; its depicted elements may unfold over time "
    "rather than remain simultaneous."
)
_LIPSYNC_DIRECTION = (
    "The visible speaking subject must continuously lip-sync to <Audio 1> with accurate "
    "mouth opening, closing, syllable rhythm, pauses, facial expression, and matching body "
    "performance. Do not merely use <Audio 1> as loose pacing. The supplied audio is a "
    "performance reference rather than the final soundtrack; do not visualize or transcribe it."
)
_SPEAKER_DEFINITION = (
    "<Audio 1> is the supplied TTS performance reference. It controls the exact timing, "
    "cadence, pauses, emotion, facial performance, and mouth movement of the visible speaker."
)
_LEGACY_TIMING_DIRECTION = (
    "Use <Audio 1> only for action timing, pauses, and emotional cadence. Mouth lip-sync is "
    "not required. The supplied audio is a performance reference rather than the final soundtrack."
)
_TIMING_DEFINITION = "<Audio 1> is an off-screen timing guide."
_AUDIO_TIMING_DIRECTION = (
    "Use <Audio 1> only for motion beats and pauses. Never mouth or display its words. "
    "Keep the scene caption-free edge to edge."
)


class H3PromptIncomplete(ValueError):
    """A conversion omitted actual visual instructions; retry, never invent them."""


_SYSTEM = r"""You are OCV H3 Prompt Agent. Your only job is to convert one already-approved,
model-neutral video prompt into the official MiniMax H3 full-reference (Ref2VA) prompt format.
Do not redesign the storyboard, alter narration boundaries, add new facts, or change the core image.
The model_neutral_video_prompt is the sole approved creative instruction for actions, timing,
staged reveals, framing and camera movement, including manual edits. For baseline APPEARANCE
(rendering style, palette, material, lighting, faces, hair and clothing), the pixels of <Picture 1>
take precedence over static textual descriptions. project_default_style is inherited context only.
Never describe a visible digital display as hand-drawn just because the source says to keep a comic
style. In subject_definitions and retention_analysis describe what is actually visible.
Keep an explicitly requested visual transition (e.g. gradually becoming hand-drawn or changing
from night to day) as a timed event, not as a description of the original image. This appearance
rule does not lock the first frame or make all stages appear together. If no image is attached,
do not claim to have seen pixels; use the source text. Never invent extra props or characters.

Follow the official h3-prompt-writing skill contract:
1. Write exactly these six sections, in exactly this order:
   subject_definitions, summary, retention_analysis, detailed_description,
   overall_soundscape, non_diegetic_music.
2. Write the section bodies in English. Keep dialogue, lyrics, and visible scene text in their
   original language. Never translate or invent visible text.
3. Inspect the core-storyboard image if attached. Use <Picture 1> as the appearance reference.
   It may depict a later stage or combine several stages. The approved video prompt determines
   what is visible when: match the reference composition at the opening if requested, but do not
   show later elements early or return to that composition merely because it is in the image.
4. Use concrete chronological stages with [Shot N] and [HH:MM-HH:MM]. The final timestamp must
   exactly equal requested_duration_seconds. Normally 4-15 seconds is recommended;
   a user-selected longer duration must be preserved exactly.
   A continuous source shot stays one [Shot 1] spanning the full duration. Chronological phases
   are not camera cuts. Add cuts or new framing only when explicitly requested in the source.
5. Describe composition, subjects, positions, environment, actions/state changes, camera motion,
   physical sound, and exactly when referenced content appears. Prefer specific observable actions.
6. Do not introduce unresolved reference labels. Define any <Subject N> before using it.
7. Preserve speaker attribution and the approved order of events. A quoted belief, thought,
   stereotype, hypothetical, or example must remain visibly framed as such.
8. Audio policy: do not invent narration, spoken dialogue, or singing. If the source explicitly asks
   for silence and reference_audio_supplied is false, write N/A for both audio sections. If audio
   is supplied for timing only (reference_audio_requires_lipsync is false), define <Audio 1> as
   off-screen timing cues. Map pauses and emphasis to the approved movements only. Do not invent a
   speaker, quote the audio, or turn it into mouth movements or on-screen words. When
   reference_audio_requires_lipsync is true, define <Audio 1> as the supplied, already-final TTS segment and
   use its exact timing, cadence, pauses, and emotional emphasis to drive visible performance; never
   transcribe it into visible text, invent extra speech, replace its wording, or add background music.
   Otherwise retain only requested physical/ambient sound effects. H3 tasks in OCV must never generate
   background music, even when the source prompt mentions or requests music. Always write
   "N/A; no background music; retain only diegetic ambient and action sound effects" in
   non_diegetic_music.
9. OCV uses H3 for silent-performance animation with generated diegetic effects only. Never generate
   human speech, dialogue, narration, whispers, chanting, humming, singing, crowd voices, or vocal
   reactions. Generate only environmental ambience and physical/action sound effects.
   Exception for visible performance: when reference_audio_requires_lipsync is true, the visible
   presenter MUST open and close their mouth naturally in precise sync with <Audio 1>. The no-speech
   output-audio policy does NOT mean closed lips or silent body acting. Supplied spoken_text is the
   exact performance script, not visible text. Do not paraphrase it, add words, or render captions.
   Put the exact original-language spoken_text only in subject_definitions as the <Audio 1> script;
   detailed_description must refer to that script and describe lip-sync, not print the dialogue.
10. Preserve the lighting direction, shadow placement, exposure, contrast, and color temperature of
   <Picture 1> as closely as possible. Do not invent dramatic relighting, flicker, lens flares, or a
   day/night change unless the approved source explicitly requests it. A centered presenter, podium,
   or stage never implies theatrical lighting. Unless the approved source explicitly requests a
   lighting change or effect, do not add a spotlight, circular pool of light, radial glow, halo,
   vignette, darkened corners, or dimmed surroundings to isolate the subject. By default, keep the
   whole frame illuminated like <Picture 1>.
11. Keep the camera locked by default. Perform only camera movement explicitly written in the approved
   model-neutral video prompt; do not add push-ins, pull-outs, pans, tilts, zooms, or handheld motion.
12. The detailed description should be rich enough for H3, but every described event must fit the
   short requested duration. Do not pad it with generic cinematic adjectives.
13. approved_visible_texts is authoritative. Only those exact strings may appear as newly generated
   visible text. Narration, subtitles, intent, quoted examples, and model-neutral prompt sentences are
   semantic context, not dialogue bubbles or titles. Remove any unapproved visible dialogue instruction
   instead of translating it. Empty approved_visible_texts means generate no new visible words. Pictorial
   thought bubbles may contain concrete places, objects, or events without written labels.
   Never generate subtitles, automatic captions, lower-third captions, narration transcription, title
   cards, explanatory overlays, or watermarks. Even when approved_visible_texts is non-empty, those exact
   short strings may appear only inside their approved in-scene container and must never become subtitles.
14. Describe change rather than redundantly reconstructing the attached image. Do not restate every
   visible hairstyle, clothing color, prop, or background object inside each shot. Instead explicitly
   preserve identity, rendering style, lighting and palette from <Picture 1>; describe what moves,
   appears, disappears or receives emphasis within the framing approved for that stage.
15. Each [Shot N] must follow this internal order: composition and framing; referenced subjects;
   environment/light continuity; visible action arc; camera movement; precisely triggered diegetic
   sound effects; and the screen position/time at which <Picture 1> content is used. Keep one coherent
   camera style per shot. A cut must reveal genuinely new information; otherwise prefer a locked shot
   or the single camera movement already approved by the source prompt.
16. Use concrete physical verbs, materials, directions, speeds, amplitudes and screen positions.
   Avoid empty adjectives such as cinematic, atmospheric, stunning, or dramatic. Aim for roughly
   250-500 English words when the approved action has enough events, but never pad a short
   shot or schedule more actions than can visibly finish.
17. detailed_description must contain the actual approved visual actions or explicitly requested
   hold, in their approved order. Never replace them with placeholders such as "the approved action
   unfolds continuously" or "follow the source prompt". The video generator receives this conversion,
   not the original source prompt. A subject list, safety policy, or reference label is not an action.
18. Separate physical movement from explanatory layers. A semi-transparent observation window,
   cutaway, X-ray reveal, target outline or diagram label is a fixed explanatory layer unless the
   source explicitly animates it. Preserve its boundary, opacity, underlying texture and attachment
   to the depicted object. Do not turn it into a liquid surface, moving scan beam, travelling white
   bands, ripples, pulsating opacity or tissue deformation merely because a nearby probe moves.
   "Emphasize/highlight the contour" alone means a restrained, steady contour contrast, NOT emitted
   light. Never translate that into "highlighted with a subtle glow" unless glow is explicitly
   requested. Keep unrelated tissue, background and labels unchanged while the specified tool moves;
   preserve tool rigidity and fixed insertion points. Do not freeze any movement explicitly requested.

Return only a JSON object: {"h3_prompt":"..."}. The h3_prompt value contains the six sections.
"""


def _clean_prompt(value: str) -> str:
    text = value.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:text)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _image_data(image_path: Path | None) -> tuple[dict[str, str] | None, str]:
    if image_path is None:
        return None, ''
    image_path = Path(image_path)
    if not image_path.is_file() or image_path.stat().st_size <= 0:
        raise ValueError('核心分镜图不存在，无法交给 H3 提示词 Agent 识图')
    digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
    with Image.open(image_path) as source:
        image = ImageOps.exif_transpose(source).convert('RGB')
        image.thumbnail((1600, 1600))
        buffer = io.BytesIO()
        image.save(buffer, format='JPEG', quality=90, optimize=True)
    return {'mime_type': 'image/jpeg', 'data': base64.b64encode(buffer.getvalue()).decode('ascii')}, digest


def _repair_section_structure(prompt: str) -> str:
    """Normalize headings and policy sections, but never fabricate visual action."""
    prompt = _clean_prompt(prompt)
    # Compatible providers sometimes wrap the required names in Markdown or
    # use spaces/hyphens instead of underscores despite the exact contract.
    for name in _SECTIONS:
        words = re.escape(name).replace(r"_", r"[\s_-]+")
        pattern = rf"(?im)^\s*(?:[#>*-]+\s*)?(?:\*\*)?{words}(?:\*\*)?\s*:?[ \t]*$"
        prompt = re.sub(pattern, f"{name}:", prompt)
    # Some providers put all six headings and their bodies on one line.
    # Recognize those before filling missing sections, otherwise valid bodies
    # become trapped in subject_definitions and duplicate placeholders appear.
    headings = '|'.join(re.escape(name).replace('_', r'[ \t_-]+') for name in _SECTIONS)
    prompt = re.sub(
        rf'(?i)(?<![\w])\s*(?:\*\*)?({headings})(?:\*\*)?[ \t]*:\s*',
        lambda match: '\n\n' + re.sub(r'[ \t-]+', '_', match.group(1).lower()) + ':\n',
        prompt,
    ).strip()
    # Split in the provider's actual order before applying defaults. _section_bounds
    # assumes canonical order and would otherwise attach prose to the wrong label.
    matches = list(re.finditer(rf'(?m)^({"|".join(_SECTIONS)}):', prompt))
    bodies = {}
    for index, match in enumerate(matches):
        name = match.group(1)
        if name in bodies:
            raise ValueError(f'H3 转换结果包含重复的 {name} 段落，请重新转换')
        end = matches[index + 1].start() if index + 1 < len(matches) else len(prompt)
        bodies[name] = prompt[match.end():end].strip()
    if 'detailed_description' not in bodies:
        raise H3PromptIncomplete('H3 转换结果缺少 detailed_description 动作/阶段内容')
    defaults = {
        "subject_definitions": "<Picture 1> is the supplied core storyboard image and visual anchor.",
        "summary": "Create the approved target-video action using <Picture 1> as the visual anchor.",
        "retention_analysis": "<Picture 1> supplies subject appearance, style, lighting, and palette.",
        "overall_soundscape": "Generate only scene-appropriate environmental ambience and physical action sound effects.",
        "non_diegetic_music": "N/A; no background music.",
    }
    sections = {**defaults, **bodies}
    prefix = prompt[:matches[0].start()].strip()
    ordered = '\n\n'.join(f'{name}:\n{sections[name]}' for name in _SECTIONS)
    return (prefix + '\n\n' + ordered).strip()


def _section_bounds(prompt: str) -> dict[str, tuple[int, int]]:
    """Locate official sections so deterministic repairs never rewrite prose blindly."""
    matches = []
    for name in _SECTIONS:
        match = re.search(rf"(?im)^\s*{re.escape(name)}\s*:\s*", prompt)
        if match:
            matches.append((name, match.start(), match.end()))
    result = {}
    for index, (name, start, body_start) in enumerate(matches):
        result[name] = (body_start, matches[index + 1][1] if index + 1 < len(matches) else len(prompt))
    return result


def _insert_in_section(prompt: str, section: str, sentence: str) -> str:
    bounds = _section_bounds(prompt)
    if section not in bounds:
        return prompt
    body_start, _ = bounds[section]
    return prompt[:body_start] + "\n" + sentence.strip() + "\n" + prompt[body_start:]


def _section_body(prompt: str, section: str) -> str:
    """Return one H3 section body for section-specific policy checks."""
    bounds = _section_bounds(prompt)
    if section not in bounds:
        return ''
    body_start, body_end = bounds[section]
    return prompt[body_start:body_end]


def _require_action_description(prompt: str) -> None:
    """Reject empty/legacy padded actions without imposing a motion or length quota.

    This is a structural guard, not a claim to verify arbitrary semantic fidelity.
    Run before policy/timing repair so those additions cannot mask a missing body.
    Strip known boilerplate too: already-normalized cached prompts use the same gate.
    """
    body = _section_body(prompt, 'detailed_description')
    for boilerplate in (
        _SUBTITLE_POLICY, _PICTURE_APPEARANCE_ANCHOR, _LEGACY_OPENING_ANCHOR, _LIPSYNC_DIRECTION,
        _LEGACY_TIMING_DIRECTION, _AUDIO_TIMING_DIRECTION,
        'The approved action unfolds continuously while preserving <Picture 1>.',
        'The approved action unfolds continuously across the requested duration.',
        'Create the approved target-video action using <Picture 1> as the visual anchor.',
        'Follow the source prompt.', 'Perform the approved actions.',
        '禁止擅自生成任何字幕、自动字幕、底部字幕条、旁白文字转写、标题卡或水印。'
        '只有阶段方案明确批准的少量场景内文字可以按原文出现；不得把配音、旁白、动作说明或提示词复制成屏幕字幕。',
    ):
        pattern = r'\s+'.join(re.escape(word) for word in boilerplate.split())
        body = re.sub(pattern, '', body, flags=re.I)
    body = re.sub(
        r'\bthe approved action unfolds continuously'
        r'(?:\s+(?:while preserving\s+<Picture\s+1>|across the requested duration))?\s*[.!]?',
        '', body, flags=re.I)
    body = _TIME_RANGE.sub('', body)
    body = re.sub(r'\[\s*Shot\s+\d+\s*\]|<(?:Picture|Subject|Audio)\s+\d+>', '', body, flags=re.I)
    residual = re.sub(r'[\W_]+', '', body, flags=re.UNICODE).casefold()
    if residual in {'', 'na', 'none', 'null', 'todo', 'tbd', '无', '待补充'}:
        raise H3PromptIncomplete('H3 转换结果缺少有效动作/阶段内容，不能用通用占位说明代替')


def _repair_picture_label(prompt: str) -> str:
    """Canonicalize or supply the one image label required by this pipeline.

    Compatible language providers occasionally paraphrase the reference as
    ``Picture 1``, ``Image 1`` or ``图1``.  That is semantically harmless but
    violates H3's exact label grammar.  Repair it locally instead of asking the
    user to spend another Agent call or blocking the GPU workflow.
    """
    prompt = _clean_prompt(prompt)
    aliases = (
        r"<\s*(?:picture|image)\s*1\s*>",
        r"\[\s*(?:picture|image)\s*1\s*\]",
        r"(?<![\w<])(?:picture|image)\s*1(?![\w>])",
        r"(?<![\w<])(?:图|图片|参考图|核心图)\s*1(?!\w)",
    )
    for pattern in aliases:
        prompt = re.sub(pattern, "<Picture 1>", prompt, flags=re.I)
    if "<Picture 1>" not in prompt:
        prompt = _insert_in_section(
            prompt, "subject_definitions",
            "<Picture 1> is the supplied core storyboard image and appearance reference.",
        )
    # The official skill expects labels to stay meaningful across the analysis
    # and playback description. Add only the missing relationship statements.
    bounds = _section_bounds(prompt)
    for section, sentence in (
        ("summary", "[reference generation] Use <Picture 1> as the visual anchor for the approved target-video action."),
        ("retention_analysis", "<Picture 1> supplies subject identity, rendering style, palette, and materials."),
        ("detailed_description", _PICTURE_APPEARANCE_ANCHOR),
    ):
        start, end = bounds.get(section, (0, 0))
        if start == end or "<Picture 1>" in prompt[start:end]:
            continue
        prompt = _insert_in_section(prompt, section, sentence)
        bounds = _section_bounds(prompt)
    return prompt


def _clock(seconds: int) -> str:
    seconds = max(0, int(seconds))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _repair_timeline(prompt: str, duration: int) -> str:
    """Normalize provider timing variations and end exactly at requested duration.

    H3 asks for exact timestamps, but compatible language models commonly end a
    12-second request at 11, 11.5 or 13 seconds. The stage order is already
    approved, so retrying the Agent adds cost without adding editorial value.
    Keep all stage text and deterministically normalize only its time ranges.
    """
    matches = list(_TIME_RANGE.finditer(prompt))
    if not matches:
        return _insert_in_section(
            prompt,
            "detailed_description",
            f"[Shot 1] [00:00-{_clock(duration)}]",
        )
    values = []
    for match in matches:
        start = int(match.group(1)) * 60 + float(match.group(2))
        end = int(match.group(3)) * 60 + float(match.group(4))
        values.append((start, end))
    largest = max(end for _, end in values)
    scale = duration / largest if largest > duration and largest > 0 else 1.0
    normalized = []
    for index, (start, end) in enumerate(values):
        new_start = max(0, min(duration, round(start * scale)))
        new_end = max(new_start, min(duration, round(end * scale)))
        if index == len(values) - 1:
            new_end = duration
            if new_start >= duration:
                new_start = max(0, duration - 1)
        normalized.append(f"[{_clock(new_start)}-{_clock(new_end)}]")
    for match, replacement in reversed(list(zip(matches, normalized))):
        prompt = prompt[:match.start()] + replacement + prompt[match.end():]
    return prompt


def _enforce_no_background_music(prompt: str) -> str:
    """Make the global H3 no-BGM policy deterministic, including cached prompts."""
    bounds = _section_bounds(prompt)
    if "non_diegetic_music" not in bounds:
        return prompt
    body_start, body_end = bounds["non_diegetic_music"]
    policy = "N/A; no background music; retain only diegetic ambient and action sound effects."
    return prompt[:body_start] + policy + "\n" + prompt[body_end:]


def _enforce_visual_and_sound_policy(prompt: str, *, lipsync: bool = False) -> str:
    """Apply only the mandatory H3 output-audio policy to the submitted prompt.

    Lighting and camera guidance belongs to the conversion Agent's system
    contract and must not be pasted as boilerplate into every final prompt.
    """
    bounds = _section_bounds(prompt)
    if "overall_soundscape" in bounds:
        body_start, body_end = bounds["overall_soundscape"]
        sound = (
            "Generate only scene-appropriate diegetic environmental ambience and physical/action "
            "sound effects. Do not generate any human speech, dialogue, narration, whispering, "
            "chanting, humming, singing, crowd voices, or vocal reactions."
        )
        if lipsync:
            sound = ('Silent generated soundtrack: no speech, music, ambience or sound effects. '
                     'This restriction concerns generated sound only: the visible presenter must '
                      'speak visually with natural mouth movement synchronized to <Audio 1>, never closed-mouth narration.')
        prompt = prompt[:body_start] + sound + "\n" + prompt[body_end:]
    if _SUBTITLE_POLICY not in prompt:
        prompt = _insert_in_section(prompt, "detailed_description", _SUBTITLE_POLICY)
    return prompt


def _enforce_reference_audio(prompt: str, *, reference_audio: bool, lipsync: bool) -> str:
    """Keep the Agent from weakening the selected per-shot audio behavior."""
    if not reference_audio:
        return prompt
    if lipsync:
        if _SPEAKER_DEFINITION not in prompt:
            prompt = _insert_in_section(prompt, "subject_definitions", _SPEAKER_DEFINITION)
        if _LIPSYNC_DIRECTION not in prompt:
            prompt = _insert_in_section(prompt, "detailed_description", _LIPSYNC_DIRECTION)
        return prompt

    # Upgrade only OCV's boilerplate, in place. Keep an existing timing
    # definition, the order of the shot instructions and all in-scene labels.
    for section, old, new, marker in (
        ("subject_definitions", _SPEAKER_DEFINITION, _TIMING_DEFINITION, "<Audio 1>"),
        ("detailed_description", _LEGACY_TIMING_DIRECTION, _AUDIO_TIMING_DIRECTION, _AUDIO_TIMING_DIRECTION),
    ):
        start, end = _section_bounds(prompt)[section]
        body = prompt[start:end]
        if old in body:
            replacement = "" if marker in body.replace(old, "") else new
            body = body.replace(old, replacement, 1).replace(old, "")
            prompt = prompt[:start] + body + prompt[end:]
        elif marker not in body:
            prompt = _insert_in_section(prompt, section, new)
    return prompt


def _validate(prompt: str, duration: int, *, reference_audio: bool = False,
              lipsync: bool = False, standalone: bool = False) -> str:
    prompt = _repair_section_structure(prompt)
    positions = []
    for name in _SECTIONS:
        match = re.search(rf"(?im)^\s*{re.escape(name)}\s*:\s*", prompt)
        if not match:
            raise ValueError(f"H3 转换结果缺少 {name} 段落")
        positions.append(match.start())
    if positions != sorted(positions) or len(set(positions)) != len(positions):
        raise ValueError("H3 转换结果的六段结构顺序不正确")
    _require_action_description(prompt)
    prompt = _repair_picture_label(prompt)
    if "<Picture 1>" not in prompt:
        raise ValueError("H3 转换结果没有保留核心分镜图标签 <Picture 1>")
    prompt = _enforce_reference_audio(prompt, reference_audio=reference_audio, lipsync=lipsync)
    prompt = _enforce_visual_and_sound_policy(prompt, lipsync=bool(reference_audio and lipsync))
    prompt = _enforce_no_background_music(prompt)
    if reference_audio and lipsync:
        prompt = prompt.replace('N/A; no background music; retain only diegetic ambient and action sound effects.',
                                'N/A; no generated soundtrack. Final narration is supplied separately.')
    prompt = _repair_timeline(prompt, duration)
    ranges = re.findall(r"\[(\d{2}):(\d{2})-(\d{2}):(\d{2})\]", prompt)
    if not ranges:
        raise ValueError("H3 转换结果缺少 [HH:MM-HH:MM] 镜头时间轴")
    ends = [int(minutes) * 60 + int(seconds) for _, _, minutes, seconds in ranges]
    if max(ends) != duration or any(end > duration for end in ends):
        raise ValueError(f"H3 转换结果的时间轴无法自动校正到 {duration} 秒")
    # Prevent a malformed response from silently becoming an expensive GPU run.
    if len(prompt) < 500 or len(prompt) > 16000:
        raise ValueError("H3 转换结果长度异常")
    if duration < 4 and not standalone:
        raise ValueError("H3 镜头请求至少需要4秒")
    return _repair_section_structure(prompt)


def validate_standalone_h3(prompt: str, seconds: float, *, lipsync: bool = False) -> str:
    """The calling AI supplies the conversion. Never bill a hidden language call."""
    import math
    if not 1 <= seconds <= 14:
        raise ValueError('单项 H3 需要 1–14 秒')
    for label in re.findall(r'<\s*audio\s*\d+\s*>', prompt, re.I):
        if not lipsync or label != '<Audio 1>':
            raise ValueError('有配音时仅使用 <Audio 1>；没有上传配音时请移除音频标签')
    try:
        return _validate(prompt, math.ceil(seconds), standalone=True,
                         reference_audio=lipsync, lipsync=lipsync)
    except ValueError as exc:
        raise ValueError(f'请先将动作描述转换为 H3 六段式提示词再提交：{exc}。未调用语言模型或视频引擎。') from exc


def source_fingerprint(shot: dict[str, Any], duration: int, *, reference_audio: bool = False,
                       lipsync: bool = False, image_digest: str = '', project_default_style: str = '') -> str:
    source = {
        "video_prompt": str(shot.get("video_prompt") or ""),
        "approved_visible_texts": approved_visible_texts(shot.get("motion_plan")),
        "duration": duration,
        "reference_audio": reference_audio,
        "reference_audio_lipsync": lipsync,
        "core_image_digest": image_digest,
        "spoken_text": [row.get('text', '') for row in shot.get('source_subtitles', [])] if reference_audio else [],
        "audio_digest": shot.get('reference_audio_digest', '') if reference_audio else '',
        "audio_interval": [0 if str(shot.get('reference_audio_digest', '')).startswith('pcm:')
                           else shot.get('start'), shot.get('duration')] if reference_audio else [],
        "skill": H3_SKILL_SOURCE,
        "project_default_style": project_default_style,
        "contract": _CONTRACT_REVISION,
    }
    return hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def _unapproved_emphasis_issues(prompt: str, source: str) -> list[str]:
    """Catch a narrow, observed mistranslation; not a general scene classifier.

    A diagram contour's emphasis is not authorization for luminous animation.
    Do not reject ordinary light/metal reflections, or explicit glow directions.
    """
    glow = r'(?:\bglow\w*\b|\bhalo\b|发光|光晕|辉光)'
    negative = r'(?:\b(?:no|not|never|without|avoid|do not)\b|不要|不得|禁止|不出现|无光|不发光)'
    source_clauses = re.split(r'[。；;\n.!?]', source)
    if any(re.search(glow, clause, re.I) and not re.search(negative, clause, re.I)
           for clause in source_clauses):
        return []
    body = _section_body(prompt, 'detailed_description')
    for clause in re.split(r'[。；;\n.!?]', body):
        if re.search(negative, clause, re.I):
            continue
        if re.search(r'\b(?:highlight\w*|emphasiz\w*|accentuat\w*)\b[^.!?;\n]{0,100}' + glow,
                     clause, re.I):
            return ['将轮廓强调擅自改成了发光效果；应保持稳定轮廓，不添加光晕或波纹']
    return []


def cached_for_h3(shot, duration, *, reference_audio, lipsync, image_digest, project_default_style):
    fingerprint = source_fingerprint(shot, duration, reference_audio=reference_audio, lipsync=lipsync,
                                     image_digest=image_digest, project_default_style=project_default_style)
    cached = str(shot.get("h3_prompt") or "").strip()
    if cached and shot.get("h3_prompt_source") == fingerprint:
        try:
            validated = _validate(cached, duration, reference_audio=reference_audio, lipsync=lipsync)
            script = '\n'.join(str(row.get('text') or '') for row in shot.get('source_subtitles', []))
            if (not _unapproved_emphasis_issues(validated, str(shot.get('video_prompt') or ''))
                    and not visual_first_prompt_issues(_section_body(validated, 'detailed_description'), shot.get('motion_plan'))
                    and (not (reference_audio and lipsync) or script in _section_body(validated, 'subject_definitions'))):
                return validated, fingerprint
        except ValueError:
            # Do not reuse old padded prompts or rewrite the user's stored shot.
            pass
    return None, fingerprint


def convert_for_h3(shot: dict[str, Any], duration: int, *, reference_audio: bool = False,
                   lipsync: bool = False, image_path: Path | None = None, project_default_style: str = '') -> tuple[str, str]:
    """Return (validated H3 prompt, source fingerprint) for one frozen storyboard shot."""
    image_data, image_digest = _image_data(image_path)
    cached, fingerprint = cached_for_h3(shot, duration, reference_audio=reference_audio, lipsync=lipsync,
                                         image_digest=image_digest, project_default_style=project_default_style)
    if cached:
        return cached, fingerprint
    generic = str(shot.get("video_prompt") or "").strip()
    if not generic:
        raise ValueError("通用视频提示词为空，无法转换为 H3 提示词")
    payload = {
        "requested_duration_seconds": duration,
        "model_neutral_video_prompt": generic,
        "project_default_style": project_default_style,
        "approved_visible_texts": approved_visible_texts(shot.get("motion_plan")),
        "reference_audio_supplied": reference_audio,
        "reference_audio_requires_lipsync": bool(reference_audio and lipsync),
        "spoken_text": '\n'.join(str(row.get('text') or '') for row in shot.get('source_subtitles', [])) if reference_audio and lipsync else '',
        "core_storyboard_image_attached": bool(image_data),
        "core_storyboard_image_sha256": image_digest,
        "reference_assets": [{"label": "<Picture 1>", "role": "core storyboard image / appearance reference"}],
    }
    if reference_audio:
        role = ("final TTS segment / timing and performance reference" if lipsync else
                "off-screen timing only; use pauses and emphasis for movement, never mouth or display words")
        payload["reference_assets"].append({"label": "<Audio 1>", "role": role})
    # One shared retry budget for malformed JSON, missing actions or invented text;
    # never fill missing creative content locally or relax
    # the approved text whitelist or submit an invalid result to generation.
    retry_feedback = ''
    for attempt in range(3):
        raw = generate_gemini_text(
            system_prompt=_SYSTEM + retry_feedback,
            user_prompt=json.dumps(payload, ensure_ascii=False),
            temperature=0.1,
            max_output_tokens=7000,
            response_mime_type="application/json",
            json_root="object",
            image_data=image_data,
        )
        try:
            result = parse_json_response(raw)
            for _ in range(2):
                if not isinstance(result, str):
                    break
                result = parse_json_response(result)
            if not isinstance(result, dict) or not isinstance(result.get('h3_prompt'), str) or not result['h3_prompt'].strip():
                raise ValueError('missing h3_prompt string')
        except (json.JSONDecodeError, ValueError, TypeError) as exc:
            if attempt == 2:
                raise ValueError('H3 提示词转换返回格式不正确，已自动重试 2 次仍未取得有效 JSON；尚未提交视频生成，原提示词及素材保留。请稍后重试或切换语言模型。') from exc
            retry_feedback = (
                '\nYour previous response could not be parsed as the required JSON object. '
                'Regenerate from the same approved inputs. Return only one valid JSON object '
                'with a non-empty string field "h3_prompt". Escape newlines as \\n and '
                'double quotes as \\" inside JSON strings; no Markdown or extra commentary.')
        else:
            try:
                prompt = _validate(result['h3_prompt'], duration, reference_audio=reference_audio, lipsync=lipsync)
            except H3PromptIncomplete as exc:
                if attempt == 2:
                    raise H3PromptIncomplete(
                        'H3 提示词转换缺少有效动作/阶段内容，已自动重试 2 次仍不完整；'
                        '尚未提交视频生成，原提示词及素材保留。请重试或切换语言模型。') from exc
                retry_feedback = (
                    '\nThe previous conversion was missing concrete visual action in detailed_description. '
                    'Regenerate all six sections from the SAME model_neutral_video_prompt and image. '
                    'Describe the actual approved actions or explicit hold, their order, and timing. '
                    'Do not substitute a subject list, safety policy, or generic instruction such as '
                    '"the approved action unfolds continuously". Do not invent movement for a hold '
                    'or add unapproved text. Return the complete h3_prompt JSON object.')
                continue
            emphasis_issues = _unapproved_emphasis_issues(prompt, generic)
            if emphasis_issues:
                if attempt == 2:
                    raise ValueError('H3 转换结果添加了未授权光效：' + '；'.join(emphasis_issues)
                                     + '；已自动纠正重试仍未通过，尚未提交视频生成。请重试或修改提示词。')
                retry_feedback = (
                    '\nThe previous conversion turned contour emphasis into an unapproved glow. '
                    'Regenerate from the SAME approved source. Use steady contour contrast instead '
                    'of emitted light; keep any transparent explanatory window fixed in shape, '
                    'opacity and texture unless the source explicitly animates it. Preserve all '
                    'approved physical actions. Return the full h3_prompt JSON object.')
                continue
            issues = visual_first_prompt_issues(
                _section_body(prompt, 'detailed_description'), shot.get('motion_plan'))
            if not issues:
                break
            if attempt == 2:
                raise ValueError('H3 转换结果重新加入了未选用的画中文字：' + '；'.join(issues)
                                 + '；已自动纠正重试仍未通过，尚未提交视频生成。')
            retry_feedback = (
                '\nThe previous conversion invented unapproved visible text: '
                + json.dumps(issues, ensure_ascii=False)
                + '\nRegenerate from the original approved inputs. Remove those invented labels, '
                  'including case numbers and card headings. Cards may remain blank shapes; '
                  'do not replace the forbidden words with synonyms or translated labels. '
                  'Text visible in the reference image is NOT permission to render it. '
                  'Only approved_visible_texts may be rendered. Preserve the approved actions '
                  'and approved text exactly. Do not quote forbidden labels even in negative instructions.')
    prompt = _validate(result["h3_prompt"], duration, reference_audio=reference_audio, lipsync=lipsync)
    # Only the playback description instructs H3 to render new on-screen
    # content.  Scanning subject_definitions with the generic quote matcher can
    # pair the closing ASCII quote of one definition with the opening quote of
    # the next and fabricate a false visible-text span across two subjects.
    issues = visual_first_prompt_issues(
        _section_body(prompt, "detailed_description"), shot.get("motion_plan")
    )
    if issues:
        raise ValueError("H3 转换结果重新加入了未选用的画中文字：" + "；".join(issues))
    if reference_audio and lipsync:
        text = payload['spoken_text']
        # Some JSON providers double-escape line breaks inside the script.
        # Compare without changing the user's script or other quoted content.
        definitions = _section_body(prompt, 'subject_definitions')
        normalized = re.sub(r'\\r\\n|\\n|\r\n?', '\n', definitions)
        if text and text not in definitions and text not in normalized:
            prompt = _insert_in_section(prompt, 'subject_definitions',
                '<Audio 1> exact spoken script (pronunciation only, never visible text):\n' + text)
    return prompt, fingerprint
