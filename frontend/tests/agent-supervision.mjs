// node frontend/tests/agent-supervision.mjs <chrome-executable>
// A standalone AI assistant panel; the test never connects to the OCV API.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const server = await createServer({
  root: fileURLToPath(new URL('../', import.meta.url)), configFile: false, logLevel: 'error',
  cacheDir: 'node_modules/.cache/agent-supervision', optimizeDeps: { include: ['vue'], noDiscovery: true },
  server: { host: '127.0.0.1', port: 0, hmr: false, open: false },
  plugins: [vue(), {
    name: 'mock-supervision',
    resolveId(id) { if (id === '/fixture.js') return id },
    load(id) { if (id === '/fixture.js') return "export { createApp, reactive } from 'vue'" }
  }]
})
let browser
try {
  await server.listen()
  const root = server.resolvedUrls.local[0]
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  const errors = []
  page.setDefaultTimeout(8000)
  page.on('pageerror', e => errors.push(String(e)))
  await page.setViewport({ width: 390, height: 844 })
  await page.setRequestInterception(true)
  page.on('request', req => {
    const url = req.url()
    if (url === root) return req.respond({ contentType: 'text/html', body: '<div id="test"></div>' })
    if (!url.startsWith(root) || url.startsWith(root + 'api/')) return req.abort()
    return req.continue()
  })
  await page.goto(root)
  await page.evaluate(async () => {
    const { createApp, reactive } = await import('/fixture.js')
    const { default: Panel } = await import('/src/components/OcvMcpEndpointPanel.vue')
    const ws = window.ws = reactive({ session: { auth_mode: 'local', user: { id: 1 } } })
    const state = window.fixture = { fail: true, enabled: true, reads: 0, writes: [], reports: [] }
    const ok = data => new Response(JSON.stringify(data))
    window.fetch = async (url, opts = {}) => {
      if (opts.method === 'PUT') state.writes.push([url, JSON.parse(opts.body)])
      if (url === '/api/ocv-mcp-endpoint') return ok({ local_mode: true, installed: true, settings: { port: 8021, upload_roots: [] } })
      if (url === '/api/ocv-mcp-endpoint/imports') return ok({ items: [] })
      if (url === '/api/agent/supervision?id=demo&revision=1') return ok({ enabled: state.enabled, reports: [state.plan] })
      if (url !== '/api/agent/supervision') return new Response('', { status: 404 })
      if (state.fail) return new Response('private-message', { status: 403 })
      if (opts.method === 'PUT') {
        state.enabled = JSON.parse(opts.body).enabled
        return ok({ enabled: state.enabled })
      }
      state.reads++
      const data = ok({ enabled: state.enabled, reports: state.reports })
      if (state.hold) return new Promise(resolve => { state.done = () => resolve(data) })
      return data
    }
    createApp(Panel, { onboarding: true }).provide('ocv', ws).mount('#test')
  })
  const panel = '#agent-supervision'
  const toggle = panel + ' [role=switch]'
  const refresh = panel + ' button:first-child'
  const read = () => page.$eval(panel, el => el.textContent)
  const enabled = () => page.$eval(toggle, el => el.ariaChecked)
  await page.waitForSelector(panel + ' [role=alert]')
  assert.equal(await page.$(toggle), null)
  assert.doesNotMatch(await read(), /private-message|已开启/)
  await page.evaluate(() => {
    const report = {
      id: 'demo', revision: 1, phase: 'plan', title: '测试', summary: '预计安排', fps: 24,
      warnings: [], shots: [{ id: 'S1', anchor: '原稿', action: '停在取消键前', base: 'gen', route: '本地', start: 24, end: 60 }]
    }
    Object.assign(window.fixture, {
      fail: false, plan: report, reports: [{ ...report, phase: 'delivery', revision: 2, summary: '时间线未核验', warnings: ['缺少预约镜头'] },
        { ...report, id: 'other', summary: '另一份报告' }]
    })
  })
  await page.click(refresh)
  await page.waitForSelector(toggle)
  assert.equal(await enabled(), 'true')
  assert.match(await read(), /强烈建议开启.*查漏镜.*时间线.*换成静图/s)
  assert.match(await read(), /优先推荐 OCV 动态视频.*原理、数据.*Vibe 图解动画.*最终由你决定/s)
  assert.match(await read(), /单独出图、配音等不受影响.*不会自动花钱.*不改变预算、权限或确认模式/s)
  assert.match(await read(), /时间线未核验.*缺少预约镜头/s)
  await page.click(panel + ' summary')
  assert.match(await read(), /停在取消键前.*0:01.0.*0:02.5.*生成视频.*本地/s)
  await page.click(panel + ' select + button')
  assert.match(await read(), /预计安排/)
  assert.doesNotMatch(await read(), /缺少预约镜头/)
  await page.click(panel + ' select + button')
  assert.match(await read(), /缺少预约镜头/)
  assert.equal(await page.$eval(panel, el => el.scrollWidth <= el.clientWidth + 1), true)
  await page.$eval(panel + ' select', el => { el.selectedIndex = 1; el.dispatchEvent(new Event('change')) })
  assert.match(await read(), /另一份报告/)
  await page.type('.roots textarea', 'draft')
  await page.click(toggle)
  await page.waitForSelector(toggle + '[aria-checked=false]')
  assert.match(await read(), /已按你的选择关闭.*已有报告仍可查看.*另一份报告/s)
  assert.doesNotMatch(await read(), /强烈建议开启|优先推荐 OCV 动态视频/)
  assert.equal(await page.$eval('.roots textarea', el => el.value), 'draft')
  assert.deepEqual(await page.evaluate(() => window.fixture.writes), [['/api/agent/supervision', { enabled: false }]])
  await page.evaluate(() => { window.fixture.fail = true })
  await page.click(toggle)
  await page.waitForSelector(panel + ' [role=alert]')
  assert.equal(await enabled(), 'false')
  assert.doesNotMatch(await read(), /private-message/)
  await page.evaluate(() => { Object.assign(window.fixture, { fail: false, hold: true }) })
  await page.click(refresh)
  await page.waitForFunction(() => !!window.fixture.done)
  await page.evaluate(() => {
    Object.assign(window.fixture, { hold: false, reports: [], enabled: true })
    window.ws.session = { auth_mode: 'account', user: { id: 2 } }
  })
  await page.waitForSelector(toggle + '[aria-checked=true]')
  await page.evaluate(async () => {
    window.fixture.done()
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
  })
  assert.doesNotMatch(await read(), /预计安排|缺少预约镜头|另一份报告/)
  assert.equal(await enabled(), 'true')
  await page.evaluate(() => { window.ws.session.user = null })
  await page.waitForSelector(toggle, { hidden: true })
  assert.match(await read(), /登录工作台/)
  assert.deepEqual(errors, [])
  console.log('AI supervision: unavailable, report selection, save, rollback, permission draft, account change and late responses passed')
} finally {
  await browser?.close()
  await server.close()
}
