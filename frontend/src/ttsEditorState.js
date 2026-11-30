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
