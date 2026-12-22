"""A bounded, explicitly approved list of already quoted clips. No automatic re-quoting."""
from contextlib import ExitStack
from decimal import Decimal
import re
import threading
import time

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import agent_cloud_h3 as single, agent_tools


class Shot(BaseModel):
    model_config = ConfigDict(extra='forbid')
    task_id: str = Field(pattern=r'^vid_[a-f0-9]{16}$')
    after: list[str] = Field(default_factory=list, max_length=19)


class Batch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    shots: list[Shot] = Field(min_length=1, max_length=20)
    max_points: str = Field(pattern=r'^(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,2})?$')


def _path(user, folder_for, batch):
    if not re.fullmatch('batch_[a-f0-9]{16}', batch):
        raise ValueError('批次编号无效。')
    example = folder_for(user, 'vid_' + '0' * 16)
    single._check_path(example)
    folder = example.parent.parent / 'video_batches' / batch
    if folder.resolve() != example.parent.parent.resolve() / 'video_batches' / batch:
        raise ValueError('批次目录无效。')
    return folder


def _get(user, folder_for, batch):
    folder = _path(user, folder_for, batch)
    manifest = folder / 'manifest.json'
    if manifest.resolve() != manifest:
        raise ValueError('批次记录路径无效。')
    record = agent_tools.read_json(manifest)
    if record.get('batch_id') != batch:
        raise HTTPException(404, '未找到本人的批次')
    if record.get('binding') != single._digest([
            {k: record[k] for k in ('service', 'account', 'points', 'max_points', 'unit', 'expires_at', 'shots')},
            record['authorized']]):
        raise ValueError('批次记录已变化，请逐镜查询原单。')
    return folder, record


def _view(folder, record, user, folder_for):
    rows = []
    for shot in record['shots']:
        path = folder_for(user, shot['task_id'])
        state = single.snapshot(path, single._state(path))
        row = {k: state[k] for k in ('task_id', 'phase', 'status', 'mode', 'billing', 'quote', 'error',
                                    'progress', 'resume_kind', 'cancel_requested') if k in state}
        if row['status'] == 'awaiting_confirmation':
            row['status'] = 'waiting'
        rows.append(dict(row, after=shot['after']))
    with single._transition(folder):
        state = single._state(folder)
        if state.get('status') == 'running':
            free = single._lease(folder, '.worker')
            if free:
                free.close()
                state.update(status='interrupted', message='仅可在原授权与报价有效期内继续未发镜头；已发镜头先查原单。')
    if state.get('status') in ('cancelled', 'partial', 'expired'):
        for row in rows:
            if row['status'] == 'waiting':
                row.update(status='not_sent', message='未发单；如需生成，请单独重新询价。')
    return dict(state, batch_id=record['batch_id'], shots=rows, points=record['points'], unit='积分',
                max_points=record['max_points'], expires_at=min(record['expires_at'], record['prepared_at'] + 600),
                completed=sum(row['status'] == 'completed' for row in rows), total=len(rows),
                assets={'operation': 'ocv_agent_assets', 'arguments': {
                    'query': {'ids': ','.join(s['task_id'] for s in rows)}}})


def prepare(user, folder_for, body, headers=None):
    rows, authorized, owner = [], {}, None
    total = Decimal(0)
    for shot in body.shots:
        task = shot.task_id
        if task in authorized or not set(shot.after).issubset(authorized):
            raise ValueError('候选不能重复；依赖只能引用本批前面已列的镜头。')
        folder = folder_for(user, task)
        view = single.confirmation(folder, user)
        binding = view.pop('binding')
        identity = (view['service'], view['account'])
        if owner is not None and owner != identity:
            raise ValueError('一批仅能使用同一集群账号。')
        owner = identity
        authorized[task] = binding
        rows.append(dict(view, task_id=task, after=shot.after))
        total += Decimal(view['points'])
    if total > Decimal(body.max_points):
        raise ValueError('正式报价合计超过批次上限，未发单。')
    reply = dict(service=owner[0], account=owner[1], points=str(total), max_points=body.max_points,
                 unit='积分', expires_at=min(r['expires_at'] for r in rows), shots=rows)
    reply['binding'] = single._digest([reply, authorized])
    if headers is None:
        return reply
    ident = single._headers(headers)
    single._bind(headers, reply['binding'])
    batch = 'batch_' + ident[:16]
    root = _path(user, folder_for, batch)
    record = dict(reply, batch_id=batch, prepared_at=float(headers['x-ocv-prepared-at']),
                  owner_hash=single._record(folder_for(user, rows[0]['task_id']))['owner_hash'],
                  authorized=authorized)
    client = single._check_account(user, record)
    single.protocol.check_balance(client.account_summary().get('credits', {}).get('available'), str(total))
    # Ordered, local-only locks. Reserve every shot before any of them can run.
    with ExitStack() as locks:
        targets = [folder_for(user, task) for task in sorted(authorized)]
        for path in targets:
            locks.enter_context(single._transition(path))
            state = single._state(path)
            if (state['status'] != 'awaiting_confirmation' or state.get('batch_id')
                    or single._cancelled(path) or single._record(path)['owner_hash'] != record['owner_hash']):
                raise ValueError('镜头已有其他确认或状态已变化。')
        try:
            root.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            raise ValueError('此批次已领取，请查原批次。') from None
        single._write_record(root / 'manifest.json', record)
        for path in targets:
            single._write(path, batch_id=batch, budget_shots=1, paid=True, message='批次已获授权，等待依赖或排队。')
    return action(user, folder_for, batch, 'resume')


def action(user, folder_for, batch, action='status'):
    root, record = _get(user, folder_for, batch)
    if action != 'status':
        single._check_account(user, record)
        with single._transition(root):
            state = single._state(root)
            if state.get('status') not in ('completed', 'cancelled', 'partial', 'expired'):
                if action == 'cancel':
                    (root / '.cancel').touch()
                    single._write(root, status='cancelled', message='仅停止后续派发；在途镜头请按任务号单独取消。')
                elif not single._cancelled(root):
                    lease = single._lease(root, '.worker')
                    if lease is None:
                        raise HTTPException(409, '批次已在执行，请查询进度。')
                    try:
                        single._write(root, status='running', message='按依赖串行派发，排队数不代表显卡并发。')
                        threading.Thread(target=_run, args=(root, record, user, folder_for, lease), daemon=True).start()
                    except BaseException:
                        lease.close()
                        raise
    return _view(root, record, user, folder_for)


def _run(root, record, user, folder_for, lease):
    with lease:
        done = set()
        status, note = 'completed', '批次完成，按镜头编号批量取回。'
        try:
            for shot in record['shots']:
                task = shot['task_id']
                if single._cancelled(root):
                    return
                if not set(shot['after']).issubset(done):
                    continue
                folder = folder_for(user, task)
                state = single._state(folder)
                if state.get('batch_id') != record['batch_id']:
                    raise ValueError('批次中断，镜头归属不符。')
                if state['status'] == 'awaiting_confirmation':
                    if time.time() >= min(record['expires_at'], record['prepared_at'] + 600):
                        raise TimeoutError
                    auth = single.confirmation(folder, user, batch=record['batch_id'])
                    single._bind({'x-ocv-h3-binding': auth['binding']}, record['authorized'][task])
                    with single._transition(root), single._transition(folder):
                        if single._cancelled(root):
                            return
                        if single._cancelled(folder) or single._state(folder)['status'] != 'awaiting_confirmation':
                            continue
                        info = single._record(folder)
                        single._bind({'x-ocv-h3-binding': single._digest(
                            [task, info, {k: v for k, v in auth.items() if k != 'binding'}])},
                            record['authorized'][task])
                        info.update(prepared_at=record['prepared_at'], batch_id=record['batch_id'],
                                    batch_until=record['expires_at'])
                        single._write_record(folder / 'request.json', info)
                        single._launch(folder, user, 'confirm', info)
                elif state.get('dispatched') and state['status'] not in single._TERMINAL:
                    single.recover(folder, user)
                while True:
                    if single._cancelled(root):
                        return
                    free = single._lease(folder, '.worker')
                    if free:
                        free.close()
                        break
                    time.sleep(.10)
                final = single.snapshot(folder, single._state(folder))
                if final['status'] == 'completed':
                    done.add(task)
                elif final['status'] not in ('failed', 'cancelled'):
                    raise ValueError('有在途或未核实的镜头，暂停批次；请先查原单再继续。')
            if len(done) != len(record['shots']):
                status, note = 'partial', '有失败、取消或依赖未满足的镜头。仅对需返工的镜头重新询价并确认。'
        except TimeoutError:
            status, note = 'expired', '确认或报价已过期，已完成镜头保留，未派发镜头请重新询价。'
        except Exception:
            status, note = 'interrupted', '批次暂停，请核对账号、授权时限、原任务和报价。未自动重投。'
        with single._transition(root):
            if not single._cancelled(root):
                single._write(root, status=status, message=note)
