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

const engineNames = {
  indextts25: '本地 GPU · IndexTTS-2.5', indextts2: '本地 GPU · IndexTTS-2',
  drama3: '本地 GPU · Drama 3', cluster: '集群 GPU · IndexTTS-2.5', qwen: 'Qwen-TTS',
}

export function ttsEngineName(engine) {
  return engineNames[engine] || '原配音引擎'
}

export function ttsGpuAdvice(health) {
  if (health?.tts25_gpu_status === 'unavailable') return '未检测到可用的 NVIDIA 显卡或驱动，本地配音可能失败。建议改用集群 GPU（消耗积分）或 Qwen-TTS。'
  if (health?.tts25_gpu_status === 'unknown') return '暂时无法确认 NVIDIA 显卡状态。若本机没有可用显卡，建议选择集群 GPU 或 Qwen-TTS。'
  return ''
}

// Changing engines starts a fresh attempt, never a second billable submission
// while an existing cluster request might still be live.
export function canSwitchFailedTts(job) {
  const req = job?.request
  if (!job?.id || job.status !== 'failed' || job.step !== 'tts' || !req?.script?.trim() || req.skip_tts || req.subtitle_only) return false
  if (req._step_mode_stage && req._step_mode_stage !== 'audio_running') return false
  if (req._cloud_tts_submit_pending) return false
  if (req._cloud_job_id && !['failed', 'cancelled', 'expired'].includes(req._cloud_job_status)) return false
  return !Object.entries(job.artifacts || {}).some(([key, value]) => value && (key === 'audio' || key.startsWith('video')))
}

// The drawer is shared with new projects. Use this job's voice settings only,
// never copy another draft's API keys, script or image/pipeline options.
export function ttsSwitchForm(request, defaults) {
  const fields = ['tts_voice_id', 'drama3_reference_text', 'tts_speed', 'tts_volume', 'tts_pitch',
    'tts_parallelism', 'tts_emotion', 'tts_emotion_weight', 'cluster_voice_type', 'cluster_voice_id',
    'qwen_tts_voice', 'qwen_tts_instructions', 'skip_tts']
  return Object.fromEntries(fields.map(key => [key, request[key] ?? defaults[key]]))
}

export function ttsSwitchParameters(engine, form, voice) {
  const audio = { tts_engine: engine, tts_speed: form.tts_speed, tts_volume: form.tts_volume, tts_pitch: form.tts_pitch }
  const emotion = { tts_emotion: form.tts_emotion || null, tts_emotion_weight: form.tts_emotion_weight }
  if (engine === 'cluster') {
    if (!voice?.id) throw new Error('请选择可用的集群音色。')
    return { ...audio, ...emotion, cluster_voice_type: voice.type === 'preset' ? 'preset' : 'uploaded', cluster_voice_id: voice.id }
  }
  if (engine === 'qwen') return { tts_engine: engine, qwen_tts_voice: form.qwen_tts_voice, qwen_tts_instructions: form.qwen_tts_instructions || '' }
  if (engine === 'drama3') return { ...audio, tts_voice_id: form.tts_voice_id, tts_parallelism: 1, tts_emotion: null, drama3_reference_text: form.drama3_reference_text }
  if (engine === 'indextts25') return { ...audio, ...emotion, tts_voice_id: form.tts_voice_id, tts_parallelism: form.tts_parallelism }
  throw new Error('请选择可用的配音引擎。')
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
