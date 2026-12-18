// Exercise the real Vue review model and step handler with local, deferred API calls.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { setImmediate as flush } from 'node:timers/promises'
import { computed, effectScope, reactive, ref, watch } from 'vue'
import { parse, compileScript } from '@vue/compiler-sfc'

const source = file => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')
const descriptor = parse(source('components/GuidedPromptReview.vue')).descriptor
const code = compileScript(descriptor, { id: 'review' }).content.replace(/^import .*$/gm, '').replace('export default', 'return')
function plan(revision) {
  return { revision, items: [
    { id: 'p1', part: 1, kind: 'poster', text: '本镜', prompt: '正文' },
    { id: 's1', part: 2, kind: 'scene', text: '共用', prompt: '场景' },
  ] }
}
function mount(t, api, advance) {
  const storage = new Map()
  const sessionStorage = { getItem: k => storage.get(k) || null, setItem: (k, v) => storage.set(k,v), removeItem: k => storage.delete(k) }
  const component = new Function('computed','ref','watch','api','sessionStorage',code)(computed,ref,watch,api,sessionStorage)
  const props = reactive({ jobId: 'a', userId: 1, advance })
  const scope = effectScope()
  t.after(() => scope.stop())
  const state = scope.run(() => component.setup(props, { expose() {} }))
  return { props, state, storage }
}

test('stale responses, account switches and new revisions never inherit another review', async t => {
  let late, revision = 'r1'
  const { props, state } = mount(t, { stepWorkflowPrompts: id => id === 'a'
    ? new Promise(resolve => { late = resolve }) : plan(revision) })
  props.jobId = 'b'
  await flush()
  state.edit('新稿')
  late(plan('old'))
  await flush()
  assert.equal(state.current.value.draft, '新稿')
  props.userId = 2
  await flush()
  assert.equal(state.current.value.draft, '正文')
  props.userId = 1
  await flush()
  assert.equal(state.current.value.draft, '新稿')
  revision = 'r2'
  state.retry.value++
  await flush()
  assert.equal(state.current.value.draft, '正文')
})

test('confirmation sends only edited prompts, guards empties and double clicks, keeps drafts after failure', async t => {
  const calls = []
  const { state, storage } = mount(t, { stepWorkflowPrompts: () => plan('r') },
    async (...args) => { calls.push(args); return calls.length > 1 })
  await flush()
  assert.equal(state.scenes.value, 1)
  state.select(1)
  state.edit('   ')
  await state.approve()
  state.edit('字'.repeat(12001))
  await state.approve()
  assert.equal(calls.length, 0)
  state.edit('房间')
  await Promise.all([state.approve(), state.approve()])
  assert.deepEqual(calls, [['confirm_prompts', { jobId: 'a', revision: 'r', updates: { s1: '房间' } }]])
  assert.equal(storage.size, 1)
  state.edit('场景')
  await state.approve()
  assert.deepEqual(calls[1][1].updates, {})
  assert.equal(storage.size, 0)
})

test('guided planning and direct modes use identical visual settings; approval never resubmits them', async () => {
  const js = source('useWorkspace.js')
  const stage = ref('visual_setup'), form = reactive({ visual_backend: 'poster' })
  const calls = []
  let finish
  const job = ref({ id: 'a', request: {}, status: 'waiting_confirmation' })
  const deps = { activeJob: job, guidedStage: stage, form, computed, session: ref({user:{id:1}}),
    guidedAdvancing: ref(false), guidedStageMessage: ref(''), guidedStageError: ref(false),
    followLiveJob: ref(false), refresh: async () => {}, guidedVisualParameters: () => ({method:'running'}),
    api: { advanceStepWorkflow: (...args) => { calls.push(args); return new Promise(r => { finish = r }) } } }
  const guard = js.slice(js.indexOf('const guidedCanPreviewPrompts ='), js.indexOf('const guidedPromptPhase ='))
  const handler = js.slice(js.indexOf('async function advanceGuidedWorkflow('),js.indexOf('async function continueGuidedJob('))
  const run = new Function(...Object.keys(deps), guard + handler + '; return advanceGuidedWorkflow')(...Object.values(deps))
  job.value.request.dynamic_video = true
  await run('preview_prompts')
  job.value.request.dynamic_video = false
  form.visual_backend = 'html'
  await run('preview_prompts')
  assert.equal(calls.length, 0)
  form.visual_backend = 'poster'
  for (const action of ['start_visual', 'preview_prompts']) {
    const pending = run(action)
    assert.deepEqual(calls.at(-1), ['a', action, { method: 'running' }])
    finish(job.value)
    await pending
  }
  stage.value = 'prompt_review'
  const approval = { jobId: 'a', revision: 'r', updates: { p1: '新图' } }
  await run('confirm_prompts', { ...approval, jobId:'b' })
  const pending = run('confirm_prompts', approval)
  await run('confirm_prompts', approval)
  assert.equal(calls.length, 3)
  assert.deepEqual(calls[2], ['a','confirm_prompts',{ revision:'r', updates:{p1:'新图'} }])
  job.value = { id:'b' }
  finish({ id:'a' })
  await pending
  assert.equal(job.value.id, 'b')
})
