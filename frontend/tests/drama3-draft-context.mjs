// Real useStudio draft navigation + useWorkspace; fetch answers are delayed by hand, no OCV process.
// An upload or transcription started in draft A must never change draft B — also when A and B use the
// same voice and the same text — neither on screen nor in the auto-saved draft. Of two uploads in a
// row, the last one the user started is the one that counts.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const root = fileURLToPath(new URL('../', import.meta.url))
const store = new Map()
globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) }
globalThis.sessionStorage = { getItem: () => null, setItem() {}, removeItem() {} }
globalThis.window = globalThis.window || { addEventListener() {}, removeEventListener() {}, location: { href: 'http://127.0.0.1/', search: '' }, localStorage: globalThis.localStorage }
globalThis.Audio = class { constructor(src) { this.src = src; this.paused = true } pause() { this.paused = true } play() { this.paused = false; return Promise.resolve() } addEventListener() {} }

const waiting = { upload: [], transcribe: [], preset: [], list: [] }
const answer = (resolve, payload) => resolve({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) })
globalThis.fetch = async (url, options = {}) => {
  const path = String(url)
  if (path.includes('/api/tts/reference-text')) return new Promise((resolve) => waiting.transcribe.push(resolve))
  if (path.endsWith('/api/editor/uploads') && options.method === 'POST') return new Promise((resolve) => waiting.upload.push(resolve))
  if (path.includes('/api/parameter-presets/')) return new Promise((resolve) => waiting.preset.push(resolve))
  if (path.endsWith('/api/editor/uploads') && waiting.holdList) return new Promise((resolve) => waiting.list.push(resolve))
  return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' }
}
const tick = () => new Promise((resolve) => setTimeout(resolve, 0))
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const upload = (name) => ({ target: { files: [new File(['RIFF'], name)], value: '' } })

const server = await createServer({ root, configFile: false, logLevel: 'error', server: { middlewareMode: true, hmr: false }, optimizeDeps: { noDiscovery: true, include: [] } })
try {
  const { useWorkspace } = await server.ssrLoadModule('/src/useWorkspace.js')
  const { useStudio } = await server.ssrLoadModule('/src/useStudio.js')
  const w = useWorkspace()
  const studio = useStudio(w)
  w.settings.value = { tts: { presets: [{ id: 'ocv:a', name: 'A', gender: '男' }] } }
  const draft = (id, text) => ({ id, kind: 'audio', name: id, form: { ...w.form, script: '口播', tts_voice_id: 'ocv:a', drama3_reference_text: text } })
  const saved = (id) => JSON.parse([...store.entries()].find(([key]) => key.includes('draft'))?.[1] || '[]').find((row) => row.id === id)

  // Upload started in draft A, then draft B (same voice) is opened before the upload answers.
  studio.newProject('audio', draft('draft-a', '同一段原话'))
  await sleep(50)
  const pendingA = w.uploadTtsVoice(upload('a.wav'))
  await tick()
  studio.newProject('audio', draft('draft-b', '同一段原话'))
  await sleep(50)
  answer(waiting.upload.shift(), { asset: { id: '1_a.wav', name: 'a.wav', kind: 'audio', url: '/api/editor/uploads/1_a.wav' } })
  await pendingA
  await sleep(900)  // let the draft auto-save run
  assert.equal(w.form.tts_voice_id, 'ocv:a')
  assert.equal(w.form.drama3_reference_text, '同一段原话')
  assert.equal(w.ttsVoiceUploadError.value, '')
  studio.saveDraft?.()
  const savedB = saved('draft-b')
  assert.ok(savedB, 'draft B was auto-saved')
  assert.equal(savedB.form.tts_voice_id, 'ocv:a')
  assert.equal(savedB.form.drama3_reference_text, '同一段原话')

  // Transcription started in draft A, answered after draft B (same voice and text) is open.
  studio.newProject('audio', draft('draft-a', '同一段原话'))
  await sleep(50)
  const pendingT = w.transcribeDrama3Reference()
  await tick()
  studio.newProject('audio', draft('draft-b', '同一段原话'))
  await sleep(50)
  answer(waiting.transcribe.shift(), { text: 'A 的听写结果' })
  await pendingT
  await sleep(900)
  assert.equal(w.form.drama3_reference_text, '同一段原话')
  assert.equal(w.drama3ReferenceMessage.value, '')
  assert.equal(saved('draft-b').form.drama3_reference_text, '同一段原话')

  // Two uploads in a row; the first answers first: the second (last chosen) one wins.
  const first = w.uploadTtsVoice(upload('first.wav'))
  await tick()
  const second = w.uploadTtsVoice(upload('second.wav'))
  await tick()
  answer(waiting.upload.shift(), { asset: { id: '2_first.wav', name: 'first.wav', kind: 'audio' } })
  await first
  await tick()
  assert.equal(w.ttsVoiceUploading.value, true)  // still waiting for the one that counts
  assert.equal(w.form.tts_voice_id, 'ocv:a')
  answer(waiting.upload.shift(), { asset: { id: '3_second.wav', name: 'second.wav', kind: 'audio' } })
  await second
  await tick()
  assert.equal(w.form.tts_voice_id, 'upload:3_second.wav')
  assert.equal(w.ttsVoiceUploading.value, false)
  // "Load preset" clicked in draft A, answered after draft B is open: B (screen and saved draft) unchanged.
  const presetPayload = (name, voice) => ({ name, parameters: { script: `${name} 的正文`, tts_voice_id: voice,
                                                                drama3_reference_text: `${name} 的原话` } })
  studio.newProject('audio', draft('draft-a', 'A 的原话'))
  await sleep(50)
  w.selectedParameterPreset.value = 'p1'
  const loading = w.loadSelectedParameterPreset()
  await tick()
  studio.newProject('audio', draft('draft-b', 'B 的原话'))
  await sleep(50)
  answer(waiting.preset.shift(), presetPayload('p1', 'ocv:z'))
  await loading
  await sleep(900)
  studio.saveDraft?.()
  assert.equal(w.form.script, '口播')
  assert.equal(w.form.tts_voice_id, 'ocv:a')
  assert.equal(w.form.drama3_reference_text, 'B 的原话')
  assert.equal(w.parameterPresetMessage.value, '')
  const keptB = saved('draft-b')
  assert.deepEqual([keptB.form.script, keptB.form.tts_voice_id, keptB.form.drama3_reference_text], ['口播', 'ocv:a', 'B 的原话'])

  // Two preset loads in a row: only the last one requested is applied, whatever order the answers come in.
  w.selectedParameterPreset.value = 'p1'
  const older = w.loadSelectedParameterPreset()
  await tick()
  w.selectedParameterPreset.value = 'p2'
  const newer = w.loadSelectedParameterPreset()
  await tick()
  const [olderAnswer, newerAnswer] = waiting.preset.splice(0, 2)
  answer(newerAnswer, presetPayload('p2', 'ocv:a'))
  await newer
  answer(olderAnswer, presetPayload('p1', 'ocv:z'))
  await older
  await tick()
  assert.equal(w.form.script, 'p2 的正文')
  assert.equal(w.form.drama3_reference_text, 'p2 的原话')
  assert.match(w.parameterPresetMessage.value, /p2/)
  // Reference-image labels: A's late asset list must not relabel draft B's images.
  waiting.holdList = true
  w.editorAssets.value = []
  studio.newProject('audio', { ...draft('draft-a', 'A 的原话'), form: { ...draft('draft-a', 'A 的原话').form, reference_image_ids: ['A-image'] } })
  await sleep(50)
  const labels = w.restoreSavedProtagonistReferenceImageLabel()
  await tick()
  studio.newProject('audio', { ...draft('draft-b', 'B 的原话'), form: { ...draft('draft-b', 'B 的原话').form, reference_image_ids: ['B-image'] } })
  await sleep(50)
  w.referenceImageNames.value = ['B-label']
  answer(waiting.list.shift(), { assets: [{ id: 'A-image', name: 'A-label', kind: 'image' }, { id: 'B-image', name: 'B-label', kind: 'image' }] })
  await labels
  await tick()
  assert.deepEqual(w.referenceImageNames.value, ['B-label'])
  assert.deepEqual(w.form.reference_image_ids, ['B-image'])
  waiting.holdList = false
  console.log('Uploads, transcriptions, preset loads and image labels stay with the draft that started them; last one wins: passed')
} catch (error) {
  console.error(error)
  process.exitCode = 1
} finally {
  await server.close()
  process.exit(process.exitCode || 0)  // the workspace keeps polling timers alive
}
