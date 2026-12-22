"""Fail-closed standalone H3 v1 contract. No I/O, account access or fallback.

The project H3 endpoint may support audio without supporting lip-sync. Only
an explicit standalone capability and a matching frozen quote authorize this path.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_CEILING
import math
import re
import time

from .h3_limits import validate_dimensions

_ROUTE = {'protocol': 'ocv-h3/1', 'engine': 'tela', 'recipe': '4+2', 'model': 'minimax-h3'}
_UNIT = '积分'
_SIZES = {(1664, 936), (936, 1664), (1536, 864), (864, 1536), (1280, 720),
          (720, 1280), (512, 512), (640, 384), (384, 640)}
_RULE = {'currency': 'CNY', 'credits_per_yuan': '1', 'duration_basis': 'requested',
         'threshold_seconds': 10, 'rounding': 'ceil_cent'}
_RATES = ('first_10_seconds_rate', 'additional_seconds_rate')
_VERSION = re.compile(r'[A-Za-z0-9_.-]{1,80}')
_ASSET = re.compile(r'h3asset_[a-f0-9]{32}')
_UNSUPPORTED = '集群未声明独立 H3 v1 · Tela 4+2 能力，旧版参考音不能视为口型。'
_BAD_PRICE = '无法核对集群积分费率、版本或单位，请刷新后重新确认。'
_DRIFT = '集群返回的规格、素材、模式或推理帧数与确认内容不一致。'


def _matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _number(value):
    return type(value) in (float, int) and -1e12 < value < 1e12


def _money(value):
    if type(value) not in (int, float, str) or not re.fullmatch(r'[0-9]{1,15}(?:\.[0-9]{1,6})?', str(value)):
        raise ValueError(_BAD_PRICE)
    return Decimal(str(value))


def _pricing(data):
    if (not isinstance(data, dict) or not _matches(_VERSION, data.get('version'))
            or any(data.get(k) != v for k, v in _RULE.items())):
        raise ValueError(_BAD_PRICE)
    rates = dict(_RULE, version=data['version'])
    for field in _RATES:
        rate = _money(data.get(field))
        if not 0 < rate <= 100:
            raise ValueError(_BAD_PRICE)
        rates[field] = format(rate.normalize(), 'f')
    return rates


def _price(seconds, rates):
    """Mirror h3_billing.price only for this known tariff, never price pad frames."""
    duration = Decimal(str(seconds))
    amount = (min(duration, 10) * Decimal(rates[_RATES[0]])
              + max(duration - 10, 0) * Decimal(rates[_RATES[1]]))
    return amount.quantize(Decimal('.01'), rounding=ROUND_CEILING)


def capabilities(raw: dict) -> dict:
    if not isinstance(raw, dict) or any(raw.get(k) != v for k, v in _ROUTE.items()):
        raise ValueError(_UNSUPPORTED)
    if raw.get('enabled') is not True or raw.get('test_mode') is not False:
        raise ValueError('当前账号未开放独立集群 H3 或处于测试通道。')
    if raw.get('node_ready') is not True:
        raise ValueError('集群 Tela 4+2 节点未就绪。')
    if raw.get('accepting_jobs') is not True:
        raise ValueError('集群当前不接新单或队列忙，请稍后刷新。')
    if raw.get('unit') != _UNIT:
        raise ValueError(_BAD_PRICE)
    if (not _matches(_VERSION, raw.get('workflow_revision'))
            or raw.get('fps') != 24 or raw.get('frame_divisor') != 17
            or raw.get('frame_remainder') != 5 or not isinstance(raw.get('modes'), list)):
        raise ValueError(_UNSUPPORTED)
    modes = [mode for mode in ('image', 'rhythm', 'lip') if mode in raw['modes']
             and (mode == 'image' or raw.get('audio_supported') is True)]
    if not modes:
        raise ValueError('该节点没有已声明可用的独立 H3 模式。')
    sizes = []
    for item in raw.get('resolutions') if isinstance(raw.get('resolutions'), list) else ():
        if isinstance(item, dict):
            w, h = item.get('width'), item.get('height')
            if type(w) is int and type(h) is int and (w, h) in _SIZES:
                sizes.append({'width': w, 'height': h})
    limits = raw.get('duration_seconds')
    policy = raw.get('duration_policy')
    if (not sizes or not isinstance(limits, dict) or not _number(limits.get('min'))
            or not _number(limits.get('max')) or not 1 <= limits['min'] <= limits['max'] <= 14
            or policy not in ('fractional', 'whole_seconds')):
        raise ValueError('集群未提供兼容的尺寸或时长规则。')
    rates = _pricing(raw['pricing']) if raw.get('pricing') is not None else None
    return dict(_ROUTE, available=True, unit=_UNIT, fps=24, workflow_revision=raw['workflow_revision'],
                modes=modes, resolutions=sizes, duration_policy=policy,
                duration_seconds={'min': limits['min'], 'max': limits['max']},
                pricing=rates, pricing_version=rates['version'] if rates else None)


def _prompt(text, seconds, mode):
    from . import h3_prompt_agent as h3
    if not isinstance(text, str) or not 0 < len(text.strip()) <= 12000:
        raise ValueError('请提供 1–12000 字符的 H3 六段式提示词。')
    text = text.strip()
    if mode == 'rhythm':
        # Reject explicit lip prompts before applying the shared rhythm policy.
        if (any(tag != '<Audio 1>' for tag in re.findall(r'<\s*audio\s*\d+\s*>', text, re.I))
                or h3._LIPSYNC_DIRECTION in text or 'mouth movement of the visible speaker.' in text
                or '<Audio 1> exact spoken script' in text):
            raise ValueError('仅节奏模式只能引用 <Audio 1>，不可复用要求口型的提示词。')
        text = h3._validate(text, math.ceil(seconds), standalone=True, reference_audio=True, lipsync=False)
    else:
        if mode == 'lip' and any(rule in text for rule in (h3._AUDIO_TIMING_DIRECTION, h3._LEGACY_TIMING_DIRECTION)):
            raise ValueError('口型模式不可复用仅节奏提示词。')
        text = h3.validate_standalone_h3(text, seconds, lipsync=mode == 'lip')
    if len(text) > 12000:
        raise ValueError('规范化后提示词超过集群 12000 字符上限。')
    return text


def plan(caps: dict, *, mode: str, width: int, height: int, duration: float | None,
         audio_samples: int, prompt: str, seed: int) -> dict:
    if mode not in ('image', 'rhythm', 'lip') or mode not in caps['modes']:
        raise ValueError('未指定模式或节点不支持该模式，不能自动切换。')
    if type(seed) is not int or not 0 <= seed < 2**32:
        raise ValueError('集群 H3 种子必须是 0 至 4294967295 的整数。')
    if (type(audio_samples) is not int or audio_samples < 0
            or (mode == 'image') != (audio_samples == 0)):
        raise ValueError('普通模式不能带音频；仅节奏与原声口型必须带已授权的音频。')
    low, high = caps['duration_seconds']['min'], caps['duration_seconds']['max']
    voice = audio_samples / 48000
    if duration is not None and (not _number(duration) or not 0 < duration <= high):
        raise ValueError(f'请求时长不正确或超过 {high} 秒，请拆分镜头。')
    if mode == 'lip':
        if voice > high:
            raise ValueError(f'原声超过 {high} 秒，请先拆句；不会截短原声。')
        if voice < low:
            if duration != low:
                raise ValueError(f'原声短于集群下限，须另行确认按 {low} 秒计价并显式填 duration={low}。')
        else:
            requested = math.ceil(voice) if caps['duration_policy'] == 'whole_seconds' else voice
            if duration is not None and duration != requested and duration != voice:
                raise ValueError('口型时长由最终原声决定，请省略 duration。')
            duration = requested
    if duration is None or duration < low:
        raise ValueError(f'请明确填写至少 {low} 秒的请求时长。')
    if caps['duration_policy'] == 'whole_seconds':
        duration = math.ceil(duration)
    if duration > high or audio_samples > round(duration * 48000):
        raise ValueError('上传音频或取整后的时长超过请求限制，不能截短原声。')
    validate_dimensions(width, height, duration)
    if {'width': width, 'height': height} not in caps['resolutions']:
        raise ValueError('集群未声明该分辨率，不能自动改尺寸。')
    rates = caps['pricing']
    return dict(_ROUTE, workflow_revision=caps['workflow_revision'], width=width, height=height,
                duration_seconds=duration, mode=mode, seed=seed, fps=24, audio_samples=audio_samples,
                num_frames=5 + 17 * math.ceil((math.ceil(duration * 24) - 5) / 17),
                prompt=_prompt(prompt, duration, mode), pricing=rates,
                pricing_version=caps['pricing_version'], unit=_UNIT,
                max_points=str(_price(duration, rates)) if rates else None)


def spec_for(plan: dict, image_id: str, audio_id: str = '') -> dict:
    if not _matches(_ASSET, image_id):
        raise ValueError('集群参考图编号无效。')
    result = {k: plan[k] for k in ('prompt', 'width', 'height', 'duration_seconds', 'seed')}
    result.update(reference_image_asset_id=image_id, reference_audio_lipsync=plan['mode'] == 'lip')
    if plan['mode'] != 'image':
        if not _matches(_ASSET, audio_id) or image_id == audio_id:
            raise ValueError('集群音频素材编号无效。')
        result['reference_audio_asset_id'] = audio_id
    elif audio_id:
        raise ValueError('普通模式不能上传音频。')
    return result


def _same(expected, actual):
    # In Python True == 1, which is not an explicit JSON Boolean.
    return ((type(expected) is type(actual) or (_number(expected) and _number(actual)))
            and expected == actual)


def _verify_spec(row, spec, plan):
    normalized = row.get('normalized_spec', row.get('spec'))
    if not isinstance(normalized, dict) or ('spec' in row and normalized != row['spec']):
        raise ValueError(_DRIFT)
    duration = spec['duration_seconds']
    expected = dict(spec, **_ROUTE, fps=24,
                    num_frames=5 + 17 * math.ceil((math.ceil(duration * 24) - 5) / 17))
    if plan is not None:
        if (any(not _same(expected[k], plan.get(k)) for k in (
                'width', 'height', 'seed', 'prompt', 'duration_seconds', 'num_frames', 'fps'))
                or spec.get('reference_audio_lipsync') is not (plan['mode'] == 'lip')
                or ('reference_audio_asset_id' in spec) != (plan['mode'] != 'image')):
            raise ValueError(_DRIFT)
        expected['workflow_revision'] = plan['workflow_revision']
    if (not _matches(_VERSION, normalized.get('workflow_revision'))
            or any(not _same(value, normalized.get(key)) for key, value in expected.items())
            or normalized.get('reference_audio_asset_id') != spec.get('reference_audio_asset_id')
            or set(normalized) - set(expected) - {'actual_duration_seconds', '_billing', 'workflow_revision'}
            or ('actual_duration_seconds' in normalized and not _same(
                expected['num_frames'] / 24, normalized['actual_duration_seconds']))):
        raise ValueError(_DRIFT)
    return normalized


def _verify_price(row, normalized, plan):
    rates = _pricing(row.get('pricing'))
    amount = _money(row.get('credits'))
    sec = normalized['duration_seconds']
    if (row.get('unit') != _UNIT or row.get('test_mode') is not False
            or ('credits_total' in row and amount != _money(row['credits_total']))
            or amount != _price(sec, rates)
            or (plan is not None and (plan.get('unit') != _UNIT
                or (plan['pricing'] is not None and rates != plan['pricing'])
                or (plan['pricing_version'] is not None and rates['version'] != plan['pricing_version'])
                or (plan['max_points'] is not None and amount > _money(plan['max_points']))))):
        raise ValueError(_BAD_PRICE)
    for frozen in (row['pricing'], normalized.get('_billing', row['pricing'])):
        seconds = str(frozen.get('duration_seconds')) if isinstance(frozen, dict) else ''
        if (rates != _pricing(frozen) or amount != _money(frozen.get('credits'))
                or not re.fullmatch(r'[0-9]{1,2}(?:\.[0-9]{1,20})?', seconds)
                or Decimal(seconds) != Decimal(str(sec))):
            raise ValueError(_BAD_PRICE)
    return rates, amount


def check_balance(available, points):
    try:
        enough = _money(available) >= _money(points) > 0
    except ValueError:
        raise ValueError('无法核对集群可用积分，请刷新余额。') from None
    if not enough:
        raise ValueError('集群可用积分不足，未提交生成。')


def check_quote(quote: dict, spec: dict, plan: dict, *, now: float | None = None) -> dict:
    if not isinstance(quote, dict) or not _matches(r'h3quote_[0-9a-f]{32}', quote.get('quote_id')):
        raise ValueError('没有可核实的 H3 报价编号。')
    normalized = _verify_spec(quote, spec, plan)
    rates, amount = _verify_price(quote, normalized, plan)
    try:
        stamp = quote.get('expires_at')
        if not _number(stamp):
            dt = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if dt.utcoffset() is None:
                raise ValueError()
            stamp = dt.timestamp()
        if stamp <= (time.time() if now is None else now):
            raise ValueError()
    except (ValueError, TypeError, AttributeError, OSError, OverflowError):
        raise ValueError('集群报价已过期或没有可信的有效期，请重新确认。') from None
    check_balance(quote.get('available_credits'), str(amount))
    return dict(quote_id=quote['quote_id'], points=format(amount, '.2f'), unit=_UNIT,
                expires_at=stamp, pricing_version=rates['version'])


def billing(job: dict) -> dict:
    """Report only an explicit, internally consistent wallet receipt; never infer from job success."""
    uncertain = dict(unit=_UNIT, status='unknown', charged=None, refunded=None, reserved=None)
    if (not isinstance(job, dict) or job.get('unit') != _UNIT
            or not isinstance(job.get('settlement'), dict)):
        return uncertain
    ledger = job['settlement']
    try:
        amount = _money(job.get('credits'))
        debited, returned, held = (_money(ledger.get(key)) for key in ('charged', 'refunded', 'reserved'))
    except ValueError:
        return uncertain
    expected = {
        'settled': (('succeeded',), amount, 0, 0),
        'released': (('failed', 'cancelled'), 0, amount, 0),
        'reserved': (('queued', 'running', 'cancelling'), 0, 0, amount),
    }
    state = ledger.get('status')
    if (amount <= 0 or ledger.get('unit') != _UNIT or not isinstance(state, str)
            or state not in expected or job.get('status') not in expected[state][0]
            or (debited, returned, held) != expected[state][1:]):
        return uncertain
    return dict(unit=_UNIT, status=state, charged=str(debited), refunded=str(returned), reserved=str(held))


def check_job(job: dict, client_job_id: str, spec: dict, *, job_id: str | None = None,
              plan: dict | None = None, quote: dict | None = None) -> dict:
    """Verify every submit/lookup/cancel response before trusting it, including by-client lookups."""
    if (not isinstance(job, dict) or not _matches(r'h3job_[a-f0-9]{32}', job.get('job_id'))
            or job_id and job['job_id'] != job_id
            or not _matches(r'[A-Za-z0-9._:-]{1,128}', client_job_id)
            or job.get('client_job_id') != client_job_id
            or not _matches(r'h3quote_[0-9a-f]{32}', job.get('quote_id'))):
        raise ValueError('集群任务与原请求编号不符，不能改用另一单。')
    normalized = _verify_spec(job, spec, plan)
    rates, amount = _verify_price(job, normalized, plan)
    if quote is not None and (quote.get('quote_id') != job['quote_id'] or quote.get('unit') != _UNIT
                              or quote.get('pricing_version') != rates['version']
                              or _money(quote.get('points')) != amount):
        raise ValueError('原订单与确认的报价或价目版本不一致。')
    state, stage, raw_progress = job.get('status'), job.get('stage'), job.get('progress')
    if state not in ('queued', 'running', 'cancelling', 'cancelled', 'succeeded', 'failed'):
        raise ValueError('集群任务当前状态不明确，仅能查原单。')
    if stage not in ('queued', 'dispatching', 'node_processing', 'reconnecting',
                     'completed', 'failed', 'cancelled', 'cancelling'):
        stage = state
    # The mirror reports fractions. Do not synthesize a value from elapsed time.
    percent = raw_progress * 100 if _number(raw_progress) and 0 <= raw_progress <= 1 else None
    digest = None
    if state == 'succeeded':
        result = job.get('result')
        if (not isinstance(result, dict) or not _matches(r'[0-9a-f]{64}', result.get('sha256'))
                or any(not _same(normalized[k], result.get(k)) for k in (
                    *_ROUTE, 'workflow_revision', 'width', 'height', 'fps', 'num_frames', 'reference_audio_lipsync'))):
            raise ValueError('云端结果缺少有效摘要，或成片规格、口型模式与原单不符。')
        digest = result['sha256']
    return dict(job_id=job['job_id'], client_job_id=client_job_id, status=state, stage=stage,
                progress=percent, sha256=digest, credits=str(amount), unit=_UNIT,
                settlement=billing(job))
