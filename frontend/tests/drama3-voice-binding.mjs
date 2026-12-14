// Real useWorkspace state and watchers; fetch is faked with delayed answers, no OCV process is needed.
// - Restoring drafts/presets never clears a transcript; only an explicit voice choice does.
// - Late answers (transcription, upload, label lookup) never override a newer choice.
// - The preview always plays the voice in use.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'

const root = fileURLToPath(new URL('../', import.meta.url))
const store = new Map()
globalThis.localStorage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) }
globalThis.window = globalThis.window || { addEventListener() {}, removeEventListener() {}, location: { href: 'http://127.0.0.1/', search: '' }, localStorage: globalThis.localStorage }
globalThis.Audio = class { constructor(src) { this.src = src; this.paused = true } pause() { this.paused = true } play() { this.paused = false; return Promise.resolve() } addEventListener() {} }

const waiting = {}
const reply = (key, payload) => waiting[key]({ ok: true, status: 200, json: async () => payload, text: async () => JSON.stringify(payload) })
globalThis.fetch = async (url, options = {}) => {
  const path = String(url)
  if (path.includes('/api/tts/reference-text')) return new Promise((resolve) => { waiting.transcribe = resolve })
  if (path.endsWith('/api/editor/uploads') && options.method === 'POST') return new Promise((resolve) => { waiting.upload = resolve })
  if (path.endsWith('/api/editor/uploads')) return new Promise((resolve) => { waiting.list = resolve })
  return { ok: true, status: 200, json: async () => ({}), text: async () => '{}' }
}
const tick = () => new Promise((resolve) => setTimeout(resolve, 0))
const preview = (id) => `/api/tts/voice-presets/${encodeURIComponent(id)}/audio`

const server = await createServer({ root, configFile: false, logLevel: 'error', server: { middlewareMode: true, hmr: false }, optimizeDeps: { noDiscovery: true, include: [] } })
try {
  const { useWorkspace } = await server.ssrLoadModule('/src/useWorkspace.js')
  const w = useWorkspace()
  w.settings.value = { tts: { presets: [{ id: 'ocv:a', name: 'A', gender: '男' }, { id: 'ocv:b', name: 'B', gender: '女' }] } }

  // First load: the default voice has a working preview.
  w.form.tts_voice_id = 'ocv:a'
  await tick()
  assert.equal(w.ttsVoicePreviewUrl.value, preview('ocv:a'))

  // Two drafts, different voices, same standard script: opening B after A keeps B's transcript.
  const script = '大家好，这是同一段标准口播。'
  w.form.drama3_reference_text = script
  await tick()
  w.form.tts_voice_id = 'ocv:b'            // restore of draft B sets its own voice + the same text
  w.form.drama3_reference_text = script
  await tick()
  assert.equal(w.form.drama3_reference_text, script)
  w.form.tts_voice_id = 'ocv:a'            // a preset that only brings a voice keeps the text too
  await tick()
  assert.equal(w.form.drama3_reference_text, script)
  assert.equal(w.ttsVoicePreviewUrl.value, preview('ocv:a'))

  // An explicit choice in the picker clears the transcript written for the previous voice.
  w.selectTtsVoicePreset('ocv:b')
  await tick()
  assert.equal(w.form.drama3_reference_text, '')
  assert.equal(w.ttsVoicePreviewUrl.value, preview('ocv:b'))

  // B starts transcribing -> user picks A and types -> the late answer for B is not applied.
  const job = w.transcribeDrama3Reference()
  await tick()
  w.selectTtsVoicePreset('ocv:a')
  await tick()
  w.form.drama3_reference_text = 'A 的原话'
  await tick()
  reply('transcribe', { text: 'B 的原话' })
  await job
  await tick()
  assert.equal(w.form.drama3_reference_text, 'A 的原话')
  assert.match(w.drama3ReferenceMessage.value, /没有填入/)

  // Slow upload of voice C, meanwhile the user picks B and writes B's words: the upload must not win.
  const upload = w.uploadTtsVoice({ target: { files: [new File(['RIFF'], 'c.wav')], value: '' } })
  await tick()
  w.selectTtsVoicePreset('ocv:b')
  await tick()
  w.form.drama3_reference_text = 'B 的原话'
  await tick()
  reply('upload', { asset: { id: '9_c.wav', name: 'c.wav', kind: 'audio', url: '/api/editor/uploads/9_c.wav' } })
  await upload
  await tick()
  assert.equal(w.form.tts_voice_id, 'ocv:b')
  assert.equal(w.form.drama3_reference_text, 'B 的原话')
  assert.equal(w.ttsVoicePreviewUrl.value, preview('ocv:b'))
  assert.match(w.ttsVoiceUploadError.value, /没有切换/)

  // An upload that finishes undisturbed is selected (and clears the old transcript).
  const quiet = w.uploadTtsVoice({ target: { files: [new File(['RIFF'], 'd.wav')], value: '' } })
  await tick()
  reply('upload', { asset: { id: '10_d.wav', name: 'd.wav', kind: 'audio', url: '/api/editor/uploads/10_d.wav' } })
  await quiet
  await tick()
  assert.equal(w.form.tts_voice_id, 'upload:10_d.wav')
  assert.equal(w.form.drama3_reference_text, '')
  assert.equal(w.ttsVoicePreviewUrl.value, '/api/editor/uploads/10_d.wav')

  // Restoring a preset with uploaded voice E: the asset list answers late, after the user picked A.
  w.editorAssets.value = []
  w.form.tts_voice_id = 'upload:11_e.wav'
  await tick()
  const label = w.restoreSavedTtsVoiceLabel()
  await tick()
  w.selectTtsVoicePreset('ocv:a')
  await tick()
  reply('list', { assets: [{ id: '11_e.wav', name: 'e.wav', url: '/api/editor/uploads/11_e.wav' }] })
  await label
  await tick()
  assert.equal(w.form.tts_voice_id, 'ocv:a')
  assert.equal(w.ttsVoicePreviewUrl.value, preview('ocv:a'))

  // A classic sample voice has no preview file.
  w.form.tts_voice_id = 'voice_05.wav'
  await tick()
  assert.equal(w.ttsVoicePreviewUrl.value, '')
  console.log('Voice/transcript restore, explicit choice and late answers: passed')
} finally {
  await server.close()
}
