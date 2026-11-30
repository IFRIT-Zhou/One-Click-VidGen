import assert from 'node:assert/strict'
import { ttsEditorFailure, ttsEditorEmptyTitle } from '../src/ttsEditorState.js'
const restricted = ttsEditorFailure(new Error('visual editing is available after a job completes'))
assert.equal(restricted.load_state, 'restricted')
assert.match(ttsEditorEmptyTitle(restricted), /暂不允许编辑/)
assert.match(restricted.message, /不代表配音不存在/)
assert.equal(restricted.available, false)
assert.equal(restricted.task.status, 'idle')
const failed = ttsEditorFailure(new Error('Failed to fetch'))
assert.equal(ttsEditorEmptyTitle(failed), '逐句配音读取失败')
assert.equal(failed.message, 'Failed to fetch')
assert.equal(ttsEditorEmptyTitle({ available: false }), '暂未读取到可编辑的逐句配音')
console.log('tts editor state: 8 assertions passed')
