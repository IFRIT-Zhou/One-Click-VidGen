"""Shared, local-only visual cues for shot suggestions and advisory film review."""
import re

# Look at what the shot is meant to *show*. Narrating an operation is not a
# request to animate one: a chart about surgical outcomes is still a chart.
_EVIDENCE = re.compile(r'病理切片|组织切片|原文切片|染色切片|显微照片|镜下原图|病理原图|组织学原图|病理显微图')
_STILL = re.compile(
    r'静图|静帧|静态(?:图|画面|照片|海报|展示)|保持静态|静止画面|定格|风景照|合影照|原始照片|原始切片|保留原图|片头标题|片尾字幕|引用原文|'
    r'只(?:用|保留|展示).{0,4}(?:照片|原图|一张图|静态)|不(?:要|用|生成)(?:动画|视频|动态)'
)
_DIAGRAM = re.compile(r'图解|图表|示意图|结构图|流程图|柱状图|柱形图|条形图|折线图|森林图|散点图|饼图|表格|时间线|步骤图|关系图')
_PRECISION = re.compile(
    r'原理|公式|推导|因果关系|逻辑关系|几何关系|工作机制|坐标|刻度|阈值|读数|数值|百分比|精确轨迹|数据(?:关系|对照|分布)|'
    r'署名|共同第一作者|发表出处|分组比较|多因素模型|分母|入组流程|队列选择|指标面板|组织架构|数据对比|信息卡|清单'
)
_METRICS = re.compile(r'百分之|\d(?:\.\d+)?\s*[%％]|比值比|置信区间|风险比|样本量|反应率|P\s*值',re.I)
# Motion cues distinguish a live scene with labels from a diagram about that scene.
_ACTION = re.compile(
    r'实拍|动态底片|走进|走出|手持|拿起|拿着|放下|递给|伸手|按下|停在|犹豫|转身|对视|皱眉|演示操作|'
    r'切开|夹闭|抽血|采血|解体|破裂|流入|形变|受压|转动|旋转|(?:器械|机械臂|手术刀).{0,10}(?:沿|移动)'
)
_OVERLAY = re.compile(r'叠加|叠层|叠上|后叠|画中画|小窗|旁边显示')


def visual_intent(intent, action='', details=''):
    """Classify the proposed visual, not the topic of its voiceover."""
    subject = ' '.join((intent, action)).strip() or details
    if _EVIDENCE.search(subject + ' ' + details):
        return 'evidence'
    if _STILL.search(intent or subject):
        return 'still'
    diagram = _DIAGRAM.search(subject)
    if diagram or _PRECISION.search(subject) or _METRICS.search(subject):
        if _ACTION.search(subject) and (not diagram or _OVERLAY.search(subject)):
            return 'mixed'
        return 'diagram'
    return 'scene'


def compares_metrics(narration):
    return len(_METRICS.findall(narration)) >= 2
