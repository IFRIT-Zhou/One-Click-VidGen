"""Default (zero-model) motion plan: bind elements to subtitle cues and pick effects.

The plan is plain data. A model may later edit it, but only through validate().
"""
from __future__ import annotations

import json
import re
import sys
from difflib import SequenceMatcher
from pathlib import Path

EFFECTS = {
    'subject': ['spotlight', 'stay'],
    'title': ['wipe', 'rise', 'fade', 'stay'],
    'text': ['rise', 'wipe', 'fade', 'stay'],
    'number': ['pop', 'fade', 'rise', 'stay'],
    'icon': ['pop', 'fade', 'stay'],
    'bar': ['grow', 'stay'],
    'card': ['stay'],
}
DEFAULT = {'subject': 'spotlight', 'title': 'wipe', 'text': 'rise', 'number': 'pop',
           'icon': 'pop', 'bar': 'grow', 'card': 'stay'}
ENTER = {'spotlight': 0.9, 'wipe': 0.8, 'rise': 0.6, 'fade': 0.6, 'pop': 0.5, 'grow': 1.0, 'stay': 0.0}
TAIL_HOLD = 0.6  # every element is settled this long before the shot ends


def _norm(text):
    return re.sub(r'[\s\W_]+', '', text or '').lower()


def _match(a, b):
    """(shared run length, position in the cue text)."""
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0, 0
    m = SequenceMatcher(None, a, b, autojunk=False).find_longest_match()
    return m.size, m.b


def _strong(score, text):
    n = len(_norm(text))
    return score >= 4 or (score >= 2 and score >= 0.5 * n)


def _center(box):
    return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)


def default_plan(elements, cues, duration):
    by_id = {e['id']: e for e in elements}
    texts = [e for e in elements if e.get('text')]
    rows = []

    # 1) text-bearing elements: longest shared run with a cue (>=2 chars) wins
    bound = {}  # id -> (cue index, position of the mention inside the cue text)
    titles = [e for e in elements if e['type'] == 'title']
    headline = max(titles, key=lambda e: (e['box'][2] - e['box'][0]) * (e['box'][3] - e['box'][1]))['id'] if titles else None
    for e in texts:
        scores = [_match(e['text'], c['text']) for c in cues]
        best = max(range(len(cues)), key=lambda i: scores[i][0]) if cues else None
        if best is None or not _strong(scores[best][0], e['text']):
            continue
        if e['id'] == headline and best != 0 and scores[best][0] < 0.6 * len(_norm(e['text'])):
            continue  # the headline opens the shot unless the narration clearly reads it later
        bound[e['id']] = (best, scores[best][1])

    # 2) a person takes the cue of the name written closest below its face
    for e in elements:
        if e['type'] != 'subject' or not e.get('person'):
            continue
        cx = _center(e['box'])[0]
        names = [t for t in texts if t['id'] in bound and t['box'][1] > e['box'][1]
                 and e['box'][0] - 40 <= _center(t['box'])[0] <= e['box'][2] + 40]
        if names:
            name = min(names, key=lambda t: abs(_center(t['box'])[0] - cx) + 0.3 * (t['box'][1] - e['box'][3]))
            bound[e['id']] = bound[name['id']]

    # 3) bars and their numbers follow the label on the same row
    for e in elements:
        if e['type'] == 'bar' and e['id'] not in bound:
            cy = _center(e['box'])[1]
            near = [t for t in texts if t['id'] in bound and abs(_center(t['box'])[1] - cy) < 1.6 * (e['box'][3] - e['box'][1]) + 40]
            if near:
                bound[e['id']] = bound[min(near, key=lambda t: abs(_center(t['box'])[1] - cy))['id']]
    for e in elements:
        if e['type'] == 'number' and e['id'] not in bound:
            cy = _center(e['box'])[1]
            bars = [b for b in elements if b['type'] == 'bar' and b['id'] in bound
                    and abs(_center(b['box'])[1] - cy) < 3 * (b['box'][3] - b['box'][1]) + 40]
            if bars:
                bound[e['id']] = bound[min(bars, key=lambda b: abs(_center(b['box'])[1] - cy))['id']]

    # 4) everything else: titles open the shot, the rest follows reading order across cues
    order = sorted(elements, key=lambda e: (e['box'][1] // 60, e['box'][0]))
    loose = [e for e in order if e['id'] not in bound and e['type'] != 'card']
    for k, e in enumerate(loose):
        if e['type'] == 'title' or not cues:
            idx = 0
        else:
            idx = min(len(cues) - 1, (k * len(cues)) // max(1, len(loose)))
        bound[e['id']] = (idx, 10_000)

    latest = max(0.0, duration - TAIL_HOLD)
    stagger = {}
    # within one cue: the order things are mentioned, then reading order
    sequence = sorted((e for e in order if e['type'] != 'card' and e['id'] in bound),
                      key=lambda e: (bound[e['id']][0], bound[e['id']][1], order.index(e)))
    for e in sequence:
        idx = bound[e['id']][0]
        effect = DEFAULT[e['type']]
        base = cues[idx]['start'] if cues else 0.0
        pos = bound[e['id']][1]
        if cues and pos < 10_000:  # spoken mention: place it where it is read inside the cue
            cue = cues[idx]
            base += 0.85 * (cue['end'] - cue['start']) * pos / max(1, len(_norm(cue['text'])))
        if idx == 0:
            base = max(base, 0.15)
        at = base + 0.12 * stagger.get((idx, round(base, 1)), 0)
        stagger[(idx, round(base, 1))] = stagger.get((idx, round(base, 1)), 0) + 1
        at = min(at, latest - ENTER[effect])
        rows.append({'id': e['id'], 'effect': effect, 'cue': cues[idx]['cue'] if cues else None,
                     'at': round(max(0.0, at), 3), 'mentioned': pos < 10_000})
    # emphasis: glow on the largest title once it is in place
    titles = [e for e in elements if e['type'] == 'title']
    emphasis = []
    if titles:
        t = max(titles, key=lambda e: (e['box'][2] - e['box'][0]) * (e['box'][3] - e['box'][1]))
        start = next(r['at'] for r in rows if r['id'] == t['id']) + ENTER['wipe'] + 0.3
        if start + 1.0 < latest:
            emphasis.append({'id': t['id'], 'effect': 'glow', 'at': round(start, 3)})
    return {'version': 'anchored-plan-v1', 'duration': duration, 'rows': rows, 'emphasis': emphasis}


def validate(plan, elements, cues, duration):
    """Keep every legal row; replace illegal ones with the default. Never raises on content."""
    fallback = {r['id']: r for r in default_plan(elements, cues, duration)['rows']}
    by_id = {e['id']: e for e in elements}
    cue_start = {c['cue']: c['start'] for c in cues}
    notes, rows, seen = [], [], set()
    for r in plan.get('rows', []) if isinstance(plan, dict) else []:
        eid = r.get('id') if isinstance(r, dict) else None
        if eid not in by_id or eid in seen:
            notes.append(f'忽略未知或重复元素 {eid}')
            continue
        e = by_id[eid]
        effect = r.get('effect')
        if effect not in EFFECTS.get(e['type'], []):
            notes.append(f'{eid}: 效果 {effect} 不适用于 {e["type"]}，改用默认')
            effect = fallback.get(eid, {}).get('effect', 'stay')
        cue = r.get('cue')
        if cue not in cue_start:
            notes.append(f'{eid}: 字幕 {cue} 不存在，改用默认')
            cue = fallback.get(eid, {}).get('cue')
        offset = r.get('offset', 0)
        offset = offset if isinstance(offset, (int, float)) and -0.5 <= offset <= 3 else 0
        at = max(0.0, min(cue_start.get(cue, 0.0) + offset, duration - TAIL_HOLD - ENTER[effect]))
        rows.append({'id': eid, 'effect': effect, 'cue': cue, 'at': round(at, 3)})
        seen.add(eid)
    for eid, r in fallback.items():
        if eid not in seen:
            rows.append(r)
    emphasis = [x for x in (plan.get('emphasis') or []) if isinstance(x, dict) and x.get('id') in by_id
                and by_id[x['id']]['type'] in ('title', 'text', 'number') and isinstance(x.get('at'), (int, float))
                and 0 <= x['at'] <= duration - TAIL_HOLD - 1.0] if isinstance(plan, dict) else []
    return {'version': 'anchored-plan-v1', 'duration': duration, 'rows': rows,
            'emphasis': [{'id': x['id'], 'effect': 'glow', 'at': round(float(x['at']), 3)} for x in emphasis[:2]],
            'notes': notes}


