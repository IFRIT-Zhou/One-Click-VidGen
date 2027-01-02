// node frontend/tests/poster-rescue-browser.mjs <chrome> — loopback UI, mocked API only.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const server = await createServer({
  root: fileURLToPath(new URL('../', import.meta.url)),
  configFile: false, logLevel: 'error', cacheDir: 'node_modules/.cache/rescue-browser',
  plugins: [vue()], optimizeDeps: { entries: ['index.html'] },
  server: { host: '127.0.0.1', port: 0, hmr: false, open: false },
})
let browser
try {
  await server.listen()
  const origin = server.resolvedUrls.local[0]
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  await page.setViewport({ width: 1270, height: 850 })
  page.setDefaultTimeout(25000)
  const failures = []
  page.on('pageerror', error => failures.push(error.stack))
  const job = {
    id: 'test-job', status: 'failed', step: 'visual', message: '图片生成失败', progress: 84,
    request: { project_name: '测试', script: '测试。', step_mode: true, _step_workflow_version: 2, _step_mode_stage: 'visual_running' },
    artifacts: {}, logs: [],
  }
  const items = ['story_plan.part_001', 'story_plan.part_003'].map(part => ({
    part, id: 'poster_001', revision: part, prompt: '原提示词', reason: '图片审核未通过',
    references: ['场景', '人物', '参考物'], keep: [0, 2], resolved: false,
  }))
  await page.setRequestInterception(true)
  page.on('request', req => {
    if (!req.url().startsWith(origin)) return req.abort()
    const path = new URL(req.url()).pathname
    if (!path.startsWith('/api/')) return req.continue()
    if (req.method() !== 'GET' && path.startsWith('/api/jobs/')) {
      assert.equal(path, '/api/jobs/test-job/poster-rescue')
      const target = items.find(row => !row.resolved)
      if (target.revision === 'stale') {
        target.revision = 'updated'
        return req.respond({ status: 409, contentType: 'application/json', body: JSON.stringify({ detail: '已变化' }) })
      }
      target.resolved = true
    }
    const payload = {
      '/api/session': { user: { id: 7 }, auth_mode: 'local' },
      '/api/health': { ok: true, tts25_online: true },
      '/api/jobs': { jobs: [job] },
      '/api/jobs/test-job': job,
      '/api/jobs/test-job/tts-editor': { available: false, segments: [], task: { status: 'idle' } },
      '/api/jobs/test-job/visual-editor': { items: [], task: { status: 'idle' }, version: 0 },
      '/api/jobs/test-job/scene-assets': { items: [] },
      '/api/jobs/test-job/poster-rescue': { items },
      '/api/codex-bridge/drafts': { items: [] },
      '/api/codex-bridge/projects': { items: [] },
      '/api/api-keys': { keys: { language: {}, image: {}, qwen_tts: {} } },
      '/api/video-model': { has_api_key: false, protocol: 'async_task' },
      '/api/image-profiles': { profiles: [] },
      '/api/language-presets': { presets: [], current: { configured: false } },
    }[path] || {}
    return req.respond({ status: 200, contentType: 'application/json', body: JSON.stringify(payload) })
  })
  await page.goto(origin)
  await page.waitForSelector('.rail .new-button')
  await page.evaluate(async () => {
    const original = window.fetch
    window.posts = []
    window.fetch = (url, options) => {
      if (url.includes('/api/jobs/') && options?.method === 'POST') {
        posts.push(Object.fromEntries([...options.body].map(([k, v]) => [k, v instanceof File ? v.name : v])))
      }
      return original(url, options)
    }
    window.ws = document.querySelector('#app').__vue_app__._instance.setupState
    await ws.openProject({ id: 'test-job' })
  })
  await page.waitForSelector('.rescue-open:not(:disabled)')
  const resumeDisabled = () => page.$eval('.queue-notice > button:last-child', el => el.disabled)
  assert.equal(await resumeDisabled(), true)
  await page.click('.rescue-open')
  await page.waitForSelector('.rescue-dialog[open]')
  assert.equal(await page.$eval('.rescue-save', e => e.disabled), true)
  assert.deepEqual(await page.$$eval('.rescue-dialog input[type=checkbox]', els => els.map(e => e.checked)), [true, false, true])
  await page.click('.rescue-dialog input[type=checkbox]')
  await page.click('.rescue-save')
  await page.waitForFunction(() => document.querySelector('.rescue-dialog strong')?.innerText.includes('第 3 段'))
  assert.equal(await resumeDisabled(), true)
  await page.click('.rescue-dialog input[value=image]')
  await page.waitForSelector('.rescue-dialog input[type=file]')
  const setFile = name => page.$eval('.rescue-dialog input[type=file]', (e, n) => {
    const transfer = new DataTransfer()
    transfer.items.add(new File([new Uint8Array([1])], n))
    e.files = transfer.files
    e.dispatchEvent(new Event('change', { bubbles: true }))
  }, name)
  await setFile('wrong.svg')
  assert.equal(await page.$eval('.rescue-save', e => e.disabled), true)
  await setFile('still.png')
  await page.click('.rescue-save')
  await page.waitForSelector('.rescue-dialog[open]', { hidden: true })
  assert.equal(await resumeDisabled(), false)
  assert.deepEqual(await page.evaluate(() => posts), [
    { part: items[0].part, id: items[0].id, revision: items[0].revision, prompt: items[0].prompt, keep: '[2]' },
    { part: items[1].part, id: items[1].id, revision: items[1].revision, image: 'still.png' },
  ])
  // A regular project also supports prompt editing. A stale revision requires
  // an explicit refresh and re-entry, never a silent retry.
  job.request = { project_name: '传统模式', script: '测试。', step_mode: false }
  items.splice(0, 2, { ...items[0], part: 'story_plan', revision: 'stale', resolved: false })
  await page.evaluate(async () => {
    ws.goHome()
    await ws.openProject({ id: 'test-job' })
  })
  await page.waitForSelector('.rescue-open:not(:disabled)')
  await page.click('.rescue-open')
  await page.type('.rescue-dialog textarea', '新提示')
  await page.click('.rescue-save')
  await page.waitForSelector('.rescue-dialog [role=alert]')
  assert.equal(await page.$eval('.rescue-save', e => e.disabled), true)
  assert.equal(await page.evaluate(() => posts.length), 3)
  await page.click('.rescue-dialog [role=alert] + button')
  await page.waitForSelector('.rescue-open:not(:disabled)')
  await page.click('.rescue-open')
  await page.type('.rescue-dialog textarea', '调整')
  await page.click('.rescue-save')
  await page.waitForSelector('.rescue-dialog[open]', { hidden: true })
  assert.equal(await resumeDisabled(), false)
  const latest = await page.evaluate(() => posts.at(-1))
  assert.equal(latest.revision, 'updated')
  assert.match(latest.prompt, /调整/)
  assert.deepEqual(failures, [])
  console.log('PASS: guided and regular jobs, per-part rescue, references, local replacement, stale edits, no automatic resume')
} finally {
  await browser?.close()
  await server.close()
}
