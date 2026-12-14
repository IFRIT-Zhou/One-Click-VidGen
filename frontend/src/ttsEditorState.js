export function ttsEditorFailure(error) {
  const message = String(error?.message || '无法读取逐句配音')
  const restricted = /visual editing is available after a job completes/i.test(message)
  return { available: false, load_state: restricted ? 'restricted' : 'error', message: restricted
    ? '当前任务状态暂不允许编辑配音。这不代表配音不存在；请等待任务进入可编辑阶段或完成后刷新。'
    : message, segments: [], task: { status: 'idle' } }
}

export function ttsEditorEmptyTitle(editor) {
  if (editor?.load_state === 'restricted') return '当前任务暂不允许编辑配音'
  if (editor?.load_state === 'error') return '逐句配音读取失败'
  return '暂未读取到可编辑的逐句配音'
}

// Only a refusal at job creation is evidence that this submission did not reserve credits.
// A 429 when polling an existing cloud job, for instance, says nothing about its billing.
export function clusterTtsQueueNotice(job) {
  if (job?.status !== 'failed' || job.step !== 'tts' || job.request?.tts_engine !== 'cluster') return null
  if (job.request._cloud_job_id || job.request._cloud_job_status) return null
  const error = String(job.error || '').trim()
  const confirmed = error.startsWith('[CLUSTER_TTS_QUEUE_FULL] ')
  if (!confirmed) {
    if (error !== 'Queue quota exceeded' || !Array.isArray(job.logs)) return null
    // Old versions saved no HTTP status. Match the final submit/fail pair, never an
    // earlier attempt's log or the English phrase alone; don't promise billing status.
    const [submit, fail] = job.logs.slice(-2).map(line => String(line).replace(/^\[\d{2}:\d{2}:\d{2}\]\s*/, '').trim())
    if (!/^正在提交集群 TTS：\d+ 个分块将全部入队，由空闲 GPU 自动调度$/.test(submit || '') ||
        fail !== '失败: Queue quota exceeded') return null
  }
  return {
    title: '配音未开始：你的云端配音队列已满',
    description: (confirmed ? '这次配音没有排进队列，也没有预扣积分。' : '这次提交没有收到云端任务编号。') +
      '等账号里已有的配音任务完成后，在这里重试即可，不用新建项目。',
    retryLabel: '重试配音',
  }
}
