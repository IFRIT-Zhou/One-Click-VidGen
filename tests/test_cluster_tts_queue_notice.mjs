import assert from 'node:assert/strict'
import test from 'node:test'
import { clusterTtsQueueNotice } from '../frontend/src/ttsEditorState.js'

const confirmed = {
  id: 'example', status: 'failed', step: 'tts', request: { tts_engine: 'cluster' },
  error: '[CLUSTER_TTS_QUEUE_FULL] 集群配音暂未开始：账号的排队名额已满',
}
const archived = {
  ...confirmed, error: 'Queue quota exceeded',
  logs: ['[13:55:12] 正在提交集群 TTS：7 个分块将全部入队，由空闲 GPU 自动调度', '[13:55:15] 失败: Queue quota exceeded'],
}

test('confirmed pre-admission rejection explains why, credits, and how to retry in place', () => {
  const notice = clusterTtsQueueNotice(confirmed)
  assert.match(notice.title, /配音.*队列已满/)
  assert.match(notice.description, /没有预扣积分/)
  assert.match(notice.description, /已有的配音任务完成后/)
  assert.equal(notice.retryLabel, '重试配音')
})

test('old submit/fail record is readable without claiming unrecorded billing status', () => {
  const notice = clusterTtsQueueNotice(archived)
  assert.match(notice.title, /队列已满/)
  assert.doesNotMatch(notice.description, /扣费|积分/)
  for (const logs of [[], undefined, [archived.logs[1]], [...archived.logs, '查询云端任务失败'],
    [archived.logs[0], '云端任务已创建', archived.logs[1]],
    ['正在提交集群 TTS：本次配音共 7 个分块，等待云端确认入队', archived.logs[1]]]) {
    assert.equal(clusterTtsQueueNotice({ ...archived, logs }), null)
  }
})

test('other errors, running jobs, and previously accepted jobs retain their normal UI', () => {
  for (const item of [
    null, {}, { ...confirmed, status: 'queued' }, { ...confirmed, status: 'running' },
    { ...confirmed, status: 'cancelled' }, { ...confirmed, step: 'visual' },
    { ...confirmed, request: { tts_engine: 'qwen' } },
    ...[confirmed, archived].flatMap(job => ['_cloud_job_id', '_cloud_job_status'].map(field =>
      ({...job, request: {...job.request, [field]: 'already-submitted'}}))),
    ...['HTTP 429', 'Concurrent job quota exceeded', 'Daily quota exceeded', 'Insufficient credits',
      '连接超时', '查询失败: Queue quota exceeded', '云端任务failed：Queue quota exceeded']
      .map(error => ({...archived, error})),
  ]) assert.equal(clusterTtsQueueNotice(item), null)
})
