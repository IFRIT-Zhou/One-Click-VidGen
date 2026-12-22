"""Standalone cloud H3. Local-only preflight; upload, quote and one-way dispatch are separate.

The OS lease is held by one worker across its lifetime, never by a network caller
waiting to cancel. Persist the point of no return *before* the first create call.
Only a fresh, explicitly authorized worker can dispatch. Recovery has no submit path.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

from fastapi import HTTPException

from . import agent_tools as tools, h3_terms
from . import agent_h3_protocol as protocol, agent_h3_media as media
from .cloud_client import CloudApiError, CloudClient, cloud_client_for

_GATE = 'OCV_T_CLOUD_H3_ENABLED'
_DISABLED = '本机已关闭独立集群 H3 新单，仍可查询、取消或取回原单。'
_WAIT = '集群原单结果暂不明确，不能据此判断扣款。只允许继续查询原单，禁止重新投递。'
_ACCOUNT = '请切回原集群账号和服务地址；没有向其他账号发起操作。'
_LOCK = threading.RLock()
_TERMINAL = ('completed', 'failed', 'cancelled')
_FIELDS = ('mode', 'width', 'height', 'duration_seconds', 'num_frames', 'seed', 'unit',
           'pricing_version', 'max_points')


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def _file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for part in iter(lambda: stream.read(1048576), b''):
            h.update(part)
    return h.hexdigest()


def _disabled():
    return os.getenv(_GATE, '1') != '1'


def _require_enabled():
    if _disabled():
        raise ValueError(_DISABLED)


class _OneShot(CloudClient):
    def _send(self, method, path, **kwargs):
        kwargs['allow_redirects'] = False
        if method == 'POST':
            kwargs['retry_auth'] = False
        return super()._send(method, path, **kwargs)


def _account(user, expected=None):
    shared = cloud_client_for(user)
    identity = tools.cluster_identity(shared, user)
    if not identity:
        raise ValueError('请先登录 OCV 集群账号；无需个人视频 Key。')
    url = urlsplit(identity['base_url'])
    if (url.scheme != 'https' or not url.hostname or url.username is not None or
            url.query or url.fragment or url.password is not None):
        raise ValueError('请使用可信的 HTTPS 集群服务地址。')
    fingerprint = _digest([user, identity['base_url'], identity['account_id']])
    if expected is not None and expected != fingerprint:
        raise ValueError(_ACCOUNT)
    client = tools.pinned_cluster_client(shared, user, identity)
    if isinstance(client, CloudClient):
        client = _OneShot(user, config=replace(client.config, retry_count=0), session_store=client.sessions)
    return client, dict(owner_hash=fingerprint, service=identity['base_url'], account='账号 …' + fingerprint[-8:])


def _new_order(user, expected=None):
    _require_enabled()
    client, owner = _account(user, expected)
    h3_terms.require(user)
    caps = protocol.capabilities(client.video_capabilities())
    return client, owner, caps


def options(user, access):
    result = dict(available=False, modes=[], unit='积分', engine='tela', recipe='4+2',
                  scope='只上传去元数据的参考图、可选单声道音频、六段 H3 词和必要参数；不上传项目。')
    if _disabled():
        return dict(result, code='DISABLED', reason=_DISABLED)
    try:
        client, owner = _account(user)
    except (ValueError, tools.ClusterAccountChanged) as exc:
        return dict(result, code='LOGIN_OR_SERVICE_REQUIRED', reason=str(exc))
    if not access.get('accepted'):
        return dict(result, code=access.get('code'), reason=access.get('message'))
    try:
        caps = protocol.capabilities(client.video_capabilities())
    except ValueError as exc:
        return dict(result, code='CAPABILITY_MISMATCH', reason=str(exc))
    except (CloudApiError, tools.ClusterAccountChanged):
        return dict(result, code='UNREACHABLE', reason='暂时无法读取集群能力，请检查登录或稍后再查。')
    from .agent_h3_examples import examples
    result.update(caps, account=owner['account'], service=owner['service'],
                  quote_only_required=caps.get('pricing') is None,
                  prompt_format='h3_ref2va', examples=examples(caps),
                  cost='每镜占 1 个 paid_video_shots 预算，实际积分另看报价及结算。无可靠上限先 quote_only=true 授权询价，另确认建单。',
                  audio=('必须明确指定 mode。画外旁白通常用 image，不传音频；人物开口用 lip，按最终配音取时长、只回封一次原声。'
                         '仅需动作跟拍时才选 rhythm，优先用无台词的节拍参考；人声可能诱发跟读和伪字幕。'))
    return result


def _headers(headers):
    plan_id = headers.get('x-ocv-plan-id', '')
    try:
        age = time.time() - float(headers.get('x-ocv-prepared-at', ''))
    except (TypeError, ValueError):
        age = math.inf
    if not re.fullmatch('[0-9a-f]{32}', plan_id) or not -5 <= age <= 600:
        raise ValueError('请用新版 OCV-T 重新准备并确认（授权限时 10 分钟）。')
    return plan_id


def _bind(headers, value):
    if headers.get('x-ocv-h3-binding') != value:
        raise ValueError('文件、账号、报价或规格发生变化，请重新准备并确认。')


def _write_record(path, data):
    tmp = path.with_name(uuid.uuid4().hex + '.tmp')
    with tmp.open('x', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def _default_size(caps, info):
    # Only infer a size for an omitted choice. Never rotate or downscale an explicit request.
    sizes = [(row['width'], row['height']) for row in caps['resolutions']]
    if info['width'] == info['height']:
        squares = [(w, h) for w, h in sizes if w == h]
        if squares:
            return max(squares)
    portrait = info['height'] > info['width']
    candidates = [(w, h) for w, h in sizes if w != h and (h > w) == portrait]
    if not candidates:
        raise ValueError('集群没有与参考图方向匹配的尺寸，请从能力列表明确选择分辨率。')
    return max(candidates, key=lambda size: size[0] * size[1])


def _input(user, folder, image, audio, mode, resolution, duration, prompt, seed, quote_only):
    if mode not in ('image', 'rhythm', 'lip') or (audio is not None) != (mode != 'image'):
        raise ValueError('显式指定 image（无音频）、rhythm（仅节奏）或 lip（原声口型），不得自动推断。')
    if not image or len(image) > 30 * 1024**2 or (audio is not None and not 0 < len(audio) <= 30 * 1024**2):
        raise ValueError('图片及所选音频须非空且各不超过 30 MiB。')
    prompt = prompt.strip()
    if not 1 <= len(prompt) <= 12000:
        raise ValueError('请提供合法六段 H3 提示词，最多 12000 字符；不会代调语言接口。')
    _, owner, caps = _new_order(user)
    info = media.prepare(folder, image, audio, mode)
    if resolution:
        if not re.fullmatch(r'[1-9]\d{1,3}x[1-9]\d{1,3}', resolution):
            raise ValueError('请按能力列表指定分辨率，格式为宽x高。')
        w, h = map(int, resolution.split('x'))
    else:
        w, h = _default_size(caps, info)
    plan = protocol.plan(caps, mode=mode, width=w, height=h, duration=duration,
                         audio_samples=info['audio_samples'], prompt=prompt, seed=seed)
    if plan['max_points'] is None and not quote_only:
        raise ValueError('没有可靠的积分上限。请先单独授权 quote_only=true 仅上传询价，再确认正式报价。')
    inputs = {'image': hashlib.sha256(image).hexdigest(),
              'audio': hashlib.sha256(audio).hexdigest() if audio else None,
              'prompt': _digest(prompt), 'declared_duration': duration}
    binding = _digest([owner, plan, inputs, quote_only])
    view = {key: plan.get(key) for key in _FIELDS}
    view.update(binding=binding, account=owner['account'], service=owner['service'], quote_only=quote_only,
                upload=['image.png', 'audio.wav'] if audio else ['image.png'], audio_samples=info['audio_samples'])
    return view, dict(**owner, plan=plan, media=info, inputs=inputs, binding=binding, quote_only=quote_only,
                      backend='cloud_h3', prompt=plan['prompt'])


def _lease(folder, name):
    # Non-blocking OS lock: released on process death, unlike a PID/flag file.
    f = (folder / name).open('a+b')
    try:
        f.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        f.close()
        return None


@contextmanager
def _transition(folder):
    # Only held across local transitions (not uploads/polling).
    with _LOCK:
        for _ in range(100):
            # The lock must exist before publishing the stage. Windows cannot
            # rename a directory containing an open file.
            f = _lease(folder.parent, '.' + folder.name + '.transition')
            if f:
                with f:
                    yield
                return
            time.sleep(.01)
    raise HTTPException(409, '任务状态正在变更，请重新查询')


def _state(folder):
    return tools.read_state(folder)


def _write(folder, **fields):
    tools.write_state(folder, **fields)


def _cancelled(folder):
    return (folder / '.cancel').is_file()


def _record(folder):
    _check_path(folder)
    path = folder / 'request.json'
    if path.resolve() != path:
        raise ValueError('原始任务记录路径已变化。')
    data = tools.read_json(path)
    if (not data or data.get('backend') != 'cloud_h3' or
            'vid_' + str(data.get('plan_id', ''))[:16] != folder.name):
        raise ValueError('本机缺少原始集群记录，不能重新提交。')
    owner = {k: data.get(k) for k in ('owner_hash', 'service', 'account')}
    if data.get('binding') != _digest([owner, data.get('plan'), data.get('inputs'), data.get('quote_only')]):
        raise ValueError('原始任务记录已变化，请核实。')
    return data


def snapshot(folder, state):
    _check_path(folder)
    with _transition(folder):
        return _snapshot_locked(folder, _state(folder) or dict(state))


def _snapshot_locked(folder, state):
    # Never touch the network while enumerating local assets.
    if state['status'] not in _TERMINAL:
        if _cancelled(folder):
            state['cancel_requested'] = True
        free = _lease(folder, '.worker')
        if free:
            free.close()
            state = _state(folder) or state
            if state.get('status') in _TERMINAL:
                return state
            if state.get('status') == 'awaiting_confirmation':
                return state
            if state.get('dispatched'):
                state.update(status='interrupted' if state.get('job_id') else 'unknown',
                             resume_kind='cloud_recover', resume_available=True,
                             error=state.get('error') or '请用继续查询原单或恢复取回，不重新发单。')
            else:
                state.update(status='cancelled' if _cancelled(folder) else 'failed',
                             error='已在发单前停止，需重新确认才可新建。', resume_available=False)
    return state


def _check_account(user, record):
    return _account(user, record['owner_hash'])[0]


def _check_path(folder):
    if folder.resolve() != folder.parents[3].resolve() / folder.parents[2].name / 'tools' / 'video' / folder.name:
        raise ValueError('独立视频任务目录无效。')


def prepare(user, folder_for, headers, **inputs):
    """With no headers this is a disposable, local-only upload preflight."""
    plan_id = _headers(headers) if headers is not None else None
    task_id = 'vid_' + (plan_id or uuid.uuid4().hex)[:16]
    folder = folder_for(user, task_id)
    _check_path(folder)
    folder.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix='.prepare-', dir=folder.parent))
    try:
        view, record = _input(user, stage, **inputs)
        if headers is None:
            return view
        _bind(headers, view['binding'])
        record.update(plan_id=plan_id, prepared_at=float(headers['x-ocv-prepared-at']),
                      client_job_id='ocv-h3-' + uuid.uuid4().hex)
        _write_record(stage / 'request.json', record)
        _write(stage, task_id=task_id, backend='cloud_h3', runtime='tela', recipe='4+2',
               status='queued', phase='preparing', created_at=time.time(), mode=view['mode'],
               service=view['service'], account=view['account'], lipsync=view['mode'] == 'lip',
               duration=view['duration_seconds'], resolution=f"{view['width']}x{view['height']}",
               quote_only=view['quote_only'], max_points=view['max_points'], dispatched=False,
               paid=not view['quote_only'], budget_shots=int(not view['quote_only']),
               billing={'unit': '积分', 'status': 'unknown', 'charged': None, 'refunded': None})
        with _transition(folder):
            if folder.exists():
                old = _record(folder)
                if old.get('plan_id') != plan_id or old.get('binding') != view['binding']:
                    raise ValueError('原计划已经被其他请求占用。')
                return _snapshot_locked(folder, _state(folder))
            stage.rename(folder)
            return _launch(folder, user, 'upload', record)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _valid_quote(user, record, *, dispatch=False):
    quote = record['quote']
    deadline = min(quote['expires_at'], record.get('batch_until', math.inf))
    if deadline <= time.time() or (dispatch and time.time() - record['prepared_at'] >= 600):
        raise ValueError('正式报价或确认已过期；未提交，请重新询价。')
    return _check_account(user, record)


def confirmation(folder, user, headers=None, *, batch=None):
    _check_path(folder)
    state = _state(folder)
    if (state.get('backend') != 'cloud_h3' or state.get('status') != 'awaiting_confirmation'
            or state.get('batch_id') != batch or state.get('dispatched') or _cancelled(folder)):
        raise ValueError('仅已授权上传且未提交的原报价可以确认。')
    record = _record(folder)
    _valid_quote(user, record)
    _, _, caps = _new_order(user, record['owner_hash'])
    plan, quote = record['plan'], record['quote']
    _verify_caps(caps, record)
    values = {k: plan[k] for k in _FIELDS if k in plan}
    values.update(service=record['service'], account=record['account'], points=quote['points'],
                  expires_at=quote['expires_at'], unit=quote['unit'], pricing_version=quote['pricing_version'])
    values['binding'] = _digest([folder.name, record, values])
    if headers is None:
        return values
    plan_id = _headers(headers)
    _bind(headers, values['binding'])
    with _transition(folder):
        state = _state(folder)
        if (state['status'] != 'awaiting_confirmation' or state['dispatched']
                or _cancelled(folder) or not record['quote_only'] or state.get('batch_id') != batch
                or _record(folder) != record):
            raise ValueError('此报价已经处理，不能再发单。')
        record.update(confirmation_plan=plan_id, prepared_at=float(headers['x-ocv-prepared-at']))
        _write_record(folder / 'request.json', record)
        return _launch(folder, user, 'confirm', record, budget_shots=1, paid=True)


def _verify_caps(caps, record):
    plan = record['plan']
    duration = plan['duration_seconds']
    if (not caps['duration_seconds']['min'] <= duration <= caps['duration_seconds']['max']
            or (caps['duration_policy'] == 'whole_seconds' and duration != int(duration))
            or (plan.get('pricing') is not None and caps.get('pricing') != plan['pricing'])
            or caps.get('workflow_revision') != plan['workflow_revision'] or plan['mode'] not in caps['modes']
            or {'width': plan['width'], 'height': plan['height']} not in caps['resolutions']
            or (caps.get('pricing_version') and caps['pricing_version'] != record['quote']['pricing_version'])):
        raise ValueError('集群工作流、可用规格或价格版本已变化，请重新询价。')


def _launch(folder, user, kind, record, **fields):
    lease = _lease(folder, '.worker')
    if not lease:
        raise HTTPException(409, '已在处理本任务，请查询进度。')
    try:
        _write(folder, status='running', phase=kind, resume_available=False, resume_kind=None,
               error='', **fields)
        response = _state(folder)
        threading.Thread(target=_worker, args=(folder, user, kind, lease, record), daemon=True).start()
        return response
    except BaseException:
        lease.close()
        raise


def recover(folder, user, cancel=False):
    _check_path(folder)
    record = _record(folder)
    _check_account(user, record)
    with _transition(folder):
        state = _state(folder)
        if state['status'] in _TERMINAL:
            return state
        if cancel:
            (folder / '.cancel').touch()
            if not state['dispatched']:
                _write(folder, status='cancelled', phase='cancelled', cancel_requested=True,
                       error='发单前已取消，未提交生成；已上传素材按集群期限清理。')
                return _state(folder)
        if not state.get('dispatched'):
            raise ValueError('尚未提交；继续不能发起首次生成。已询价的任务请单独确认。')
        if cancel:
            live = _lease(folder, '.worker')
            if live is None:
                return dict(state, status='cancelling', cancel_requested=True, message='已记录取消意图，待原单确认。')
            live.close()
        return _launch(folder, user, 'recover', record)


def _before_submit(folder, user, record, phase):
    with _transition(folder):
        if _cancelled(folder) or _state(folder)['dispatched']:
            raise ValueError('发单已取消或已提交。')
        _write(folder, phase=phase)
    _require_enabled()
    h3_terms.require(user)
    return _check_account(user, record)


def _upload(folder, user, record):
    plan = record['plan']
    ids = {}
    for kind in ('image', 'audio') if plan['mode'] != 'image' else ('image',):
        path = folder / ('image.png' if kind == 'image' else 'audio.wav')
        if path.resolve() != path or _file_hash(path) != record['media'][kind + '_sha256']:
            raise ValueError('本机上传副本已变化，未提交。')
        client = _before_submit(folder, user, record, 'upload_' + kind)
        data = client.video_asset(path, kind=kind)
        if (data.get('kind') != kind or
                data.get('sha256', record['media'][kind + '_sha256']) != record['media'][kind + '_sha256']):
            raise ValueError('集群返回素材类型或摘要不匹配。')
        ids[kind] = data['asset_id']
    spec = protocol.spec_for(plan, ids['image'], ids.get('audio', ''))
    client = _before_submit(folder, user, record, 'quoting')
    payload = client.video_quote(spec)
    if 'available_credits' not in payload:
        payload['available_credits'] = client.account_summary().get('credits', {}).get('available')
    quote = protocol.check_quote(payload, spec, plan)
    record.update(spec=spec, quote=quote)
    _write_record(folder / 'request.json', record)
    with _transition(folder):
        if _cancelled(folder):
            return False
        _write(folder, quote={k: v for k, v in quote.items() if k != 'quote_id'},
               status='awaiting_confirmation' if record['quote_only'] else 'running',
               phase='quoted', message='只完成询价；未建单，确认报价后才会提交。' if record['quote_only'] else '')
    return not record['quote_only']


def _dispatch(folder, user, record):
    # Check the actual quote and current gate again, including for the two-stage route.
    client, _, caps = _new_order(user, record['owner_hash'])
    _verify_caps(caps, record)
    protocol.check_balance(client.account_summary().get('credits', {}).get('available'), record['quote']['points'])
    with ExitStack() as locks:
        if record.get('batch_id'):
            root = folder.parent.parent / 'video_batches' / record['batch_id']
            locks.enter_context(_transition(root))
            if _cancelled(root):
                _write(folder, status='cancelled', phase='cancelled', message='批次已停止，未发单。')
                return None
        locks.enter_context(_transition(folder))
        if _cancelled(folder) or _state(folder)['dispatched']:
            return None
        if _record(folder) != record:
            raise ValueError('本地授权记录已变化。')
        client = _valid_quote(user, record, dispatch=True)
        _write(folder, phase='submitting', dispatched=True, message='正在提交；回包不明时仅查原单。')
    try:
        return client.create_video_job(record['quote']['quote_id'], record['client_job_id'])
    except CloudApiError as exc:
        # Only explicit no-order responses are terminal. 409, 404, transport failures,
        # throttling and an unparseable response cannot prove what happened.
        details = exc.details if isinstance(exc.details, dict) else {}
        if (exc.status_code in {400, 402, 422, 429} and details.get('job_created') is False
                and details.get('charged') is False and exc.code in {
                    'QUEUE_FULL', 'CONCURRENCY_FULL', 'INSUFFICIENT_CREDITS', 'QUOTE_EXPIRED'}):
            _write(folder, phase='rejected', status='failed', finished_at=time.time(), message='',
                   error='集群明确拒绝，未建单、未扣积分。新建必须重新授权。',
                   billing=dict(status='rejected', charged='0', refunded='0', unit='积分'))
            return None
        raise


def _finish(folder, user, record, state):
    raw = folder / 'raw.mp4'
    expected = state['raw_sha256']
    if not raw.is_file() or raw.is_symlink() or _file_hash(raw) != expected:
        _write(folder, phase='downloading', progress=None, message='取回原单成片，不重新推理。')
        target = folder / ('incoming-' + uuid.uuid4().hex + '.mp4')
        try:
            client = _check_account(user, record)
            client.download_to('/cloud/video/jobs/' + state['job_id'] + '/result', target,
                               max_bytes=media.MAX_RAW_BYTES)
            if _file_hash(target) != expected:
                raise ValueError('下载摘要不符，只能重取原单。')
            media.validate_raw(target, record['plan'])
            target.replace(raw)
        finally:
            target.unlink(missing_ok=True)
    plan = record['plan']
    _write(folder, phase='muxing' if plan['mode'] == 'lip' else 'validating', progress=None, message='')
    if plan['mode'] == 'lip' and _file_hash(folder / 'original.wav') != record['media']['original_sha256']:
        raise ValueError('本地终稿原音已变化，不能错配，请恢复对应原音。')
    result = media.finish(folder, plan, plan['mode'], record['media']['audio_samples'])
    _write(folder, status='completed', phase='completed', result=result, finished_at=time.time(),
           error='', progress=None, message='集群已完成，视频已校验。', resume_available=False)


def _follow(folder, user, record, remote):
    start = time.monotonic()
    cancel_sent = False
    while True:
        state = _state(folder)
        if state.get('raw_sha256'):
            return _finish(folder, user, record, state)
        client = _check_account(user, record)
        if remote is None:
            remote = client.video_job(state.get('job_id') or record['client_job_id'],
                                      by_client=not state.get('job_id'))
        job = protocol.check_job(remote, record['client_job_id'], record['spec'],
                                 job_id=state.get('job_id'), plan=record['plan'], quote=record['quote'])
        status = job['status']
        data = dict(job_id=job['job_id'], phase=job['stage'], progress=job['progress'],
                    billing=job['settlement'], remote_status=status, message='', error='')
        if status in ('cancelled', 'failed'):
            data['message'] = '集群原单失败；新建需重新确认。' if status == 'failed' else '集群已确认取消。'
            _write(folder, status=status, **data, finished_at=time.time(), resume_available=False)
            return
        if status == 'succeeded':
            _write(folder, **data, raw_sha256=job['sha256'])
            return _finish(folder, user, record, _state(folder))
        cancel = _cancelled(folder)
        _write(folder, **data, status='cancelling' if cancel else status)
        if cancel and not cancel_sent and status != 'cancelling':
            cancel_sent = True
            # No local cancellation success until the service confirms a terminal state.
            remote = _check_account(user, record).cancel_video_job(job['job_id'])
            continue
        if time.monotonic() - start > client.config.max_wait_seconds:
            raise ValueError('本次等待超时，原任务可能仍在运行。')
        remote = None
        time.sleep(max(.01, min(client.config.poll_interval, 5)))


def _worker(folder, user, kind, lease, record):
    with lease:
        try:
            remote = None
            if kind == 'upload' and not _upload(folder, user, record):
                return
            if kind in ('upload', 'confirm'):
                remote = _dispatch(folder, user, record)
                if remote is None:
                    return
            _follow(folder, user, record, remote)
        except Exception as exc:
            with _transition(folder):
                state = _state(folder)
                if state['status'] in _TERMINAL:
                    return
                # Provider exception strings can contain secrets or signed URLs.
                safe = str(exc) if type(exc) in (ValueError, tools.ClusterAccountChanged) else ''
                if not state.get('dispatched'):
                    _write(folder, status='failed', error=(safe or '请求准备或询价失败。') + ' 未发起视频生成。',
                           finished_at=time.time(), message='', resume_available=False)
                else:
                    info = ('云端已完成，只恢复下载或封装，不重新生成。' if state.get('raw_sha256') else _WAIT)
                    _write(folder, status='interrupted' if state.get('job_id') else 'unknown',
                           error=safe + info, message='', resume_kind='cloud_recover', resume_available=True)
