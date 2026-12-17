// Run: node frontend/tests/agent-settings-link.mjs <chrome-executable>
// Real Studio page in an isolated browser. No Vite proxy, live OCV or external network.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const root = fileURLToPath(new URL('../', import.meta.url))
const server = await createServer({
  root, configFile: false, logLevel: 'error', cacheDir: 'node_modules/.cache/agent-settings-link',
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
  let configured = false
  page.on('pageerror', error => errors.push(error.stack))
  await page.setRequestInterception(true)
  page.on('request', request => {
    if (!request.url().startsWith(origin)) return request.abort()
    const path = new URL(request.url()).pathname
    if (!path.startsWith('/api/')) return request.continue()
    if (request.method() !== 'GET') {
      mutations.push([request.method(), path, request.postData()])
      if (path === '/api/api-keys' && request.method() === 'PUT') configured = true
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
  const expectTab = async id => {
    await page.waitForSelector('#service-tab-' + id + '[aria-selected=true]')
    if (id !== 'overview') await page.waitForSelector('#service-' + id, { visible: true })
    assert.equal(new URL(page.url()).hash, '')
  }
  const navigate = id => page.evaluate(value => new Promise(resolve => {
    window.addEventListener('hashchange', () => requestAnimationFrame(() => resolve()), { once: true })
    location.hash = 'ocv-settings=' + value
  }), id)
  await page.goto(origin + '#ocv-settings=images')
  await expectTab('images')
  for (const id of ['video', 'language', 'tts']) {
    await navigate(id)
    await expectTab(id)
  }
  const input = '.qwen-setup input[type=password]'
  await page.waitForSelector(input, { visible: true })
  await page.click(input)
  await page.type(input, 'unsaved-dummy')
  await navigate('video')
  await expectTab('video')
  await navigate('tts')
  await expectTab('tts')
  assert.equal(await page.$eval(input, node => node.value), '')
  await page.click(input)
  await page.type(input, 'dummy-not-a-key')
  assert.deepEqual(mutations, [])
  await page.click('.qwen-setup button')
  await page.waitForFunction(() => document.querySelector('.qwen-setup')?.textContent.includes('无需重复填写'))
  assert.deepEqual(mutations, [['PUT', '/api/api-keys', JSON.stringify({ qwen_tts_api_key: 'dummy-not-a-key' })]])
  assert.equal(await page.$(input), null)
  await page.reload()
  await page.waitForSelector('.rail-bottom')
  assert.equal(await page.$('.services-page'), null)
  for (const value of ['unknown', 'video&api_key=invalid', 'tts?save=true', 'language/extra']) {
    await navigate(value)
    assert.equal(await page.$('.services-page'), null)
  }
  await page.evaluate(() => history.replaceState(null, '', location.pathname))
  await page.evaluate(() => [...document.querySelectorAll('.rail-bottom button')].find(b => b.textContent.includes('接口与服务')).click())
  await expectTab('overview')
  await page.click('#service-tab-tts')
  assert.equal(await page.$('.qwen-setup'), null)
  await navigate('tts')
  await expectTab('tts')
  await page.waitForFunction(() => document.querySelector('.qwen-setup')?.textContent.includes('无需重复填写'))
  assert.equal(await page.$(input), null)
  assert.equal(mutations.length, 1)
  await page.click('.rail .new-button')
  const title = '.creation-project-title input'
  await page.waitForSelector(title, { visible: true })
  await page.type(title, '-keep-manual-edit')
  const draftTitle = await page.$eval(title, node => node.value)
  await navigate('language')
  assert.equal(await page.$('.services-page'), null)
  assert.equal(await page.$eval(title, node => node.value), draftTitle)
  assert.equal(mutations.length, 1)
  assert.deepEqual(errors, [])
  console.log('Settings links: initial, hash changes, four tabs, no auto-save, isolated Qwen key, explicit save, already saved, ordinary entry, invalid fragments and active editor passed')
} finally {
  if (browser) await browser.close()
  await server.close()
}
