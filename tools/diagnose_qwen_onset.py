"""Offline Qwen onset diagnostic: no speech, model, accounts, network or user input.

From the OCV root: runtime/python/python.exe -B tools/diagnose_qwen_onset.py
Each marker is a 24 kHz PCM16 sine burst of known duration and RMS level.
Measure *sample loss* only when the output is a byte-exact suffix of the input.
This probes the local trim stage, not the cause of any particular speech defect.
"""

import json
import math
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from module1_agent_director import FFMPEG, _normalize_qwen_audio  # noqa: E402

RATE = 24_000
BYTES_MS = 2 * RATE // 1000


def tone(ms, rms_db, hz):
    peak = math.sqrt(2) * 32767 * 10 ** (rms_db / 20)
    return b''.join(struct.pack('<h', round(peak * math.sin(math.tau * hz * i / RATE)))
                    for i in range(ms * RATE // 1000))


def quiet(ms):
    return bytes(ms * BYTES_MS)


def measure(source, target, raw, lead, onset, rest, *, standalone):
    if standalone:
        _normalize_qwen_audio(source, target, preserve_onset=True)
    else:
        _normalize_qwen_audio(source, target)
    with wave.open(str(target), 'rb') as wav:
        if wav.getparams()[:3] != (1, 2, RATE):
            raise RuntimeError('Unexpected output format; cannot compare sample positions')
        output = wav.readframes(wav.getnframes())
    suffix = raw.endswith(output)
    removed = len(raw) - len(output)
    retained = max(0, min(len(onset), len(lead) + len(onset) - removed))
    return {
        'out_ms': round(len(output) / BYTES_MS, 3),
        'exact_pcm_suffix': suffix,
        'trimmed_ms': round(removed / BYTES_MS, 3) if suffix else None,
        'onset_retained_ms': round(retained / BYTES_MS, 3) if suffix and onset else None,
        'rest_exact': output.endswith(rest) if rest else None,
    }


def probe(work, case, level, onset_ms, rest, gap_ms=0, lead_ms=300):
    lead = quiet(lead_ms)
    onset = tone(onset_ms, level, 400) if level is not None else b''
    raw = lead + onset + quiet(gap_ms) + rest
    source, target = work / 'source.wav', work / 'trimmed.wav'
    with wave.open(str(source), 'wb') as wav:
        wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        wav.writeframes(raw)
    result = dict(case=case, onset_rms_dbfs=level, raw_ms=len(raw) / BYTES_MS,
                  lead_ms=lead_ms, onset_ms=onset_ms)
    for mode in ('legacy', 'standalone'):
        try:
            result[mode] = measure(source, target, raw, lead, onset, rest, standalone=(mode == 'standalone'))
        except RuntimeError as exc:
            if case != 'silence_only' or '全静音' not in str(exc):
                raise
            result[mode] = {'rejected_silence': True}
    return result


def main():
    version = subprocess.check_output([str(FFMPEG), '-version'], encoding='utf-8').splitlines()[0]
    following = tone(480, -18, 800) + quiet(420)
    cases = [
        ('silence_only', None, 0, quiet(900)),
        ('weak_only', -54, 180, quiet(420)),
        ('weak_then_normal', -54, 180, following),
        ('near_threshold', -42, 180, following),
        ('normal_then_normal', -18, 180, following),
        ('normal_without_lead', -18, 180, following, 0, 0),
        ('short_then_gap', -18, 45, following, 150),
        ('internal_and_tail_pauses', -18, 180, quiet(250) + following),
    ]
    with TemporaryDirectory(prefix='ocv-onset-') as folder:
        rows = [probe(Path(folder), *case) for case in cases]
    print(json.dumps({'ffmpeg': version, 'sample_rate': RATE, 'cases': rows}, indent=2))


if __name__ == '__main__':
    main()
