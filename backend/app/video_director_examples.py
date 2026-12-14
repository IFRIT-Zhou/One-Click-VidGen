"""Illustrative inputs for the two built-in creative video directors only."""

_SOURCE = (
    '小安摊开地图：“周末去草地野餐吧！”小林想到垫子被雨淋湿，问：“万一下雨呢？”'
    '小安把手指移到地图上的凉亭：“那就选这个有顶的地方。”两人点头。'
)
_CORE = (
    '剪纸插画。桌左的小安按住地图的草地区域，桌右的小林看着野餐垫皱眉。'
    '小林头顶的想象气泡里，雨滴打湿了垫子；桌上的真垫子仍是干的。'
)
_QUESTION = '万一下雨呢？'
_SPEAKER = {'text': _QUESTION, 'owner': '小林', 'container': '对话气泡'}
_VISIBLE_QUESTION = f'小林的对话气泡写着“{_QUESTION}”。'
_INTENT = '小安的提议因小林担心下雨而改变；改选凉亭，不等于已经下雨。'
_SCOPE = (
    '只借鉴从原文找到关系、再把变化按顺序呈现的方法，不沿用人物、剪纸画风、气泡或阶段数。'
    '反例：原文若是“阀门开大，出口的细流变粗”，核心图可只画阀门和出水口；'
    '动态只需阀片转开、水束变粗，不需要人物、气泡或切镜。'
)


def _core_example(image, explanation):
    return {
        'source': _SOURCE, 'user_visual_setting': '剪纸插画', 'intent': _INTENT,
        'illustrative_image_prompt': image, 'why_it_works': explanation, 'scope': _SCOPE,
    }


def _motion_example(core, question_stage, question_texts, explanation):
    # The reference depicts the worry in beat 2, not the first frame and not
    # the real outcome. Only the optional spoken label differs across modes.
    return {
        'source': _SOURCE, 'core_image': core,
        'motion_plan': {
            'version': 2, 'scene_anchor': '室内同一张桌子与摊开的地图，两人正在商量去处',
            'participants': ['小安', '小林'],
            'beats': [
                {'action': '小安展开地图指向草地，小林顺着手指望去。', 'texts': []},
                {'action': '小林皱眉，看向身旁的干垫子；想象气泡里垫子被雨滴打湿。'
                           + question_stage, 'texts': question_texts},
                {'action': '小林的气泡消失，小安才将手指从草地移到地图上的凉亭。'
                           '小林放松眉头，两人点头，停在共同选中的凉亭位置。', 'texts': []},
            ],
            'reference_beat': 2, 'reference_visual': core,
            'reference_participants': ['小安', '小林'], 'reference_texts': list(question_texts),
        },
        'why_it_works': explanation, 'scope': _SCOPE,
    }


CORE_DESIGN_EXAMPLE = _core_example(
    _CORE + _VISIBLE_QUESTION, '图中小林是提问和想象的人，小安是听的人。问句和雨中的垫子均有归属；'
    '不需要把最后的决定挤进同一张图。',
)
MOTION_DESIGN_EXAMPLE = _motion_example(
    CORE_DESIGN_EXAMPLE['illustrative_image_prompt'], _VISIBLE_QUESTION, [_SPEAKER],
    '短问句仅在小林担心时出现；结尾手指移到凉亭，是两人作出选择，不是转场到目的地。',
)
VISUAL_FIRST_CORE_DESIGN_EXAMPLE = _core_example(
    _CORE, '小林的视线和想象中的湿垫子已说明顾虑，这里无需再把问句写到画面上。',
)
VISUAL_FIRST_MOTION_DESIGN_EXAMPLE = _motion_example(
    _CORE, '桌上没有下雨，小安停住手势等他回应。', [],
    '用干垫子与想象中的湿垫子区分实况和顾虑，再用手指的移动表达改选；'
    '此例不需要可见文字，不代表其他镜头禁用必要的短标签。',
)
