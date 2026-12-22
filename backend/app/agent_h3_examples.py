"""Examples for capabilities, never auto-submit. No user project content."""


def examples(caps):
    size = caps['resolutions'][0]
    duration = min(caps['duration_seconds']['max'], max(4, caps['duration_seconds']['min']))
    rows = {}
    for mode in caps['modes']:
        actor = mode == 'lip'
        subject = 'An original puppet in a blue scarf' if actor else 'A folded yellow paper boat on a stream'
        action = ('The puppet gently nods while speaking, then pauses with its mouth closed.' if actor else
                  'Water softly ripples and the bow turns slightly to the left in the current.')
        prompt = (f'subject_definitions: <Picture 1> {subject}.\nsummary: {action}\n'
                  'retention_analysis: Preserve the original subject, colors and light. Keep the framing stable.\n'
                  f'detailed_description: [Shot 1] [00:00-00:{int(duration):02}] {action} The camera stays still.\n'
                  'overall_soundscape: Soft background ambience.\nnon_diegetic_music: N/A')
        form = dict(backend='cloud_h3', mode=mode, seed=42, prompt=prompt,
                    resolution=f"{size['width']}x{size['height']}", quote_only=caps['pricing'] is None)
        args = {'local_path': '已授权的参考图.png', 'form': form}
        if not actor:
            form['duration'] = duration
        if mode != 'image':
            args['audio_path'] = '已授权的终稿原声.wav' if actor else '已授权的节奏参考.wav'
        rows[mode] = dict(operation='ocv_agent_video_create', arguments=args)
    return rows
