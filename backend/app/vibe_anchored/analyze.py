"""Decompose a storyboard into anchored elements (local OCR + RMBG + shape analysis), no model calls.

Usage: python analyze.py <case-dir> [<case-dir> ...]
Writes <case>/work/elements.json and <case>/work/overlay.jpg.
Uses the OCV-bundled RapidOCR (CPU) and RMBG runtimes; downloads nothing.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont


NUMBER = re.compile(r'^[\sPp<>=≤≥%‰.,:：·×xX0-9\-+]+$')


# ---------- raw detectors ----------

def ocr(source: Path, cache: Path):
    from ..vibe_ocr_runtime import analyze_image
    report = analyze_image(source, cache)
    if report.get('status') != 'ready':
        raise RuntimeError('OCR unavailable: ' + str(report.get('reason')))
    return report['texts'], report.get('elapsed_seconds')


def subject_mask(source: Path, work: Path):
    """Full-size RMBG alpha (0-255), cached by file."""
    cached = work / 'rmbg_alpha.png'
    if cached.is_file():
        return np.array(Image.open(cached)), 0.0
    from ..vibe_rmbg import run_cutouts
    started = time.monotonic()
    out = work / 'rmbg_tmp'
    out.mkdir(exist_ok=True)
    result = run_cutouts({'full': source}, out, trim_padding=None)
    alpha = Image.open(result['full']).getchannel('A')
    alpha.save(cached)
    result['full'].unlink()
    out.rmdir()
    return np.array(alpha), round(time.monotonic() - started, 2)


# ---------- grouping ----------

def _h(b):
    return b[3] - b[1]


def _vo(a, b):
    """Vertical overlap ratio relative to the smaller box."""
    inter = min(a[3], b[3]) - max(a[1], b[1])
    return max(0.0, inter) / max(1.0, min(_h(a), _h(b)))


def _union(a, b):
    return [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]


def text_blocks(lines):
    """Merge OCR lines: same row neighbours first, then stacked lines of a similar size."""
    lines = [l for l in lines if len(l['text'].strip()) > 1 or l['text'].strip().isalnum()]  # lone bullets
    rows = [dict(box=list(l['box']), parts=[l], size=_h(l['box'])) for l in lines]
    rows.sort(key=lambda r: (r['box'][1], r['box'][0]))
    merged = True
    while merged:  # same row: "刘连新" + "教授"
        merged = False
        for i in range(len(rows)):
            for j in range(len(rows)):
                if i == j:
                    continue
                a, b = rows[i], rows[j]
                gap = b['box'][0] - a['box'][2]
                if -0.3 * max(a['size'], b['size']) <= gap < 0.9 * max(a['size'], b['size']) and _vo(a['box'], b['box']) > 0.5:
                    a['box'] = _union(a['box'], b['box'])
                    a['parts'] += b['parts']
                    a['size'] = max(a['size'], b['size'])
                    rows.pop(j)
                    merged = True
                    break
            if merged:
                break
    blocks = [dict(box=r['box'], lines=[r], size=r['size']) for r in rows]
    blocks.sort(key=lambda r: (r['box'][1], r['box'][0]))
    merged = True
    while merged:  # stacked lines of one title / paragraph
        merged = False
        for i in range(len(blocks)):
            for j in range(len(blocks)):
                if i == j:
                    continue
                a, b = blocks[i], blocks[j]
                last = a['lines'][-1]['size']
                first = b['lines'][0]['size']
                gap = b['box'][1] - a['box'][3]
                ratio = max(last, first) / max(1.0, min(last, first))
                aligned = (abs(a['box'][0] - b['box'][0]) < 1.2 * last
                           or abs((a['box'][0] + a['box'][2]) - (b['box'][0] + b['box'][2])) < 2.4 * last
                           or abs(a['box'][2] - b['box'][2]) < 1.2 * last)
                if -0.2 * last <= gap < 0.35 * last and ratio < 1.15 and aligned:
                    a['box'] = _union(a['box'], b['box'])
                    a['lines'] += b['lines']
                    blocks.pop(j)
                    merged = True
                    break
            if merged:
                break
    out = []
    for b in blocks:
        text = '\n'.join(''.join(p['text'] for p in sorted(r['parts'], key=lambda p: p['box'][0])) for r in b['lines'])
        out.append(dict(box=[int(round(v)) for v in b['box']], text=text,
                        size=round(max(r['size'] for r in b['lines']), 1), lines=len(b['lines'])))
    return out


def subjects_from_mask(alpha, text_boxes, canvas):
    W, H = canvas
    mask = (alpha > 128).astype(np.uint8)
    for x0, y0, x1, y1 in text_boxes:  # text is never part of a subject
        mask[max(0, y0 - 4):y1 + 4, max(0, x0 - 4):x1 + 4] = 0
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((7, 7), np.uint8))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
    found = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if area < 0.012 * W * H:
            continue
        found.append(dict(box=[int(x), int(y), int(x + w), int(y + h)], area=int(area), label=i))
    found.sort(key=lambda s: -s['area'])
    return found[:4], labels


def faces(rgb, alpha):
    """Frontal faces that lie on the RMBG subject (drops faces in decorations)."""
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    found = []
    for x, y, w, h in cascade.detectMultiScale(gray, 1.1, 6, minSize=(60, 60)):
        if (alpha[y:y + h, x:x + w] > 128).mean() > 0.6:
            found.append([int(x), int(y), int(x + w), int(y + h)])
    return found


def split_people(rgb, labels, subject, face_boxes):
    """Watershed one RMBG component into one region per face. Larger face = nearer."""
    inside = [f for f in face_boxes if _inside(f, subject['box'], pad=0)]
    if len(inside) < 2:
        return [dict(subject, faces=inside)]
    comp = (labels == subject['label'])
    markers = np.zeros(labels.shape, np.int32)
    markers[~comp] = 1
    for k, (x0, y0, x1, y1) in enumerate(inside, start=2):
        cx, cy, r = (x0 + x1) // 2, (y0 + y1) // 2, max(4, (x1 - x0) // 4)
        markers[cy - r:cy + r, cx - r:cx + r] = k
    cv2.watershed(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR), markers)
    # Pixels of the component that flooded to the background/edge go to the nearest person.
    from scipy import ndimage
    owned = comp & (markers >= 2)
    _, (iy, ix) = ndimage.distance_transform_edt(~owned, return_indices=True)
    nearest = markers[iy, ix]
    markers = np.where(comp & ~owned, nearest, markers)
    people = []
    for k, f in enumerate(inside, start=2):
        region = (markers == k) & comp
        ys, xs = np.nonzero(region)
        if not len(xs):
            continue
        people.append(dict(box=[int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1],
                           area=int(region.sum()), faces=[f], region=region))
    people.sort(key=lambda p: -(p['faces'][0][2] - p['faces'][0][0]))
    for depth, p in enumerate(people):
        p['depth'] = depth  # 0 = nearest (drawn on top)
    return people


def bar_fill(rgb, box):
    """Measure the filled part of a horizontal bar against its own track colour."""
    x0, y0, x1, y1 = box
    band = np.median(rgb[y0 + (y1 - y0) // 3:y1 - (y1 - y0) // 3, x0:x1].astype(np.float32), axis=0)
    n = x1 - x0
    track = np.median(band[int(n * 0.90):int(n * 0.97)], axis=0)  # skip the rounded end cap
    diff = np.linalg.norm(band - track, axis=1)
    filled = diff > 25.0
    filled[int(n * 0.97):] = False
    if not filled.any():
        return None
    end = int(np.nonzero(filled)[0].max())
    return [x0, y0, x0 + end + 1, y1] if end < (x1 - x0) - 4 else None


def rect_shapes(rgb, canvas):
    """Card / panel / bar candidates from edges. Returns boxes with a kind hint."""
    W, H = canvas
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(edges, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    out = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if w * h < 0.002 * W * H or w * h > 0.45 * W * H or w < 20 or h < 8:
            continue
        rect_fill = cv2.contourArea(c) / float(w * h)
        approx = cv2.approxPolyDP(c, 0.02 * cv2.arcLength(c, True), True)
        if rect_fill < 0.75 or not 4 <= len(approx) <= 8:
            continue
        kind = 'bar' if (w > 5 * h and h < 0.06 * H) else 'card'
        out.append(dict(box=[x, y, x + w, y + h], kind=kind))
    # drop near duplicates (inner/outer edge of one border)
    out.sort(key=lambda r: -(r['box'][2] - r['box'][0]) * (r['box'][3] - r['box'][1]))
    kept = []
    for r in out:
        if any(_iou(r['box'], k['box']) > 0.8 for k in kept):
            continue
        kept.append(r)
    return kept


def _iou(a, b):
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    area = lambda r: (r[2] - r[0]) * (r[3] - r[1])
    return inter / max(1, area(a) + area(b) - inter)


def _inside(inner, outer, pad=6):
    return inner[0] >= outer[0] - pad and inner[1] >= outer[1] - pad and inner[2] <= outer[2] + pad and inner[3] <= outer[3] + pad


# ---------- assemble ----------

def analyze(case: Path):
    shot = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
    source = case / shot['source']
    work = case / 'work'
    work.mkdir(exist_ok=True)
    rgb = np.array(Image.open(source).convert('RGB'))
    H, W = rgb.shape[:2]
    timings = {}
    started = time.monotonic()
    lines, timings['ocr_seconds'] = ocr(source, work / 'ocr_cache')
    # Small square shapes that are not inside a text line are icons; OCR inside them is artwork.
    icon_boxes = [r['box'] for r in rect_shapes(rgb, (W, H)) if r['kind'] == 'card'
                  and max(r['box'][2] - r['box'][0], r['box'][3] - r['box'][1]) / max(1, min(r['box'][2] - r['box'][0], r['box'][3] - r['box'][1])) < 1.6
                  and (r['box'][2] - r['box'][0]) * (r['box'][3] - r['box'][1]) < 0.015 * W * H
                  and not any(_inside(r['box'], l['box']) for l in lines)]
    lines = [l for l in lines if not any(_iou(l['box'], i) > 0.3 or _inside(l['box'], i) for i in icon_boxes)]
    blocks = text_blocks(lines)
    alpha, timings['rmbg_seconds'] = subject_mask(source, work)
    raw_subjects, labels = subjects_from_mask(alpha, [b['box'] for b in blocks], (W, H))
    face_boxes = faces(rgb, alpha)
    subjects, bars = [], []
    for s in raw_subjects:
        w, h = s['box'][2] - s['box'][0], s['box'][3] - s['box'][1]
        if w > 5 * h and h < 0.08 * H:
            bars.append(s)
        else:
            subjects += split_people(rgb, labels, s, face_boxes)
    shapes = rect_shapes(rgb, (W, H))
    regions = {}

    median = float(np.median([b['size'] for b in blocks])) if blocks else 0
    top = max([b['size'] for b in blocks], default=0)
    elements = []

    def add(kind, box, **extra):
        elements.append(dict(id=f'e{len(elements) + 1}', type=kind, box=[int(v) for v in box], **extra))

    for s in subjects:
        extra = {'depth': s['depth']} if 'depth' in s else {}
        if s.get('faces'):
            extra['person'] = True
        add('subject', s['box'], area=s['area'], **extra)
        if 'region' in s:
            regions[elements[-1]['id']] = s['region']
    for s in bars:
        add('bar', s['box'], fill=bar_fill(rgb, s['box']))
    for b in blocks:
        plain = b['text'].replace('\n', '')
        if len(plain.strip()) <= 1 and not plain.strip().isalnum():
            continue  # OCR noise such as a lone bullet
        if NUMBER.match(plain) and any(ch.isdigit() for ch in plain):
            kind = 'number'
        elif b['size'] >= 1.35 * median and b['size'] >= 0.035 * H and b['size'] >= 0.75 * top:
            kind = 'title'
        else:
            kind = 'text'
        add(kind, b['box'], text=b['text'], size=b['size'])
    for r in shapes:
        box = r['box']
        if any(_iou(box, e['box']) > 0.6 for e in elements):
            continue  # an outline around one text block is part of that text
        if any(e['type'] in ('text', 'title', 'number', 'bar') and _inside(box, e['box']) for e in elements):
            continue  # a glyph stroke, not a shape
        w, h = box[2] - box[0], box[3] - box[1]
        if r['kind'] == 'card' and max(w, h) / max(1, min(w, h)) < 1.6 and w * h < 0.015 * W * H:
            add('icon', box)
            continue
        if any(e['type'] == 'subject' and _inside(box, e['box']) for e in elements):
            continue
        add(r['kind'], box)
    # text recognised inside an icon is the icon's artwork
    icons = [e['box'] for e in elements if e['type'] == 'icon']
    elements = [e for e in elements if not (e['type'] in ('text', 'number') and any(_iou(e['box'], i) > 0.3 for i in icons))]
    for k, e in enumerate(elements, start=1):
        if e['id'] in regions:
            regions[f'e{k}'] = regions.pop(e['id'])
        e['id'] = f'e{k}'
    # containment: cards own the text inside them
    for e in elements:
        if e['type'] == 'card':
            e['children'] = [t['id'] for t in elements
                             if t['type'] in ('text', 'title', 'number', 'bar') and _inside(t['box'], e['box'])]
    for e in elements:
        if e['type'] == 'subject' and e['id'] in regions:
            np.save(work / f"region_{e['id']}.npy", np.packbits(regions[e['id']]))
    timings['total_seconds'] = round(time.monotonic() - started, 2)
    report = dict(tag=shot['tag'], canvas=[W, H], timings=timings, elements=elements)
    (work / 'elements.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    draw_overlay(source, alpha, elements, work / 'overlay.jpg')
    return report


COLORS = {'subject': (255, 80, 200), 'title': (255, 210, 0), 'text': (0, 220, 255),
          'number': (120, 255, 120), 'card': (255, 140, 0), 'bar': (180, 120, 255), 'icon': (255, 90, 90)}


def draw_overlay(source, alpha, elements, dest):
    im = Image.open(source).convert('RGB')
    tint = Image.new('RGB', im.size, (255, 80, 200))
    im = Image.composite(Image.blend(im, tint, 0.35), im, Image.fromarray((alpha > 128).astype(np.uint8) * 255))
    d = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype('msyh.ttc', 26)
    except OSError:
        font = ImageFont.load_default()
    for e in elements:
        c = COLORS.get(e['type'], (255, 255, 255))
        d.rectangle(e['box'], outline=c, width=4)
        if e.get('fill'):
            d.rectangle(e['fill'], outline=(255, 255, 255), width=3)
        label = f"{e['id']} {e['type']}" + (f" z{e['depth']}" if 'depth' in e else '')
        tx, ty = e['box'][0] + 4, max(0, e['box'][1] - 30)
        d.rectangle([tx - 2, ty, tx + 12 * len(label) + 20, ty + 30], fill=(0, 0, 0))
        d.text((tx, ty), label, fill=c, font=font)
    im.convert('RGB').resize((im.width // 2, im.height // 2)).save(dest, quality=88)


