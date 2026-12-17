// Run: node frontend/tests/agent-onboarding.mjs <chrome-executable> [optional screenshot prefix]
// Only mock responses: no access to OCV, OS clipboard, AI tool settings or generation.
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import puppeteer from 'puppeteer-core'
import { fileURLToPath } from 'node:url'

process.chdir(fileURLToPath(new URL('../', import.meta.url)))
const server = await createServer({
  server: { host: '127.0.0.1', port: 0, open: false },
  plugins: [{ name: 'agent-page-test',
    resolveId(id) { if (id === '/agent-test-entry.js') return id },
    load(id) { if (id === '/agent-test-entry.js') return "export { createApp, h } from 'vue'" },
    configureServer(vite) {
    vite.middlewares.use((req, res, next) => {
      if (req.url.startsWith('/api/')) { res.statusCode = 403; return res.end() }
      if (req.url !== '/agent-test') return next()
      res.setHeader('Content-Type', 'text/html; charset=utf-8')
      res.end('<!doctype html><html lang="zh-CN"><body><div class="studio live-studio"><section id="test" class="content agent-content" style="display:grid;grid-template-columns:minmax(0,1fr);gap:18px;max-width:1400px"></section></div></body></html>')
    })
  }}]
})
let browser
try {
  await server.listen()
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  page.setDefaultTimeout(6500)
  const errors = []
  page.on('pageerror', e => errors.push(String(e)))
  await page.setViewport({ width: 1260, height: 940 })
  await page.goto(server.resolvedUrls.local[0] + 'agent-test')
  await page.evaluate(async () => {
    const { createApp, h } = await import('/agent-test-entry.js')
    const { default: Panel } = await import('/src/components/OcvMcpEndpointPanel.vue')
    const { default: Budget } = await import('/src/components/AgentBudgetSettings.vue')
    for (const css of ['style','prototype/prototype','studio','polish']) await import('/src/' + css + '.css')
    const { useAppearance } = await import('/src/useAppearance.js')
    window.theme = useAppearance()
    const state = window.fixture = {
      calls: [], clipboard: '', fail: false, installed: true, local: true, entries: [],
      settings: { port: 8021, auto_start: false, allow_generation: false, upload_roots: [] },
      budget: { limited: false, limits: { daily: {}, total: {} }, used: { daily: {}, total: {} }, remaining: { daily: {}, total: {} } }
    }
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => {
      if (state.fail) throw Error('clipboard blocked')
      state.clipboard = text
    } } })
    const ok = result => new Response(JSON.stringify(result))
    window.fetch = async (url, {method = 'GET', body} = {}) => {
      state.calls.push(method + ' ' + url)
      if (url.startsWith('/api/agent/activity?')) return ok({ budget: state.budget, items: [] })
      if (url === '/api/agent/budget' && method === 'PUT') {
        state.budget.limits = JSON.parse(body)
        state.budget.limited = true
        return ok(state.budget)
      }
      const base = '/api/ocv-mcp-endpoint'
      if (url === base + '/register-clients') return ok({clients:[
        { client:'Codex', status:'registered' },
        { client:'Claude Code', status:'already_registered', unverified:true },
        { client:'Cursor', status:'already_registered', differs:true },
        { client:'Claude 桌面版', status:'not_installed' }
      ]})
      if (url === base + '/connection-info') return ok({ url: 'http://127.0.0.1:8021/mcp', header:'Authorization', value:'Bearer test-private-value' })
      if (url === base && method === 'PUT') state.settings = JSON.parse(body)
      else if (url === base + '/stop') state.entries = []
      else if (url === base + '/start') {
        if (state.failStart) return new Response('{"detail":"模拟启动失败"}', {status:409})
        state.entries = [{ port:state.settings.port, allow_generation:state.settings.allow_generation }]
      } else if (url !== base || method !== 'GET') throw Error('Unexpected request ' + url)
      return ok({ local_mode:state.local, installed:state.installed, settings:state.settings,
        running:state.entries.length > 0, entries:state.entries, local_client:{ codex:'mock-config', claude_code:'mock-command', json:'mock-json' } })
    }
    createApp({render: () => [h(Panel,{onboarding:true}),h(Budget)]}).mount('#test')
  })
  const calls = () => page.evaluate(() => window.fixture.calls)
  const clipboard = () => page.evaluate(() => window.fixture.clipboard)
  const content = selector => page.$eval(selector, el => el.textContent)
  const click = async selector => {
    await page.click(selector)
    // Connection actions share the panel's busy flag. Wait for response.json()
    // and Vue to finish before checking feedback or clicking the next button.
    await page.waitForSelector('.agent-check .copy-prompt:enabled')
  }
  const screen = async name => {
    if (process.argv[3]) await page.screenshot({ path:process.argv[3] + name + '.png', fullPage:true })
  }
  const checkFit = async () => assert.deepEqual(await page.evaluate(() =>
    [...document.querySelectorAll('#test, .connection-card, .agent-prompts, .permissions, .ab-card')].filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.className)
  ), [])
  await page.waitForSelector('.register-clients')
  await page.waitForSelector('.ab-table')
  await screen('local')
  await checkFit()
  if (process.argv[3]) {
    const bottom = await page.$eval('.agent-examples', el => Math.ceil(el.getBoundingClientRect().bottom) + 16)
    await page.screenshot({ path:process.argv[3] + 'start.png', clip:{ x:0, y:0, width:1260, height:bottom } })
  }
  assert.doesNotMatch(await content('.connection-card'), /未开启|已连通/)
  await click('.agent-check .copy-prompt')
  assert.match(await clipboard(), /ocv_guide.*ocv_connection.*不要上传/)
  assert.match(await clipboard(), /只检查连接，不要打开浏览器、引导配置或索取密钥/)
  assert.doesNotMatch(await clipboard(), /ocv_open_settings|注册|号池|集群|托管费/)
  assert.equal(await page.$eval('.service-help', el => el.open), false)
  await click('.service-help summary')
  assert.match(await content('.service-help'), /本地 Tela.*还没配.*没登录云端.*浏览器打开对应设置页.*不要发到聊天里/s)
  assert.match(await content('.service-help'), /语言模型.*图像接口.*视频接口.*Qwen 配音/s)
  assert.match(await content('.service-help'), /注册新账户.*服务概览.*使用号池.*集群.*稳定版.*5% 托管费.*固定报价不再加收/s)
  await checkFit()
  await click('.service-help summary')
  assert.ok(await page.$('.agent-check .prompt-success'))
  assert.equal(await page.$('.agent-examples .prompt-success'), null)
  const buttons = await page.$$('.example-list button')
  assert.equal(buttons.length, 7)
  for (const button of buttons) {
    await button.click()
    await click('.agent-examples .copy-prompt')
    assert.equal(await clipboard(), await content('.example-text p'))
    assert.match(await clipboard(), /等我确认/)
    assert.doesNotMatch(await clipboard(), /ocv_open_settings|注册|号池|托管费/)
  }
  assert.deepEqual((await calls()).sort(), ['GET /api/agent/activity?limit=200&include_edits=true','GET /api/ocv-mcp-endpoint'])
  await click('.register-clients')
  await page.waitForSelector('.reg-results')
  assert.match(await content('.reg-results'), /已登记.*尚未核实.*未覆盖.*未检测到/s)
  await click('.connection-card summary')
  await click('.connection-card details button:nth-child(2)')
  assert.equal(await clipboard(), 'mock-config')
  await click('.route-picker button:last-child')
  assert.equal(await page.$('.reg-results'), null)
  assert.match(await content('.connection-card'), /网址入口未开启/)
  await click('.connection-card button.primary')
  await page.waitForSelector('.web-fields')
  await screen('web')
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.setViewport({ width:1260, height:940 })
  assert.match(await content('.connection-card'), /入口已开启/)
  assert.ok(!(await calls()).some(s => s.includes('connection-info')))
  await click('.web-fields button')
  assert.equal(await clipboard(), 'http://127.0.0.1:8021/mcp')
  await click('.agent-check .copy-prompt')
  assert.ok(await page.$('.prompt-success'))
  assert.doesNotMatch(await clipboard(), /ocv_open_settings|注册|号池|集群|托管费/)
  await click('.web-fields > div:last-child button')
  assert.equal(await clipboard(), 'Bearer test-private-value')
  assert.ok(!(await content('body')).includes('test-private-value'))
  assert.equal(await page.$('.prompt-success'), null)
  await page.evaluate(() => { window.fixture.fail = true })
  await click('.web-fields > div:last-child button')
  assert.ok(!(await content('body')).includes('test-private-value'))
  await click('.agent-check .copy-prompt')
  assert.match(await content('.agent-check [role="alert"]'), /请勿直接粘贴/)
  assert.match(await content('.agent-check .manual-copy'), /ocv_connection/)
  await page.evaluate(() => { window.fixture.fail = false })
  await click('.ai-heading nav button')
  assert.equal(await page.evaluate(() => document.activeElement.id), 'agent-permissions')
  await click('.check-generation input')
  await page.type('.roots textarea','D:\\A\nD:\\B')
  await click('.route-picker button:first-child')
  assert.ok(await page.$eval('.register-clients', el => el.disabled))
  await click('.permissions button.primary')
  assert.deepEqual(await page.evaluate(() => window.fixture.settings), { port:8021, auto_start:false, allow_generation:true, upload_roots:['D:\\A','D:\\B'] })
  assert.match(await content('.permissions'), /请重启网址入口/)
  await click('.route-picker button:last-child')
  await page.evaluate(() => { window.fixture.failStart = true })
  await click('.connection-card .mcp-actions button')
  assert.match(await content('.connection-card'), /网址入口未开启.*模拟启动失败/s)
  await click('.connection-card summary')
  await click('.connection-card details input[type=checkbox]')
  await click('.connection-card button.primary:not(:disabled)')
  assert.deepEqual(await page.evaluate(() => window.fixture.settings), { port:8021, auto_start:true, allow_generation:true, upload_roots:['D:\\A','D:\\B'] })
  await click('.ai-heading nav button:nth-child(2)')
  assert.equal(await page.evaluate(() => document.activeElement.id), 'agent-budget')
  await click('.ab-presets button:nth-of-type(2)')
  await click('.ab-filters input')
  // Budget settings have their own busy state while refreshing activity.
  await page.waitForSelector('.ab-filters input:enabled')
  assert.equal(await page.$eval('.ab-table input', el => el.value), '10')
  assert.equal(await page.$eval('.ab-actions .primary-btn', el => el.disabled), false)
  await click('.ab-actions .primary-btn')
  await page.waitForSelector('.ab-filters input:enabled')
  assert.equal(await page.evaluate(() => window.fixture.budget.limits.daily.paid_tts_requests), 5)
  assert.doesNotMatch(await content('.ab-table'), /undefined/)
  await click('.ai-heading nav button:last-child')
  assert.equal(await page.evaluate(() => document.activeElement.id), 'agent-activity')
  await page.evaluate(() => { window.fixture.installed = false })
  await click('.connection-card .quiet')
  assert.match(await content('.connection-card code'), /-NoRegister/)
  await click('.route-picker button:first-child')
  assert.doesNotMatch(await content('.connection-card code'), /-NoRegister/)
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.evaluate(() => { window.fixture.local = false })
  await click('.connection-card .quiet')
  assert.equal(await page.$('.register-clients'), null)
  assert.ok(await page.$eval('.check-generation input', el => el.disabled))
  await page.evaluate(() => window.theme.chooseTheme(window.theme.appearancePresets[1]))
  await screen('phone')
  await checkFit()
  assert.equal(await page.$eval('.ab-period', el => getComputedStyle(el).display), 'block')
  assert.deepEqual(errors, [])
  console.log('AI onboarding: read-only entry, prompts, registration, URL privacy, permission changes, failed restart, budget, setup and account restrictions passed')
} finally {
  if (browser) await browser.close()
  await server.close()
}
