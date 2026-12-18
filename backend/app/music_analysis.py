# SPDX-License-Identifier: AGPL-3.0-only
"""Local edit cues. Times refer to the selected music excerpt, never to speech or project cuts."""
from __future__ import annotations

from bisect import bisect_left
import math
from pathlib import Path
import subprocess

import numpy as np

from .pipeline import ffmpeg_binary


_RATE = 16000
_HOP = 128  # 8 ms; use the window centre as the event time.
_WINDOW = 512
_HZ = _RATE // _HOP
_BANDS = ("low", "mid", "high")


def _decode(path: Path, start: float, duration: float) -> np.ndarray:
    # No playlists, redirects, external movie tracks or network protocols.
    # Decode a short lead-in for compressed frames referencing earlier data.
    lead = min(.5, start)
    args = [
        ffmpeg_binary(), "-nostdin", "-v", "error", "-xerror",
        "-protocol_whitelist", "file", "-format_whitelist", "wav,mp3,aac,flac,ogg,mov",
        "-ss", f"{start - lead:.8f}", "-i", str(path.absolute()),
        "-ss", f"{lead:.8f}", "-t", f"{duration:.8f}",
        "-map", "0:a:0", "-ac", "1", "-ar", str(_RATE), "-f", "f32le", "pipe:1",
    ]
    try:
        out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             check=True, timeout=40)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("读取音乐超时，请缩短分析区间或换用 WAV 文件。") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError("无法解码音乐。请检查音频是否完整，或先转为 WAV。") from exc
    except OSError as exc:
        raise ValueError("无法启动 FFmpeg，请检查本机的 OCV 运行环境。") from exc
    samples = np.frombuffer(out.stdout, dtype="<f4")
    if not samples.size:
        raise ValueError("没有读到音乐，请确认起点在音频时长以内。")
    if not np.isfinite(samples).all() or np.max(np.abs(samples)) > 256:
        raise ValueError("音乐中有异常采样值，请重新导出音频。")
    return samples


def _attacks(samples: np.ndarray) -> np.ndarray:
    """Measure increases in spectral amplitude, preserving weak treble transients."""
    pad = _WINDOW // 2
    # Extending the edge avoids inventing a sudden jump to/from zero at a cut.
    y = np.pad(samples, (pad, pad - 1), mode="reflect")
    windows = np.lib.stride_tricks.sliding_window_view(y, _WINDOW)[::_HOP]
    taper = np.hanning(_WINDOW).astype(np.float32)
    result = np.zeros((len(windows), 3), dtype=np.float32)
    # Keep FFT work space independent of the length of the clip.
    for first in range(0, len(windows), 512):
        start = max(0, first - 1)
        frames = windows[start:first + 512] * taper
        spectrum = np.abs(np.fft.rfft(frames, axis=1))
        rise = np.maximum(0, np.diff(np.sqrt(spectrum), axis=0))
        # 31–219 Hz / 250–1969 Hz / 2–8 kHz. Soft weighting reduces the
        # dependence on the number of bins in each band.
        for channel, (a, b) in enumerate(((1, 8), (8, 64), (64, 257))):
            power = np.sum(rise[:, a:b] ** 2, axis=1) / math.sqrt(b - a)
            result[start + 1:start + len(frames), channel] = power
    # Windows crossing a cut can report a false attack from the reflected
    # waveform. Keep boundary hits only when the real samples also get louder.
    if len(samples) >= 6 * _HOP:
        edges = np.concatenate((samples[:3 * _HOP], samples[-6 * _HOP:]))
        level = np.mean(edges.reshape(9, _HOP) ** 2, axis=1)
        if level[1:3].max() <= 1.8 * level[0]:
            result[:3] = 0
        if level[-3:].max() <= 1.8 * level[3:6].mean():
            result[-2:] = 0
    return result


def _peaks(power: np.ndarray) -> tuple[np.ndarray, list[int]]:
    # Suppress sustained sounds and background activity with a local noise floor.
    total = power.sum(axis=1)
    smooth = np.convolve(np.pad(total, 1), [.25, .5, .25], mode="valid")
    surrounding = np.lib.stride_tricks.sliding_window_view(np.pad(smooth, 20, mode="reflect"), 41)
    floor = np.median(surrounding, axis=1)
    salience = np.maximum(0, smooth - 1.75 * floor)
    threshold = max(.015, .055 * salience.max(), .8 * np.percentile(salience, 85))
    before, after = np.pad(salience, (1, 0))[:-1], np.pad(salience, (0, 1))[1:]
    candidates = np.flatnonzero((salience > threshold) & (salience > before) & (salience >= after))
    # Keep the stronger attack of a cluster, even when it comes second.
    taken = np.zeros(len(total), dtype=bool)
    indices = []
    for pos in candidates[np.argsort(-salience[candidates], kind="stable")]:
        if not taken[pos]:
            indices.append(int(pos))
            taken[max(0, pos - 11):pos + 12] = True
    return salience, sorted(indices)


def _tempo(curve: np.ndarray, peaks: list[int]) -> dict | None:
    if len(peaks) < 6 or len(curve) < 3 * _HZ:
        return None
    # Look for recurring attacks, not just a typical gap between any two notes.
    pulse = np.zeros_like(curve)
    pulse[peaks] = np.sqrt(curve[peaks])
    pulse = np.convolve(pulse, [1, 2, 3, 4, 3, 2, 1], mode="same")
    lags = np.arange(math.ceil(60 * _HZ / 185), _HZ + .1, .25)
    # A strong syncopated pair need not repeat. Check how the proposed pulse
    # holds up over the next four beats, allowing fractional sample periods.
    norm = np.sum(pulse ** 2)
    periods = np.arange(int(lags[0]), min(4 * _HZ + 1, len(pulse) // 2 + 1))
    corr = np.array([np.sum(pulse[:-k] * pulse[k:]) / norm for k in periods])
    scores = np.zeros_like(lags, dtype=float)
    weights = np.zeros_like(scores)
    for multiple, weight in enumerate((1., .8, .65, .55), 1):
        active = multiple * lags <= periods[-1]
        scores[active] += weight * np.interp(multiple * lags[active], periods, corr)
        weights[active] += weight
    scores /= weights
    j = int(scores.argmax())
    if scores[j] < .38 or scores[j] - np.median(scores) < .18:
        return None
    lag = float(lags[j])
    return {"bpm": round(60 * _HZ / lag, 1), "confidence": round(float(scores[j]), 3)}


def _edit_suggestions(samples: np.ndarray, peaks: list[int], target_s: float, reaches_file_end: bool) -> dict:
    """One splice only. Keep both ends of the excerpt; never imply a listening review."""
    duration = len(samples) / _RATE
    delta = target_s - duration
    candidates = []
    result = dict(target_s=target_s, reaches_file_end=reaches_file_end, candidates=candidates)
    if abs(delta) < .5 / _RATE:
        return dict(result, status="already_fits", note="选段已符合目标时长。")

    def profile(peak):
        # A little over one second on either side, in 64 ms spectra. Centre
        # the attack inside a block so a few ms jitter won't split it.
        start = peak * _HOP - 16 * 1024 - 512
        blocks = samples[start:start + 33 * 1024].reshape(33, 1024)
        return np.abs(np.fft.rfft(blocks, axis=1))[:, 1:]

    # Reserve space for the intro and outro, including the analysis windows.
    margin = min(6., max(1.5, duration * .08))
    ranked = []
    for i, early in enumerate(peaks):
        # At most one match: peaks are separated by at least 96 ms.
        j = bisect_left(peaks, early + (abs(delta) - .032) * _HZ, lo=i + 1)
        if i == 0 or j + 1 >= len(peaks) or early < margin * _HZ or peaks[j] > (duration - margin) * _HZ:
            continue
        late = peaks[j]
        error = abs((late - early) / _HZ - abs(delta))
        if error > .032:
            continue
        # Avoid matching two isolated hits or rests without rhythmic context.
        if any(max(peaks[k] - peaks[k - 1], peaks[k + 1] - peaks[k]) > _HZ for k in (i, j)):
            continue
        left, right = profile(early), profile(late)
        # Normalized overlap penalizes changes in level as well as timbre.
        similarity = float(2 * np.sum(left * right) / (np.sum(left**2) + np.sum(right**2) + 1e-12))
        if similarity < .85:
            continue
        gap = min(early - peaks[i - 1], late - peaks[j - 1]) / _HZ
        fade = round(min(.12, gap / 3), 6)
        # Complete the overlap before the incoming attack. Moving the second
        # clip by delta (not delta + fade) keeps the result exactly on length.
        end = round((late if delta > 0 else early) / _HZ - .048, 6)
        join = round(end - fade, 6)
        segments = [dict(start_s=0., end_s=end), dict(start_s=round(join - delta, 9), end_s=duration)]
        item = dict(segments=segments, join_s=join, crossfade_s=fade, similarity=round(similarity, 3))
        ranked.append((similarity - 3 * error, item))
    for _, item in sorted(ranked, key=lambda pair: -pair[0]):
        if all(abs(item["join_s"] - other["join_s"]) >= 1.5 for other in candidates):
            candidates.append(item)
            if len(candidates) == 3:
                break
    if not candidates:
        return dict(result, status="no_match", note="未找到兼顾首尾和目标时长的可靠单次接点，请人工选点。")
    note = "按重音间距和局部频谱匹配，仅供试听，未经听审。源时间相对选段，join_s 为成品交叉淡化起点。"
    if not reaches_file_end:
        note += "保留的仅为选段末尾，未到文件结尾。"
    return dict(result, status="audition", note=note)


def analyze_music(path: Path, *, start_s: float = 0.0, duration_s: float = 60.0,
                  fps: float = 30.0, target_s: float | None = None) -> dict:
    """Analyze an already authorized local audio file. No file writes or model calls."""
    if not (0 <= start_s <= 86400 and .25 <= duration_s <= 300 and 1 <= fps <= 120):
        raise ValueError("请检查分析起点（0–86400 秒）、时长（0.25–300 秒）和帧率（1–120）。")
    if target_s is not None and not .25 <= target_s <= 600:
        raise ValueError("目标时长应在 0.25–600 秒之间。")
    # Probe just beyond the selection only when requested. The extra samples
    # distinguish an exact EOF from a truncated excerpt and are never scored.
    samples = _decode(path, start_s, duration_s if target_s is None else duration_s + .008)
    if target_s is not None:
        limit = round(duration_s * _RATE)
        reaches_file_end = len(samples) <= limit
        samples = samples[:limit]
    duration = len(samples) / _RATE
    count = math.ceil(duration * fps)
    energy = []
    for pos in range(0, len(samples), _RATE // 2):
        chunk = samples[pos:pos + _RATE // 2]
        energy.append(round(10 * math.log10(max(1e-10, float(np.mean(chunk ** 2)))), 2))
    power = _attacks(samples)
    curve, peaks = _peaks(power)
    maximum = curve.max()
    events = {}
    for pos in peaks:
        # Use the rising window's centre, not the nearest nominal beat.
        time_s = pos / _HZ
        frame = min(count - 1, math.floor(time_s * fps + .5))
        strength = round(float(curve[pos] / maximum), 3)
        if frame in events and strength <= events[frame]["strength"]:
            continue
        bands = power[max(0, pos - 1):pos + 2].sum(axis=0)
        band = _BANDS[int(bands.argmax())] if bands.max() > .58 * bands.sum() else "wide"
        events[frame] = dict(time_s=time_s, frame=frame, strength=strength, band=band)
    result = dict(start_s=start_s, duration_s=duration, fps=fps, frame_count=count,
                  tempo=_tempo(curve, peaks), events=list(events.values()),
                  energy_step_s=.5, energy_dbfs=energy)
    if target_s is not None:
        result["edit_suggestions"] = _edit_suggestions(samples, peaks, target_s, reaches_file_end)
    return result
