// node frontend/tests/realita-studio.mjs — Vue compilation and in-memory API only.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { computed, nextTick, ref, watch } from 'vue'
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
  const calls = [], revoked = [], downloads = [], confirmations = []
  const fixture = {
    status: { ready: true, profile: 'c', gpu: { available: true }, jobs: [], busy: false },
    preflight: { duration: 60, target_frames: 1440, width: 1056, height: 1408, can_generate: true },
    terms: true, termsChecks: 0,
    job: running, logs: { lines: [] }, consent: false, zip: null,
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
    if (path.endsWith('/logs')) return fixture.logs
    throw Error(path)
  }
  const context = {
    ref, computed, watch, onMounted(fn) { mount = fn }, onUnmounted(fn) { unmount = fn },
    window: {
      confirm(text) { confirmations.push(text); return fixture.consent },
      setTimeout(fn) { fn() },
    },
    fetch(path, options) { calls.push([path, options]); return fixture.zip },
    document: {
      body: { appendChild() {} },
      createElement() { return { click() { downloads.push(this.download) }, remove() {} } },
    },
    URL: { createObjectURL: file => 'blob:' + file.name, revokeObjectURL: url => revoked.push(url) },
    setTimeout(fn) { assert.equal(timer, undefined); timer = fn; return 1 },
    clearTimeout() { timer = undefined },
    requestJSON: mock,
    ensureH3Terms() { fixture.termsChecks++; return fixture.terms },
  }
  const panel = new Function(...Object.keys(context), setup +
    '\nreturn { choose, sources, rights, exclusive, check, canGenerate, selected, error, needsRefresh, refresh, preflight, generate, cancel, prompt, progress, clip, format, changeSize, changeAspect, tiers, selectedId, hasDiagnostics, logsOpen, logText, loadLogs, exportDiagnostics, exportMessage, target, changeTarget, changeDimension, sizeError, belowRecommended, previewRatio, changeMode, singleMode, isSingleJob, supportsOutput }'
  )(...Object.values(context))
  const pick = (index, name) => panel.choose(panel.sources[index], { files: [new File(['content'], name)] })
  return { ...panel, fixture, calls, revoked, downloads, confirmations, mount, unmount, pick,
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
const singleSizes = [
  ['portrait_single', '3:4', 576, 768], ['landscape_single', '16:9', 1024, 576],
  ['vertical_single', '9:16', 576, 1024], ['square_single', '1:1', 768, 768],
].map(([id, ratio, width, height]) => ({ id, ratio, tier: '标准', width, height, base_width: width, base_height: height }))
test('single-pass defaults to the current aspect and cannot reuse an identically sized 4+2 preflight', async () => {
  const p = supportsFormats()
  Object.assign(p.fixture.status, { single_sizes: singleSizes, custom_output: true, default_size_id: small.id })
  Object.assign(p.fixture.preflight, { size_id: small.id, width: small.width, height: small.height })
  await p.mount()
  assert.equal(p.singleMode.value, false)
  await p.prepare()
  p.exclusive.value = true
  assert.equal(p.canGenerate.value, true)
  p.changeMode(true)
  assert.equal(p.format.value.id, 'landscape_single')
  assert.equal(p.check.value, null)
  assert.equal(p.exclusive.value, false)
  assert.equal(p.supportsOutput.value, false)
  p.changeTarget('1080p')
  p.changeSize(landscape.id)
  assert.equal(p.format.value.id, 'landscape_single')
  await p.preflight()
  assert.match(p.error.value, /尺寸/)
  assert.equal(p.check.value, null)
  p.fixture.preflight = { ...p.fixture.preflight, size_id: 'landscape_single' }
  const checking = p.preflight()
  p.changeMode(false)
  await checking
  assert.equal(p.check.value.size_id, 'landscape_single')
  await p.refresh()
  assert.equal(p.format.value.id, 'landscape_single')
  assert.equal(p.isSingleJob(p.check.value), true)
  assert.equal(p.isSingleJob({ size_id: small.id }), false)
  p.exclusive.value = true
  await p.generate()
  assert.equal(p.calls.at(-1)[0], '/api/realita/jobs')
  assert.deepEqual(JSON.parse(p.calls.at(-1)[1].body), {
    image_id: 'person.png', audio_id: 'voice.wav', confirm_rights: true,
    exclusive_gpu: true, size_id: 'landscape_single',
  })
  assert.equal(p.calls.filter(([url]) => url === '/api/editor/uploads').length, 2)
  p.unmount()
})

test('4+2 remembers custom dimensions, old servers never receive single-pass IDs', async () => {
  const p = supportsFormats()
  p.fixture.status.custom_output = true
  await p.mount()
  p.changeTarget('720p')
  p.changeMode(true)
  assert.equal(p.format.value.id, 'custom_1280x720')
  p.fixture.status = { ...p.fixture.status, single_sizes: singleSizes }
  await p.refresh()
  p.changeMode(true)
  assert.equal(p.target.value, null)
  assert.equal(p.format.value.id, 'landscape_single')
  for (const size of singleSizes) {
    p.changeAspect(size.ratio)
    assert.equal(p.format.value.id, size.id)
    assert.equal(p.tiers.value.length, 1)
    assert.equal(p.previewRatio.value, size.width / size.height)
  }
  await p.refresh()
  p.changeMode(false)
  assert.equal(p.format.value.id, 'custom_1280x720')
  p.changeMode(true)
  p.pick(0, 'person.png')
  p.pick(1, 'voice.wav')
  p.rights.value = true
  Object.assign(p.fixture.preflight, { size_id: 'landscape_single', width: 1024, height: 576 })
  await p.preflight()
  assert.ok(p.check.value)
  p.exclusive.value = true
  p.fixture.status = { ...p.fixture.status, single_sizes: undefined }
  await p.refresh()
  assert.equal(p.format.value.id, 'custom_1280x720')
  assert.equal(p.singleMode.value, false)
  assert.equal(p.exclusive.value, false)
  assert.equal(p.check.value, null)
  p.changeSize('portrait_single')
  await p.preflight()
  assert.equal(JSON.parse(p.calls.at(-1)[1].body).size_id, 'custom_1280x720')
  p.unmount()
})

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

test('free VRAM below 14 GiB is advisory; only backend eligibility controls the GPU', async () => {
  for (const free of [0, 8192, 14335, 14336]) {
    const p = supportsFormats()
    p.fixture.status.gpu = { available: true, low_vram: true, free_mib: free }
    Object.assign(p.fixture.preflight, { size_id: portraitLite.id, width: 768, height: 1024 })
    await p.mount()
    assert.equal(p.belowRecommended.value, free < 14336)
    assert.equal(p.format.value.id, portraitLite.id)
    await p.prepare()
    p.exclusive.value = true
    assert.equal(p.canGenerate.value, true)
    p.fixture.status = { ...p.fixture.status, gpu: { available: false, low_vram: true, free_mib: free } }
    await p.refresh()
    p.exclusive.value = true
    assert.equal(p.canGenerate.value, false)
    p.unmount()
  }
})

test('custom dimensions are opt-in and invalid inputs cannot upload or use earlier checks', async () => {
  const p = supportsFormats()
  await p.mount()
  p.changeTarget('manual')
  assert.equal(p.target.value, null)
  p.fixture.status = { ...p.fixture.status, custom_output: true }
  await p.refresh()
  for (const [id, width, height] of [['720p',1280,720], ['1080p',1920,1080], ['720p-vertical',720,1280],
    ['1080p-vertical',1080,1920], ['square',1024,1024]]) {
    p.changeTarget(id)
    assert.equal(p.format.value.id, `custom_${width}x${height}`)
    assert.equal(p.previewRatio.value, width / height)
  }
  p.changeTarget('manual')
  p.pick(0, 'avatar.png')
  p.pick(1, 'audio.wav')
  p.rights.value = true
  for (const [w,h] of [['',720], [256,254], [1922,1080], [1279,720], [512,513], [512.5,512],
    [1920,1082], [256,514], [514,256], [1442,1440]]) {
    p.changeDimension('width', w)
    p.changeDimension('height', h)
    assert.ok(p.sizeError.value)
    await p.preflight()
  }
  assert.equal(p.calls.length, 2, 'no upload for an invalid size')
  for (const [width,height] of [[256,512],[512,256],[1440,1440]]) {
    p.changeDimension('width', String(width))
    p.changeDimension('height', String(height))
    assert.equal(p.sizeError.value, '')
  }
  const requested = { size_id: 'custom_1440x1440', width: 1440, height: 1440 }
  Object.assign(p.fixture.preflight, requested, { native_width: 1024, native_height: 1024 })
  const checking = p.preflight()
  p.changeDimension('width', 666)
  p.changeTarget('native')
  await checking
  assert.equal(p.check.value.size_id, requested.size_id)
  p.exclusive.value = true
  assert.equal(p.canGenerate.value, true)
  p.changeDimension('width', 1441)
  assert.equal(p.check.value, null)
  assert.equal(p.exclusive.value, false)
  p.changeTarget('native')
  assert.equal(p.format.value.id, portrait.id)
  p.unmount()
})

test('target and native pixels are distinct; API accepts only the verified size_id', async () => {
  const p = supportsFormats()
  p.fixture.status.custom_output = true
  await p.mount()
  p.changeTarget('1080p-vertical')
  Object.assign(p.fixture.preflight, { size_id: 'custom_1080x1920', width: 896, height: 1536,
    native_width: 896, native_height: 1536 })
  await p.prepare()
  assert.equal(p.check.value, null)
  Object.assign(p.fixture.preflight, { width: 1080, height: 1920 })
  await p.preflight()
  await p.refresh()
  assert.equal(p.check.value.size_id, 'custom_1080x1920')
  assert.equal(p.format.value.ratio, '9:16')
  p.exclusive.value = true
  await p.generate()
  assert.deepEqual(JSON.parse(p.calls.at(-1)[1].body), {
    image_id: 'person.png', audio_id: 'voice.wav', confirm_rights: true,
    exclusive_gpu: true, size_id: 'custom_1080x1920',
  })
  p.fixture.status = { ...p.fixture.status, custom_output: false }
  await p.refresh()
  assert.equal(p.target.value, null)
  assert.equal(p.check.value, null)
  assert.equal(p.format.value.id, portrait.id)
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

const failed = { id: 'abc', status: 'failed', diagnostics_available: true, last_stage: '高清细化' }
const zip = () => new Response('test', { headers: { 'content-type': 'application/zip' } })

test('a restored failure opens sanitized logs on demand and requires consent for a local ZIP', async () => {
  const p = lab()
  p.fixture.status.jobs = [failed]
  await p.mount()
  assert.equal(p.calls.length, 1)
  assert.equal(p.hasDiagnostics.value, true)
  p.fixture.logs = { lines: ['开始', '高清细化', '失败'] }
  await p.loadLogs()
  assert.equal(p.calls.at(-1)[0], '/api/realita/jobs/abc/logs')
  assert.equal(p.logText.value, '开始\n高清细化\n失败')
  await p.exportDiagnostics()
  assert.match(p.confirmations[0], /脱敏.*不包含原图、音频、视频或提示词.*不会自动上传/)
  assert.equal(p.calls.length, 2)
  p.fixture.consent = true
  p.fixture.zip = zip()
  await Promise.all([p.exportDiagnostics(), p.exportDiagnostics()])
  assert.equal(p.calls.length, 3)
  assert.equal(p.calls.at(-1)[0], '/api/realita/jobs/abc/diagnostics')
  assert.deepEqual(p.downloads, ['OCV-Realita-abc.zip'])
  assert.equal(p.revoked.length, 1)
  assert.match(p.exportMessage.value, /未上传/)
  assert.ok(p.calls.every(([, options]) => !options.method && !options.body))
  p.stopped()
  p.unmount()
})

test('old records do not fetch unavailable logs or inherit late responses from another task', async () => {
  const p = lab()
  p.fixture.status.jobs = [failed, { id: 'prior', status: 'completed' }]
  await p.mount()
  let finishLog, finishZip
  p.fixture.logs = new Promise(done => { finishLog = done })
  p.fixture.zip = new Promise(done => { finishZip = done })
  p.fixture.consent = true
  const requests = [p.loadLogs(), p.exportDiagnostics()]
  p.selectedId.value = 'prior'
  assert.equal(p.hasDiagnostics.value, false)
  assert.ok(p.calls.slice(1).every(([, options]) => options.signal.aborted))
  finishLog({ lines: ['old log'] })
  finishZip(zip())
  await Promise.all(requests)
  assert.equal(p.logsOpen.value, false)
  assert.equal(p.logText.value, '')
  assert.equal(p.exportMessage.value, '')
  assert.equal(p.downloads.length, 0)
  await p.loadLogs()
  await p.exportDiagnostics()
  assert.equal(p.calls.length, 3)
  assert.equal(p.confirmations.length, 1)
  p.unmount()
})

test('log and ZIP errors cannot interrupt a running task; open logs refresh on failure', async () => {
  const p = lab()
  p.fixture.status.jobs = [{ ...running, diagnostics_available: true }]
  await p.mount()
  await p.exportDiagnostics()
  assert.equal(p.confirmations.length, 0)
  p.fixture.logs = { lines: [{}] }
  await p.loadLogs()
  assert.match(p.logText.value, /无法读取日志/)
  p.fixture.logs = { lines: ['已停止'] }
  p.fixture.job = failed
  await p.tick()
  await nextTick()
  assert.equal(p.logText.value, '已停止')
  p.fixture.consent = true
  p.fixture.zip = new Response('<html>login</html>')
  await p.exportDiagnostics()
  assert.match(p.exportMessage.value, /导出失败/)
  assert.equal(p.error.value, '')
  assert.equal(p.downloads.length, 0)
  assert.equal(p.needsRefresh.value, false)
  p.stopped()
  p.unmount()
})
