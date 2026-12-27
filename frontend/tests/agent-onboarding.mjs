// Run: node frontend/tests/agent-onboarding.mjs <chrome-executable> [optional screenshot prefix]
// Only mock responses: no access to OCV, OS clipboard, AI tool settings or generation.
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'
import { fileURLToPath } from 'node:url'

process.chdir(fileURLToPath(new URL('../', import.meta.url)))
const server = await createServer({
  // Do not share the running app's proxy or optimized dependencies.
  configFile: false, cacheDir: 'node_modules/.cache/agent-onboarding',
  optimizeDeps: { include: ['vue'], noDiscovery: true },
  server: { host: '127.0.0.1', port: 0, hmr: false, open: false },
  plugins: [vue(), { name: 'agent-page-test',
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
      calls: [], clipboard: '', fail: false, installed: true, local: true, entries: [], upgrades: [],
      receipts: { reports: [], recent: { id:'recent', time:0, items:[], external:[], missing:0 } },
      files: [{ name:'之前的照片.jpg', bytes:120, uri:'ocv://imports/' + '0'.repeat(32) }], uploads: [],
      settings: { port: 8021, auto_start: false, allow_generation: false, upload_roots: [] },
      budget: { limited: false, limits: { daily: {}, total: {} }, used: { daily: {}, total: {} }, remaining: { daily: {}, total: {} } }
    }
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => {
      if (state.fail) throw Error('clipboard blocked')
      state.clipboard = text
    } } })
    const ok = result => new Response(JSON.stringify(result))
    window.fetch = async (url, {method = 'GET', body, headers} = {}) => {
      state.calls.push(method + ' ' + url)
      if (url === '/api/codex-bridge/info' && method === 'GET') return ok({ client_path: 'mock-client' })
      if (method === 'GET' && ['/api/codex-bridge/drafts?include_archived=true', '/api/codex-bridge/projects'].includes(url)) return ok({ items: [] })
      if (url === '/api/agent/production-receipts' && method === 'GET') return state.receipts
        ? ok(state.receipts) : new Response('{"detail":"private-error"}', { status:404 })
      if (url.startsWith('/api/agent/activity?')) return ok({ budget: state.budget, items: [] })
      if (url === '/api/agent/budget' && method === 'PUT') {
        state.budget.limits = JSON.parse(body)
        state.budget.limited = true
        return ok(state.budget)
      }
      const base = '/api/ocv-mcp-endpoint'
      if (url === base + '/upgrade-uploads') {
        const h = new Headers(headers)
        if (method !== 'POST' || h.get('X-OCV-Upgrade') !== '1' || h.get('Content-Type') !== 'application/json') throw Error('Invalid upgrade request')
        const request = JSON.parse(body)
        state.upgrades.push(request)
        if (state.failUpgrade) return new Response('{"detail":"模拟检查失败"}', { status:409 })
        if (request.client === 'cursor') return ok({ client:'Cursor', status:'skipped', reason:'自定义配置未修改' })
        if (request.client === 'claude-desktop') return ok({ client:'Claude 桌面版', status:'already_live', reason:'已跟随设置' })
        return request.dry_run
          ? ok({ client:request.client === 'workbuddy' ? 'WorkBuddy' : 'Codex', status:'would_upgrade', reason:'可以升级' })
          : ok({ client:'Codex', status:'upgraded', reason:'已升级', backup:'private-backup-path' })
      }
      if (url === base + '/imports' && method === 'GET') return ok({ items:state.files })
      if (url.startsWith(base + '/imports')) {
        const h = new Headers(headers)
        if (method !== 'POST' || h.get('X-OCV-Import') !== '1') throw Error('Missing import header')
        if (url === base + '/imports/revoke') {
          if (h.get('Content-Type') !== 'application/json') throw Error('Expected JSON')
          const { uri } = JSON.parse(body)
          state.files = state.files.filter(f => f.uri !== uri)
          return ok({ items:state.files, warning:state.revokeWarning })
        }
        if (state.uploading || !(body instanceof FormData) || [...body.keys()].join() !== 'file' || h.has('Content-Type')) {
          throw Error('Expected serial, single-file multipart uploads')
        }
        state.uploading = true
        await new Promise(resolve => setTimeout(resolve, 10))
        state.uploading = false
        const file = body.get('file')
        state.uploads.push(file.name)
        if (file.name === 'bad.mp3') return new Response('{"detail":"模拟文件错误"}', { status:422 })
        const duplicate = state.files.find(item => item.name === file.name)
        if (duplicate) return ok(duplicate)
        const item = { name:file.name, bytes:file.size, uri:'ocv://imports/' + String(state.uploads.length).padStart(32, '0') }
        state.files.unshift(item)
        return ok(item)
      }
      if (url === base + '/register-clients') return ok({clients:[
        { client:'Codex', status:'registered' },
        { client:'Claude Code', status:'already_registered', unverified:true },
        { client:'Cursor', status:'already_registered', differs:true },
        { client:'Claude 桌面版', status:'not_installed' },
        ...(state.legacy ? [] : [{ client:'WorkBuddy', status:'registered' }])
      ]})
      if (url === base + '/connection-info') return ok({ url: 'http://127.0.0.1:8021/mcp', header:'Authorization', value:'Bearer test-private-value' })
      if (url === base && method === 'PUT') state.settings = JSON.parse(body)
      else if (url === base + '/stop') state.entries = []
      else if (url === base + '/start') {
        if (state.failStart) return new Response('{"detail":"模拟启动失败"}', {status:409})
        state.entries = [{ port:state.settings.port, allow_generation:state.settings.allow_generation, live_uploads:true }]
      } else if (url !== base || method !== 'GET') throw Error('Unexpected request ' + url)
      return ok({ local_mode:state.local, installed:state.installed, settings:state.settings,
        running:state.entries.length > 0, entries:state.entries, local_client:{
          codex:'mock-config', claude_code:'mock-command', json:JSON.stringify({ mcpServers: {
            ocv:{ command:'D:/测试 安装/python.exe', args:['D:/测试 安装/mcp_server.py','--use-app-settings'] }
          } })
        } })
    }
    createApp({render: () => [h(Panel,{onboarding:true}),h(Budget)]}).mount('#test')
  })
  const calls = () => page.evaluate(() => window.fixture.calls)
  const clipboard = () => page.evaluate(() => window.fixture.clipboard)
  const selectFiles = names => page.$eval('.file-imports input[type=file]', (input, names) => {
    const data = new DataTransfer()
    for (const name of names) data.items.add(new File(['mock'], name))
    input.files = data.files
    input.dispatchEvent(new Event('change', { bubbles:true }))
  }, names)
  const upload = n => 'ocv://imports/' + String(n).padStart(32, '0')
  const copiedUris = async () => (await clipboard()).match(/ocv:\/\/imports\/[0-9a-f]{32}/g)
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
    [...document.querySelectorAll('#test, .connection-card, .agent-prompts, .permissions, .file-imports, .import-list, .ab-card, #agent-receipt, .receipt-actions, .receipt-summary')].filter(el => el.scrollWidth > el.clientWidth + 1).map(el => el.className)
  ), [])
  await page.waitForSelector('.register-clients:enabled')
  await page.waitForSelector('.ab-table')
  await screen('local')
  await checkFit()
  if (process.argv[3]) {
    const bottom = await page.$eval('.agent-examples', el => Math.ceil(el.getBoundingClientRect().bottom) + 16)
    await page.screenshot({ path:process.argv[3] + 'start.png', clip:{ x:0, y:0, width:1260, height:bottom } })
  }
  assert.doesNotMatch(await content('.connection-card'), /未开启|已连通/)
  assert.match(await content('.route-picker button:first-child'), /WorkBuddy/)
  assert.match(await content('.connection-card'), /手机遥控.*执行任务的电脑/)
  await click('.agent-check .copy-prompt')
  assert.match(await clipboard(), /ocv_guide.*ocv_connection.*connected=true.*entry_points.*配音和视频.*check.*不要上传/)
  assert.match(await clipboard(), /不要展示路径或凭据.*模型就绪/)
  assert.match(await clipboard(), /只检查连接，不要打开浏览器、引导配置或索取密钥/)
  assert.doesNotMatch(await clipboard(), /ocv_open_settings|注册|号池|集群|托管费/)
  assert.equal(await page.$eval('.service-help', el => el.open), false)
  await click('.service-help summary')
  assert.match(await content('.service-help'), /本地 Tela.*还没配.*没登录云端.*浏览器打开对应设置页.*不要发到聊天里/s)
  assert.match(await content('.service-help'), /首次设置.*预填自定义语言和视频节点.*刷新节点.*补填 Key.*保存后再选择是否设为当前/s)
  assert.match(await content('.service-help'), /语言模型.*图像接口.*视频接口.*Qwen 配音/s)
  assert.match(await content('.service-help'), /注册新账户.*服务概览.*使用号池.*集群.*稳定版.*5% 托管费.*固定报价不再加收/s)
  await checkFit()
  await click('.service-help summary')
  assert.ok(await page.$('.agent-check .prompt-success'))
  assert.equal(await page.$('.agent-examples .prompt-success'), null)
  const [setup, ...buttons] = await page.$$('.example-list button')
  assert.equal(await setup.evaluate(el => el.textContent), '首次设置')
  assert.equal(await setup.evaluate(el => el.getAttribute('aria-pressed')), 'true')
  await click('.agent-examples .copy-prompt')
  const setupPrompt = await clipboard()
  assert.equal(setupPrompt, await content('.example-text p'))
  assert.match(setupPrompt, /首次设置.*先检查连接和已有配置.*自己的 API.*登录号池.*以后再说/)
  assert.match(setupPrompt, /整片制作.*监督.*强烈建议开启.*漏镜.*动态镜头.*换成静图.*不代表同意付费.*已关闭就不再问/)
  assert.match(setupPrompt, /素材目录.*可以跳过.*只用工具箱/)
  assert.match(setupPrompt, /我确认后预填接口地址、模型和协议.*Key 我自己在 OCV 本机粘贴/)
  assert.match(setupPrompt, /不要代登录、授权目录、生成或付费/)
  assert.doesNotMatch(setupPrompt, /等我确认后再上传、修改或生成/)
  assert.equal(buttons.length, 8)
  assert.equal(await buttons[4].evaluate(el => el.textContent), '按原稿做口播')
  for (const button of buttons) {
    await button.click()
    await click('.agent-examples .copy-prompt')
    assert.equal(await clipboard(), await content('.example-text p'))
    assert.match(await clipboard(), /等我确认/)
    if (buttons.indexOf(button) < 4) assert.doesNotMatch(await clipboard(), /整片监督|开启监督|漏镜|分镜方案/)
    if (button === buttons[4]) {
      assert.match(await clipboard(), /不改稿.*ocv_guide.*ocv_connection.*没连上就停下.*出镜还是只用旁白/)
      assert.match(await clipboard(), /授权.*原声.*对口型.*样片的制作方案.*不擅自改成配图轮播.*不用代码编曲/)
    }
    if (button === buttons[5]) assert.match(await clipboard(), /我来写解说词.*OCV.*实拍或代码动画/)
    if (button === buttons[5] || button === buttons[6]) {
      assert.match(await clipboard(), /优先推荐 OCV 动态视频.*原理.*Vibe 图解动画.*由我/)
    }
    if (button === buttons[6]) {
      assert.match(await clipboard(), /按我的原稿.*没收到原稿就先问我要/)
      assert.match(await clipboard(), /整片监督设置.*开启时核对漏镜.*关闭就不再问/)
    }
    assert.doesNotMatch(await clipboard(), /ocv_open_settings|注册|号池|托管费/)
  }
  assert.deepEqual((await calls()).sort(), ['GET /api/agent/activity?limit=200&include_edits=true','GET /api/agent/production-receipts','GET /api/ocv-mcp-endpoint','GET /api/ocv-mcp-endpoint/imports'])
  await click('.ai-heading nav button:nth-child(3)')
  assert.equal(await page.evaluate(() => document.activeElement.id), 'agent-receipt')
  assert.match(await content('#agent-receipt'), /还没有可查的 AI 制作记录/)
  assert.equal(await page.$('.copy-receipt'), null)
  await click('.ask-receipt')
  assert.match(await clipboard(), /哪些由 OCV 实际完成.*没用 OCV 就直说.*不要重新生成.*ocv_agent_production_receipt_save/)
  const refreshReceipt = async () => {
    await click('.refresh-receipt')
    await page.waitForSelector('.refresh-receipt:enabled')
  }
  await page.evaluate(() => {
    const { reports, recent } = window.fixture.receipts
    recent.time = 1700000000
    recent.items = [{ stage:'图片', status:'pending', detail:'已提交' }]
    const voice = { stage:'配音', status:'completed', channel:'本地 IndexTTS', detail:'已生成', cost:'本地运行', ref:'tts_' + 'a'.repeat(48), path:'private-path' }
    reports.push({ id:'b'.repeat(32), time:1700000001, external:['剪辑','配乐'], missing:1, items:[
      voice, { ...voice, ref:'tts_2' }, ...recent.items, { stage:'导出', status:'unverified' }, { stage:'视频', status:'failed' }
    ] })
  })
  await refreshReceipt()
  await page.waitForSelector('.receipt-summary')
  assert.match(await content('#agent-receipt .confirmed'), /配音 × 2/)
  assert.doesNotMatch(await content('#agent-receipt .confirmed'), /图片|导出|视频|剪辑|配乐/)
  assert.match(await content('#agent-receipt .external'), /自述.*未经 OCV 核实.*剪辑、配乐/)
  assert.match(await content('#agent-receipt .unresolved'), /图片、导出、视频.*1 项未找到/)
  await click('#agent-receipt summary')
  await click('.copy-receipt')
  assert.match(await clipboard(), /本地 IndexTTS.*本地运行.*tts_a.*未完成.*图片.*待核实.*导出.*未成功.*视频.*用量不是扣费金额/s)
  assert.doesNotMatch(await clipboard(), /private-path|test-private-value/)
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.setViewport({ width:1260, height:940 })
  await page.select('#agent-receipt select', 'recent')
  assert.equal(await page.$('#agent-receipt [role=status]'), null)
  assert.match(await content('#agent-receipt'), /不同作品.*暂无已核实.*不能判断/s)
  await page.select('#agent-receipt select', 'b'.repeat(32))
  await page.evaluate(() => { window.fixture.receipts.recent.time += 2 })
  await refreshReceipt()
  assert.equal(await page.$eval('#agent-receipt select', el => el.value), 'recent')
  await page.evaluate(() => { window.fixture.receipts = null })
  await refreshReceipt()
  assert.match(await content('#agent-receipt [role=alert]'), /未能读取/)
  assert.doesNotMatch(await content('#agent-receipt'), /private-error|没有可查/)
  assert.equal(await page.$('.copy-receipt'), null)
  await click('.register-clients')
  await page.waitForSelector('.reg-results')
  assert.match(await content('.reg-results'), /已登记.*尚未核实.*未覆盖.*未检测到/s)
  assert.match(await content('.reg-results'), /WorkBuddy：已登记.*新开任务/s)
  await page.evaluate(() => { window.fixture.legacy = true })
  await click('.register-clients')
  assert.doesNotMatch(await content('.reg-results'), /WorkBuddy：已登记/)
  await click('.connection-card summary')
  assert.match(await content('.connection-card details'), /WorkBuddy.*插件 → MCP 服务器 → 配置 MCP.*不要覆盖原文件.*不要把配置发到聊天里/s)
  await click('.copy-mcp-json')
  assert.deepEqual(JSON.parse(await clipboard()), { mcpServers:{
    ocv:{command:'D:/测试 安装/python.exe', args:['D:/测试 安装/mcp_server.py','--use-app-settings']}
  } })
  assert.ok(!(await calls()).some(s => s.includes('connection-info')))
  assert.equal(await page.$('.prompt-success'), null)
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.setViewport({ width:1260, height:940 })
  await click('.connection-card details button:nth-child(2)')
  assert.equal(await clipboard(), 'mock-config')
  const upgrades = () => page.evaluate(() => window.fixture.upgrades)
  await click('.upgrade-uploads summary')
  assert.deepEqual(await upgrades(), [])
  assert.equal(await page.$('.confirm-uploads'), null)
  await page.select('.upgrade-uploads select', 'workbuddy')
  await click('.check-uploads')
  assert.match(await content('.confirm-uploads'), /WorkBuddy/)
  assert.match(await content('.upgrade-uploads'), /手选导入.*固定目录和单文件授权独立保留.*生成和删除权限不变/s)
  await click('.confirm-uploads + button')
  assert.equal(await page.$('.confirm-uploads'), null)
  await click('.check-uploads')
  await page.select('.upgrade-uploads select', 'cursor')
  assert.equal(await page.$('.confirm-uploads'), null)
  await click('.check-uploads')
  assert.match(await content('.upgrade-uploads'), /自定义配置未修改/)
  assert.equal(await page.$('.confirm-uploads'), null)
  await page.select('.upgrade-uploads select', 'claude-desktop')
  await click('.check-uploads')
  assert.match(await content('.upgrade-uploads'), /已配置为跟随素材授权/)
  assert.equal(await page.$('.confirm-uploads'), null)
  await page.select('.upgrade-uploads select', 'codex')
  await click('.check-uploads')
  await page.evaluate(() => { window.fixture.failUpgrade = true })
  await click('.check-uploads')
  assert.equal(await page.$('.confirm-uploads'), null)
  assert.match(await content('.connection-card [role=alert]'), /模拟检查失败/)
  await page.evaluate(() => { window.fixture.failUpgrade = false })
  await click('.check-uploads')
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.setViewport({ width:1260, height:940 })
  assert.deepEqual(await upgrades(), ['workbuddy', 'workbuddy', 'cursor', 'claude-desktop', 'codex', 'codex', 'codex'].map(client => ({ client, dry_run:true })))
  await click('.confirm-uploads')
  assert.deepEqual((await upgrades()).filter(s => !s.dry_run), [{ client:'codex', dry_run:false }])
  assert.equal(await page.$('.confirm-uploads'), null)
  assert.match(await content('.upgrade-uploads'), /已备份并升级.*重启 Codex.*新对话.*live_uploads.*accepts_import_uri/s)
  assert.doesNotMatch(await content('.upgrade-uploads'), /private-backup/)
  await click('.verify-uploads')
  assert.match(await clipboard(), /ocv_guide.*ocv_connection.*live_uploads.*accepts_import_uri.*不要上传/)
  await click('.route-picker button:last-child')
  assert.equal(await page.$('.upgrade-uploads'), null)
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
  assert.match(await content('.import-list'), /之前的照片/)
  assert.equal(await page.$('.copy-batch'), null)
  const pair = ['private-image.png', 'voice.wav']
  const previous = await clipboard()
  await selectFiles(pair)
  assert.match(await content('.file-imports .pending'), /private-image\.png.*voice\.wav/)
  await click('.store-files + button')
  assert.equal(await page.$('.store-files'), null)
  await selectFiles(pair)
  assert.ok(!(await calls()).some(s => s.startsWith('POST ') && s.includes('/imports')))
  await click('.store-files')
  assert.deepEqual(await page.evaluate(() => window.fixture.uploads), pair)
  assert.equal(await clipboard(), previous)
  assert.doesNotMatch(await content('.file-imports'), /ocv:\/\//)
  await click('.copy-batch')
  assert.deepEqual(await copiedUris(), [upload(1), upload(2)])
  assert.match(await clipboard(), /等我确认.*图片：ocv:.*音频：ocv:/s)
  assert.doesNotMatch(await clipboard(), /private-image|voice\.wav|之前的照片/)
  await click('.import-list li:first-child button')
  assert.deepEqual(await copiedUris(), [upload(1)])
  await click('.web-fields > div:last-child button')
  assert.equal(await page.$('.file-imports [role=status]'), null)
  await page.evaluate(() => { window.fixture.fail = true })
  await click('.copy-batch')
  assert.match(await content('.file-imports [role=alert]'), /请勿直接粘贴/)
  assert.ok(!(await content('body')).includes('test-private-value'))
  assert.equal((await content('.file-imports pre')).includes(upload(0)), false)
  await page.evaluate(() => { window.fixture.fail = false })
  await selectFiles(['a'.repeat(100) + '.jpeg', 'bad.mp3', 'voice2.wav'])
  assert.equal(await page.$('.copy-batch'), null)
  await click('.store-files')
  assert.match(await content('.file-imports [role=alert]'), /bad\.mp3.*模拟文件错误/)
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.setViewport({ width:1260, height:940 })
  await click('.copy-batch')
  assert.deepEqual(await copiedUris(), [upload(3), upload(5)])
  await click('.import-list li:first-child button:last-child')
  assert.equal(await page.$('.copy-batch'), null)
  assert.match(await content('.file-imports [role=status]'), /已撤销/)
  assert.equal(await page.$$eval('.import-list li', list => list.length), 4)
  assert.doesNotMatch(await content('.import-list'), /aaa\.jpeg/)
  assert.match(await content('.import-list'), /之前的照片/)
  await selectFiles(['voice.wav', 'voice.wav'])
  await click('.store-files')
  assert.equal(await page.$$eval('.import-list li', list => list.length), 4)
  assert.equal(await page.$('.copy-batch'), null)
  await click('.import-list li:first-child button')
  assert.deepEqual(await copiedUris(), [upload(2)])
  await page.evaluate(() => { window.fixture.revokeWarning = '文件已被修改，保留该文件。' })
  await click('.import-list li:first-child button:last-child')
  assert.match(await content('.file-imports [role=status]'), /已撤销/)
  assert.doesNotMatch(await content('.file-imports [role=status]'), /删除/)
  assert.match(await content('.file-imports [role=alert]'), /文件已被修改/)
  assert.equal(await page.$eval('.roots textarea', el => el.value), '')
  assert.equal(await page.$eval('.check-generation input', el => el.checked), false)
  await page.type('.roots textarea','D:\\A')
  await click('.permissions button.primary')
  assert.match(await content('.permissions [role=status]'), /自动刷新/)
  assert.doesNotMatch(await content('.connection-card'), /旧权限/)
  assert.equal(await page.$('.permissions .warn'), null)
  assert.ok(!(await calls()).some(s => s.endsWith('/stop')))
  await click('.check-generation input')
  await page.type('.roots textarea','\nD:\\B')
  await click('.route-picker button:first-child')
  assert.ok(await page.$eval('.register-clients', el => el.disabled))
  assert.ok(await page.$eval('.check-uploads', el => el.disabled))
  await click('.permissions button.primary')
  assert.deepEqual(await page.evaluate(() => window.fixture.settings), { port:8021, auto_start:false, allow_generation:true, upload_roots:['D:\\A','D:\\B'] })
  assert.match(await content('.permissions'), /请重启网址入口/)
  await click('.upgrade-uploads summary')
  await click('.check-uploads')
  assert.deepEqual(await page.$$eval('.upgrade-uploads li', rows => rows.map(row => row.textContent)), ['D:\\A', 'D:\\B'])
  await click('.route-picker button:last-child')
  await page.evaluate(() => { window.fixture.failStart = true })
  await click('.connection-card .mcp-actions button')
  assert.match(await content('.connection-card'), /网址入口未开启.*模拟启动失败/s)
  await click('.connection-card summary')
  await click('.connection-card details input[type=checkbox]')
  await click('.connection-card button.primary:not(:disabled)')
  assert.deepEqual(await page.evaluate(() => window.fixture.settings), { port:8021, auto_start:true, allow_generation:true, upload_roots:['D:\\A','D:\\B'] })
  // Older HTTP entries do not advertise live_uploads and need a restart even for roots alone.
  await page.evaluate(() => { window.fixture.entries = [{ port:8021, allow_generation:true }] })
  await click('.connection-card .quiet')
  await page.type('.roots textarea','\nD:\\C')
  await click('.permissions button.primary')
  assert.match(await content('.permissions .warn'), /请重启网址入口/)
  await page.evaluate(() => { window.fixture.failStart = false })
  await click('.connection-card .mcp-actions button')
  assert.equal(await page.$('.permissions .warn'), null)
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
  const countImports = async () => (await calls()).filter(s => s.includes('/imports')).length
  const beforeLock = await countImports()
  await page.evaluate(() => { window.fixture.installed = false })
  await click('.connection-card .quiet')
  assert.equal(await page.$('.file-imports'), null)
  assert.match(await content('.connection-card code'), /-NoRegister/)
  await click('.route-picker button:first-child')
  assert.doesNotMatch(await content('.connection-card code'), /-NoRegister/)
  await page.setViewport({ width:390, height:844 })
  await checkFit()
  await page.evaluate(() => { window.fixture.installed = true; window.fixture.local = false })
  await click('.connection-card .quiet')
  assert.equal(await page.$('.register-clients'), null)
  assert.equal(await page.$('.upgrade-uploads'), null)
  assert.equal(await page.$('.file-imports'), null)
  assert.equal(await countImports(), beforeLock)
  assert.ok(await page.$eval('.check-generation input', el => el.disabled))
  await page.evaluate(() => window.theme.chooseTheme(window.theme.appearancePresets[1]))
  await screen('phone')
  await checkFit()
  assert.equal(await page.$eval('.ab-period', el => getComputedStyle(el).display), 'block')
  // The compact project handoff must respect the same preference, without implicitly authorizing a run.
  await page.evaluate(async () => {
    const { createApp } = await import('/agent-test-entry.js')
    const { default: Bridge } = await import('/src/components/CodexBridgePanel.vue')
    createApp(Bridge, { compact: true }).mount(document.body.appendChild(document.createElement('div')))
  })
  await page.waitForSelector('.bridge-tools button')
  await page.click('.bridge-tools button')
  assert.match(await clipboard(), /只做素材不问整片设置.*优先推荐 OCV 动态视频.*Vibe 图解动画.*最终由我决定/)
  assert.match(await clipboard(), /已关闭就不再询问，不得自行开启.*监督不等于授权付费.*不授权生成、付费或删除/s)
  assert.deepEqual(errors, [])
  console.log('AI onboarding: read-only entry, prompts, registration, opt-in upload upgrade, URL privacy, imports, revocation, permission refresh, failed restart, budget, setup and account restrictions passed')
} finally {
  if (browser) await browser.close()
  await server.close()
}
