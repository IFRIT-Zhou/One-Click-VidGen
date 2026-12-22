"""Durable cluster H3 clip client; no direct GPU or ComfyUI access."""
from __future__ import annotations
import copy
import hashlib
import json
import math
from pathlib import Path
import tempfile
import threading
import time
import uuid
from decimal import Decimal, ROUND_CEILING
from fastapi import HTTPException
from .cloud_client import cloud_client_for, CloudApiError
from . import agent_h3_protocol as tela
from . import video_studio as studio
from .h3_limits import fits_dimensions, validate_dimensions


def is_cloud_shot(record, shot):
    saved_backend = (shot.get('video_request') or {}).get('backend')
    options_backend = (shot.get('video_generation_options') or {}).get('backend')
    if not shot.get('video_request') and not shot.get('video_task_id') and shot.get('video_execution_started') is False:
        # A deliberate backend switch can retain the old backend in its history.
        backend = options_backend or shot.get('video_backend') or record.get('active_video_backend')
    else:
        backend = saved_backend or shot.get('video_backend') or options_backend or record.get('active_video_backend')
    return backend == 'cloud_h3'


def not_submitted(shot):
    """Only positively known pre-submit states are safe to offer as generation."""
    if shot.get('video_terminal'):
        # A new attempt can fail before replacing the previous terminal request.
        return True
    if shot.get('video_task_id') or shot.get('video_execution_started') is True:
        return False
    saved = shot.get('video_request') or {}
    if saved:
        # Missing flags on older frozen requests are ambiguous, not proof of no POST.
        return saved.get('backend') == 'cloud_h3' and shot.get('video_execution_started') is False
    if shot.get('video_execution_started') is False and not (shot.get('video_state_file') or shot.get('video')):
        # Invalidating a completed attempt clears the request but keeps its attempt
        # counter/history, explicitly resetting execution before preparing a new one.
        return True
    return not (shot.get('video_state_file') or shot.get('video_attempt') or shot.get('video'))


def interrupted_values(shot, *, preparation_message='集群 H3 请求准备已中断，尚未提交视频任务；可重试本镜'):
    if not_submitted(shot):
        terminal = bool(shot.get('video_terminal'))
        saved = shot.get('video_request') or {}
        return dict(video_status='failed' if terminal else 'pending', video_terminal=terminal,
                    video_not_submitted=True,
                    video_resume_available=bool(saved.get('client_job_id')) and not terminal,
                    video_progress_message=preparation_message, video_finished_at=time.time())
    return dict(video_status='unknown', video_terminal=False, video_not_submitted=False,
                video_resume_available=True,
                video_progress_message='本地查询或下载已中断，尚未确认结果；请继续查询原任务')


def recover_unsubmitted(record):
    """Repair legacy pre-submit errors without contacting a provider or changing assets."""
    changed = False
    for index, shot in enumerate(record.get('shots', []), 1):
        if (shot.get('kind') != 'video' or shot.get('video_status') != 'unknown' or
                shot.get('video_terminal') or not is_cloud_shot(record, shot) or not not_submitted(shot)):
            continue
        shot.update(interrupted_values(shot))
        message = f'第 {index:02d} 镜（{shot["id"]}）：请求尚未提交，已恢复为可重试；原始错误保留。'
        record.setdefault('logs', []).append(message)
        changed = True
    if changed:
        record['revision'] += 1
    return changed


def accept_quote(saved, quote, spec):
    try:
        amount = Decimal(str(quote.get('credits_total', quote.get('credits', '-1'))))
        duration = Decimal(str(spec['duration_seconds']))
        legacy_free = amount == 0 and quote.get('test_mode') is True
        if not legacy_free:
            pricing = quote['pricing']
            first, extra = Decimal(str(pricing['first_10_seconds_rate'])), Decimal(str(pricing['additional_seconds_rate']))
            threshold = Decimal(str(pricing['threshold_seconds']))
            if (not all(v.is_finite() and v > 0 for v in (amount, first, extra, threshold))
                    or not pricing.get('version') or pricing.get('currency') != 'CNY'
                    or pricing.get('duration_basis') != 'requested' or pricing.get('rounding') != 'ceil_cent'):
                raise ValueError()
            expected = (min(duration, threshold)*first + max(duration-threshold, Decimal(0))*extra).quantize(Decimal('.01'), rounding=ROUND_CEILING)
            if amount != expected:
                raise ValueError()
        saved['credits'] = str(amount)
        saved['pricing'] = quote.get('pricing')
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ValueError('集群 H3 报价不符合服务端费率，本次未提交，请刷新价格') from None
    normalized=quote.get('normalized_spec',quote.get('spec',spec))
    fields = ('prompt', 'reference_image_asset_id', 'reference_audio_asset_id', 'width', 'height', 'duration_seconds', 'seed')
    if (_tela_route(normalized) or 'reference_audio_lipsync' in normalized
            or any(normalized.get(key) != spec.get(key) for key in fields)):
        raise ValueError('云端报价更改了生成参数，本次未提交，请刷新配置')
    saved.update(spec=spec,quote_id=quote['quote_id'],normalized_spec=normalized)


def create_or_renew(client, saved, persist):
    """Renew only a definitively expired quote after an authoritative identity miss."""
    try:
        return client.create_video_job(saved['quote_id'],saved['client_job_id'])
    except CloudApiError as exc:
        expired=exc.status_code in {409,410} and (exc.code=='QUOTE_EXPIRED' or str(exc).strip()=='Quote expired; request a new quote')
        if not expired:
            raise
        try:
            return client.video_job(saved['client_job_id'],by_client=True)
        except CloudApiError as lookup:
            if lookup.status_code!=404:
                raise
        # Same assets, seed, dimensions and client identity; a fresh quote never
        # authorizes a second job because the server also locks that identity.
        spec=saved['spec']
        quote=client.video_quote(spec)
        if Decimal(str(quote.get('credits_total', quote.get('credits', '-1')))) != Decimal(str(saved.get('credits', '0'))):
            raise ValueError('原报价已过期且费用发生变化，请确认新价格后重新生成；本次未提交')
        accept_quote(saved,quote,spec)
        persist(saved)
        return client.create_video_job(saved['quote_id'],saved['client_job_id'])


def workflow(capabilities):
    # Do not let a partial/disabled new declaration silently select h3-fast.
    if _tela_route(capabilities):
        caps = tela.capabilities(capabilities)
        if not caps['pricing']:
            raise ValueError('集群 Tela 未公布可核对的费率，请刷新后再生成。')
        return dict(caps, workflow_id='h3-fast', audio_supported=capabilities.get('audio_supported') is True,
                    default_resolutions=capabilities.get('default_resolutions'))
    candidates = capabilities.get('workflows') or [{**capabilities, 'workflow_id': 'h3-fast', 'available': capabilities.get('enabled', False)}]
    result = next((row for row in candidates if (row.get('workflow_id') or row.get('id')) == 'h3-fast'), None)
    if not result or result.get('available', capabilities.get('available', False)) is not True:
        raise ValueError('集群 H3 暂不可用，请稍后刷新')
    return {'audio_supported': capabilities.get('audio_supported', False), **result}


def _tela_route(row):
    return ('protocol' in row or row.get('engine') == 'tela' or row.get('recipe') == '4+2'
            or str(row.get('workflow_revision', '')).startswith('h3-tela42-'))


def _mode(audio, lip):
    return ('lip' if lip else 'rhythm') if audio else 'image'


def _tela_plan(saved):
    # Project video covers the requested timeline; the voice can be shorter.
    # Unlike standalone lip clips, final audio comes from the project master.
    lip = saved.get('reference_audio_lipsync')
    mode = _mode(saved.get('reference_audio_file'), lip)
    if (type(lip) is not bool or (lip and mode == 'image')
            or saved.get('prompt_format') != 'h3_ref2va'
            or any(saved.get(k) != v for k, v in tela._ROUTE.items())):
        raise ValueError('原集群 Tela 请求的协议、提示词或口型模式不完整，请核实原单。')
    seconds = saved['duration']
    rates = saved['tela_rates']
    return dict(tela._ROUTE, mode=mode, workflow_revision=saved['workflow_revision'],
                width=saved['width'], height=saved['height'], seed=saved['seed'], prompt=saved['prompt'],
                duration_seconds=seconds, fps=24, num_frames=5 + 17 * math.ceil((24 * seconds - 5) / 17),
                unit='积分', pricing=rates, pricing_version=rates['version'], max_points=None)


def _tela_assets(client, path, saved, plan):
    from . import agent_h3_media as media, video_generation as vg
    picture = vg._asset(path, saved['reference_files'][0])
    voice = vg._asset(path, saved['reference_audio_file']) if saved.get('reference_audio_file') else None
    ids = {}
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        info = media.prepare(folder, picture.read_bytes(), voice.read_bytes() if voice else None, plan['mode'])
        if info['audio_samples'] > plan['duration_seconds'] * 48000:
            raise ValueError('本镜配音长于请求时长，不会截断配音。')
        for kind in (('image', 'audio') if voice else ('image',)):
            asset = client.video_asset(folder / ('image.png' if kind == 'image' else 'audio.wav'), kind=kind)
            digest = info[kind + '_sha256']
            if asset.get('kind') != kind or asset.get('sha256', digest) != digest:
                raise ValueError('集群返回素材类型或摘要不匹配。')
            ids[kind] = asset['asset_id']
    return tela.spec_for(plan, ids['image'], ids.get('audio', ''))


def _prepare_tela_order(client, path, saved, plan):
    # Only called before the first create. Even an expired quote must never
    # lead to another create if the previous response might have been lost.
    caps = workflow(client.video_capabilities())
    if (caps.get('protocol') != plan['protocol'] or caps['workflow_revision'] != plan['workflow_revision']
            or caps['pricing'] != plan['pricing'] or plan['mode'] not in caps['modes']
            or {'width': plan['width'], 'height': plan['height']} not in caps['resolutions']
            or not caps['duration_seconds']['min'] <= plan['duration_seconds'] <= caps['duration_seconds']['max']):
        raise ValueError('集群 Tela 工作流、音频模式、尺寸或费率已变化，未改用其他引擎。')
    spec = saved.get('spec') or _tela_assets(client, path, saved, plan)
    offer = client.video_quote(spec)
    available = client.account_summary().get('credits', {}).get('available')
    offer.setdefault('available_credits', available)
    checked = tela.check_quote(offer, spec, plan)
    tela.check_balance(available, checked['points'])
    saved.update(spec=spec, quote_id=checked['quote_id'], tela_quote=checked, credits=checked['points'],
                 pricing=offer['pricing'], normalized_spec=offer.get('normalized_spec', offer.get('spec')))


def _download_tela(client, output, receipt, plan):
    from . import agent_h3_media as media
    # Keep the project master and the untrimmed validated picture separate.
    # video_export discards generated audio for all cloud reference-audio shots.
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        target = Path(temp) / 'incoming.mp4'
        client.download_to('/cloud/video/jobs/' + receipt['job_id'] + '/result', target,
                           max_bytes=media.MAX_RAW_BYTES)
        if media.validate_raw(target, plan)['sha256'] != receipt['sha256']:
            raise ValueError('集群视频下载摘要不符，请重取原单。')
        target.replace(output)


def cloud_audio_policy(record, shot):
    from .presenter_mode import audio_policy

    # H3 can receive reference audio while the prompt agent is enabled.
    return audio_policy(record.get('creation_parameters', {}), shot, False, record.get('references', []))


def dimensions_for(capabilities, options, ratio, seconds=14):
    selected = workflow(capabilities)
    raw = selected.get('dimensions') or selected.get('supported_dimensions') or selected.get('resolutions') or []
    allowed = [(int(row['width']), int(row['height'])) if isinstance(row, dict) else tuple(map(int, row)) for row in raw]
    advertised = list(allowed)
    allowed = [pair for pair in allowed if fits_dimensions(*pair, seconds)]
    portrait = ratio == '9:16'
    if ratio not in ('16:9', '9:16') and options.get('resolution') != 'custom' and selected.get('free_dimensions') is True:
        # Other ratios once the cluster accepts free sizes: the largest exact-ratio size inside the 1664×936 box.
        # Without that capability the original orientation-based selection below stays unchanged.
        from .h3_limits import fit_ratio, parse_ratio
        if parse_ratio(ratio) is None:
            raise ValueError(f'画面比例无效：{ratio}')
        dimensions = fit_ratio(ratio)
        validate_dimensions(*dimensions, seconds)
        return selected, dimensions
    if options.get('resolution') == 'custom':
        dimensions = (options.get('width'), options.get('height'))
        validate_dimensions(*dimensions, seconds)
    elif options.get('resolution'):
        candidates = [pair for pair in allowed if (pair[1] > pair[0]) == portrait and min(pair) == {'480p':480,'720p':720,'1080p':1080}.get(options['resolution'])]
        if not candidates:
            raise ValueError('集群当前不支持所选分辨率，请选择能力列表中的尺寸')
        dimensions = candidates[0]
    else:
        candidates = [pair for pair in allowed if (pair[1] > pair[0]) == portrait and pair[0] != pair[1]]
        if not candidates:
            raise ValueError('集群没有可用的对应画幅尺寸')
        defaults = selected.get('default_resolutions')
        if defaults is not None:
            default = defaults.get('portrait' if portrait else 'landscape', {})
            dimensions = (default.get('width'), default.get('height'))
            if dimensions in advertised and not fits_dimensions(*dimensions, seconds):
                # No saved selection: choose a supported default within this clip's limit.
                dimensions = max(candidates, key=lambda pair: pair[0]*pair[1])
            if dimensions not in candidates:
                raise ValueError('集群默认尺寸与能力列表不一致，请刷新配置；不会自动降低分辨率')
        else:
            # Older servers did not name a default. Preserve their supported
            # sizes, but do not silently choose the lowest-quality thumbnail.
            dimensions = max(candidates, key=lambda pair: pair[0]*pair[1])
    if dimensions not in allowed:
        raise ValueError('集群当前不支持所选尺寸，不会自动降低分辨率')
    return selected, dimensions


def validate_duration(shot, selected):
    """A new clip must cover its timeline and fit the H3 request limits."""
    if type(shot.get('generation_duration')) is not int:
        raise ValueError('视频请求时长必须是整数秒，请重新规划分镜')
    try:
        seconds = float(shot.get('generation_duration') or 0)
        timeline = float(shot.get('duration') or 0)
        limits = selected.get('duration_seconds') or selected.get('duration', {})
        minimum = max(2, float(selected.get('min_duration_seconds', limits.get('min', 2))))
        maximum = min(14, float(selected.get('max_duration_seconds', limits.get('max', 14))))
    except (TypeError, ValueError, OverflowError):
        raise ValueError('镜头时长无效，请重新规划分镜') from None
    if not all(math.isfinite(value) for value in (seconds, timeline, minimum, maximum)):
        raise ValueError('镜头时长无效，请重新规划分镜')
    if not 0 < timeline <= seconds or not minimum <= seconds <= maximum:
        raise ValueError(f"镜头 {shot.get('id', '?')}：画面 {timeline:g} 秒，请求 {seconds:g} 秒，"
                         f'当前允许 {minimum:g}–{maximum:g} 秒；请拆分分镜（可用“自动拆分”）或调整字幕边界，不会自动裁短')


def handles(identity, data, user_id):
    with studio.LOCK:
        record = studio.read(studio.directory(user_id, identity))
        if any(s.get('vibe_reserved') and s['id'] in data.shot_ids for s in record['shots']):
            raise HTTPException(409, '所选镜头已预留 Vibe，请采用本机动效，或先取消预留再调用视频模型')
        if any(studio.has_vibe_output(s) and s['id'] in data.shot_ids and
               (data.regenerate_completed or s.get('video_status') != 'completed') for s in record['shots']):
            raise HTTPException(409, '所选镜头已采用本机 Vibe 动效；如需切换到视频模型，请先撤回采用')
        chosen = [s for s in record['shots'] if s['kind'] == 'video' and not studio.has_vibe_output(s) and (not data.shot_ids or s['id'] in data.shot_ids)]
        return any(((data.options or data.shot_options.get(s['id'])).backend if (data.options or data.shot_options.get(s['id'])) else
                   (s.get('video_generation_options') or {}).get('backend') or (s.get('video_request') or {}).get('backend') or
                   record.get('creation_parameters', {}).get('video_generation_backend')) == 'cloud_h3' for s in chosen)


def generate_cloud(identity, data, user_id, *, replace_api=False):
    from . import video_generation as vg, h3_terms
    client = cloud_client_for(user_id)
    owner = None
    capability_error = None
    try:
        capabilities = client.video_capabilities()
    except CloudApiError as exc:
        # A maintenance outage of new-order admission must not disable
        # existing order lookup, cancellation or retrieval.
        capabilities, capability_error = {}, exc
    with studio.LOCK:
        path = studio.directory(user_id, identity)
        record = studio.read(path)
        studio.editable(record, data.revision, allow_image_edits=True)
        if record['status'] not in vg.VIDEO_GENERATION_ENTRY_STAGES or str(path) in studio.ACTIVE:
            raise HTTPException(409, '请先完成当前阶段并确认核心分镜图')
        catalog = {s['id']: s for s in record['shots']}
        if len(set(data.shot_ids)) != len(data.shot_ids) or any(k not in catalog or catalog[k]['kind'] != 'video' for k in data.shot_ids):
            raise HTTPException(400, '选择的动态镜头无效')
        if (data.options and (len(data.shot_ids) != 1 or data.shot_options)) or set(data.shot_options)-set(data.shot_ids):
            raise HTTPException(400, '镜头配置与本次选择不一致')
        if data.regenerate_completed and not data.shot_ids:
            raise HTTPException(400, '重新生成必须明确选择镜头')
        shots = [s for s in record['shots'] if s['kind']=='video' and not studio.has_vibe_output(s) and (not data.shot_ids or s['id'] in data.shot_ids) and (data.regenerate_completed or s.get('video_status')!='completed')]
        if not shots:
            raise HTTPException(409, '没有需要生成的镜头')
        if replace_api:
            if len(shots) != 1 or not vg.unresolved_api(shots[0]) or studio.uses_vibe(shots[0]):
                raise HTTPException(409, '原视频状态已变化，请刷新本镜后重新确认')
            studio.shot_editable(record, data.revision, shots[0]['id'], next_options_only=True)
        resolved = {}
        needs_generation = False
        try:
            for shot in shots:
                options = vg._resolve_generation_options(record, shot, user_id, data.options or data.shot_options.get(shot['id']))
                if options['backend'] != 'cloud_h3':
                    raise ValueError('本次请单独选择集群 H3 镜头，或将全部动态镜头统一设置为集群 H3')
                if not replace_api and shot.get('video_request') and not shot.get('video_terminal') and shot.get('video_status') != 'completed':
                    if shot['video_request'].get('backend') != 'cloud_h3' or data.regenerate_completed:
                        raise ValueError('原任务尚未确认结束，请先继续查询，不能重复生成')
                vg._inputs(path, record, shot)
                if not str(shot.get('video_prompt') or '').strip():
                    raise ValueError('视频提示词不能为空')
                if studio.image_edit_key(record['id'], shot['id']) in studio.IMAGE_EDITS or (shot.get('image_task') or {}).get('status')=='running':
                    raise ValueError('请等待图片编辑完成')
                previous=shot.get('video_request') or {}
                if not replace_api and previous and not shot.get('video_terminal') and shot.get('video_status')!='completed':
                    frozen_dimensions=(previous.get('width'),previous.get('height'))
                    if options.get('resolution')=='custom' and (options.get('width'),options.get('height'))!=frozen_dimensions:
                        raise ValueError('原任务尚未结束，不能更换尺寸，请先查询原任务')
                    resolved[shot['id']] = (options, {'workflow_revision':previous.get('workflow_revision'),
                                                       'model':previous.get('model'),
                                                       'lookup_only':capability_error is not None}, frozen_dimensions)
                    continue
                needs_generation = True
                if capability_error is not None:
                    raise HTTPException(capability_error.status_code or 503, str(capability_error))
                validate_duration(shot, workflow(capabilities))
                selected, dimensions = dimensions_for(capabilities, options, record['settings'].get('ratio','16:9'), shot['generation_duration'])
                reference_audio, lipsync = cloud_audio_policy(record, shot)
                if _tela_route(selected):
                    if _mode(reference_audio, lipsync) not in selected['modes']:
                        raise ValueError('当前集群 Tela 不支持所选镜头模式，请刷新集群能力；不会改成其他模式。')
                    if owner is None:
                        from .agent_cloud_h3 import _account
                        _, owner = _account(user_id)
                    selected['owner_hash'] = owner['owner_hash']
                if reference_audio:
                    if selected.get('audio_supported') is not True:
                        raise ValueError('当前集群 H3 暂未开启参考音频，请联系管理员')
                    if not vg._asset(path, record.get('audio') or 'assets/audio.wav').is_file():
                        raise ValueError('项目缺少已确认配音，请先完成配音或上传已有配音')
                resolved[shot['id']] = (options, selected, dimensions)
        except ValueError as exc:
            raise HTTPException(409,str(exc)) from exc
        if needs_generation:
            h3_terms.require(user_id)
        for shot in shots:
            if replace_api:
                old_execution = shot.get('video_execution_started')
                studio._invalidate_shot_video(record, shot, '用户要求重新生成：单独改用集群 H3，原 API 记录保留，不取消也不重发')
                shot['video_history'][-1].update(video_backend='api', video_execution_started=old_execution)
            elif data.regenerate_completed or (shot.get('video_terminal') and (shot.get('video_request') or {}).get('backend') != 'cloud_h3'):
                studio._invalidate_shot_video(record,shot,'用户明确重新生成集群 H3 片段')
            shot['video_generation_options']=resolved[shot['id']][0]
            shot['video_queued']=True
            shot.pop('video_queue_cancelled',None)
        record.pop('cloud_login_required',None)
        record.update(status='video_generating', active_video_backend='cloud_h3', error='', revision=record['revision']+1)
        studio.save(path,record)
        event=threading.Event()
        studio.ACTIVE.add(str(path));studio.CANCEL_EVENTS[str(path)]=event
        threading.Thread(target=_worker,args=(path,user_id,[s['id'] for s in shots],resolved,event),daemon=True,name='ocv-cloud-h3').start()
        return record


def _worker(path,user_id,identities,resolved,event):
    from . import video_generation as vg
    current_id=None
    stage='集群连接'
    def update(identity, **values):
        with studio.LOCK:
            record=studio.read(path);shot=studio._find_shot(record,identity)
            shot.update(values);record['revision']+=1;studio.save(path,record)
    try:
        shared=cloud_client_for(user_id)
        for identity in identities:
            if event.is_set(): break
            current_id=identity
            stage='请求准备'
            options,selected,dimensions=resolved[identity]
            with studio.LOCK:
                record=studio.read(path);live=studio._find_shot(record,identity)
                if live.get('video_queue_cancelled'):continue
                update(identity,video_queued=False,video_status='running',video_started_at=time.time(),video_finished_at=None,video_error='',video_progress_message='正在准备集群 H3 请求')
                record=studio.read(path);shot=copy.deepcopy(studio._find_shot(record,identity))
            saved=shot.get('video_request') or {}
            fresh = not saved or shot.get('video_terminal')
            route = selected if fresh else saved
            is_tela = _tela_route(route) or 'reference_audio_lipsync' in (route.get('spec') or {})
            client = shared
            if is_tela:
                from .agent_cloud_h3 import _account
                client, _ = _account(user_id, route['owner_hash'])
            if fresh:
                prompt=vg.enforce_no_auto_subtitles(shot['video_prompt']) if options['h3_prompt_agent'] else shot['video_prompt']
                reference_audio, lipsync = cloud_audio_policy(record, shot)
                mode = _mode(reference_audio, lipsync)
                if is_tela and (mode not in selected['modes'] or not options['h3_prompt_agent']):
                    raise ValueError('集群 Tela 需要已支持的模式和转换完成的 H3 提示词。')
                if reference_audio:
                    if selected.get('audio_supported') is not True:
                        raise ValueError('当前集群 H3 暂未开启参考音频，请联系管理员')
                    from .presenter_mode import spoken_text
                    prompt = vg._prompt_with_reference_audio(prompt, lipsync=lipsync)
                    if lipsync and spoken_text(shot).strip():
                        prompt += '\n【仅用于发音，不可上屏的台词】\n' + spoken_text(shot)
                if options['h3_prompt_agent']:
                    stage='H3 提示词转换（语言模型）'
                    update(identity,video_progress_message='正在转换 H3 提示词（语言模型），尚未提交视频任务')
                    prompt,source,reused=vg._prepare_h3(path,record,shot,prompt,reference_audio,lipsync,user_id)
                    update(identity,h3_prompt=prompt,h3_prompt_source=source,h3_prompt_skill=vg.H3_SKILL_SOURCE,
                           h3_cache_version=2,video_progress_message='已复用 H3 提示词' if reused else '已缓存 H3 提示词')
                if is_tela:
                    prompt = tela._prompt(prompt, shot['generation_duration'], mode)
                    if len(vg.enforce_no_auto_subtitles(prompt)) > 12000:
                        raise ValueError('规范化后的 H3 提示词超过集群 12000 字符上限。')
                if event.is_set(): break
                stage='本地请求准备'
                with studio.LOCK:
                    record=studio.read(path);live=studio._find_shot(record,identity)
                    vg._freeze_local_request(path,record,live,'h3-fast',prompt=prompt,prompt_format='h3_ref2va' if options['h3_prompt_agent'] else 'generic',dimensions=dimensions,resolution=options['resolution'],include_reference_audio=reference_audio)
                    saved=live['video_request'];saved.update(backend='cloud_h3',seed=int(saved['seed']) % (2**32),client_job_id='ocv-h3-'+uuid.uuid4().hex,workflow_revision=selected['workflow_revision'],model=selected.get('model','minimax-h3'))
                    if is_tela:
                        saved.update(protocol=selected['protocol'], engine=selected['engine'], recipe=selected['recipe'],
                                     reference_audio_lipsync=mode == 'lip', tela_rates=selected['pricing'],
                                     owner_hash=selected['owner_hash'])
                    live.update(video_backend='cloud_h3',video_terminal=False,video_resume_available=True,video_execution_started=False,video_not_submitted=True,video_status='running')
                    request_file=vg._asset(path,live['video']).parent/'request.json'
                    request_file.write_text(json.dumps(saved,ensure_ascii=False,indent=2),encoding='utf-8')
                    studio.save(path,record);shot=copy.deepcopy(live)
            client_id=saved['client_job_id']
            plan = _tela_plan(saved) if is_tela else None
            remote=None
            stage='原任务查询'
            try:
                remote=client.video_job(shot['video_task_id']) if shot.get('video_task_id') else client.video_job(client_id,by_client=True)
            except CloudApiError as exc:
                if exc.status_code!=404: raise
                if shot.get('video_task_id'): raise ValueError('已保存的云端任务不存在，请联系管理员核实；不会重新提交') from exc
            if remote is None:
                if event.is_set(): break
                if is_tela and not not_submitted(shot):
                    raise ValueError('集群 Tela 原单暂未查到，不能确认未扣费；只允许继续查询，不会重投。')
                if selected.get('lookup_only'):
                    raise ValueError('暂时无法核实集群接单能力，仅查询原单，未发起生成。')
                from . import h3_terms
                stage='MiniMax H3 使用条件确认'
                h3_terms.require(user_id)
                # Recovery can query old tasks; an absent task must obey today's limits
                # before any new upload, quote or creation, even with a saved quote ID.
                try:
                    validate_dimensions(saved.get('width'), saved.get('height'), saved.get('duration'))
                except ValueError as exc:
                    update(identity, video_status='failed', video_terminal=True, video_resume_available=False,
                           video_error=str(exc), video_progress_message='原任务不存在，保存的参数超出当前限制，请修改后重新生成')
                    continue
                if is_tela:
                    stage='集群 Tela 素材与报价核对'
                    _prepare_tela_order(client, path, saved, plan)
                    update(identity,video_request=saved)
                elif not saved.get('quote_id'):
                    stage='参考图上传'
                    asset=client.video_asset(vg._asset(path,saved['reference_files'][0]))
                    spec=dict(prompt=saved['prompt'],reference_image_asset_id=asset['asset_id'],width=saved['width'],height=saved['height'],duration_seconds=saved['duration'],seed=saved['seed'])
                    if saved.get('reference_audio_file'):
                        stage='本镜参考配音上传'
                        audio = client.video_asset(vg._asset(path, saved['reference_audio_file']), kind='audio')
                        spec['reference_audio_asset_id'] = audio['asset_id']
                    stage='集群报价核对'
                    quote=client.video_quote(spec)
                    accept_quote(saved,quote,spec)
                    update(identity,video_request=saved)
                if event.is_set(): break
                stage='集群任务提交'
                if is_tela:
                    client, _ = _account(user_id, saved['owner_hash'])
                update(identity,video_execution_started=True,video_not_submitted=False)
                if is_tela:
                    try:
                        remote=client.create_video_job(saved['quote_id'],client_id)
                    except CloudApiError as exc:
                        details = exc.details if isinstance(exc.details, dict) else {}
                        if (exc.status_code in {400,402,422,429} and details.get('job_created') is False
                                and details.get('charged') is False and exc.code in {
                                    'QUEUE_FULL', 'CONCURRENCY_FULL', 'INSUFFICIENT_CREDITS', 'QUOTE_EXPIRED'}):
                            update(identity,video_terminal=True, video_execution_started=False, video_resume_available=False)
                        raise
                else:
                    remote=create_or_renew(client,saved,lambda value:update(identity,video_request=value))
            else:
                # Even a malformed response is evidence of an existing task.
                update(identity,video_execution_started=True,video_not_submitted=False)
            remote_id=shot.get('video_task_id')
            if not is_tela:
                remote_id=str(remote.get('id') or remote.get('job_id') or '')
                if not remote_id: raise ValueError('云端返回缺少任务编号，已保留幂等键')
                update(identity,video_task_id=remote_id)
            deadline=time.monotonic()+max(7200,client.config.max_wait_seconds)
            cancel_sent=False
            while True:
                stage='集群任务查询'
                if is_tela:
                    receipt = tela.check_job(remote, client_id, saved['spec'], job_id=remote_id,
                                             plan=plan, quote=saved['tela_quote'])
                    remote_id=receipt['job_id']
                    saved['tela_receipt'] = receipt
                    update(identity, video_task_id=remote_id, video_request=saved)
                state=remote.get('status')
                update(identity,video_progress_message=str(remote.get('message') or remote.get('stage') or state),video_resume_available=True)
                if state in {'succeeded','completed'}:
                    stage='视频结果下载与校验'
                    output=vg._asset(path,shot['video'])
                    message = '集群视频已完成并下载'
                    if is_tela:
                        _download_tela(client, output, receipt, plan)
                        if receipt['settlement']['status'] == 'unknown':
                            message += '，积分结算待核实'
                    else:
                        client.download_to('/cloud/video/jobs/'+remote_id+'/result',output,max_bytes=1024*1024*1024)
                        from .pipeline import probe_media_duration
                        try:
                            duration=probe_media_duration(output)
                            if not math.isfinite(duration) or duration <= 0:
                                raise ValueError('集群返回的视频无法解码，请继续查询或联系管理员')
                            expected=(remote.get('result') or {}).get('sha256')
                            if expected and hashlib.sha256(output.read_bytes()).hexdigest()!=expected:
                                raise ValueError('视频下载校验失败，请继续查询并重新下载原结果')
                        except Exception:
                            output.unlink(missing_ok=True)
                            raise
                    update(identity,video_status='completed',video_terminal=False,video_resume_available=False,video_version=vg._video_version(output),video_design_changed=False,video_finished_at=time.time(),video_progress_message=message)
                    break
                if state in {'failed','cancelled','expired'}:
                    error=remote.get('error')
                    if isinstance(error,dict):
                        error='：'.join(str(value) for value in (error.get('code'),error.get('message')) if value)
                    update(identity,video_status='stopped' if state=='cancelled' else 'failed',video_terminal=True,video_resume_available=False,video_error=str(error or remote.get('message') or state),video_finished_at=time.time())
                    break
                if event.is_set() and not cancel_sent:
                    remote=client.cancel_video_job(remote_id);cancel_sent=True;continue
                if time.monotonic()>deadline: raise TimeoutError('云端仍未完成，已保留任务编号，请继续查询')
                time.sleep(max(1,min(10,float(remote.get('poll_after_seconds') or 2))))
                remote=client.video_job(remote_id)
            if event.is_set() or state in {'failed','cancelled','expired'}: break
    except Exception as exc:
        with studio.LOCK:
            record=studio.read(path)
            message=f'{stage}失败：{exc}'[:1800]
            if current_id:
                shot=studio._find_shot(record,current_id)
                index=next(i for i,s in enumerate(record['shots'],1) if s['id']==current_id)
                message=f'第 {index:02d} 镜（{current_id}）{message}'
                preparation_message=('H3 提示词转换失败，视频任务尚未提交；可直接重新开始本镜，反复失败时可检查或切换语言模型渠道'
                                     if stage=='H3 提示词转换（语言模型）' else
                                     f'{stage}失败，视频任务尚未提交；请检查错误后重试本镜')
                shot.update(interrupted_values(shot,preparation_message=preparation_message),video_error=message)
            record['error']=message
            record.setdefault('logs',[]).append(message)
            record['revision']+=1
            if isinstance(exc,CloudApiError) and exc.status_code==401: record['cloud_login_required']=True
            studio.save(path,record)
    finally:
        with studio.LOCK:
            record=studio.read(path)
            for shot in record['shots']:
                shot['video_queued']=False
                if shot.get('video_status')=='running':shot.update(interrupted_values(shot))
            record.update(status='video_review',revision=record['revision']+1)
            studio.save(path,record)
            studio.ACTIVE.discard(str(path));studio.CANCEL_EVENTS.pop(str(path),None)
