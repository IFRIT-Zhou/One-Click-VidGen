# SPDX-License-Identifier: AGPL-3.0-only
"""Local edit cues. Times refer to the selected music excerpt, never to speech or project cuts."""
from __future__ import annotations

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


def analyze_music(path: Path, *, start_s: float = 0.0, duration_s: float = 60.0,
                  fps: float = 30.0) -> dict:
    """Analyze an already authorized local audio file. No file writes or model calls."""
    if not (0 <= start_s <= 86400 and .25 <= duration_s <= 300 and 1 <= fps <= 120):
        raise ValueError("请检查分析起点（0–86400 秒）、时长（0.25–300 秒）和帧率（1–120）。")
    samples = _decode(path, start_s, duration_s)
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
    return dict(start_s=start_s, duration_s=duration, fps=fps, frame_count=count,
                tempo=_tempo(curve, peaks), events=list(events.values()),
                energy_step_s=.5, energy_dbfs=energy)
