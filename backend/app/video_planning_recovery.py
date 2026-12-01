"""Preserve completed planning phases after a local storyboard edit."""
import copy


def sync_planning_edits(record):
    state = record.get('planning_state')
    if not isinstance(state, dict) or not state.get('shots'):
        return
    old = {s['id']: s for s in state['shots']}
    shots = record.get('shots', [])
    if set(old) != {s['id'] for s in shots} or any(
            s.get('slide_ids') != old[s['id']].get('slide_ids') for s in shots):
        return
    from .video_agents import audit_storyboard
    refs = {r['id'] for r in record.get('references', [])}
    fields = ('intent', 'action', 'image_prompt', 'video_prompt', 'motion_plan', 'semantic', 'kind')
    completed = state.setdefault('completed', {})
    for shot in shots:
        if all(shot.get(k) == old[shot['id']].get(k) for k in fields):
            continue
        try:
            audit_storyboard([copy.deepcopy(shot)], refs, parameters=record.get('creation_parameters'))
            valid = True
        except ValueError:
            valid = False
        for phase in ('core', 'motion', 'image', 'video'):
            done = set(completed.get(phase, []))
            done.discard(shot['id'])
            if valid and (phase in ('core', 'image') or shot.get('kind') == 'video'):
                done.add(shot['id'])
            completed[phase] = sorted(done)
    state['shots'] = copy.deepcopy(shots)
    record['planning_checkpoint'] = dict(context=copy.deepcopy(state.get('context', {})),
        shots=copy.deepcopy(shots), stage=state.get('stage', '局部编辑'))
    record['planning_resume_available'] = True
    return True
