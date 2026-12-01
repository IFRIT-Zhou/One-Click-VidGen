"""v2 "vibe" renderer: build the storyboard on a clean stage, beat by beat, with a guided camera.

Usage: python render2.py <case-dir> [plan.json]
Needs <case>/clean_bg.png (a foreground-free background). The final hold is the original storyboard.
Writes <case>/work/vibe_silent.mp4, vibe_preview.mp4, vibe_strip.jpg, vibe_report.json.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

OUT_W, OUT_H, FPS = 1920, 1080, 30
RENDERER = 'ocv-anchored-v1'
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def _ffmpeg():
    from ..pipeline import ffmpeg_binary
    return ffmpeg_binary()


def _font(names, size):
    from PIL import ImageFont
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def border_patch(rgb):
    """Coons patch from the box border: a smooth guess of the background under the text."""
    a = rgb.astype(np.float32)
    h, w = a.shape[:2]
    top, bot = a[0][None], a[-1][None]
    left, right = a[:, :1], a[:, -1:]
    v = np.linspace(0, 1, h)[:, None, None]
    u = np.linspace(0, 1, w)[None, :, None]
    c00, c01, c10, c11 = a[0, 0], a[0, -1], a[-1, 0], a[-1, -1]
    return ((1 - v) * top + v * bot + (1 - u) * left + u * right
            - ((1 - u) * (1 - v) * c00 + u * (1 - v) * c01 + (1 - u) * v * c10 + u * v * c11))


def ink_mask(rgb):
    """Pixels that stand out from the border-interpolated background (text strokes, outlines, glow)."""
    smooth = cv2.medianBlur(rgb, 3)
    diff = np.abs(smooth.astype(np.float32) - border_patch(smooth)).max(axis=2)
    mask = (diff > 28).astype(np.uint8) * 255
    return cv2.dilate(mask, np.ones((5, 5), np.uint8))




def smart_patch(rgb):
    """Background guess under a text box from its cleanest pair of borders."""
    a = rgb.astype(np.float32)
    h, w = a.shape[:2]
    def rough(line):
        k = max(3, (len(line) // 8) | 1)
        med = cv2.medianBlur(np.clip(line, 0, 255).astype(np.uint8).reshape(1, -1, 3), min(k, 255)).reshape(-1, 3)
        return float(np.abs(line - med).mean()), med.astype(np.float32)
    rt, top = rough(a[0]); rb, bot = rough(a[-1]); rl, left = rough(a[:, 0]); rr, right = rough(a[:, -1])
    v = np.linspace(0, 1, h)[:, None, None]
    u = np.linspace(0, 1, w)[None, :, None]
    horiz = (1 - u) * left[:, None, :] + u * right[:, None, :]
    vert = (1 - v) * top[None, :, :] + v * bot[None, :, :]
    tb, lr = rt + rb + 1e-3, rl + rr + 1e-3
    if tb > 1.8 * lr:
        return horiz
    if lr > 1.8 * tb:
        return vert
    return 0.5 * (horiz + vert)


def smooth(t):
    t = min(1.0, max(0.0, t))
    return t * t * (3 - 2 * t)


def ease_out(t):
    t = min(1.0, max(0.0, t))
    return 1 - (1 - t) ** 3


class Stage:
    ENTER = {'person': 0.8, 'subject': 0.8, 'text': 0.0, 'deco': 0.6, 'bar': 1.0, 'icon': 0.5}

    def __init__(self, case: Path, plan: dict, labels: Path | None = None):
        self.case = case
        shot = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
        rep = json.loads((case / 'work' / 'elements.json').read_text(encoding='utf-8'))
        self.shot, self.duration, self.cues = shot, float(shot['duration']), shot['cues']
        self.orig = np.array(Image.open(case / shot['source']).convert('RGB'))
        H, W = self.orig.shape[:2]
        self.W, self.H = W, H
        self.camera_style = plan.get('camera') if plan.get('camera') in {'still', 'push', 'follow'} else (
            'push' if plan.get('camera_only') else 'still')
        if plan.get('camera_only'):
            self._camera_only(rep, plan)
            return
        self.clean = (case / 'clean_bg.png').is_file()
        if self.clean:
            bg = Image.open(case / 'clean_bg.png').convert('RGB')
            self.bg = np.array(bg.resize((W, H), Image.LANCZOS)).astype(np.float32)
        self.orig_f = self.orig.astype(np.float32)
        if self.clean:  # shift-tolerant comparison: a repainted stage moves things by a few pixels
            self.diff_soft = np.abs(cv2.GaussianBlur(self.orig_f, (0, 0), 6) - cv2.GaussianBlur(self.bg, (0, 0), 6)).max(axis=2)
        lab = labels or case / 'chart_labels.json'
        self.charts = json.loads(lab.read_text(encoding='utf-8'))['labels'] if lab.is_file() else []
        def in_chart(box):
            area = max(1, (box[2] - box[0]) * (box[3] - box[1]))
            for c in self.charts:
                cb = c['box']
                inter = max(0, min(box[2], cb[2]) - max(box[0], cb[0])) * max(0, min(box[3], cb[3]) - max(box[1], cb[1]))
                if inter / area > 0.7:  # mostly inside a chart: part of the chart (axes, legends, OCR noise on icons)
                    return True
            return False
        self.in_chart = in_chart
        # one-character OCR hits on artwork (e.g. a row of icons read as "膏") are noise, not text
        rep = dict(rep, elements=[e for e in rep['elements'] if not (e['type'] in ('title', 'text')
                   and len((e.get('text') or '').strip()) <= 1)])
        # elements the director keeps still (text on objects inside the picture) stay in the stage
        static = set(plan.get('static_ids') or [])
        rep = dict(rep, elements=[e for e in rep['elements'] if e['id'] not in static])
        self.elements = {e['id']: e for e in rep['elements']}
        self.rows = {r['id']: r for r in plan['rows']}
        self.layers = []
        claimed = np.zeros((H, W), bool)       # persons, subjects, bars, charts, markers
        claimed_text = np.zeros((H, W), bool)  # text boxes (a banner under them is still a decoration)
        # the original with text strokes removed: what a person looks like before its name appears
        strokes = np.zeros((H, W), np.uint8)
        for e in rep['elements']:
            if e['type'] in ('title', 'text', 'number', 'icon') and not in_chart(e['box']):
                x0, y0, x1, y1 = e['box']
                big = self._countable(e) is not None  # large numbers carry glow and outlines
                py = int(0.2 * (y1 - y0)) if big else 6
                x0, y0, x1, y1 = max(0, x0 - 10), max(0, y0 - py), min(W, x1 + 10), min(H, y1 + py)
                for c in (self.charts if big else []):  # a big number never reaches into the chart above it
                    cb = c['box']
                    if cb[0] < x1 and cb[2] > x0 and cb[1] < e['box'][1] < cb[3] + 40:
                        y0 = min(max(y0, cb[3]), e['box'][1])
                crop = cv2.medianBlur(self.orig[y0:y1, x0:x1], 3)
                d = np.abs(crop.astype(np.float32) - (smart_patch(crop) if big else border_patch(crop))).max(axis=2)
                k = 15 if big else 5
                strokes[y0:y1, x0:x1] |= cv2.dilate(((d > (16 if big else 28)) * 255).astype(np.uint8), np.ones((k, k), np.uint8))
        self.unlettered = self._fill(self.orig, strokes, rep)
        # people / subjects: RMBG region of the original
        for e in rep['elements']:
            if not self.clean or e['type'] != 'subject' or e['id'] not in self.rows or in_chart(e['box']):
                continue
            path = case / 'work' / f"region_{e['id']}.npy"
            if path.is_file():
                region = np.unpackbits(np.load(path))[:W * H].reshape(H, W).astype(np.uint8) * 255
            else:
                alpha = np.array(Image.open(case / 'work' / 'rmbg_alpha.png'))
                region = np.zeros_like(alpha)
                x0, y0, x1, y1 = e['box']
                region[y0:y1, x0:x1] = alpha[y0:y1, x0:x1]
            # name plates cut out of a person belong to that person's body
            for t in rep['elements']:
                if t['type'] in ('title', 'text', 'number'):
                    tx0, ty0, tx1, ty1 = t['box']
                    ring = np.concatenate([region[max(0, ty0 - 14), tx0:tx1], region[min(H - 1, ty1 + 14), tx0:tx1],
                                           region[ty0:ty1, max(0, tx0 - 14)], region[ty0:ty1, min(W - 1, tx1 + 14)]])
                    if ring.size and (ring > 128).mean() > 0.5:
                        region[max(0, ty0 - 8):ty1 + 8, max(0, tx0 - 8):tx1 + 8] = 255
            inside = region > 128
            # judge the subject itself, not the text the edit removed from inside it
            texty = np.zeros((H, W), bool)
            for t in rep['elements']:
                if t['type'] in ('title', 'text', 'number'):
                    tx0, ty0, tx1, ty1 = t['box']
                    py = int(0.25 * (ty1 - ty0)) + 8
                    texty[max(0, ty0 - py):ty1 + py, max(0, tx0 - 12):tx1 + 12] = True
            body = inside & ~texty
            removed = float(self.diff_soft[body].mean()) if body.sum() > 500 else 0
            if removed < 30:
                claimed |= inside  # the image edit kept it in the stage (organs, devices): it is background
                continue
            self._add(e, 'person' if e.get('person') else 'subject', region, source=self.unlettered)
            claimed |= inside
        # text: strokes against the border-interpolated background of the original crop
        for e in rep['elements']:
            if e['type'] not in ('title', 'text', 'number', 'icon') or e['id'] not in self.rows or in_chart(e['box']):
                continue
            x0, y0, x1, y1 = e['box']
            py = int(0.2 * (y1 - y0)) if self._countable(e) else 6
            x0, y0, x1, y1 = max(0, x0 - 10), max(0, y0 - py), min(W, x1 + 10), min(H, y1 + py)
            crop = self.orig[y0:y1, x0:x1]
            diff = np.abs(cv2.medianBlur(crop, 3).astype(np.float32) - border_patch(cv2.medianBlur(crop, 3))).max(axis=2)
            ink = np.clip((diff - 12) / 30, 0, 1)
            region = np.zeros((H, W), np.uint8)
            region[y0:y1, x0:x1] = (cv2.GaussianBlur(ink, (3, 3), 0) * 255).astype(np.uint8)
            kind = 'icon' if e['type'] == 'icon' else 'text'
            count = self._countable(e)
            self._add(e, 'count' if count else kind, region)
            if count:
                self.layers[-1].update(count)
            claimed_text[y0:y1, x0:x1] = True
        # bars, line charts, radial charts, pictogram rows
        moving = strokes.copy()
        self.track = []
        self.local_panels = []
        for e in rep['elements']:
            if e['type'] == 'bar' and e.get('fill') and e['id'] in self.rows and not in_chart(e['box']):
                x0, y0, x1, y1 = e['fill']
                region = np.zeros((H, W), np.uint8)
                region[y0:y1, x0:x1] = 255
                self._add(e, 'bar', region)
                self.track.append((e['box'], e['fill']))
                if self.clean:
                    bx0, by0, bx1, by1 = e['box']
                    trk = self.orig[by0:by1, min(bx1 - 6, x1 + 6):bx1 - 6]
                    empty = self.orig_f[by0:by1, bx0:bx1].copy()
                    if trk.shape[1] >= 2:
                        col = np.median(trk, axis=1).astype(np.float32)[:, None, :]
                        empty[:, 6:x1 + 2 - bx0] = np.repeat(col, x1 + 2 - bx0 - 6, axis=1)
                    src = self.orig_f.copy()
                    src[by0:by1, bx0:bx1] = empty
                    tr = np.zeros((H, W), np.uint8)
                    tr[by0:by1, bx0:bx1] = 255
                    row = dict(self.rows[e['id']])
                    self._add({'id': e['id'] + '_track', 'type': 'deco', 'box': e['box']}, 'deco', tr, row=row, source=src)
                    self.layers[-1]['anchor'] = e['id']
                    claimed[by0:by1, bx0:bx1] = True
        for c in self.charts:
            x0, y0, x1, y1 = c['box']
            crop = self.orig[y0:y1, x0:x1]
            if c['kind'] == 'line':
                hsv = cv2.cvtColor(crop, cv2.COLOR_RGB2HSV)
                ink = ((hsv[..., 1] > 90) & (hsv[..., 2] > 80)).astype(np.uint8) * 255
                ink = cv2.dilate(ink, np.ones((3, 3), np.uint8))
            else:
                sm = cv2.medianBlur(crop, 3)
                d = np.abs(sm.astype(np.float32) - smart_patch(sm)).max(axis=2)
                ink = (np.clip((d - 14) / 30, 0, 1) * 255).astype(np.uint8)
            ink = ink * (strokes[y0:y1, x0:x1] == 0)  # overlapping text belongs to that text, not to the chart
            if self.clean and c['kind'] == 'line':
                # an evidence panel stays in the stage; only its curves are lifted out locally (clean on white)
                self.local_panels.append((c['box'], cv2.dilate((ink > 60).astype(np.uint8) * 255, np.ones((5, 5), np.uint8))))
            elif self.clean:
                kept = self.diff_soft[y0:y1, x0:x1]
                if float(kept[ink > 60].mean() if (ink > 60).any() else 0) < 30:
                    continue  # still in the stage
            region = np.zeros((H, W), np.uint8)
            region[y0:y1, x0:x1] = ink
            moving[y0:y1, x0:x1] |= cv2.dilate((ink > 60).astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
            claimed[y0:y1, x0:x1] = True  # everything inside a chart moves with the chart
            cid = f"chart_{c['kind']}_{x0}"
            row = {'at': 0.4, 'cue': self.cues[0]['cue'] if self.cues else None, 'mentioned': False}
            self._add({'id': cid, 'type': c['kind'], 'box': c['box']}, c['kind'], region, row=row)
            if c['kind'] == 'radial':
                cx, cy = c.get('center', [(x0 + x1) / 2, (y0 + y1) / 2])
                L = self.layers[-1]
                bx0, by0, bx1, by1 = L['box']
                yy, xx = np.mgrid[by0:by1, bx0:bx1]
                L['angle'] = ((np.arctan2(xx - cx, -(yy - cy)) / (2 * np.pi)) % 1.0)[..., None].astype(np.float32)
        if not self.clean:
            # local stage: only what moves is removed from the original
            stage = self._fill(self.orig, moving, rep)
            for box, fill in self.track:
                bx0, by0, bx1, by1 = box
                fx1 = fill[2]
                trk = self.orig[by0:by1, min(bx1 - 6, fx1 + 6):bx1 - 6]
                if trk.shape[1] >= 2:
                    col = np.median(trk, axis=1).astype(np.float32)[:, None, :]
                    stage[by0:by1, bx0 + 6:fx1 + 2] = np.repeat(col, fx1 + 2 - (bx0 + 6), axis=1)
            self.bg = stage
        # bullets / small markers hugging text: whole components of what the stage removed, even beside text boxes
        if self.clean:
            raw = (np.abs(self.orig_f - self.bg).max(axis=2) > 75).astype(np.uint8)
            n0, lab0, st0, _ = cv2.connectedComponentsWithStats(raw, 8)
            for i in range(1, n0):
                x, y, w, h, area = st0[i]
                if not (40 <= area <= 3000 and max(w, h) <= 64 and max(w, h) <= 2.2 * min(w, h)):
                    continue
                box = [int(x), int(y), int(x + w), int(y + h)]
                beside = [t for t in rep['elements'] if t['type'] in ('title', 'text', 'number')
                          and abs((t['box'][1] + t['box'][3]) / 2 - (y + h / 2)) < 0.6 * (t['box'][3] - t['box'][1])
                          and -10 < t['box'][0] - (x + w) < 60]
                if not beside:
                    continue
                region = cv2.dilate((lab0 == i).astype(np.uint8) * 255, np.ones((5, 5), np.uint8))
                anchor = beside[0]['id']
                row = dict(self.rows.get(anchor, {'at': 0.2, 'cue': None}))
                self._add({'id': f'mark{i}', 'type': 'deco', 'box': box}, 'deco', region, row=row)
                self.layers[-1]['anchor'] = anchor
                claimed |= region > 0
        # decorations: what the clean stage removed and no element claims (banners, rules, frames)
        diff = np.abs(self.orig_f - self.bg).max(axis=2) * (1.0 if self.clean else 0.0)
        deco = ((diff > 75) & ~cv2.dilate(claimed.astype(np.uint8), np.ones((15, 15), np.uint8)).astype(bool)).astype(np.uint8)
        self.claimed_text = claimed_text
        deco = cv2.morphologyEx(deco, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(deco, 8)
        for i in range(1, n):
            x, y, w, h, area = stats[i]
            box = [int(x), int(y), int(x + w), int(y + h)]
            if area < 60 or (area < 400 and max(w, h) > 60):
                continue  # specks; small round bullets and ticks next to text are kept below
            # Only what hugs a text element is a removed decoration (banner, rule under a title).
            # Anything else that differs is the background repainted by the image model: keep the original.
            reach = 90 if area >= 400 else 40
            near = any(box[0] < t['box'][2] + reach and box[2] > t['box'][0] - reach and
                       box[1] < t['box'][3] + reach and box[3] > t['box'][1] - reach
                       for t in rep['elements'] if t['type'] in ('title', 'text', 'number'))
            if not near:
                continue
            if area > 0.12 * W * H:
                continue  # a repainted region this large is background, never a plate under text
            comp = labels == i
            textish = cv2.dilate(self.claimed_text.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
            if (comp & ~textish).sum() < 0.12 * comp.sum():
                continue  # only glyph strokes (they belong to the text layer), not a plate under the text
            region = (comp.astype(np.uint8) * 255)
            region = cv2.dilate(region, np.ones((5, 5), np.uint8))
            # a banner keeps its body where its text was carved out; the text types on later
            contours, _ = cv2.findContours(region, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            cv2.drawContours(region, contours, -1, 255, thickness=cv2.FILLED)
            anchor = self._nearest(box)
            row = dict(self.rows[anchor]) if anchor else {'at': 0.2, 'cue': self.cues[0]['cue'] if self.cues else None}
            self._add({'id': f'deco{i}', 'type': 'deco', 'box': box}, 'deco', region, row=row, source=self.unlettered)
            self.layers[-1]['anchor'] = anchor
        # Self-check: if the image edit also changed the surroundings of an element, its seam would show
        # a smear. Such elements stay still (part of the original picture) instead of animating.
        if self.clean:
            kept_layers, dropped = [], []
            covered = np.zeros((H, W), bool)  # where some layer will paint anyway
            for M in self.layers:
                x0, y0, x1, y1 = M['box']
                covered[y0:y1, x0:x1] |= M['a'][..., 0] > 0.2
            covered = cv2.dilate(covered.astype(np.uint8), np.ones((9, 9), np.uint8)).astype(bool)
            # detail energy: removed content (e.g. erased book titles) loses edges; a mere tint shift does not
            gray_o = cv2.cvtColor(self.orig, cv2.COLOR_RGB2GRAY).astype(np.float32)
            gray_b = cv2.cvtColor(np.clip(self.bg, 0, 255).astype(np.uint8), cv2.COLOR_RGB2GRAY).astype(np.float32)
            det_o = cv2.GaussianBlur(np.abs(cv2.Laplacian(gray_o, cv2.CV_32F)), (0, 0), 3)
            det_b = cv2.GaussianBlur(np.abs(cv2.Laplacian(gray_b, cv2.CV_32F)), (0, 0), 3)
            self.ring_scores = {}
            for L in self.layers:
                if L['kind'] in ('text', 'count', 'icon', 'deco'):
                    x0, y0, x1, y1 = L['box']
                    rx0, ry0, rx1, ry1 = max(0, x0 - 30), max(0, y0 - 30), min(W, x1 + 30), min(H, y1 + 30)
                    ring = np.ones((ry1 - ry0, rx1 - rx0), bool)
                    ring[y0 - ry0:y1 - ry0, x0 - rx0:x1 - rx0] = False
                    ring &= ~covered[ry0:ry1, rx0:rx1]
                    if ring.sum() > 200:
                        eo = float(det_o[ry0:ry1, rx0:rx1][ring].mean())
                        eb = float(det_b[ry0:ry1, rx0:rx1][ring].mean())
                        score = (eo - eb) / max(eo, 1.0)  # share of surrounding detail the edit erased
                    else:
                        score = 0.0
                    self.ring_scores[L['id']] = round(score, 2)
                    if score > 0.3:
                        dropped.append(L['id'])
                        continue
                kept_layers.append(L)
            self.layers = kept_layers
            self.dropped = dropped
        if not self.clean:
            self._guard_local_fill()
        # The repainted background is only used where a foreground layer will cover it.
        cover = np.zeros((H, W), np.float32)
        for L in (self.layers if self.clean else []):
            x0, y0, x1, y1 = L['box']
            cover[y0:y1, x0:x1] = np.maximum(cover[y0:y1, x0:x1], L['a'][..., 0])
        hard = cv2.dilate((cover > 0.3).astype(np.uint8), np.ones((21, 21), np.uint8)).astype(np.float32)
        if not self.clean:
            hard[:] = 1.0  # the local stage is already the original minus moving parts
        # match the repainted background's tone to the original (low frequencies only, foreground excluded)
        keep = 1 - cv2.dilate(hard, np.ones((41, 41), np.uint8))
        diff = (self.orig_f - self.bg) * keep[..., None]
        num = cv2.GaussianBlur(diff, (0, 0), 45)
        den = cv2.GaussianBlur(keep, (0, 0), 45)[..., None]
        if self.clean:
            self.bg = np.clip(self.bg + num / np.maximum(den, 1e-3), 0, 255)
        # wide, soft seams: the repainted stage and the original differ slightly at glows and edges
        cover = cv2.GaussianBlur(cv2.dilate(hard, np.ones((25, 25), np.uint8)), (0, 0), 10)[..., None]
        if self.clean:
            self.bg = self.orig_f * (1 - cover) + self.bg * cover
            for (x0, y0, x1, y1), m in self.local_panels:
                self.bg[y0:y1, x0:x1] = cv2.inpaint(self.orig[y0:y1, x0:x1], m, 5, cv2.INPAINT_TELEA).astype(np.float32)
        self._schedule()
        self.camera = self._camera_keys()
        self.particles = np.random.default_rng(7).random((70, 5))

    def _camera_only(self, rep, plan):
        """Illustration shots: the picture stays exactly as it is; only the camera and the ambience move."""
        self.orig_f = self.orig.astype(np.float32)
        self.bg = self.orig_f.copy()
        self.clean, self.charts, self.dropped, self.local_panels = False, [], [], []
        self.elements = {e['id']: e for e in rep['elements']}
        self.rows = {r['id']: r for r in plan['rows']}
        self.layers = []
        self.build_end, self.settle = 0.4, self.duration - 1.0
        # the camera still follows the narration: look at what each sentence talks about
        self.targets = []
        for r in plan['rows']:
            e = self.elements.get(r['id'])
            if e is None or not r.get('mentioned') or r.get('at') is None:
                continue
            kind = 'person' if e.get('person') else 'text'
            self.targets.append({'id': e['id'], 'box': e['box'], 'kind': kind, 'beat_at': float(r['at']), 'mentioned': True})
        self.camera = self._camera_keys()
        self.particles = np.random.default_rng(7).random((70, 5))

    def _schedule(self):
        """Build the whole poster quickly, then let the narration drive focus (not appearance)."""
        rank = {'deco': 0, 'person': 1, 'subject': 1, 'title': 2, 'text': 3, 'icon': 4,
                'line': 5, 'radial': 5, 'icons': 5, 'bar': 6, 'count': 6}
        def key(L):
            e = self.elements.get(L['id'], {})
            kind = 'title' if e.get('type') == 'title' else L['kind']
            depth = e.get('depth', 0)
            return (rank.get(kind, 3), depth, L['box'][1] // 80, L['box'][0])  # front person first
        build = min(2.4, max(1.2, 0.3 * self.duration))
        if not self.layers:  # nothing to build: camera and ambience only
            self.build_end, self.settle = 0.4, self.duration - 1.0
            return
        main = [L for L in self.layers if L['kind'] != 'deco']
        main.sort(key=key)
        step = (build - 0.15) / max(1, len(main))
        chart_kinds = ('bar', 'count', 'line', 'radial', 'icons')
        for i, L in enumerate(main):
            L['beat_at'] = L['at']            # when the narration reaches it (focus)
            L['at'] = 0.1 + i * step          # when it is built
            L['build_at'] = L['at']
            if L['kind'] == 'text':
                L['enter'] = min(0.9, L['enter'])
            if L['kind'] in chart_kinds:
                L['enter'] = {'bar': 1.3, 'count': 1.3, 'line': 2.0, 'radial': 1.6, 'icons': 1.2}[L['kind']]
                # a value can wait for the sentence that reads it, but never past the middle of the shot
                if L['mentioned'] and L['at'] < L['beat_at'] < 0.55 * self.duration:
                    L['at'] = L['beat_at']
        for L in main:  # a number beside a bar rises with that bar
            if L['kind'] == 'count':
                cy = (L['box'][1] + L['box'][3]) / 2
                bars = [B for B in main if B['kind'] == 'bar' and abs((B['box'][1] + B['box'][3]) / 2 - cy) < 3 * (B['box'][3] - B['box'][1]) + 30]
                if bars:
                    B = min(bars, key=lambda B: abs((B['box'][1] + B['box'][3]) / 2 - cy))
                    L['at'], L['enter'] = B['at'], B['enter']
        for L in self.layers:
            if L['kind'] == 'deco':
                L['beat_at'] = None
                anchors = [M for M in main if M['id'] == L.get('anchor')]
                # a bar's empty track is part of the build even when its fill waits for the narration
                key = 'build_at' if L['id'].endswith('_track') else 'at'
                L['at'] = max(0.0, min((M[key] for M in anchors), default=0.1) - 0.2)
        self.build_end = max(L['at'] + L['enter'] for L in self.layers)
        # draw order: back people under front people, everything else above them
        order = {'deco': 0, 'person': 1, 'subject': 1}
        self.layers.sort(key=lambda L: (order.get(L['kind'], 2),
                                        -self.elements.get(L['id'], {}).get('depth', 0)))
        self.settle = self.duration - 1.0

    def _guard_local_fill(self):
        """Without a clean background, never show a smeared patch before an element appears.

        Around each moving element: if the background is plain (one colour), fill the hole with that colour;
        otherwise the hole cannot be rebuilt honestly, so the element stays put in the picture (not animated).
        """
        H, W = self.H, self.W
        guarded = ('text', 'deco', 'icon', 'icons', 'count', 'subject', 'person')
        union = np.zeros((H, W), np.uint8)
        for L in self.layers:
            x0, y0, x1, y1 = L['box']
            union[y0:y1, x0:x1] |= (L['a'][..., 0] > 0.05).astype(np.uint8)
        union = cv2.dilate(union, np.ones((9, 9), np.uint8))
        kept, dropped = [], list(getattr(self, 'dropped', []))
        for L in self.layers:
            if L['kind'] not in guarded:
                kept.append(L)
                continue
            x0, y0, x1, y1 = L['box']
            region = cv2.dilate((L['a'][..., 0] > 0.05).astype(np.uint8), np.ones((7, 7), np.uint8)).astype(bool)
            pad = max(10, int(0.15 * max(x1 - x0, y1 - y0)))
            rx0, ry0, rx1, ry1 = max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)
            ring = np.ones((ry1 - ry0, rx1 - rx0), bool)
            ring[y0 - ry0:y1 - ry0, x0 - rx0:x1 - rx0] = False
            ring &= union[ry0:ry1, rx0:rx1] == 0
            px = self.orig[ry0:ry1, rx0:rx1][ring].astype(np.float32)
            patch = self.bg[y0:y1, x0:x1]
            if px.shape[0] >= 50 and float(px.std(axis=0).max()) < 9:
                patch[region] = np.median(px, axis=0)  # plain background: a clean flat fill
                kept.append(L)
            else:
                patch[region] = self.orig_f[y0:y1, x0:x1][region]  # busy background: keep it static
                dropped.append(L['id'])
        self.layers, self.dropped = kept, dropped

    def _fill(self, img, mask, rep):
        """Remove masked pixels: inside text boxes use the box-border interpolation, elsewhere inpaint."""
        out = cv2.inpaint(img, mask, 5, cv2.INPAINT_TELEA).astype(np.float32)
        H, W = mask.shape
        for e in rep['elements']:
            if e['type'] not in ('title', 'text', 'number', 'icon') or self.in_chart(e['box']):
                continue
            x0, y0, x1, y1 = e['box']
            x0, y0, x1, y1 = max(0, x0 - 10), max(0, y0 - 10), min(W, x1 + 10), min(H, y1 + 10)
            m = mask[y0:y1, x0:x1]
            if not m.any():
                continue
            patch = smart_patch(cv2.medianBlur(img[y0:y1, x0:x1], 5))
            soft = cv2.GaussianBlur((m > 0).astype(np.float32), (0, 0), 2)[..., None]
            out[y0:y1, x0:x1] = out[y0:y1, x0:x1] * (1 - soft) + patch * soft
        return out

    def _countable(self, e):
        import re
        text = (e.get('text') or '').replace('\n', '')
        m = re.search(r'\d+(?:\.\d+)?', text)
        h = e['box'][3] - e['box'][1]
        if not m or e['type'] not in ('number', 'title') or len(re.sub(r'[\d.%\s个月例天年岁倍]', '', text)) > 2:
            return None
        bars = [x for x in self.elements.values() if x['type'] == 'bar' and x.get('fill')]
        beside = any(abs((x['box'][1] + x['box'][3]) / 2 - (e['box'][1] + e['box'][3]) / 2) < 1.5 * (x['box'][3] - x['box'][1]) + 20
                     and e['box'][0] >= x['box'][2] - 10 for x in bars)
        if not (beside or h >= 0.06 * self.H):
            return None  # axis ticks and small labels do not count
        x0, y0, x1, y1 = e['box']
        crop = self.orig[y0:y1, x0:x1].astype(np.float32)
        sm = cv2.medianBlur(self.orig[y0:y1, x0:x1], 3)
        ink = np.abs(sm.astype(np.float32) - border_patch(sm)).max(axis=2) > 40
        if ink.any():  # the face of the digits, not their dark outline or glow
            lum = crop.mean(axis=2)
            ink = ink & (lum >= np.percentile(lum[ink], 55))
        color = np.median(crop[ink], axis=0) if ink.any() else np.array([240, 240, 240], np.float32)
        rows = np.nonzero(ink.any(axis=1))[0]
        if len(rows) > 4:
            top = crop[rows[0]:rows[0] + max(1, len(rows) // 4)][ink[rows[0]:rows[0] + max(1, len(rows) // 4)]]
            bot = crop[rows[-1] - max(1, len(rows) // 4):rows[-1] + 1][ink[rows[-1] - max(1, len(rows) // 4):rows[-1] + 1]]
            grad = (np.median(top, axis=0) if len(top) else color, np.median(bot, axis=0) if len(bot) else color)
        else:
            grad = (color, color)
        decimals = len(m.group().split('.')[1]) if '.' in m.group() else 0
        return {'value': float(m.group()), 'decimals': decimals, 'prefix': text[:m.start()], 'suffix': text[m.end():],
                'color': tuple(int(c) for c in color), 'grad': [list(map(float, g)) for g in grad]}

    def _count_image(self, L, value):
        from PIL import ImageDraw, ImageFont
        x0, y0, x1, y1 = L['box']
        w, h = x1 - x0, y1 - y0
        s = f"{L['prefix']}{value:.{L['decimals']}f}{L['suffix']}"
        cjk = any(ord(c) > 127 for c in s)
        font = _font(['msyhbd.ttc', 'msyh.ttc', 'NotoSansCJK-Bold.ttc'] if cjk else ['bahnschrift.ttf', 'arialbd.ttf', 'DejaVuSans-Bold.ttf'], int(h * 0.95))
        if not cjk:
            try:
                font.set_variation_by_name('Bold')
            except Exception:
                pass
        img = Image.new('L', (w * 2, h * 2), 0)
        ImageDraw.Draw(img).text((0, h * 0.1), s, fill=255, font=font)
        box = img.getbbox()
        if not box:
            return None
        glyph = img.crop(box)
        scale = min(w / glyph.width, h * 0.92 / glyph.height)
        glyph = glyph.resize((max(1, int(glyph.width * scale)), max(1, int(glyph.height * scale))), Image.LANCZOS)
        a = np.zeros((h, w), np.float32)
        oy = (h - glyph.height) // 2
        a[oy:oy + glyph.height, 0:glyph.width] = np.array(glyph, np.float32) / 255
        top, bot = np.array(L['grad'][0], np.float32), np.array(L['grad'][1], np.float32)
        v = np.zeros((h, 1, 1), np.float32)
        v[oy:oy + glyph.height, 0, 0] = np.linspace(0, 1, glyph.height)
        rgb = np.broadcast_to(top + (bot - top) * v, (h, w, 3)).astype(np.float32)
        return a[..., None], rgb

    def _nearest(self, box):
        cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        best, dist = None, 1e9
        for eid, r in self.rows.items():
            e = self.elements.get(eid)
            if not e:
                continue
            ex = min(max(cx, e['box'][0]), e['box'][2])
            ey = min(max(cy, e['box'][1]), e['box'][3])
            d = math.hypot(cx - ex, cy - ey)
            if d < dist:
                best, dist = eid, d
        return best

    def _add(self, e, kind, region, row=None, source=None):
        row = row or self.rows[e['id']]
        ys, xs = np.nonzero(region > 3)
        if not len(xs):
            return
        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1
        a = cv2.GaussianBlur(region[y0:y1, x0:x1], (3, 3), 0).astype(np.float32)[..., None] / 255
        text = (self.elements.get(e['id'], {}).get('text') or '').replace('\n', '')
        rgb = (self.orig_f if source is None else source)[y0:y1, x0:x1]
        if kind in ('text', 'count', 'icon'):
            blur = cv2.GaussianBlur(rgb, (0, 0), 1.0)
            rgb = np.clip(rgb + 0.45 * (rgb - blur), 0, 255)
        self.layers.append(dict(id=e['id'], kind=kind, box=(x0, y0, x1, y1), a=a,
                                rgb=rgb, at=float(row['at']),
                                enter=self.ENTER.get(kind, 0.6) if kind != 'text' else min(1.4, 0.25 + 0.07 * max(1, len(text))),
                                cue=row.get('cue'), mentioned=row.get('mentioned', False), chars=max(1, len(text))))

    # ---------- camera ----------
    def _focus_groups(self):
        """Narrated elements grouped by their beat time (after the build)."""
        pool = self.layers or getattr(self, 'targets', [])
        named = sorted((L for L in pool if L.get('beat_at') is not None and L['mentioned']),
                       key=lambda L: L['beat_at'])
        groups = []
        for L in named:
            t = max(L['beat_at'], self.build_end + 0.9)
            if t > self.settle - 1.2:
                continue
            if groups and t - groups[-1]['t'] < 3.0:
                groups[-1]['layers'].append(L)
            else:
                groups.append({'t': t, 'layers': [L]})
        return groups

    def _camera_keys(self):
        W, H = self.W, self.H
        keys = [(0.0, (W / 2, H / 2, 1.05)), (self.build_end, (W / 2, H / 2, 1.0))]
        self.focus = self._focus_groups()
        def frame_box(L):
            x0, y0, x1, y1 = L['box']
            if L['kind'] == 'person':  # frame a person by head and shoulders, not the full figure
                return x0, y0, x1, y0 + int(0.55 * (y1 - y0))
            return x0, y0, x1, y1
        for g in self.focus:
            people = [L for L in g['layers'] if L['kind'] == 'person']
            boxes = [frame_box(L) for L in (people or g['layers'])]
            x0 = min(b[0] for b in boxes); y0 = min(b[1] for b in boxes)
            x1 = max(b[2] for b in boxes); y1 = max(b[3] for b in boxes)
            pad_w, pad_h = (x1 - x0) * 0.3 + 0.08 * W, (y1 - y0) * 0.3 + 0.08 * H
            bw = max(x1 - x0 + pad_w, (y1 - y0 + pad_h) * W / H)
            zoom = max(1.0, min(1.12, W / bw))
            cx = min(max((x0 + x1) / 2, W / (2 * zoom)), W - W / (2 * zoom))
            cy = min(max((y0 + y1) / 2, H / (2 * zoom)), H - H / (2 * zoom))
            keys.append((g['t'] - 0.6, (cx, cy, zoom)))
            g['until'] = g['t'] + 2.4
        # after each focus, return to the full frame unless the next focus starts first
        for g, nxt in zip(self.focus, self.focus[1:] + [None]):
            back = g['until'] + 0.2
            if (nxt is None or nxt['t'] - 0.6 > back + 1.5) and back < self.settle - 2.0:
                keys.append((back, (W / 2, H / 2, 1.0)))
        keys.append((self.settle - 1.6, (W / 2, H / 2, 1.0)))
        return sorted(keys, key=lambda k: k[0])

    def camera_at(self, t):
        keys = self.camera
        if t <= keys[0][0]:
            return keys[0][1]
        for (t0, a), (t1, b) in zip(keys, keys[1:]):
            if t < t1:
                # move over at most 1.1 s after each key, then hold (with a slow drift)
                k = smooth(smooth((t - t0) / min(2.0, max(0.4, t1 - t0))))  # slow in, slow out
                return tuple(a[i] + (b[i] - a[i]) * k for i in range(3))
        return keys[-1][1]

    # ---------- frame ----------
    def frame(self, t):
        W, H = self.W, self.H
        if t >= self.settle + 0.5:  # last 0.5 s: the storyboard itself
            return cv2.resize(self.orig, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
        canvas = self.bg.copy()
        for L in self.layers:
            p = (t - L['at']) / max(0.01, L['enter']) if L['enter'] else (1.0 if t >= L['at'] else 0.0)
            if p <= 0:
                continue
            x0, y0, x1, y1 = L['box']
            a, rgb = L['a'], L['rgb']
            k = ease_out(p)
            if L['kind'] in ('person', 'subject'):
                dy = int((1 - k) * 0.06 * (y1 - y0))
                a = a * k
                if dy:
                    a = np.vstack([np.zeros((dy, a.shape[1], 1), np.float32), a[:-dy]])
                    rgb = np.vstack([np.zeros((dy, rgb.shape[1], 3), np.float32), rgb[:-dy]])
            elif L['kind'] == 'text':
                # type-on: characters appear left to right, each with a short fade
                n, w = L['chars'], x1 - x0
                dur = max(0.25, min(1.4, 0.07 * n + 0.2))
                q = (t - L['at']) / dur
                if q < 1:
                    pos = q * (w + w / n)
                    ramp = np.clip((pos - np.arange(w)) / max(1.0, w / n), 0, 1)[None, :, None]
                    a = a * ramp
            elif L['kind'] in ('bar', 'icons'):
                w = x1 - x0
                kk = ease_out(p) if L['kind'] == 'bar' else smooth(p)
                edge = kk * w
                a = a * np.clip((edge - np.arange(w)) / max(2.0, 0.02 * w), 0, 1)[None, :, None]
            elif L['kind'] == 'line':
                w = x1 - x0
                edge = smooth(p) * w * 1.04
                a = a * np.clip((edge - np.arange(w)) / max(2.0, 0.03 * w), 0, 1)[None, :, None]
            elif L['kind'] == 'radial':
                a = a * np.clip((smooth(p) * 1.02 - L['angle']) / 0.02, 0, 1)
            elif L['kind'] == 'count':
                if p < 1:
                    img = self._count_image(L, L['value'] * ease_out(p))
                    if img is None:
                        continue
                    a, rgb = img
                    a = a * min(1.0, p * 4)
                else:
                    q = min(1.0, (t - L['at'] - L['enter']) / 0.3)
                    img = self._count_image(L, L['value'])
                    if img is not None and q < 1:
                        ca, crgb = img
                        canvas[y0:y1, x0:x1] = canvas[y0:y1, x0:x1] * (1 - ca * (1 - q)) + crgb * ca * (1 - q)
                    a = a * q
            elif L['kind'] == 'deco':
                w = x1 - x0
                edge = k * w * 1.1
                a = a * np.clip((edge - np.arange(w)) / max(1.0, 0.08 * w), 0, 1)[None, :, None]
            else:
                a = a * k
            # focus: while a narrated group is in focus, everything else rests slightly dimmer
            g = next((g for g in self.focus if g['t'] - 0.3 <= t < g['until']), None)
            anchor = next((M for M in self.layers if M['id'] == L.get('anchor')), None) if L['kind'] == 'deco' else L
            if g is not None and anchor is not None:  # a plate dims together with the text it carries
                L_focus = anchor
                w = smooth((t - g['t'] + 0.3) / 0.4) * (1 - smooth((t - g['until'] + 0.4) / 0.4))
                if L_focus in g['layers']:
                    rgb = rgb * (1 + 0.08 * w)
                else:
                    rgb = rgb * (1 - 0.3 * w)
            canvas[y0:y1, x0:x1] = canvas[y0:y1, x0:x1] * (1 - a) + rgb * a
            if g is not None and L in g['layers'] and L['kind'] in ('text', 'icon'):
                q = (t - g['t']) / 0.9
                if 0 < q < 1:
                    w2 = x1 - x0
                    centre = -0.2 * w2 + q * 1.4 * w2
                    band = np.exp(-((np.arange(w2) - centre) / (0.07 * w2)) ** 2)[None, :, None]
                    canvas[y0:y1, x0:x1] += L['a'] * band * 55 * math.sin(math.pi * q)
        canvas = np.clip(canvas, 0, 255)
        # settle: blend into the exact original while the camera returns
        if t > self.settle:
            m = smooth((t - self.settle) / 0.5)
            canvas = canvas * (1 - m) + self.orig_f * m
        # Camera style is the user's choice: still (default, best for flat posters), push (one slow steady
        # push-in, no jumps or sway) or follow (look at what the narration talks about, with a gentle push).
        style = getattr(self, 'camera_style', 'still')
        live = 1 - smooth((t - self.settle + 0.6) / 0.6)
        if style == 'follow':
            cx, cy, zoom = self.camera_at(t)
            push = 0.045 * smooth((t - self.build_end) / max(0.5, self.settle - 0.6 - self.build_end)) * live
            zoom *= 1 + push + 0.008 * (0.5 + 0.5 * math.sin(t * 0.7)) * live
        elif style == 'push':
            cx, cy, zoom = W / 2, H / 2, 1 + 0.035 * smooth(t / max(0.5, self.settle)) * live
        else:
            cx, cy, zoom = W / 2, H / 2, 1.0
        M = np.array([[zoom * OUT_W / W, 0, OUT_W / 2 - cx * zoom * OUT_W / W],
                      [0, zoom * OUT_H / H, OUT_H / 2 - cy * zoom * OUT_H / H]], np.float32)
        img = np.clip(canvas, 0, 255).astype(np.uint8)
        if abs(zoom - 1.0) < 1e-3 and abs(cx - W / 2) < 0.5 and abs(cy - H / 2) < 0.5:
            out = cv2.resize(img, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)  # best plain downscale
        else:
            # supersample, then area-downscale: sharper than one bilinear warp, no Lanczos ringing on text
            M2 = M * 2
            big = cv2.warpAffine(img, M2, (OUT_W * 2, OUT_H * 2), flags=cv2.INTER_CUBIC)
            out = cv2.resize(big, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
        return self._particles(out, t)

    def _particles(self, img, t):
        fade = 1 - smooth((t - self.settle) / 0.5)
        if fade <= 0:
            return img
        out = img.astype(np.float32)
        for px, py, speed, size, phase in self.particles:
            x = int(px * OUT_W)
            y = int((py * OUT_H - t * (12 + 28 * speed)) % OUT_H)
            r = 1 + int(size * 3)
            glow = (0.35 + 0.65 * (0.5 + 0.5 * math.sin(t * 2 + phase * 6.28))) * 70 * fade
            y0, y1, x0, x1 = max(0, y - 2 * r), min(OUT_H, y + 2 * r + 1), max(0, x - 2 * r), min(OUT_W, x + 2 * r + 1)
            yy, xx = np.ogrid[y0:y1, x0:x1]
            spot = np.exp(-((yy - y) ** 2 + (xx - x) ** 2) / (r * r))[..., None]
            out[y0:y1, x0:x1] += spot * glow * np.array([0.75, 0.88, 1.0])
        return np.clip(out, 0, 255).astype(np.uint8)


def render(case: Path, plan_path: Path | None = None, labels: Path | None = None, tag: str = 'vibe', progress=None):
    """progress(fraction) is called while frames are encoded; returning True stops the render."""
    global OUT_W, OUT_H
    work = case / 'work'
    plan = json.loads((plan_path or work / 'plan_default.json').read_text(encoding='utf-8'))
    shot_info = json.loads((case / 'shot.json').read_text(encoding='utf-8'))
    with Image.open(case / shot_info['source']) as im:  # portrait sources render portrait
        OUT_W, OUT_H = (1080, 1920) if im.height > im.width else (1920, 1080)
    started = time.monotonic()
    stage = Stage(case, plan, labels)
    prep = time.monotonic() - started
    frames = int(round(stage.duration * FPS))
    silent = work / f'{tag}_silent.mp4'
    proc = subprocess.Popen([_ffmpeg(), '-v', 'error', '-y', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                             '-s', f'{OUT_W}x{OUT_H}', '-r', str(FPS), '-i', '-', '-c:v', 'libx264',
                             '-preset', 'medium', '-crf', '14', '-tune', 'animation', '-pix_fmt', 'yuv420p', str(silent)],
                            stdin=subprocess.PIPE, creationflags=_NO_WINDOW)
    stills = {}
    marks = sorted({0, int(0.6 * FPS), int(stage.build_end * FPS), *[min(frames - 1, int((g['t'] + 0.6) * FPS)) for g in stage.focus],
                    int(stage.settle * FPS) - 20, frames - 1})
    for i in range(frames):
        img = stage.frame(i / FPS)
        if i in marks:
            stills[i] = img
        proc.stdin.write(img.tobytes())
        if progress is not None and i % 15 == 0 and progress(i / max(1, frames)):
            proc.stdin.close()
            proc.kill()
            proc.wait()
            raise InterruptedError('stopped')
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError('ffmpeg failed')
    final = cv2.resize(stage.orig, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA)
    tiles = [Image.fromarray(stills[k]).resize((480, 270)) for k in sorted(stills)]
    strip = Image.new('RGB', (480 * len(tiles), 270))
    for k, tile in enumerate(tiles):
        strip.paste(tile, (480 * k, 0))
    strip.save(work / f'{tag}_strip.jpg', quality=86)
    subprocess.run([_ffmpeg(), '-v', 'error', '-y', '-i', str(silent), '-ss', str(stage.shot['audio_start']),
                    '-t', str(stage.duration), '-i', stage.shot['audio'], '-map', '0:v', '-map', '1:a',
                    '-c:v', 'copy', '-c:a', 'aac', '-b:a', '192k', '-shortest', str(work / f'{tag}_preview.mp4')], check=True,
                   creationflags=_NO_WINDOW)
    report = dict(frames=frames, layers=len(stage.layers), width=OUT_W, height=OUT_H, fps=FPS,
                  duration=round(frames / FPS, 3), dropped=list(getattr(stage, 'dropped', [])), camera=[(round(k, 2), [round(v, 2) for v in c]) for k, c in stage.camera],
                  settle=round(stage.settle, 2), last_frame_max_diff=int(np.abs(stills[frames - 1].astype(int) - final.astype(int)).max()),
                  prepare_seconds=round(prep, 2), total_seconds=round(time.monotonic() - started, 2),
                  still_times=[round(k / FPS, 2) for k in sorted(stills)])
    (work / f'{tag}_report.json').write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding='utf-8')
    return report


