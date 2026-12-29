// node frontend/tests/realita-studio-browser.mjs <Chrome/Edge path>
// Isolated Vue fixture: no OCV server, API proxy, GPU, cloud or user files.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const root = fileURLToPath(new URL('../', import.meta.url))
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
  const errors = [], submits = []
  let occupied = true, coordinated, uploads = 0, supportsSingle = true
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
    switch (route) {
      case '/api/realita/status':
        return reply({ profile: 'c', ready: true, busy: false, custom_output: true,
          gpu: { available: !occupied, coordinated, free_mib: 12288, reason: 'WSL 正在运行。' },
          sizes, single_sizes: supportsSingle ? singles : undefined, default_size_id: 'portrait_hd',
          jobs: [{ id: 'prior', status: 'completed', size_id: 'vertical_single', width: 576, height: 1024 }] })
      case '/api/realita/jobs/prior/clip': return req.respond({ status: 204 })
      case '/api/editor/uploads': uploads++; return reply({ asset: { id: 'asset' } })
      case '/api/realita/preflight':
        return reply({ can_generate: true, duration: 60, target_frames: 1440, ...sizeInfo(req) })
      case '/api/comfyui/managed/h3-terms': return reply({ accepted: true })
      case '/api/realita/jobs':
        submits.push(JSON.parse(req.postData()))
        Object.assign(running, sizeInfo(req))
        return reply(running)
      case '/api/realita/jobs/active1': return reply(running)
      case '/api/realita/jobs/active1/cancel': return reply({ id: running.id, status: 'canceled' })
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
  await page.evaluate(() => {
    const img = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII='
    document.querySelectorAll('.picker input').forEach((el, index) => {
      const dt = new DataTransfer()
      dt.items.add(index === 0
        ? new File([Uint8Array.from(atob(img), c => c.charCodeAt(0))], 'image.png', { type: 'image/png' })
        : new File(['fixture'], 'song.mp3', { type: 'audio/mpeg' }))
      el.files = dt.files
      el.dispatchEvent(new Event('change', { bubbles: true }))
    })
  })
  await page.click('.consent input')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.equal(await page.$eval('.primary', el => el.disabled), true)
  assert.match(await page.$eval('.device', el => el.innerText), /WSL/)
  assert.match(await page.$eval('.device', el => el.innerText), /空闲显存偏低.*14 GB/)
  const permission = () => page.$eval('.direction + .consent', el => el.innerText)
  assert.match(await permission(), /我已确认没有集群/)
  assert.doesNotMatch(await permission(), /让出显卡/)
  if (process.argv[3]) await page.screenshot({ path: process.argv[3], fullPage: true })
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
  const target = 'select[aria-label="目标分辨率"]'
  await page.select(target, '1080p-vertical')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.match(await page.$eval('.report', el => el.innerText), /864 × 1536[\s\S]*1080 × 1920/)
  await page.select(target, 'manual')
  assert.equal(await page.$('.report'), null)
  const dimension = (name, value) => page.$eval('input[aria-label="输出' + name + '"]', (el, n) => {
    el.value = n
    el.dispatchEvent(new Event('input', { bubbles: true }))
  }, value)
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
  assert.equal(await page.$('.dimension-fields'), null)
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
  assert.equal(await page.$eval('.direction + .consent input', el => el.disabled), true)
  await page.click('.render-mode button:first-of-type')
  assert.equal(await page.$('.report'), null)
  assert.equal(await page.$eval(target, el => el.value), 'manual')
  await page.select(target, 'native')
  await page.click('.wide:not(.primary)')
  await page.waitForSelector('.report')
  assert.match(await page.$eval('.report', el => el.innerText), /576 × 1024/)
  assert.equal(uploads, 2)
  occupied = false
  coordinated = true
  await page.click('.page-heading button')
  await page.waitForSelector('.direction + .consent input:enabled')
  assert.match(await permission(), /无需关闭集群/)
  assert.match(await permission(), /本地生成会中止并让出显卡/)
  assert.equal(await page.$eval('.primary', el => el.disabled), true)
  await page.type('textarea', '微笑')
  await page.click('.direction + .consent input')
  await page.click('.primary')
  await page.waitForSelector('progress')
  assert.equal(submits[0].prompt, '微笑')
  assert.equal(submits[0].exclusive_gpu, true)
  assert.equal(submits[0].size_id, 'vertical_lite')
  assert.match(await page.$eval('.history .job', el => el.innerText), /576 × 1024/)
  assert.doesNotMatch(await page.$eval('.history .job', el => el.innerText), /单采/)
  assert.equal(await page.$eval('progress', el => el.value), 21)
  await page.click('.progress-row button')
  await page.waitForSelector('.progress-row', { hidden: true })
  assert.match(await page.$eval('.screen', el => el.innerText), /已取消/)
  await page.click('.history button:last-child')
  await page.waitForSelector('video')
  coordinated = false
  supportsSingle = false
  await page.click('.page-heading button')
  await page.waitForSelector('.direction + .consent input:enabled')
  assert.equal(await page.$('.render-mode'), null)
  assert.match(await permission(), /我已确认没有集群/)
  assert.doesNotMatch(await permission(), /让出显卡/)
  assert.equal(submits.length, 1)
  assert.deepEqual(errors, [])
  console.log('Realita: crop, blocked GPU, preflight, refresh, generation, cancel and clip navigation passed')
} finally {
  await browser?.close()
  await server.close()
}
