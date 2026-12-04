"""Local-only, project-wide image-video entrance selection."""
from functools import lru_cache
from pathlib import Path
from typing import Literal

IllustratedTransition = Literal['none','layered','brush','pencil','dissolve','black','white','left','right','up','down']
KINDS={'none','layered','brush','pencil','dissolve','black','white','left','right','up','down'}

def normalize(value):
    value=value or 'none'
    if value not in KINDS:raise ValueError('不支持的图文入场转场')
    return value

def xfade(kind):
    kind=normalize(kind)
    names={'dissolve':'fade','black':'fadeblack','white':'fadewhite',
           'left':'coverright','right':'coverleft','up':'coverdown','down':'coverup'}
    if kind in names:return 'transition='+names[kind]
    if kind=='brush':
        raise ValueError('画笔转场使用预渲染蒙版（transition_mask），不走 xfade 表达式')
    if kind=='pencil':
        raise ValueError('铅笔排线使用预渲染蒙版（transition_mask），不走 xfade 表达式')
    if kind=='layered':
        raise ValueError('分块渐入使用预渲染蒙版（transition_mask），不走 xfade 表达式')
    raise ValueError('无转场使用直接拼接')


# ---------------------------------------------------------------- brush reveal
# A painterly reveal: a few broad, slightly wavy strokes sweep across in a serpentine order, each with
# a soft bristled leading edge and ragged top/bottom edges that overlap the neighbouring stroke.
# Everything is precomputed as a "reveal time" map (0 = first, 1 = last), so a frame is one cheap threshold.
# FFmpeg expressions were 50x too slow for this shape at 1080p; the map is shared by 图文 and Vibe.

def _box_blur(values, radius):
    import numpy as np
    if radius < 1:
        return values
    size = 2*radius+1
    for axis in (0, 1):
        padded = np.pad(values, [(radius, radius) if a == axis else (0, 0) for a in (0, 1)], mode='edge')
        total = np.cumsum(padded, axis=axis, dtype=np.float64)
        total = np.concatenate([np.zeros_like(total.take([0], axis=axis)), total], axis=axis)
        values = (total.take(range(size, total.shape[axis]), axis=axis)
                  - total.take(range(0, total.shape[axis]-size), axis=axis)) / size
    return values.astype(np.float32)


@lru_cache(maxsize=4)
def brush_time_map(width:int, height:int):
    import numpy as np
    rng = np.random.default_rng(7)  # fixed: every render and preview looks the same
    rows = 4 if width >= height else 6
    x = (np.arange(width, dtype=np.float32)+.5)/width
    y = (np.arange(height, dtype=np.float32)+.5)/height
    X, Y = np.meshgrid(x, y)
    band = Y*rows + 0.20*np.sin(2*np.pi*(X*0.85+0.13)) + 0.06*np.sin(2*np.pi*(X*2.6+0.4))
    stroke = 0.44
    reveal = np.full((height, width), 9.0, dtype=np.float32)
    for row in range(rows):
        across = band - row
        along = (1-X) if row % 2 else X
        edge = 0.15 + 0.06*np.sin(2*np.pi*(along*2.3+row*0.37)) + 0.018*np.sin(2*np.pi*(along*7.7+row*0.9))
        covered = ((across > -edge) | (row == 0)) & ((across < 1+edge) | (row == rows-1))
        inside = np.clip(across, 0, 1)
        tip = along + 0.12*(2*inside-1)**2 + 0.04*(inside-0.5)*(1 if row % 2 == 0 else -1)
        bristles = np.zeros_like(inside)
        for k in range(6):
            bristles += (0.018/(1+k*0.35))*np.sin(2*np.pi*rng.uniform(9, 46)*across + rng.uniform(0, 2*np.pi))
        start = row*(1-stroke)/(rows-1)
        reveal = np.where(covered, np.minimum(reveal, start + stroke*np.clip((tip+bristles+0.08)/1.30, 0, 1)), reveal)
    reveal = np.where(reveal > 1.5, 1.0, reveal)
    return np.clip(_box_blur(reveal, max(1, round(height*0.006))), 0, 1)


@lru_cache(maxsize=4)
def pencil_time_map(width:int, height:int):
    """Fine pencil / flat-brush hatching: many thin, slightly slanted strokes laid down in quick succession."""
    import numpy as np
    rng = np.random.default_rng(11)
    rows = 11 if width >= height else 16
    x = (np.arange(width, dtype=np.float32)+.5)/width
    y = (np.arange(height, dtype=np.float32)+.5)/height
    X, Y = np.meshgrid(x, y)
    band = (Y + 0.16*(X-0.5)*(width/height)/1.78)*rows/1.16 + 0.5 + 0.12*np.sin(2*np.pi*(X*1.3+0.2))
    stroke = 0.20
    reveal = np.full((height, width), 9.0, dtype=np.float32)
    for row in range(rows+2):
        across = band - row
        along = (1-X) if row % 2 else X
        edge = 0.10 + 0.04*np.sin(2*np.pi*(along*3.7+row*0.53))
        covered = ((across > -edge) | (row == 0)) & ((across < 1+edge) | (row == rows+1))
        inside = np.clip(across, 0, 1)
        tip = along + 0.05*(2*inside-1)**2
        grain = np.zeros_like(inside)
        for k in range(4):
            grain += (0.010/(1+k*0.4))*np.sin(2*np.pi*rng.uniform(30, 90)*across + rng.uniform(0, 2*np.pi))
        start = row*(1-stroke)/(rows+1)
        reveal = np.where(covered, np.minimum(reveal, start + stroke*np.clip((tip+grain+0.05)/1.12, 0, 1)), reveal)
    reveal = np.where(reveal > 1.5, 1.0, reveal)
    reveal = reveal + rng.uniform(-0.012, 0.012, size=reveal.shape).astype(np.float32)  # graphite grain
    return np.clip(_box_blur(reveal, max(1, round(height*0.0025))), 0, 1)


def _threshold(reveal, progress:float, feather:float):
    import numpy as np
    from PIL import Image
    p = max(0., min(1., float(progress)))
    shape = reveal.shape
    if p <= 0:
        return Image.new('L', (shape[1], shape[0]), 0)
    if p >= 1:
        return Image.new('L', (shape[1], shape[0]), 255)
    p = p*p*(3-2*p)
    return Image.fromarray((np.clip((p*(1+feather) - reveal)/feather, 0, 1)*255).astype(np.uint8))


def pencil_mask(width:int, height:int, progress:float):
    return _threshold(pencil_time_map(width, height), progress, 0.045)


def brush_mask(width:int, height:int, progress:float, feather:float=0.07):
    """8-bit mask (255 = new picture) for progress 0..1; exactly 0 at the start and 255 at the end."""
    import numpy as np
    from PIL import Image
    p = max(0., min(1., float(progress)))
    if p <= 0:
        return Image.new('L', (width, height), 0)
    if p >= 1:
        return Image.new('L', (width, height), 255)
    p = p*p*(3-2*p)
    values = np.clip((p*(1+feather) - brush_time_map(width, height))/feather, 0, 1)
    return Image.fromarray((values*255).astype(np.uint8))


MASKED = {'brush', 'pencil', 'layered'}  # rendered from precomputed masks (fast at 1080p) instead of xfade expressions


def layered_mask(width:int, height:int, progress:float):
    """Staggered 4x3 tiles fading in, same look as the former xfade expression."""
    import numpy as np
    from PIL import Image
    p = max(0., min(1., float(progress)))
    cols = np.minimum((np.arange(width)+.5)/width*4, 3.999).astype(int)
    rows = np.minimum((np.arange(height)+.5)/height*3, 2.999).astype(int)
    index = rows[:, None]*4 + cols[None, :]
    return Image.fromarray((np.clip(p*2 - index/12, 0, 1)*255).astype(np.uint8))


def transition_mask(kind:str, width:int, height:int, progress:float):
    if kind == 'brush':
        return brush_mask(width, height, progress)
    if kind == 'pencil':
        return pencil_mask(width, height, progress)
    if kind == 'layered':
        return layered_mask(width, height, progress)
    raise ValueError('该转场不使用蒙版')


def write_masks(kind:str, folder, width:int, height:int, frames:int) -> str:
    """Write frames m000.png… for one transition; returns the FFmpeg image2 pattern."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(frames):
        transition_mask(kind, width, height, (index+1)/frames).save(folder/f'm{index:03d}.png')
    return str(folder/'m%03d.png')


def write_brush_masks(folder, width:int, height:int, frames:int) -> str:
    """Write frames m000.png… for one transition; returns the FFmpeg image2 pattern."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for index in range(frames):
        brush_mask(width, height, (index+1)/(frames+1)).save(folder/f'm{index:03d}.png')
    return str(folder/'m%03d.png')
