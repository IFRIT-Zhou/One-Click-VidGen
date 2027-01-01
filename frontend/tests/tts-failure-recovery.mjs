import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { computed, reactive, ref, watch } from 'vue'
import { api } from '../src/api.js'
import * as helpers from '../src/ttsEditorState.js'
import { qwenCostNote } from '../src/qwenVoices.js'

const local = { id: 'old-project', status: 'failed', step: 'tts', request: {
  project_name: 'original', script: 'original script', tts_engine: 'indextts25', tts_speed: 1.1,
  tts_voice_id: 'ocv:male_baritone_narrator', tts_emotion: null, cluster_voice_id: null,
} }

test('only unfinished initial TTS jobs with no unsettled remote work are eligible', () => {
  const eligible = helpers.canSwitchFailedTts
  assert.equal(eligible(local), true)
  for (const alt of [{ status: 'queued' }, { step: 'visual' }, { artifacts: { audio: 'ready' } }, { artifacts: { video_raw: 'ready' } }])
    assert.equal(eligible({ ...local, ...alt }), false)
  for (const alt of [{ subtitle_only: true }, { skip_tts: true }, { _step_mode_stage: 'audio_review' },
    { _cloud_tts_submit_pending: true },
    { script: '' }, { _cloud_job_id: 'a' }, { _cloud_job_id: 'a', _cloud_job_status: 'running' }])
    assert.equal(eligible({ ...local, request: { ...local.request, ...alt } }), false)
  assert.equal(eligible({ ...local, request: { ...local.request, _step_mode_stage: 'audio_running', _cloud_job_id: 'a', _cloud_job_status: 'failed' } }), true)
  assert.match(helpers.ttsGpuAdvice({ tts25_gpu_status: 'unavailable' }), /集群 GPU/)
  assert.match(helpers.ttsGpuAdvice({ tts25_gpu_status: 'unknown' }), /无法确认/)
  for (const status of ['detected', undefined]) assert.equal(helpers.ttsGpuAdvice({ tts25_gpu_status: status }), '')
})

// Run the real Studio recovery bindings without booting the rest of the workbench.
const source = readFileSync(new URL('../src/useStudio.js', import.meta.url), 'utf8')
const recovery = source.slice(source.indexOf('  const localTtsAdvice ='), source.indexOf('  async function retryStudioClusterTts('))
function setup(kind) {
  const sent = [], confirms = []
  const wrong = { id: 'unrelated' }, current = structuredClone(local)
  if (kind === 'dynamic') Object.assign(current.request, { dynamic_video: true, _step_mode_stage: 'audio_running' })
  if (kind === 'audio') current.request.module1_only = true
  const creationDefaults = { skip_tts: false, tts_speed: 1, tts_volume: 1, tts_pitch: 0, tts_emotion: '', tts_emotion_weight: .65,
    cluster_voice_id: '', cluster_voice_type: 'preset', qwen_tts_voice: 'Elias', qwen_tts_instructions: '', drama3_reference_text: '', tts_parallelism: 1 }
  const w = {
    activeJob: ref(kind === 'audio' ? wrong : current), module1Job: ref(kind === 'audio' ? current : wrong),
    session: ref({ user: { id: 1 } }), health: ref({ tts25_online: true, drama3_online: true }),
    form: reactive({ ...creationDefaults, script: 'unrelated text', cluster_voice_id: 'unrelated-id', api_key: 'do-not-forward' }),
    resumingGeneration: ref(false), cloudBusy: ref(false), cloudSession: ref({ authenticated: true }),
    cloudReady: ref(true), cloudVoiceUploading: ref(false), effectiveCloudVoice: ref({ type: 'preset', id: 'voice_09.wav' }),
    ttsEngine: ref('qwen'), apiKeyStatus: ref({ qwen_tts: { configured: true } }), qwenFormWarning: ref(''),
    drama3ReferenceBusy: ref(false), ttsVoiceUploading: ref(false), markVoiceContext() {}, restoreSavedTtsVoiceLabel() {},
    prepareCompletionAlerts() {}, async refresh() {},
  }
  const deps = {
    w, ...helpers, qwenCostNote, computed, ref, watch, creationDefaults,
    studioProjectId: ref(local.id), studioJob: kind === 'audio' ? w.module1Job : w.activeJob,
    studioDrawer: ref(''), studioPage: ref('editor'), studioError: ref(''), studioBusy: ref(false),
    window: { confirm(message) { confirms.push(message); return confirms.length > 1 } },
    api: { async resumeJobWithTts(id, body) { sent.push([id, body]); return { id, status: 'queued' } },
      async resumeJob(id) { sent.push([id]); return { id, status: 'queued' } } },
  }
  const bindings = new Function(...Object.keys(deps), recovery + 'return {openTtsSwitch, retryDisplayedTts, ttsSwitchProblem}')(...Object.values(deps))
  return { ...bindings, ...deps, sent, confirms }
}

for (const kind of ['video', 'dynamic', 'audio']) test(kind + ': original ID, explicit consent, selected voice and no duplicate on double click', async () => {
  const { openTtsSwitch, retryDisplayedTts, w, studioJob, studioProjectId, sent, confirms } = setup(kind)
  openTtsSwitch()
  assert.equal(w.form.cluster_voice_id, '')
  await retryDisplayedTts(true)
  assert.equal(confirms.length, 0)
  w.ttsEngine.value = 'cluster'
  await retryDisplayedTts(true)
  assert.match(confirms[0], /本地 GPU.*→ 集群 GPU.*\n音色：voice_09.wav\n.*扣除积分/)
  assert.deepEqual(sent, [])
  studioProjectId.value = 'different'
  await retryDisplayedTts(true)
  assert.equal(confirms.length, 1)
  studioProjectId.value = local.id
  await Promise.all([retryDisplayedTts(true), retryDisplayedTts(true)])
  assert.deepEqual(sent, [[local.id, { expected_tts_engine: 'indextts25', confirm_remote_tts: true, parameters: {
    tts_engine: 'cluster', tts_speed: 1.1, tts_volume: 1, tts_pitch: 0, tts_emotion: null, tts_emotion_weight: .65,
    cluster_voice_id: 'voice_09.wav', cluster_voice_type: 'preset',
  } }]])
  assert.equal(studioJob.value.status, 'queued')
  assert.equal((kind === 'audio' ? w.activeJob : w.module1Job).value.id, 'unrelated')
  assert.equal(w.form.cluster_voice_id, 'unrelated-id')
})

test('old-engine resume still sends only the displayed ID; close does not submit', async () => {
  const { openTtsSwitch, retryDisplayedTts, w, studioDrawer, sent } = setup('audio')
  openTtsSwitch()
  w.ttsEngine.value = 'cluster'
  studioDrawer.value = ''
  await retryDisplayedTts(true)
  assert.deepEqual(sent, [])
  await retryDisplayedTts()
  assert.deepEqual(sent, [[local.id]])
})

test('missing credentials and unsettled voices block switching before confirmation', async () => {
  const { openTtsSwitch, retryDisplayedTts, w, sent, confirms } = setup('video')
  openTtsSwitch()
  w.ttsEngine.value = 'cluster'
  w.cloudSession.value.authenticated = false
  await retryDisplayedTts(true)
  w.cloudSession.value.authenticated = true
  w.cloudBusy.value = true
  await retryDisplayedTts(true)
  w.ttsEngine.value = 'qwen'
  w.apiKeyStatus.value.qwen_tts.configured = false
  await retryDisplayedTts(true)
  w.ttsEngine.value = 'drama3'
  await retryDisplayedTts(true)
  assert.deepEqual([sent, confirms], [[], []])
})

for (const engine of ['drama3', 'qwen', 'indextts25']) test('cluster → ' + engine + ' submits only the chosen voice type', async () => {
  const { openTtsSwitch, retryDisplayedTts, studioJob, w, sent } = setup('video')
  studioJob.value.request.tts_engine = 'cluster'
  openTtsSwitch()
  w.ttsEngine.value = engine
  w.form.drama3_reference_text = 'test reference'
  await retryDisplayedTts(true) // cancel
  await retryDisplayedTts(true) // confirm
  assert.equal(sent.length, 1)
  const [, { parameters, confirm_remote_tts, expected_tts_engine }] = sent[0]
  assert.equal(expected_tts_engine, 'cluster')
  assert.equal(confirm_remote_tts, engine === 'qwen')
  assert.equal(parameters.tts_engine, engine)
  assert.equal('qwen_tts_voice' in parameters, engine === 'qwen')
  assert.equal('drama3_reference_text' in parameters, engine === 'drama3')
  assert.equal('tts_voice_id' in parameters, engine !== 'qwen')
  assert.equal('cluster_voice_id' in parameters, false)
})

test('switch API never falls back to plain resume on old service', async t => {
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, '/api/jobs/x/resume-with-tts')
    assert.equal(options.method, 'POST')
    return new Response('{"detail":"old server"}', { status: 404 })
  })
  await assert.rejects(api.resumeJobWithTts('x', {}), /old server/)
  assert.equal(fetch.mock.callCount(), 1)
})
