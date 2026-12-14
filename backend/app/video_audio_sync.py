"""Keep completed visuals when the final narration is edited."""
import copy
import hashlib
import math
import wave

from .final_narration import remap_visual_groups, visual_playback_range


def _signature(file, start, end):
    with wave.open(str(file), 'rb') as stream:
        rate = stream.getframerate()
        stream.setpos(min(stream.getnframes(), round(max(0, start) * rate)))
        return (stream.getnchannels(), stream.getsampwidth(), rate,
                stream.readframes(round(max(0, end-start)*rate)))


def shot_audio_digest(file, shot):
    """Use only the PCM supplied to this shot, not edits elsewhere in the film."""
    start = float(shot.get('start') or 0)
    duration = float(shot.get('duration') or 0)
    if duration > 0:
        try:
            channels, width, rate, pcm = _signature(file, start, start + duration)
            if pcm:
                digest = hashlib.sha256(f'{channels}:{width}:{rate}:'.encode())
                digest.update(pcm)
                return 'pcm:' + digest.hexdigest()
        except (wave.Error, EOFError):
            pass
    # Unsupported WAV variants: retain conservative whole-file identity.
    digest = hashlib.sha256()
    with file.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _relative_cues(rows, ids, origin):
    return [(round(rows[sid]['start']-origin,3),round(rows[sid]['end']-origin,3)) for sid in ids]


def sync_shot_timings(record, scenes, old_audio, new_audio, *, new_duration=None):
    old_scenes = record['scenes']
    old_by_id = {s['slide_id']: s for s in old_scenes}
    by_id = {s['slide_id']: s for s in scenes}
    previous = {s['id']: s for s in record['shots']}
    previous_ranges = {s['id']: visual_playback_range(record['shots'], i, record.get('final_narration', {}).get('duration'))
                       for i, s in enumerate(record['shots'])}
    shots, detached = remap_visual_groups(old_scenes, scenes, record['shots'])
    for shot in shots:
        shot.update(start=by_id[shot['slide_ids'][0]]['start'], end=by_id[shot['slide_ids'][-1]]['end'])
    for index, shot in enumerate(shots):
        original = previous.get(shot['id']) or previous.get(shot.get('narration_parent_visual_id'))
        if (original and shot['id'] not in previous and shot.get('narration_parent_visual_id') and
                (original.get('vibe_reserved') or (original.get('video_request') or {}).get('backend') == 'vibe')):
            # Inserting narration in the middle can split one visual into two
            # runs with distinct IDs. The suffix may reuse the source image, not
            # the parent clip's immutable attempt/undo receipt or paid identity.
            for key in tuple(shot):
                if key == 'video' or (key.startswith('video_') and key != 'video_generation_options'):
                    shot.pop(key)
            shot.pop('motion_plan',None)
            shot.update(kind='static',action='',video_prompt='',video_status='pending',design_needs_review=True,
                        kind_adjustment='部分字幕进入新镜头，请重新预览并采用本机 Vibe 动效',
                        vibe_reserved={'original_kind':'static','original_motion':{}})
        if original is None:
            start, end = by_id[shot['slide_ids'][0]]['start'], by_id[shot['slide_ids'][-1]]['end']
            shot.update(start=start, end=end, duration=round(end-start, 3),
                        generation_duration=max(4, math.ceil(end-start)),
                        source_subtitles=[copy.deepcopy(by_id[sid]) for sid in shot['slide_ids']],
                        audio_timing_adjustment=dict(mode='trim_or_slow', needs_review=True,
                            previous_duration=0, target_duration=end-start, text_changed=True))
            continue
        old_text = ''.join(old_by_id[sid]['text'] for sid in original['slide_ids'])
        new_text = ''.join(by_id[sid]['text'] for sid in shot['slide_ids'])
        text_changed = old_text != new_text
        start, end = by_id[shot['slide_ids'][0]]['start'], by_id[shot['slide_ids'][-1]]['end']
        duration = round(end-start, 3)
        visual_duration = visual_playback_range(shots, index, new_duration)['duration']
        previous_duration = previous_ranges[original['id']]['duration']
        timing_changed = abs(visual_duration-previous_duration) > .01
        try:
            before = _signature(old_audio, original['start'], original['end'])
            after = _signature(new_audio, start, end)
            changed = before != after
            if changed and before[:3] == after[:3] and not timing_changed:
                margin = round(before[2] * .15) * before[0] * before[1]
                interior = before[3][margin:-margin] if margin else before[3]
                if len(interior) > before[2] * before[0] * before[1] * .2:
                    changed = interior not in after[3]
        except (OSError, wave.Error, EOFError):
            changed = True
        if text_changed:
            shot['image_prompt_out_of_sync'] = True
            shot['video_prompt_out_of_sync'] = True
            if any(s.get('narration_structure') for s in scenes):
                shot['design_needs_review'] = True
                shot['design_review_confirmed'] = False
        # A Vibe animation may trigger on individual subtitle entrances even
        # when the complete narration, total duration and text are unchanged.
        # Only relative cue changes matter; shifts of the entire shot do not.
        vibe_cue_changed = ((shot.get('video_request') or {}).get('backend') == 'vibe' and
                            _relative_cues(old_by_id,original['slide_ids'],original['start']) !=
                            _relative_cues(by_id,shot['slide_ids'],start))
        if text_changed or changed or timing_changed or vibe_cue_changed:
            from .presenter_mode import presenter_requested
            if (changed or timing_changed) and presenter_requested(record.get('creation_parameters', {}), shot, record.get('references', [])):
                shot['presenter_plan_status'] = 'audio_changed'
                shot['video_prompt_out_of_sync'] = True
            pending = original.get('audio_timing_adjustment') or {}
            shot['audio_timing_adjustment'] = dict(
                mode='trim_or_slow', needs_review=True,
                previous_duration=pending.get('previous_duration', previous_duration) if pending.get('needs_review') else previous_duration,
                target_duration=visual_duration,
                text_changed=text_changed or bool(pending.get('needs_review') and pending.get('text_changed')),
            )
        shot.update(start=start, end=end, duration=duration,
                    source_subtitles=[copy.deepcopy(by_id[sid]) for sid in shot['slide_ids']],
                    generation_duration=max(4, math.ceil(duration)) if shot['kind'] == 'video' else None)
        # The H3 cache checks the actual shot inputs on use. An edit to a
        # different shot must not erase this shot's conversion receipt.
    record['shots'] = shots
    if detached:
        record.setdefault('audio_retained_shots', []).extend(detached)
    return detached
