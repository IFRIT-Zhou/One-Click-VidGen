// node frontend/tests/realita-studio-browser.mjs <Chrome/Edge path>
// Isolated Vue fixture: no OCV server, API proxy, GPU, cloud or user files.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const root = fileURLToPath(new URL('../', import.meta.url))
// Runs in Chromium: real metadata, seeking and playback without relying on user audio.
function chooseFixture(seconds, includeImage = false) {
  const upload = (el, file) => {
    const dt = new DataTransfer()
    dt.items.add(file)
    el.files = dt.files
    el.dispatchEvent(new Event('change', { bubbles: true }))
  }
  const [image, audio] = document.querySelectorAll('.picker input[type=file]')
  if (includeImage) {
    const img = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='
    upload(image, new File([Uint8Array.from(atob(img), c => c.charCodeAt(0))], 'image.png', { type: 'image/png' }))
  }
  const rate = 8000, bytes = seconds * rate * 2
  const wav = new Uint8Array(44 + bytes)
  const header = new DataView(wav.buffer)
  const tag = (offset, value) => wav.set(new TextEncoder().encode(value), offset)
  tag(0, 'RIFF')
  header.setUint32(4, 36 + bytes, true)
  tag(8, 'WAVEfmt ')
  header.setUint32(16, 16, true)
  header.setUint16(20, 1, true) // PCM
  header.setUint16(22, 1, true) // mono
  header.setUint32(24, rate, true)
  header.setUint32(28, rate * 2, true)
  header.setUint16(32, 2, true)
  header.setUint16(34, 16, true)
  tag(36, 'data')
  header.setUint32(40, bytes, true)
  upload(audio, new File([wav], 'silence.wav', { type: 'audio/wav' }))
}
const fixture = {
  name: 'portrait-fixture',
  configureServer(server) {
    server.middlewares.use(async (req, res, next) => {
      if (req.url !== '/studio-test') return next()
      res.setHeader('Content-Type', 'text/html')
      res.end(await server.transformIndexHtml(req.url, `<!doctype html><html lang="zh-CN" data-ocv-theme="dark"><body>
        <div class="studio live-studio"><main id="demo"></main></div>
        <script type="module">
          import { createApp } from 'vue'
          import '/src/style.css'
          import '/src/prototype/prototype.css'
          import '/src/studio.css'
          import '/src/polish.css'
          import Studio from '/src/components/RealitaStudio.vue'
          createApp(Studio).mount('#demo')
        </script></body></html>`))
    })
  },
}
const server = await createServer({ root, configFile: false, plugins: [vue(), fixture],
  cacheDir: '../runtime/temp/vite-realita-test', server: { host: '127.0.0.1', port: 0, hmr: false } })
let browser
try {
  await server.listen()
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  const origin = server.resolvedUrls.local[0]
  const errors = [], submits = [], checks = []
  let occupied = true, coordinated, uploads = 0, supportsSingle = true, supportsControls = true
  let supportsLibrary = false, last = null, inputUploads = 0, sourceMs = 300000
  const bodies = {}, deletes = []
  const inputs = ['image', 'audio'].map(kind => ({
    kind, id: kind + '_saved', name: kind.repeat(35) + (kind === 'image' ? '.png' : '.wav'),
    url: '/api/realita/inputs/' + kind + '_saved',
  }))
  const presets = {
    follow: 'Keep the original framing.',
    wide: 'Wide shot. Keep the entire subject in view.',
    half: 'Fixed half-body shot.',
    close: 'A single continuous close-up.',
  }
  const controls = { prompt_presets: presets, default_seed: 42, max_seed: 4294967295,
    max_duration_ms: 1800000, max_continuous_ms: 154625, max_audio_mib: 512 }
  const sizes = [
    { id: 'portrait_hd', ratio: '3:4', tier: '高清', width: 1056, height: 1408, base_width: 576, base_height: 768 },
    { id: 'portrait_lite', ratio: '3:4', tier: '轻量', width: 768, height: 1024, base_width: 384, base_height: 512 },
    { id: 'landscape_hd', ratio: '16:9', tier: '高清', width: 1536, height: 864, base_width: 1024, base_height: 576 },
    { id: 'landscape_lite', ratio: '16:9', tier: '轻量', width: 1024, height: 576, base_width: 512, base_height: 288 },
    { id: 'vertical_hd', ratio: '9:16', tier: '高清', width: 864, height: 1536, base_width: 576, base_height: 1024 },
    { id: 'vertical_lite', ratio: '9:16', tier: '轻量', width: 576, height: 1024, base_width: 288, base_height: 512 },
  ]
  const singles = [
    ['portrait_single', '3:4', 576, 768], ['landscape_single', '16:9', 1024, 576],
    ['vertical_single', '9:16', 576, 1024], ['square_single', '1:1', 768, 768],
  ].map(([id, ratio, width, height]) => ({ id, ratio, tier: '标准', width, height, base_width: width, base_height: height }))
  const sizeInfo = req => {
    const { size_id } = JSON.parse(req.postData())
    if (size_id === 'custom_1080x1920') return { size_id, width: 1080, height: 1920, native_width: 864, native_height: 1536 }
    const { width, height } = [...sizes, ...singles].find(s => s.id === size_id)
    return { size_id, width, height }
  }
  const running = { id: 'active1', status: 'running', progress: 21, stage: '正在生成画面' }
  page.on('pageerror', e => errors.push(String(e)))
  await page.setRequestInterception(true)
  page.on('request', req => {
    const url = req.url()
    if (url.startsWith('blob:') || url.startsWith('data:')) return req.continue()
    if (!url.startsWith(origin)) return req.abort()
    const route = new URL(url).pathname
    if (!route.startsWith('/api/')) return req.continue()
    const reply = object => req.respond({ contentType: 'application/json', body: JSON.stringify(object) })
    const asset = inputs.find(item => item.url === route)
    if (supportsLibrary && asset) return req.respond({ contentType: asset.kind === 'image' ? 'image/png' : 'audio/wav',
      body: bodies[asset.kind] })
    switch (route) {
      case '/api/realita/status':
        return reply({ profile: 'c', ready: true, busy: false, custom_output: true,
          gpu: { available: !occupied, coordinated, free_mib: 12288, reason: 'WSL 正在运行。' },
          sizes, single_sizes: supportsSingle ? singles : undefined, default_size_id: 'portrait_hd',
          ...(supportsControls && controls),
          ...(supportsLibrary && { input_library: true, can_delete: true, output_dir: 'output/数字人/7' }),
          jobs: deletes.length ? [] : [{ id: 'prior', status: 'completed', size_id: 'vertical_single', width: 576, height: 1024,
            ...(supportsControls && { seed: 123456789, seed_locked: false }) }] })
      case '/api/realita/jobs/prior/clip': return req.respond({ status: 204 })
      case '/api/realita/jobs/prior':
        deletes.push({ method: req.method(), body: JSON.parse(req.postData() || 'null') })
        return reply({ deleted: true, id: 'prior' })
      case '/api/realita/inputs':
        if (!supportsLibrary) errors.push(route)
        if (req.method() === 'GET') return reply({ assets: inputs, last, directory: 'workspace/input/realita/7' })
        return reply({ asset: inputs[inputUploads++], reused: true })
      case '/api/editor/uploads': uploads++; return reply({ asset: { id: 'asset' } })
      case '/api/realita/preflight': {
        const check = JSON.parse(req.postData())
        checks.push(check)
        const { start_ms, duration_ms, auto_split } = check
        if (supportsLibrary) last = { image_id: check.image_id, audio_id: check.audio_id }
        const duration = supportsControls ? (duration_ms ?? ((supportsLibrary ? 1000 : sourceMs) - start_ms)) / 1000 : 60
        return reply({ can_generate: true, duration, target_frames: Math.round(duration * 24), ...sizeInfo(req),
          ...(supportsControls && { start_ms, duration_ms, auto_split, part_count: auto_split ? Math.ceil(duration / 60) : 1 }) })
      }
      case '/api/comfyui/managed/h3-terms': return reply({ accepted: true })
      case '/api/realita/jobs': {
        const job = JSON.parse(req.postData())
        submits.push(job)
        Object.assign(running, sizeInfo(req), supportsControls
          ? { seed_locked: job.seed_locked, seed: job.seed_locked ? job.seed : 7654321 }
          : { seed: undefined, seed_locked: undefined })
        return reply(running)
      }
      case '/api/realita/jobs/active1': return reply(running)
      case '/api/realita/jobs/active1/cancel': return reply({ ...running, status: 'canceled' })
      default: errors.push(route); return req.abort()
    }
  })
  page.setDefaultTimeout(7000)
  await page.setViewport({ width: 1300, height: 880 })
  await page.goto(origin + 'studio-test')
  await page.waitForSelector('.output a[download]')
  assert.equal(await page.$eval('.output a', el => el.pathname), '/api/realita/jobs/prior/clip')
  assert.match(await page.$eval('.history .job', el => el.innerText), /单采 · 576 × 1024/)
  assert.match(await page.$eval('.format', el => el.innerText), /单采 · 576 × 1024/)
  const system = '#realita-system-prompt'
  const lock = '#realita-lock-seed'
  const seed = '#realita-seed'
  const value = selector => page.$eval(selector, el => el.value)
  const pressed = selector => page.$eval(selector, el => el.getAttribute('aria-pressed') === 'true')
  const input = (selector, text) => page.$eval(selector, (el, next) => {
    el.value = next
    el.dispatchEvent(new Event('input', { bubbles: true }))
  }, text)
  assert.equal(await value(system), presets.follow)
  assert.equal(await page.$eval(lock, el => el.checked), true)
  assert.equal(await value(seed), '42')
  await page.click('#realita-preset-close')
  assert.equal(await value(system), presets.close)
  await page.click('#realita-preset-half')
  assert.equal(await value(system), presets.half)
  assert.ok(await pressed('#realita-preset-half'))
  await page.click('#realita-preset-custom')
  assert.equal(await value(system), '')
  assert.ok(await pressed('#realita-preset-custom'))
  await input(system, '自定义取景')
  assert.equal(await value(system), '自定义取景')
  await page.click('#realita-preset-follow')
  assert.equal(await value(system), presets.follow)
  await page.click('#realita-preset-wide')
  assert.equal(await value(system), presets.wide)
  const start = '#realita-start', duration = '#realita-duration', listen = '#realita-listen'
  const autoSplit = '#realita-auto-split', continuous = '#realita-continuous'
  const rights = '.consent:has(+ button.wide:not(.primary)) input'
  const range = payload => [payload.start_ms, payload.duration_ms]
  await page.evaluate(chooseFixture, 300, true)
  await page.waitForFunction(() => document.querySelector('audio')?.duration === 300)
  assert.ok(await pressed(autoSplit))
  await page.click(rights)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.deepEqual(range(checks.at(-1)), [0, null])
  assert.equal(checks.at(-1).auto_split, true)
  assert.match(await page.$eval('.report', el => el.innerText), /自动分 5 段/)
  assert.match(await page.$eval('.report', el => el.innerText), /300\.00 秒/)
  assert.match(await page.$eval('.realita', el => el.innerText), /时长增加可能增加显存消耗/)
  assert.match(await page.$eval('.audio-range .warning', el => el.innerText), /内存.*自动分段/)
  assert.equal(await page.$eval('.primary', el => el.disabled), true)
  assert.match(await page.$eval('.device', el => el.innerText), /WSL/)
  assert.match(await page.$eval('.device', el => el.innerText), /空闲显存偏低.*14 GB/)
  const permissionLabel = '.consent:has(+ button.primary)'
  const consent = permissionLabel + ' input'
  const permission = () => page.$eval(permissionLabel, el => el.innerText)
  assert.match(await permission(), /我已确认没有集群/)
  assert.doesNotMatch(await permission(), /让出显卡/)
  if (process.argv[3]) await page.screenshot({ path: process.argv[3], fullPage: true })
  await input(start, 150)
  assert.equal(await page.$('.report'), null, 'editing the range must invalidate the full preflight')
  await input(duration, 30)
  await page.click(listen)
  const playing = () => page.waitForFunction(() => {
    const audio = document.querySelector('audio')
    return !audio.paused && audio.currentTime >= 150 && audio.currentTime < 153
  })
  await playing()
  await page.click(listen)
  await page.waitForFunction(() => document.querySelector('audio').paused)
  await page.click(listen)
  await playing()
  await page.$eval('audio', el => { el.currentTime = 179.95 })
  await page.waitForFunction(() => document.querySelector('audio').paused)
  assert.equal(uploads, 2, 'preview must not upload media')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.deepEqual(range(checks.at(-1)), [150000, 30000])
  assert.match(await page.$eval('.report', el => el.innerText), /30\.00 秒/)
  assert.match(await page.$eval('.realita', el => el.innerText), /时长增加可能增加显存消耗/)
  assert.equal(await page.$('.audio-range .warning'), null)
  await page.click('#realita-next-range')
  assert.equal(Number(await value(start)), 180)
  assert.equal(Number(await value(duration)), 30)
  assert.equal(await page.$('.report'), null)
  await input(start, 250)
  await page.click('#realita-next-range')
  assert.equal(Number(await value(start)), 280)
  assert.equal(await value(duration), '20', 'partial last segment displays remaining seconds')
  assert.equal(await page.$eval('#realita-next-range', el => el.disabled), true)
  for (const [offset, length] of [[300, ''], [299, 2], [20, 0], [-1, 30]]) {
    await input(start, offset)
    await input(duration, length)
    assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
    assert.equal(await page.$eval(listen, el => el.disabled), true)
  }
  await page.click('#realita-full-audio')
  assert.equal(Number(await value(start)), 0)
  assert.equal(await value(duration), '300')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.deepEqual(range(checks.at(-1)), [0, null])
  await page.click(continuous)
  assert.ok(await pressed(continuous))
  assert.equal(await page.$('.report'), null, 'changing split mode must invalidate preflight')
  assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
  assert.match(await page.$eval('.audio-range [role=alert]', el => el.innerText), /154\.625.*自动分段/)
  await input(duration, '154.626')
  assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
  await input(duration, '154.625')
  assert.match(await page.$eval('.audio-range .warning', el => el.innerText), /不分段.*显存/)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.deepEqual(range(checks.at(-1)), [0, controls.max_continuous_ms])
  assert.equal(checks.at(-1).auto_split, false)
  assert.match(await page.$eval('.report', el => el.innerText), /整段生成，不拼接/)
  assert.equal(uploads, 2)
  const ratioSelector = 'select[aria-label="画幅"]'
  const tierSelector = 'select[aria-label="输出清晰度"]'
  assert.equal(await page.$eval(tierSelector, el => el.value), 'portrait_hd')
  for (const size of sizes) {
    await page.select(ratioSelector, size.ratio)
    await page.select(tierSelector, size.id)
    const label = await page.$eval('.format', el => el.innerText)
    assert.ok(label.includes(size.ratio) && label.includes(size.width + ' × ' + size.height))
    for (const [width, height] of [[1300, 880], [970, 1270], [900, 1270], [390, 844]]) {
      await page.setViewport({ width, height })
      const geometry = await page.evaluate(() => {
        const el = document.querySelector('.screen .crop')
        const img = el.getBoundingClientRect()
        const box = document.querySelector('.screen').getBoundingClientRect()
        return { viewport: innerWidth, content: document.documentElement.scrollWidth,
          crop: [img.width, img.height], bounds: [box.width, box.height], fit: getComputedStyle(el).objectFit }
      })
      assert.equal(geometry.fit, 'cover')
      assert.ok(geometry.content <= geometry.viewport)
      assert.ok(geometry.crop[0] <= geometry.bounds[0] && geometry.crop[1] <= geometry.bounds[1])
      assert.ok(Math.abs(geometry.crop[0] * size.height / size.width - geometry.crop[1]) < 1)
    }
  }
  assert.equal(await page.$('.report'), null)
  assert.ok(await page.evaluate(() =>
    ['start', 'duration', 'listen', 'full-audio', 'next-range', 'auto-split', 'continuous'].every(id => {
      const rect = document.querySelector('#realita-' + id).getBoundingClientRect()
      return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth
    })), 'audio controls must fit the mobile width')
  await input(start, '150.125')
  await input(duration, '29.875')
  const target = 'select[aria-label="目标分辨率"]'
  await page.select(target, '1080p-vertical')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.match(await page.$eval('.report', el => el.innerText), /864 × 1536[\s\S]*1080 × 1920/)
  assert.deepEqual(range(checks.at(-1)), [150125, 29875])
  await input(start, 150)
  await input(duration, 30)
  assert.equal(await page.$('.report'), null)
  await page.select(target, 'manual')
  assert.equal(await page.$('.report'), null)
  const dimension = (name, value) => input('input[aria-label="输出' + name + '"]', value)
  await dimension('宽度', 1025)
  assert.equal(await page.$('.screen .crop'), null)
  assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
  await dimension('高度', 1024)
  await dimension('宽度', 1024)
  assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), false)
  assert.ok(await page.$eval('.screen .crop', el => Math.abs(el.width - el.height) <= 1))
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  await page.click('.render-mode button:last-of-type')
  assert.equal(await page.$(target), null)
  assert.equal(await page.$('.dimension-fields input[aria-label^="输出"]'), null)
  assert.match(await page.$eval('.render-mode', el => el.innerText), /不做二次精修.*4 秒/)
  const nativeOutput = 'output[aria-label="原生输出尺寸"]'
  assert.equal(await page.$eval(nativeOutput, el => el.value), '768 × 768')
  assert.equal(await page.$eval(ratioSelector, el => el.options.length), 4)
  for (const size of singles) {
    await page.select(ratioSelector, size.ratio)
    assert.equal(await page.$(tierSelector), null)
    assert.equal(await page.$eval(nativeOutput, el => el.value), size.width + ' × ' + size.height)
    const label = await page.$eval('.format', el => el.innerText)
    assert.match(label, /单采/)
    assert.doesNotMatch(label, /精修/)
    assert.ok(label.includes(size.ratio) && label.includes(size.width + ' × ' + size.height))
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  }
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.match(await page.$eval('.report', el => el.innerText), /768 × 768/)
  assert.equal(await page.$eval(consent, el => el.disabled), true)
  await page.click('.render-mode button:first-of-type')
  assert.equal(await page.$('.report'), null)
  assert.equal(await page.$eval(target, el => el.value), 'manual')
  await page.select(target, 'native')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.match(await page.$eval('.report', el => el.innerText), /576 × 1024/)
  assert.deepEqual(range(checks.at(-1)), [150000, 30000])
  assert.equal(uploads, 2)
  occupied = false
  coordinated = true
  await page.click('.page-heading button')
  await page.waitForSelector(consent + ':enabled')
  assert.match(await permission(), /无需关闭集群/)
  assert.match(await permission(), /本地生成会中止并让出显卡/)
  assert.equal(await page.$eval('.primary', el => el.disabled), true)
  assert.equal(await value(system), presets.wide, 'device refresh should preserve the selected framing')
  await page.click(consent)
  assert.equal(await page.$eval('.primary', el => el.disabled), false)
  await input(system, '<Picture 1>')
  assert.equal(await page.$eval('.primary', el => el.disabled), true)
  await input(system, '')
  await page.type('#realita-prompt', '微笑')
  assert.equal(await page.$eval('.primary', el => el.disabled), false)
  await page.click('#realita-preset-wide')
  assert.equal(await page.$eval('#realita-preset-wide', el => el.getAttribute('aria-pressed')), 'true')
  assert.ok(await page.evaluate(() => {
    const fields = document.querySelectorAll('.framing button, .direction textarea, .seed-control input')
    return innerWidth === 390 && [...fields].every(el => {
      const rect = el.getBoundingClientRect()
      return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth
    })
  }), 'framing and seed controls must fit the mobile width')
  for (const invalid of ['', '0', '1.5', '4294967296']) {
    await input(seed, invalid)
    assert.equal(await page.$eval('.primary', el => el.disabled), true, 'invalid seed: ' + invalid)
    assert.equal(await page.$eval(seed, el => el.getAttribute('aria-invalid')), 'true')
  }
  await input(seed, controls.max_seed)
  assert.equal(await page.$eval('.primary', el => el.disabled), false)
  await page.click('.primary')
  await page.waitForSelector('progress')
  assert.deepEqual(range(submits[0]), range(checks.at(-1)))
  assert.equal(checks.at(-1).auto_split, false)
  assert.equal(submits[0].auto_split, false)
  assert.equal(submits[0].prompt, '微笑')
  assert.equal(submits[0].system_prompt, presets.wide)
  assert.equal(submits[0].seed_locked, true)
  assert.equal(submits[0].seed, controls.max_seed)
  assert.equal(submits[0].exclusive_gpu, true)
  assert.equal(submits[0].size_id, 'vertical_lite')
  assert.match(await page.$eval('.history .job', el => el.innerText), /576 × 1024/)
  assert.doesNotMatch(await page.$eval('.history .job', el => el.innerText), /单采/)
  assert.equal(await page.$eval('progress', el => el.value), 21)
  await page.click('.progress-row button')
  await page.waitForSelector('.progress-row', { hidden: true })
  assert.match(await page.$eval('.screen', el => el.innerText), /已取消/)
  const customPrompt = '保持全身构图，不做推镜。'
  await input(system, customPrompt)
  await page.click(lock)
  assert.equal(await page.$(seed + ':enabled'), null)
  await page.click(autoSplit)
  assert.ok(await pressed(autoSplit))
  await page.click('#realita-full-audio')
  assert.equal(await page.$eval(consent, el => el.disabled), true)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector(consent + ':enabled')
  assert.deepEqual(range(checks.at(-1)), [0, null])
  await page.click(consent)
  await page.click('.primary')
  await page.waitForSelector('progress')
  assert.equal(submits[1].system_prompt, customPrompt)
  assert.deepEqual(range(submits[1]), range(checks.at(-1)))
  assert.equal(checks.at(-1).auto_split, true)
  assert.equal(submits[1].auto_split, true)
  assert.equal(submits[1].seed_locked, false)
  assert.ok(!Object.hasOwn(submits[1], 'seed'))
  assert.match(await page.$eval('.recorded-seed', el => el.innerText), /7654321/)
  await page.click('.progress-row button')
  await page.waitForSelector('.progress-row', { hidden: true })
  await page.click('.history button:last-child')
  await page.waitForSelector('video')
  await page.click('#realita-use-seed')
  assert.equal(await page.$eval(lock, el => el.checked), true)
  assert.equal(await value(seed), '123456789')
  assert.equal(await value(system), customPrompt)
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.ok(await page.evaluate(secret => !JSON.stringify([localStorage, sessionStorage]).includes(secret), customPrompt))
  coordinated = false
  supportsSingle = false
  supportsControls = false
  await page.click('.page-heading button')
  await page.waitForSelector(start, { hidden: true })
  assert.equal(await page.$('.report'), null)
  assert.equal(await page.$('.render-mode'), null)
  assert.equal(await page.$(continuous), null)
  assert.equal(await page.$(autoSplit), null)
  const savedImage = '#realita-input-image', savedAudio = '#realita-input-audio', removeJob = '#realita-delete'
  assert.equal(await page.$(savedImage), null)
  assert.equal(await page.$(savedAudio), null)
  assert.equal(await page.$(removeJob), null)
  assert.equal(await page.$(system), null)
  assert.equal(await page.$(lock), null)
  assert.match(await permission(), /我已确认没有集群/)
  assert.doesNotMatch(await permission(), /让出显卡/)
  assert.equal(uploads, 2)
  await page.evaluate(chooseFixture, 60)
  await page.waitForFunction(() => document.querySelector('audio')?.duration === 60)
  await page.click(rights)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector(consent + ':enabled')
  await page.click(consent)
  await page.click('.primary')
  await page.waitForSelector('progress')
  assert.equal(submits.length, 3)
  for (const payload of [checks.at(-1), submits[2]]) {
    for (const field of ['start_ms', 'duration_ms', 'auto_split']) assert.ok(!Object.hasOwn(payload, field))
  }
  for (const payload of [...checks, submits[2]]) {
    for (const field of ['system_prompt', 'seed_locked', 'seed']) assert.ok(!Object.hasOwn(payload, field))
  }
  await page.click('.progress-row button')
  await page.waitForSelector('.progress-row', { hidden: true })

  // Reuse the synthetic browser files as the only contents of this mock library.
  await page.evaluate(chooseFixture, 1, true)
  for (const item of inputs) {
    const selector = item.kind === 'image' ? '.picker img' : 'audio'
    bodies[item.kind] = Buffer.from(await page.$eval(selector, async el => {
      const response = await fetch(el.src)
      return Array.from(new Uint8Array(await response.arrayBuffer()))
    }))
    item.size = bodies[item.kind].length
  }
  supportsLibrary = supportsControls = supportsSingle = true
  const previousUploads = uploads
  await page.reload()
  await page.waitForSelector(savedImage + ':enabled')
  assert.match(await page.$eval('.realita', el => el.innerText), /output\/数字人\/7/)
  for (const [selector, item] of [[savedImage, inputs[0]], [savedAudio, inputs[1]]]) {
    assert.deepEqual(await page.$eval(selector, el => [...el.options].map(o => o.value).filter(Boolean)), [item.id])
    await page.select(selector, item.id)
  }
  const libraryReady = () => page.waitForFunction(() =>
    document.querySelector('.screen .crop')?.naturalWidth === 1 && document.querySelector('audio')?.duration === 1)
  await libraryReady()
  assert.ok(await page.evaluate(() => innerWidth === 390 && document.documentElement.scrollWidth <= innerWidth &&
    [...document.querySelectorAll('.library-picker select, .picker .filename')].every(el => {
      const rect = el.getBoundingClientRect()
      return rect.width > 0 && rect.left >= 0 && rect.right <= innerWidth
    })), 'long library filenames must fit on mobile')
  assert.equal(await page.$(removeJob), null, 'selecting inputs must clear the previous job selection')
  await page.click(rights)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.deepEqual(last, { image_id: inputs[0].id, audio_id: inputs[1].id })
  assert.equal(inputUploads, 0, 'preflight must reuse saved files')
  await page.reload()
  await libraryReady()
  assert.equal(await value(savedImage), last.image_id)
  assert.equal(await value(savedAudio), last.audio_id)
  assert.equal(await page.$eval(rights, el => el.checked), false, 'restoring inputs must not restore consent')
  assert.equal(await page.$('.report'), null)
  await page.evaluate(chooseFixture, 1, true)
  await libraryReady()
  await page.click(rights)
  await page.click('.wide:not(.primary)')
  await page.waitForSelector(consent + ':enabled')
  assert.equal(inputUploads, 2)
  assert.equal(uploads, previousUploads, 'library upload must not go through the general editor')
  for (const selector of [savedImage, savedAudio]) {
    assert.equal(await page.$eval(selector, el => [...el.options].filter(o => o.value).length), 1,
      'duplicate uploads should not duplicate the library option')
  }
  await page.click(consent)
  await page.click('.primary')
  await page.waitForSelector('progress')
  assert.equal(await page.$(removeJob), null, 'running jobs must not be deletable')
  await page.click('.progress-row button')
  await page.waitForSelector('.progress-row', { hidden: true })
  await page.click('.history .job[title="prior"]')
  const confirmDelete = async accept => {
    let message
    page.once('dialog', dialog => {
      message = dialog.message()
      return accept ? dialog.accept() : dialog.dismiss()
    })
    await page.click(removeJob)
    assert.match(message, /prior.*成片/)
  }
  await confirmDelete(false)
  assert.deepEqual(deletes, [])
  assert.ok(await pressed('.history .job[title="prior"]'))
  await confirmDelete(true)
  await page.waitForSelector('.history .job[title="prior"]', { hidden: true })
  assert.deepEqual(deletes, [{ method: 'DELETE', body: { confirm: true } }])
  assert.equal(await page.$eval('.history .job', el => el.title), 'active1')
  assert.equal(await value(savedImage), inputs[0].id)
  assert.equal(await value(savedAudio), inputs[1].id)

  // A three-minute-plus song: changing the selection must never start a render.
  supportsLibrary = false
  sourceMs = 207000
  await page.reload()
  await page.waitForSelector(system)
  await page.evaluate(chooseFixture, sourceMs / 1000, true)
  await page.waitForFunction(() => document.querySelector('audio')?.duration === 207)
  const next = '#realita-next-range', full = '#realita-full-audio'
  const selected = async () => [await value(start), await value(duration)]
  const preflight = async () => {
    await page.click('.wide:not(.primary)')
    await page.waitForSelector('.report')
    return checks.at(-1)
  }
  const submissionsBefore = submits.length, checksBefore = checks.length
  assert.deepEqual(await selected(), ['0', ''])
  await page.click(rights)
  await input(start, 12)
  await input(duration, 30)
  await page.click(continuous)
  await page.click(full)
  assert.ok(await pressed(autoSplit))
  assert.deepEqual(await selected(), ['0', '207'])
  assert.equal(await page.$eval(next, el => el.disabled), true)
  assert.equal(checks.length, checksBefore)
  const all = await preflight()
  assert.deepEqual(range(all), [0, null], 'whole-file selection uses the actual decoded end')
  assert.equal(all.auto_split, true)
  assert.match(await page.$eval('.report', el => el.innerText), /自动分 4 段/)
  await page.click(continuous)
  assert.match(await page.$eval('.audio-range [role=alert]', el => el.innerText), /154\.625.*自动分段/)
  assert.match(await page.$eval(full, el => el.innerText), /使用整段并自动分段/)
  assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
  await page.click(full)
  assert.ok(await pressed(autoSplit))
  assert.equal(await page.$('.audio-range [role=alert]'), null)
  assert.deepEqual(await selected(), ['0', '207'])
  await input(duration, 60)
  for (const pair of [['60', '60'], ['120', '60'], ['180', '27']]) {
    await page.click(next)
    assert.deepEqual(await selected(), pair)
  }
  assert.equal(await page.$eval(next, el => el.disabled), true)
  assert.equal(checks.length, checksBefore + 1, 'selection buttons must not trigger preflight')
  assert.deepEqual(range(await preflight()), [180000, null], 'last partial range runs to EOF')
  await input(duration, 26)
  await input(duration, 27)
  assert.deepEqual(range(await preflight()), [180000, 27000], 'typed duration is explicit even at EOF')
  // Old HD engine, current single-pass backend, then the side-by-side HD build.
  controls.max_single_continuous_ms = 300000
  controls.experimental_after_ms = 154625
  for (const upgraded of [false, true]) {
    if (upgraded) controls.max_continuous_ms = 300000
    await page.reload()
    await page.waitForSelector(system)
    await page.evaluate(chooseFixture, 207, true)
    await page.waitForFunction(() => document.querySelector('audio')?.duration === 207)
    await page.click(rights)
    await page.click(continuous)
    if (!upgraded) {
      assert.match(await page.$eval('.audio-range [role=alert]', el => el.innerText), /省显存单采.*高清长时组件/)
      await page.click('.render-mode button:last-of-type')
    }
    await page.click(full)
    assert.deepEqual(await selected(), ['0', '207'])
    assert.ok(await pressed(continuous))
    assert.match(await page.$eval('.audio-range .warning', el => el.innerText), /长时实验.*显存.*内存/s)
    const whole = await preflight()
    assert.deepEqual(range(whole), [0, null])
    assert.equal(whole.auto_split, false)
    assert.equal(whole.size_id.endsWith('_single'), !upgraded)
    assert.match(await page.$eval('.report', el => el.innerText), /整段生成，不拼接/)
    if (!upgraded) {
      await page.click('.render-mode button:first-of-type')
      assert.equal(await page.$eval('.wide:not(.primary)', el => el.disabled), true)
      assert.equal(await page.$('.report'), null)
    }
  }
  assert.equal(submits.length, submissionsBefore)
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))
  assert.deepEqual(errors, [])
  console.log('Realita: crop, audio ranges, split modes and playback, GPU guards, preflight, framing, seeds, cancel, clip navigation, input library, deletion and legacy API passed')
} finally {
  await browser?.close()
  await server.close()
}
