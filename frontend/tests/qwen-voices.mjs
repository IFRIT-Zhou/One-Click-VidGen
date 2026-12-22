// Run: node frontend/tests/qwen-voices.mjs <chrome-executable>. No live backend, API keys or paid calls.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const root = fileURLToPath(new URL('../', import.meta.url))
const server = await createServer({
  root, configFile: false, logLevel: 'error', cacheDir: 'node_modules/.cache/qwen-voices',
  plugins: [vue()], optimizeDeps: { entries: ['index.html'] },
  server: { host: '127.0.0.1', port: 0, hmr: false, open: false },
})
let browser
try {
  await server.listen()
  const origin = server.resolvedUrls.local[0]
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  page.setDefaultTimeout(10000)
  await page.setViewport({ width: 1360, height: 940 })
  const errors = [], mutations = []
  const configured = true
  page.on('pageerror', error => errors.push(error.stack))
  await page.setRequestInterception(true)
  page.on('request', request => {
    if (!request.url().startsWith(origin)) return request.abort()
    const path = new URL(request.url()).pathname
    if (!path.startsWith('/api/')) return request.continue()
    if (request.method() !== 'GET') {
      mutations.push([request.method(), path, request.postData()])
    }
    const payload = {
      '/api/session': { user: { id: 17 }, auth_mode: 'local' },
      '/api/health': { ok: true },
      '/api/jobs': { jobs: [] },
      '/api/codex-bridge/drafts': { items: [] },
      '/api/codex-bridge/projects': { items: [] },
      '/api/api-keys': { keys: { language: {}, image: {}, qwen_tts: { configured } } },
      '/api/video-model': { has_api_key: false, protocol: 'async_task' },
      '/api/image-profiles': { profiles: [] },
      '/api/language-presets': { presets: [], current: { configured: false } },
    }[path] || {}
    return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) })
  })

  const ui = (fn, ...args) => page.evaluate(fn, ...args)
  await page.goto(origin)
  await page.waitForSelector('.rail .new-button')
  await page.click('.rail .new-button')
  await page.waitForSelector('.creation-project-title input')
  await ui(() => {
    const w = document.querySelector('#app').__vue_app__._instance.setupState
    window.ws = w
    w.form.project_name = '测试'
    w.form.script = '测试。'
    w.form.use_cloud_image_pool = false
    w.form.skip_tts = false
    w.form.step_mode = true
    w.ttsEngine = 'qwen'
    w.studioDrawer = '声音设置'
  })
  const voice = '.qwen-voice-controls select', instructions = '.qwen-instruction-field textarea'
  await page.waitForSelector(voice)
  assert.equal(await page.$eval(voice, el => el.value), 'Elias')
  assert.equal(await page.$eval(instructions, el => el.disabled), true)
  const newVoices = await page.$$eval(voice + ' optgroup:first-child option', items => items.map(el => el.value))
  assert.equal(newVoices.length, 8)
  const gates = () => ui(() => [ws.canSubmitGeneration, ws.canSubmitModule1])
  for (const old of ['Vincent', 'Ethan', 'Nofish', 'Maia']) {
    await page.select(voice, old)
    await ui(() => { ws.form.qwen_tts_instructions = '沉稳、放慢节奏' })
    assert.deepEqual(await gates(), [false, false])
    assert.match(await page.$eval('.qwen-voice-warning', el => el.textContent), /清空配音描述.*3\.1 Flash/)
    assert.equal(await page.$eval(instructions, el => el.value), '沉稳、放慢节奏')
  }
  for (const name of newVoices) {
    await page.select(voice, name)
    assert.deepEqual(await gates(), [true, true])
    assert.match(await page.$eval('.qwen-tts-config', el => el.textContent), /按输入和输出 Token/)
    assert.equal(await page.$eval(instructions, el => el.value), '沉稳、放慢节奏')
  }
  await page.select(voice, 'Vincent')
  await page.$eval(instructions, el => { el.value = ''; el.dispatchEvent(new Event('input', { bubbles: true })) })
  assert.deepEqual(await gates(), [true, true])
  assert.match(await page.$eval('.qwen-tts-config', el => el.textContent), /按字符/)
  await page.select(voice, newVoices[0])
  assert.deepEqual(await gates(), [true, true])
  assert.match(await page.$eval('.qwen-tts-config', el => el.textContent), /按输入和输出 Token/)
  await ui(() => {
    ws.visualEditorProjectId = 'mock'
    ws.ttsEditor = { engine: 'qwen', task: {}, segments: [{index:1, text:'测试。'}] }
    ws.selectedTtsSegmentIndices = [1]
    ws.ttsRefineForm.qwen_voice = 'Ethan'
    ws.ttsRefineForm.qwen_instructions = '轻声'
    ws.studioDrawer = '重配参数'
    window.notices = []
    window.alert = text => notices.push(text)
    window.confirm = text => { notices.push(text); return false }
  })
  await page.waitForSelector('.tts-refine-qwen-grid .qwen-voice-warning')
  await ui(async () => { await ws.regenerateSelectedTtsSegments(); await ws.submitTtsBoundary() })
  assert.deepEqual(await ui(() => notices.map(text => text.includes('旧版语气模型已下线'))), [true, true])
  await page.select('.tts-refine-qwen-grid select', newVoices[1])
  assert.equal(await page.$eval('.tts-refine-qwen-grid textarea', el => el.value), '轻声')
  await ui(async () => { await ws.regenerateSelectedTtsSegments() })
  assert.match(await ui(() => notices.at(-1)), /按输入和输出 Token/)
  assert.deepEqual(errors, [])
  assert.deepEqual(mutations, [])
  console.log('Qwen creation and retakes: preserved old direction, blocked obsolete combinations, 8 Audio 3.1 voices, costs, no writes: passed')
} finally {
  if (browser) await browser.close()
  await server.close()
}
