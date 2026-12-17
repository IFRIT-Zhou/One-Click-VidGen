// Execute the real Vue notice template and resume handlers with an in-memory API.
// No DOM, cloud connection, credits or user workspace needed.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { test } from 'node:test'
import { clusterTtsQueueNotice } from '../frontend/src/ttsEditorState.js'

const require = createRequire(new URL('../frontend/package.json', import.meta.url))
const Vue = require('vue')
const { parse: parseTemplate, compile } = require('@vue/compiler-dom')
const { parse, compileScript } = require('@vue/compiler-sfc')
const source = file => readFileSync(new URL('../frontend/src/' + file, import.meta.url), 'utf8')
const studio = parse(source('Studio.vue')).descriptor.template.content

function conditionalBranch(template, condition) {
  function visit(nodes) {
    for (const [i, node] of nodes.entries()) {
      if (node.props?.some(p => p.name === 'if' && p.exp?.content === condition)) {
        const next = nodes.slice(i + 1).find(n => n.type === 1)
        return { current: node.loc.source, next }
      }
      if (Array.isArray(node.children)) {
        const match = visit(node.children)
        if (match) return match
      }
    }
  }
  const result = visit(parseTemplate(template).children)
  assert.ok(result, 'missing notice condition: ' + condition)
  return result
}

function render(template, state) {
  const { code } = compile(template, { mode: 'function', prefixIdentifiers: true })
  return new Function('Vue', code)(Vue)(state, [])
}
function controls(vnode) {
  function* walk(v) {
    if (v?.type === 'button' || v?.type === 'a') yield [v.children, v]
    if (Array.isArray(v?.children)) for (const child of v.children) yield* walk(child)
  }
  return Object.fromEntries(walk(vnode))
}
function handler(file, factory, name, deps) {
  const js = source(file)
  const ast = require('@babel/parser').parse(js, { sourceType: 'module' })
  const fn = ast.program.body.find(n => n.declaration?.id?.name === factory).declaration
    .body.body.find(n => n.type === 'FunctionDeclaration' && n.id.name === name)
  assert.ok(fn, 'missing handler: ' + name)
  return new Function(...Object.keys(deps), 'return (' + js.slice(fn.start, fn.end) + ')')(...Object.values(deps))
}

test('legacy image resume: cancel never starts a run and explicit consent is scoped to this job', async () => {
  const { ref } = Vue
  for (const allow of [false, true]) {
    const calls = []
    const resumingGeneration = ref(false)
    const resume = handler('useWorkspace.js', 'useWorkspace', 'resumeGeneration', {
      activeJob: ref({ id: 'old', status: 'failed' }), module1Job: ref(null),
      resumingGeneration, canResumeGeneration: ref(true), session: ref({ user: { id: 1 } }),
      prepareCompletionAlerts() {}, async refresh() {},
      window: { confirm(message) { assert.match(message, /再次扣积分/); return allow } },
      api: { async resumeJob(id, confirmed = false) {
        calls.push([id, confirmed])
        if (!confirmed) throw Object.assign(new Error('可能再次扣积分'), { status: 428 })
        return { id, status: 'queued' }
      } },
    })
    await resume()
    assert.deepEqual(calls, allow ? [['old', false], ['old', true]] : [['old', false]])
    assert.equal(resumingGeneration.value, false)
  }
})

const queueFailure = {
  id: 'displayed-project', status: 'failed', step: 'tts', message: '生成失败',
  request: { tts_engine: 'cluster', dynamic_video: true, _step_mode_stage: 'audio_running' },
  error: 'Queue quota exceeded',
  logs: ['[09:14:00] 正在提交集群 TTS：7 个分块将全部入队，由空闲 GPU 自动调度', '[09:14:03] 失败: Queue quota exceeded'],
}
function studioRender(state) {
  const { current, next } = conditionalBranch(studio, 'studioTtsQueueNotice')
  assert.ok(next.props.some(p => p.name === 'else-if'), 'ordinary failure must be the alternate, not a second banner')
  return render(current + next.loc.source, state)
}

test('Studio: open logs or manually resume this exact project, including when another job is active', async () => {
  const { ref } = Vue
  for (const module1 of [false, true]) {
    const other = { id: 'unrelated', status: 'failed' }
    const activeJob = ref(module1 ? other : queueFailure), module1Job = ref(module1 ? queueFailure : other)
    const studioJob = module1 ? module1Job : activeJob
    const studioPage = ref('editor'), studioProjectId = ref(queueFailure.id)
    const sent = [], resumingGeneration = ref(false)
    const resumeGeneration = handler('useWorkspace.js', 'useWorkspace', 'resumeGeneration', {
      activeJob, module1Job, resumingGeneration, clusterTtsQueueNotice, session: ref({ user: { id: 1 } }),
      guidedStageMessage: ref('上一条分步任务已取消'), guidedStageError: ref(false),
      prepareCompletionAlerts() {}, async refresh() {},
      api: { async resumeJob(id) { sent.push(id); return { ...queueFailure, status: 'queued' } } },
    })
    const studioTtsQueueNotice = ref(clusterTtsQueueNotice(studioJob.value))
    const retryStudioClusterTts = handler('useStudio.js', 'useStudio', 'retryStudioClusterTts', {
      studioJob, studioProjectId, studioTtsQueueNotice, studioBusy: ref(false), studioError: ref(''), w: { resumeGeneration },
    })
    const openLogs = handler('useStudio.js', 'useStudio', 'openLogs', { saveDraft() {}, studioPage })
    const buttons = controls(studioRender({
      studioJob: studioJob.value, studioTtsQueueNotice: studioTtsQueueNotice.value,
      retryStudioClusterTts, openLogs, studioBusy: false, resumingGeneration: false,
    }))
    assert.deepEqual(Object.keys(buttons).sort(), ['查看任务日志', '重试配音'].sort())
    await buttons['查看任务日志'].props.onClick()
    assert.equal(studioPage.value, 'logs')
    assert.deepEqual(sent, [])
    studioProjectId.value = other.id  // Operator navigated before the event arrived.
    await buttons['重试配音'].props.onClick()
    assert.deepEqual(sent, [])
    studioProjectId.value = queueFailure.id
    await Promise.all([buttons['重试配音'].props.onClick(), buttons['重试配音'].props.onClick()])
    assert.deepEqual(sent, [queueFailure.id])
    assert.equal(studioJob.value.status, 'queued')
    assert.equal((module1 ? activeJob : module1Job).value.id, other.id)
  }
})

test('Studio: ordinary failures retain the original resume action; a running job has no retry action', () => {
  for (const [status, expected] of [['failed', ['断点续跑']], ['running', []]]) {
    const job = { ...queueFailure, status, error: '网络超时' }
    const buttons = controls(studioRender({ studioJob: job, studioTtsQueueNotice: clusterTtsQueueNotice(job),
      resumingGeneration: false, resumeGeneration() {} }))
    assert.deepEqual(Object.keys(buttons), expected)
  }
})

test('the guided audio card cannot show stale running, cancellation or return-to-storyboard actions over the refusal', () => {
  const { descriptor } = parse(source('components/workbench/GuidedStage.vue'))
  const code = compileScript(descriptor, { id: 'queue-test' }).content
    .replace(/^import .*$/gm, '').replace('export default', 'return')
  const ws = Vue.reactive({ studioKind: 'dynamic', studioTab: '配音', studioJob: queueFailure,
    isGuidedWorkflowJob: () => true, studioTtsQueueNotice: clusterTtsQueueNotice(queueFailure),
    guidedStage: 'audio_running', guidedStageTitle: '正在生成配音与字幕', guidedStageMessage: '上一条分步任务已取消' })
  const component = new Function('computed', 'inject', code)(Vue.computed, () => ws)
  const state = component.setup({}, { expose() {} })
  assert.equal(render(descriptor.template.content, Vue.proxyRefs(state)).type, Vue.Comment)
  ws.studioTtsQueueNotice = null
  assert.equal(state.visible.value, true, 'normal guided workflow must remain available')
})

test('classic: show one refusal notice for this job, open full logs or explicitly resume, never an old alert on a new form', async () => {
  const { descriptor } = parse(source('App.vue'))
  const { current, next } = conditionalBranch(descriptor.template.content,
    'activeTtsQueueNotice && (!form.step_mode || guidedHasExistingWorkflow)')
  assert.ok(next.props.some(p => p.name === 'else-if' && p.exp.content === 'form.step_mode'))
  const js = descriptor.script.content
  const options = require('@babel/parser').parse(js, { sourceType: 'module' }).program.body
    .find(n => n.type === 'ExportDefaultDeclaration').declaration
  const methods = options.properties.find(p => p.key?.name === 'methods').value
  const handlers = new Function('return (' + js.slice(methods.start, methods.end) + ')')()
  const sent = [], context = { activeJob: queueFailure, async resumeGeneration(id) { sent.push(id) } }
  const state = { activeTtsQueueNotice: clusterTtsQueueNotice(queueFailure), form: { step_mode: true },
    guidedHasExistingWorkflow: true, showFullLogs: false, resumingGeneration: false,
    retryClassicQueueTts: handlers.retryClassicQueueTts.bind(context) }
  const buttons = controls(render(current, state))
  assert.equal(buttons['查看任务日志'].props.href, '#jobs')
  assert.ok(descriptor.template.content.includes('id="jobs"'))
  buttons['查看任务日志'].props.onClick()
  assert.equal(state.showFullLogs, true)
  assert.deepEqual(sent, [])
  await buttons['重试配音'].props.onClick()
  assert.deepEqual(sent, [queueFailure.id])
  assert.deepEqual(controls(render(current, { ...state, guidedHasExistingWorkflow: false })), {})
})
