// node frontend/tests/realita-studio.mjs — Vue compilation and in-memory API only.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { computed, ref } from 'vue'
import { compileScript, compileStyle, compileTemplate, parse } from '@vue/compiler-sfc'

function source(name) {
  return readFileSync(new URL('../src/' + name, import.meta.url), 'utf8')
}
const component = 'components/RealitaStudio.vue'
const setup = parse(source(component)).descriptor.scriptSetup.content.replace(/^import .*$/gm, '')
test('the standalone studio stays local, gated and lazy, and compiles in the existing shell', () => {
  const shell = source('Studio.vue')
  assert.match(shell, /defineAsyncComponent\(\(\) => import\('\.\/components\/RealitaStudio.vue'\)\)/)
  assert.match(shell, /v-if="health.realita_lab === true && session.user"[^>]+studioPage='realita'/)
  assert.match(shell, /<RealitaStudio v-else-if="studioPage==='realita' && health.realita_lab === true && session.user"/)
  assert.equal(shell.match(/数字人工作室/g).length, 2)
  assert.doesNotMatch(source(component), /数字人实验室|最长 5 秒|试生成/)
  for (const filename of ['Studio.vue', component]) {
    const { descriptor, errors } = parse(source(filename), { filename })
    assert.deepEqual(errors, [])
    const script = compileScript(descriptor, { id: 'test' })
    const template = compileTemplate({ filename, id: 'test', source: descriptor.template.content,
      compilerOptions: { bindingMetadata: script.bindings } })
    assert.deepEqual(template.errors, [])
    if (filename === component) {
      assert.deepEqual(compileStyle({ filename, source: descriptor.styles[0].content, id: 'test', scoped: true }).errors, [])
    }
  }
})

const running = { id: 'abc', status: 'running', stage: '正在生成' }
function lab() {
  let mount, unmount, timer
  const calls = [], revoked = []
  const fixture = {
    status: { ready: true, profile: 'c', gpu: { available: true }, jobs: [], busy: false },
    preflight: { duration: 60, target_frames: 1440, width: 1056, height: 1408, can_generate: true },
    terms: true, termsChecks: 0,
    job: running,
  }
  const mock = async (path, options) => {
    assert.ok(options.signal && !options.signal.aborted)
    calls.push([path, options])
    if (path === '/api/realita/status') return fixture.status
    if (path === '/api/editor/uploads') return { asset: { id: options.body.get('file').name } }
    if (path === '/api/realita/preflight') return fixture.preflight
    if (path === '/api/realita/jobs') return running
    if (path === '/api/realita/jobs/abc/cancel') return { ...running, status: 'canceling' }
    if (path === '/api/realita/jobs/abc') return fixture.job
    throw Error(path)
  }
  const context = {
    ref, computed, onMounted(fn) { mount = fn }, onUnmounted(fn) { unmount = fn },
    URL: { createObjectURL: file => 'blob:' + file.name, revokeObjectURL: url => revoked.push(url) },
    setTimeout(fn) { assert.equal(timer, undefined); timer = fn; return 1 },
    clearTimeout() { timer = undefined },
    requestJSON: mock,
    ensureH3Terms() { fixture.termsChecks++; return fixture.terms },
  }
  const panel = new Function(...Object.keys(context), setup +
    '\nreturn { choose, sources, rights, exclusive, check, canGenerate, selected, error, needsRefresh, refresh, preflight, generate, cancel, prompt, progress, clip, format, changeSize, changeAspect, tiers }'
  )(...Object.values(context))
  const pick = (index, name) => panel.choose(panel.sources[index], { files: [new File(['content'], name)] })
  return { ...panel, fixture, calls, revoked, mount, unmount, pick,
    tick() { const fn = timer; timer = undefined; return fn() },
    stopped() { assert.equal(timer, undefined) },
    async prepare() {
      pick(0, 'person.png')
      pick(1, 'voice.wav')
      await panel.preflight()
      assert.equal(calls.length, 1, 'no upload without consent')
      panel.rights.value = true
      await panel.preflight()
    },
  }
}

const portrait = { id: 'portrait_hd', ratio: '3:4', tier: '高清', width: 1056, height: 1408, base_width: 576, base_height: 768 }
const portraitLite = { id: 'portrait_lite', ratio: '3:4', tier: '轻量', width: 768, height: 1024, base_width: 384, base_height: 512 }
const landscape = { id: 'landscape_hd', ratio: '16:9', tier: '高清', width: 1536, height: 864, base_width: 1024, base_height: 576 }
const small = { id: 'landscape_lite', ratio: '16:9', tier: '轻量', width: 1024, height: 576, base_width: 512, base_height: 288 }
const vertical = { id: 'vertical_lite', ratio: '9:16', tier: '轻量', width: 576, height: 1024, base_width: 288, base_height: 512 }
function supportsFormats() {
  const p = lab()
  p.fixture.status.sizes = [landscape, portrait, small, vertical, portraitLite]
  p.fixture.status.default_size_id = portrait.id
  p.fixture.preflight.size_id = portrait.id
  return p
}
test('16GB trial starts light even when busy; refresh preserves user choice and never grants GPU access', async () => {
  const p = supportsFormats()
  p.fixture.status.gpu = { available: false, trial16: true }
  Object.assign(p.fixture.preflight, { size_id: portraitLite.id, width: 768, height: 1024 })
  await p.mount()
  assert.equal(p.format.value.id, portraitLite.id)
  await p.prepare()
  p.exclusive.value = true
  await p.generate()
  assert.equal(p.calls.at(-1)[0], '/api/realita/preflight')
  assert.equal(p.fixture.termsChecks, 0)
  p.fixture.status = { ...p.fixture.status, gpu: { available: true, trial16: true } }
  await p.refresh()
  assert.equal(p.canGenerate.value, false)
  p.changeAspect('16:9')
  assert.equal(p.format.value.id, small.id)
  p.changeSize(landscape.id)
  await p.refresh()
  assert.equal(p.format.value.id, landscape.id)
  Object.assign(p.fixture.preflight, { size_id: landscape.id, width: 1536, height: 864 })
  await p.preflight()
  p.exclusive.value = true
  await p.generate()
  assert.equal(p.fixture.termsChecks, 1)
  assert.deepEqual(JSON.parse(p.calls.at(-1)[1].body), {
    image_id: 'person.png', audio_id: 'voice.wav', confirm_rights: true, exclusive_gpu: true, size_id: landscape.id,
  })
  p.unmount()
})

test('16GB default needs an explicit backend flag and a supported light preset', async () => {
  for (const trial16 of [undefined, false, 'true', true]) {
    const p = supportsFormats()
    p.fixture.status.default_size_id = landscape.id
    p.fixture.status.gpu = { available: true, free_mib: 15000, trial16 }
    await p.mount()
    assert.equal(p.format.value.id, trial16 === true ? small.id : landscape.id)
    p.unmount()
  }
  const p = lab()
  p.fixture.status.gpu.trial16 = true
  await p.mount()
  await p.prepare()
  assert.equal(p.format.value.width, 1056)
  assert.equal('size_id' in JSON.parse(p.calls.at(-1)[1].body), false)
  p.unmount()
})

test('screen format follows server defaults, changing it revokes checks but reuses uploads', async () => {
  const p = supportsFormats()
  await p.mount()
  await p.prepare()
  assert.equal(p.format.value.id, portrait.id)
  assert.equal(JSON.parse(p.calls.at(-1)[1].body).size_id, portrait.id)
  p.exclusive.value = true
  assert.equal(p.canGenerate.value, true)
  p.changeAspect('16:9')
  assert.deepEqual(p.tiers.value.map(s => s.id), [landscape.id, small.id])
  assert.equal(p.format.value.id, landscape.id)
  assert.equal(p.exclusive.value, false)
  assert.equal(p.check.value, null)
  p.changeSize(small.id)
  p.changeAspect('9:16')
  p.changeSize('forged')
  assert.equal(p.format.value.id, vertical.id)
  p.exclusive.value = true
  await p.generate()
  assert.equal(p.fixture.termsChecks, 0)
  await p.preflight()
  assert.equal(p.check.value, null, 'old dimensions may not authorize a new render')
  assert.match(p.error.value, /尺寸/)
  Object.assign(p.fixture.preflight, { width: vertical.width, height: vertical.height, size_id: vertical.id })
  await p.preflight()
  assert.equal(JSON.parse(p.calls.at(-1)[1].body).size_id, vertical.id)
  assert.equal(p.calls.filter(([url]) => url === '/api/editor/uploads').length, 2)
  await p.refresh()
  assert.equal(p.format.value.id, vertical.id)
  p.exclusive.value = true
  const start = p.generate()
  p.changeSize(portrait.id)
  await start
  assert.equal(p.calls.at(-1)[0], '/api/realita/jobs')
  assert.equal(JSON.parse(p.calls.at(-1)[1].body).size_id, vertical.id)
  p.unmount()
})

test('checking locks output selection, and a backend change requires a new preflight', async () => {
  const p = supportsFormats()
  await p.mount()
  await p.prepare()
  const checking = p.preflight()
  p.changeAspect('9:16')
  await checking
  assert.equal(p.format.value.id, portrait.id)
  assert.equal(p.check.value.size_id, portrait.id)
  p.fixture.status.sizes = [small]
  p.fixture.status.default_size_id = small.id
  await p.refresh()
  assert.equal(p.check.value, null)
  assert.equal(p.format.value.id, small.id)
  Object.assign(p.fixture.preflight, { width: small.width, height: small.height, size_id: 'stale' })
  await p.preflight()
  assert.equal(p.check.value, null, 'dimensions alone do not identify a rendering preset')
  p.unmount()
})

test('consent, asset reuse, independent GPU permission, no duplicate generation, terminal poll', async () => {
  const p = lab()
  await p.mount()
  await p.prepare()
  await p.preflight()
  assert.equal(p.fixture.termsChecks, 0)
  assert.equal(p.calls.filter(([url]) => url === '/api/editor/uploads').length, 2)
  const assets = { image_id: 'person.png', audio_id: 'voice.wav', confirm_rights: true }
  assert.deepEqual(JSON.parse(p.calls.at(-1)[1].body), assets)
  assert.equal(p.canGenerate.value, false)
  p.exclusive.value = true
  assert.equal(p.canGenerate.value, true)
  await Promise.all([p.generate(), p.generate()])
  assert.equal(p.fixture.termsChecks, 1)
  assert.deepEqual(JSON.parse(p.calls.at(-1)[1].body), { ...assets, exclusive_gpu: true })
  assert.equal(p.calls.filter(([url]) => url === '/api/realita/jobs').length, 1)
  assert.equal(p.canGenerate.value, false)
  p.fixture.job = { ...running, status: 'completed' }
  await p.tick()
  assert.equal(p.selected.value.status, 'completed')
  assert.equal(p.calls.filter(([url]) => url === '/api/realita/status').length, 1)
  p.stopped()
  p.pick(1, 'new.mp3')
  assert.equal(p.rights.value, false)
  assert.equal(p.check.value, null)
  p.unmount()
  assert.deepEqual(p.revoked, ['blob:voice.wav', 'blob:person.png', 'blob:new.mp3'])
})

test('preparation stays independent of generation eligibility', async () => {
  for (const patch of [{ ready: false }, { busy: true }, { gpu: { available: false } }, { profile: undefined },
    { duration: 60.01 }, { duration: 0 }, { can_generate: false }]) {
    const p = lab()
    Object.assign(p.fixture.status, patch)
    Object.assign(p.fixture.preflight, patch)
    await p.mount()
    await p.prepare()
    p.exclusive.value = true
    await p.generate()
    assert.equal(p.calls.at(-1)[0], '/api/realita/preflight')
    assert.equal(p.fixture.termsChecks, 0)
    p.unmount()
  }
})

test('custom direction is for generation only; declined terms block jobs and consume the GPU consent', async () => {
  const p = lab()
  await p.mount()
  p.prompt.value = '  轻轻点头  '
  await p.prepare()
  assert.ok(!('prompt' in JSON.parse(p.calls.at(-1)[1].body)))
  p.exclusive.value = true
  p.fixture.terms = false
  await p.generate()
  assert.equal(p.exclusive.value, false)
  assert.equal(p.calls.at(-1)[0], '/api/realita/preflight')
  p.fixture.terms = true
  p.exclusive.value = true
  p.prompt.value = '转'.repeat(501)
  assert.equal(p.canGenerate.value, false)
  p.prompt.value = '  轻轻点头  '
  await p.generate()
  assert.equal(JSON.parse(p.calls.at(-1)[1].body).prompt, '轻轻点头')
  p.unmount()
})

test('leaving during H3 confirmation prevents a late submit', async () => {
  const p = lab()
  await p.mount()
  await p.prepare()
  p.exclusive.value = true
  const submitting = p.generate()
  p.unmount()
  await submitting
  assert.equal(p.calls.at(-1)[0], '/api/realita/preflight')
})

test('progress is optional and bounded; a completed historical clip stays accessible', async () => {
  const p = lab()
  p.fixture.status.jobs = [running]
  await p.mount()
  assert.equal(p.progress.value, null)
  for (const [progress, expected] of [[0, 0], [42.1, 42], [101, 100]]) {
    p.fixture.job = { ...running, progress }
    await p.tick()
    assert.equal(p.progress.value, expected)
  }
  p.fixture.job = { ...running, status: 'completed', duration: 60 }
  await p.tick()
  assert.equal(p.progress.value, null)
  assert.equal(p.clip(p.selected.value), '/api/realita/jobs/abc/clip')
  p.stopped()
  p.unmount()
})

test('recover an active job, ignore superseded polls and dispose without canceling on exit', async () => {
  const p = lab()
  p.fixture.status.jobs = [running]
  p.fixture.status.busy = true
  await p.mount()
  let resolve
  p.fixture.job = new Promise(done => { resolve = done })
  const late = p.tick()
  const signal = p.calls.at(-1)[1].signal
  await p.cancel()
  assert.equal(signal.aborted, true)
  resolve(running)
  await late
  assert.equal(p.selected.value.status, 'canceling')
  p.fixture.job = { ...running, status: 'canceled' }
  await p.tick()
  assert.equal(p.selected.value.status, 'canceled')
  p.stopped()
  await p.refresh()
  const pending = p.tick()
  p.unmount()
  await pending
  assert.equal(p.calls.at(-1)[1].signal.aborted, true)
  assert.equal(p.calls.filter(([url]) => url.endsWith('/cancel')).length, 1)
  p.stopped()
})

test('ambiguous job state stops polling and requires manual recovery', async () => {
  const p = lab()
  p.fixture.status.jobs = [running]
  await p.mount()
  p.fixture.job = null
  await p.tick()
  assert.equal(p.needsRefresh.value, true)
  assert.match(p.error.value, /进度查询已暂停/)
  p.stopped()
  p.fixture.status.jobs = [{ ...running, status: 'completed' }]
  await p.refresh()
  assert.equal(p.needsRefresh.value, false)
  assert.equal(p.selected.value.status, 'completed')
  p.unmount()
})
