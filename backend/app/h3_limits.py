"""Measured cluster H3 limits; personal workflows are not restricted here."""
import math


def maximum_dimensions(seconds):
    try:
        seconds = float(seconds)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('集群 H3 请求时长须大于 0 且不超过 14 秒') from None
    if not math.isfinite(seconds) or not 0 < seconds <= 14:
        raise ValueError('集群 H3 最长 14 秒，请拆分分镜后生成')
    return (1664, 936)


def fits_dimensions(width, height, seconds):
    long, short = maximum_dimensions(seconds)
    return (type(width) is int and type(height) is int
            and 0 < min(width, height) <= short and max(width, height) <= long)


def validate_dimensions(width, height, seconds):
    long, short = maximum_dimensions(seconds)
    if not fits_dimensions(width, height, seconds):
        raise ValueError(f'集群 H3 请求 {seconds} 秒时，尺寸上限为 {long} × {short}（竖屏交换宽高）；'
                         '请重新选择尺寸，或拆分镜头；不会自动缩小已选尺寸')


def parse_ratio(ratio):
    """'4:3' -> (4, 3); None when the text is not a positive W:H ratio."""
    try:
        w, h = (int(part) for part in str(ratio).split(':'))
    except (TypeError, ValueError):
        return None
    return (w, h) if 0 < w <= 64 and 0 < h <= 64 else None


def _step(w, h, multiple):
    from math import gcd
    a, b = multiple // gcd(multiple, w), multiple // gcd(multiple, h)
    return a * b // gcd(a, b)


def exact_size(ratio, scale_limit, multiple=16):
    """W×H = (w·m, h·m): exact proportion, both sides multiples of `multiple`, m as large as scale_limit allows."""
    parsed = parse_ratio(ratio)
    if parsed is None:
        raise ValueError(f'画面比例无效：{ratio}')
    w, h = parsed
    step = _step(w, h, multiple)
    m = int(scale_limit(w, h) // step) * step
    if m <= 0 or min(w * m, h * m) < 256:
        raise ValueError(f'画面比例 {ratio} 过于狭长，无法生成')
    return w * m, h * m


def fit_ratio(ratio, long=1664, short=936, multiple=16):
    """Largest exact-ratio size inside a long×short box (portrait ratios use short×long).

    Used only for ratios other than 16:9 / 9:16, whose sizes stay exactly as before."""
    def limit(w, h):
        box_w, box_h = (long, short) if w >= h else (short, long)
        return min(box_w / w, box_h / h)
    return exact_size(ratio, limit, multiple)


def same_area(ratio, area, multiple=16):
    """Exact-ratio size with (at most) the given pixel count."""
    return exact_size(ratio, lambda w, h: (area / (w * h)) ** 0.5, multiple)
