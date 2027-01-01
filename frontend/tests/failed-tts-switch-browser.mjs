// Browser regression with intercepted requests only. No user data, GPU or cloud services.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const root = fileURLToPath(new URL('../', import.meta.url))
const server = await createServer({
  root, configFile: false, logLevel: 'error', cacheDir: 'node_modules/.cache/tts-switch',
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
  await page.setViewport({ width: 1360, height: 820 })
  const errors = [], mutations = [], confirmations = []
  let accept = false
  const job = {
    id: 'test-job', status: 'failed', step: 'tts', progress: 8, error: '本机 GPU 不可用',
    request: { project_name: '配音测试', script: '原始文案。', tts_engine: 'indextts25', tts_voice_id: 'test.wav' },
    artifacts: {}, logs: [],
  }
  page.on('pageerror', error => errors.push(error.stack))
  page.on('dialog', async dialog => {
    confirmations.push(dialog.message())
    if (accept) await dialog.accept()
    else await dialog.dismiss()
  })
  await page.setRequestInterception(true)
  page.on('request', request => {
    if (!request.url().startsWith(origin)) return request.abort()
    const path = new URL(request.url()).pathname
    if (!path.startsWith('/api/')) return request.continue()
    if (request.method() !== 'GET') mutations.push([path, request.postData()])
    const payload = {
      '/api/session': { user: { id: 17 }, auth_mode: 'local' },
      '/api/health': { ok: true, tts25_online: true, tts25_gpu_status: 'unavailable' },
      '/api/cloud/session': { configured: true, authenticated: true, user: { id: 17 } },
      '/api/cloud/voices': { items: ['one', 'two'].map(id => ({ id, type: 'preset', status: 'active', display_name: id })) },
      '/api/jobs': { jobs: [job] },
      '/api/jobs/test-job': job,
      '/api/jobs/test-job/tts-editor': { available: false, segments: [], task: { status: 'idle' } },
      '/api/jobs/test-job/visual-editor': { items: [], task: { status: 'idle' }, version: 0 },
      '/api/jobs/test-job/scene-assets': { items: [] },
      '/api/jobs/test-job/resume-with-tts': { ...job, status: 'queued', step: 'queued', request: { ...job.request, tts_engine: 'cluster' } },
      '/api/codex-bridge/drafts': { items: [] },
      '/api/codex-bridge/projects': { items: [] },
      '/api/api-keys': { keys: { language: {}, image: {}, qwen_tts: {} } },
      '/api/video-model': { has_api_key: false, protocol: 'async_task' },
      '/api/image-profiles': { profiles: [] },
      '/api/language-presets': { presets: [], current: { configured: false } },
    }[path] || {}
    return request.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) })
  })
  await page.goto(origin)
  await page.waitForSelector('.rail .new-button')
  await page.click('.rail .new-button')
  await page.waitForSelector('.creation-project-title input')
  await page.waitForFunction(() => document.body.innerText.includes('未检测到可用的 NVIDIA'))
  await page.evaluate(async () => {
    window.ws = document.querySelector('#app').__vue_app__._instance.setupState
    await ws.openProject({ id: 'test-job' })
  })
  await page.waitForSelector('.queue-actions button.primary:not(:disabled)')
  await page.click('.queue-actions button.primary')
  await page.waitForSelector('.tts-switch-footer')
  assert.equal(await page.$eval('.tts-switch-footer .primary', e => e.disabled), true)
  await page.select('.tts-engine-select select', 'cluster')
  await page.waitForSelector('select:has(option[value="preset:two"])')
  await page.select('select:has(option[value="preset:two"])', 'preset:two')
  await page.waitForSelector('.tts-switch-footer .primary:not(:disabled)')
  await page.click('.tts-switch-footer .primary')
  assert.match(confirmations.at(-1), /two/)
  assert.match(confirmations.at(-1), /积分/)
  assert.deepEqual(mutations.filter(([p]) => p.includes('/jobs')), [])
  accept = true
  await page.click('.tts-switch-footer .primary')
  await page.waitForSelector('.tts-switch-footer', { hidden: true })
  const submits = mutations.filter(([p]) => p.includes('/jobs'))
  assert.equal(submits.length, 1)
  assert.equal(submits[0][0], '/api/jobs/test-job/resume-with-tts')
  const body = JSON.parse(submits[0][1])
  assert.equal(body.expected_tts_engine, 'indextts25')
  assert.equal(body.confirm_remote_tts, true)
  assert.equal(body.parameters.tts_engine, 'cluster')
  assert.equal(body.parameters.cluster_voice_id, 'two')
  assert.ok(!('script' in body.parameters))
  assert.deepEqual(errors, [])
  console.log('PASS: GPU advice, same job, engine and voice selection, cancel, confirmed cluster retry')
} finally {
  await browser?.close()
  await server.close()
}
