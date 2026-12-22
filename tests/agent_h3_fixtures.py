"""Synthetic server-side examples for the proposed standalone H3 v1 contract.

No imports from OCV; runs in a cloud operator's isolated Python environment as well.
"""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
import math
import time

RATES = dict(version='h3-test-a', currency='CNY', credits_per_yuan='1', rounding='ceil_cent',
             duration_basis='requested', threshold_seconds=10,
             first_10_seconds_rate='0.07', additional_seconds_rate='0.09')
ENGINE = dict(protocol='ocv-h3/1', engine='tela', recipe='4+2',
              workflow_revision='linux-tela42-fixture', model='minimax-h3')
IMAGE = 'h3asset_' + 'a' * 32
AUDIO = 'h3asset_' + 'b' * 32
PROMPT = """subject_definitions: <Picture 1> A small yellow paper boat floats in a shallow stream.
summary: The paper boat turns gently to follow the current.
retention_analysis: Keep its folded corners, soft shadows and the layout of the stream unchanged.
detailed_description: [Shot 1] [00:00-00:04] The current slowly pushes the bow to the right. Small
ripples fan across clear water while the boat settles into the current. The camera stays still.
overall_soundscape: Water sounds.
non_diegetic_music: N/A"""


def mock_caps(*, whole=False, priced=True):
    return dict(**ENGINE, enabled=True, node_ready=True, accepting_jobs=True, test_mode=False,
                modes=['image', 'rhythm', 'lip'], audio_supported=True, fps=24,
                frame_divisor=17, frame_remainder=5, unit='积分',
                duration_seconds={'min': 2, 'max': 14},
                duration_policy='whole_seconds' if whole else 'fractional',
                resolutions=[dict(width=w, height=h) for w, h in (
                    (1664, 936), (936, 1664), (1280, 720), (720, 1280),
                    (640, 384), (384, 640), (512, 512))],
                pricing=RATES.copy() if priced else None)


def mock_quote(spec, *, points=None, available='100', now=None):
    normalized = dict(spec)
    seconds = Decimal(str(spec['duration_seconds']))
    amount = min(seconds, 10) * Decimal('.07') + max(seconds - 10, 0) * Decimal('.09')
    if points is None:
        points = str(amount.quantize(Decimal('.01'), rounding=ROUND_CEILING))
    pricing = dict(RATES, duration_seconds=str(seconds), credits=points)
    frames = math.ceil(float(seconds) * 24)
    frames += (5 - frames) % 17
    normalized.update(**ENGINE, fps=24, num_frames=frames, actual_duration_seconds=frames / 24,
                      _billing=pricing.copy())
    stamp = (time.time() if now is None else now) + 900
    return dict(quote_id='h3quote_' + 'c' * 32, spec=normalized, credits=points, pricing=pricing,
                expires_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat(), test_mode=False,
                available_credits=available, unit='积分')


def mock_job(quote, client_job_id, *, status='queued', sha256=None, job_id=None):
    spec = deepcopy(quote.get('normalized_spec') or quote['spec'])
    key = job_id or 'h3job_' + 'd' * 32
    success = status == 'succeeded'
    released = status in ('failed', 'cancelled')
    stage = {'running': 'node_processing', 'succeeded': 'completed'}.get(status, status)
    amount = quote['credits']
    settlement = dict(unit='积分', status='settled' if success else 'released' if released else 'reserved',
                      charged=amount if success else '0', refunded=amount if released else '0',
                      reserved='0' if success or released else amount)
    result = (dict(width=spec['width'], height=spec['height'], fps=24, num_frames=spec['num_frames'],
                   reference_audio_lipsync=spec['reference_audio_lipsync'], **ENGINE,
                   sha256=sha256 or 'f' * 64) if success else None)
    return dict(job_id=key, client_job_id=client_job_id, quote_id=quote['quote_id'],
                spec=spec, status=status, stage=stage, progress=None, test_mode=False,
                pricing=quote['pricing'].copy(), unit='积分', credits=amount,
                settlement=settlement, result=result)
