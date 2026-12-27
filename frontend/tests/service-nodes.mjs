// node frontend/tests/service-nodes.mjs <chrome-executable>
// Two standalone service panels; the test never connects to the OCV API.
import assert from 'node:assert/strict'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const server = await createServer({
  root: fileURLToPath(new URL('../', import.meta.url)), configFile: false, logLevel: 'error',
  cacheDir: 'node_modules/.cache/service-nodes', optimizeDeps: { include: ['vue'], noDiscovery: true },
  server: { host: '127.0.0.1', port: 0, hmr: false, open: false },
  plugins: [vue(), {
    name: 'mock-nodes',
    resolveId(id) { if (id === '/fixture.js') return id },
    load(id) { if (id === '/fixture.js') return "export { createApp, reactive, h, nextTick } from 'vue'" }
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
    const { createApp, reactive, h } = await import('/fixture.js')
    const { default: Language } = await import('/src/components/services/LanguageServicePanel.vue')
    const { default: Video } = await import('/src/components/services/VideoServicePanel.vue')
    const ws = window.ws = reactive({ session: { auth_mode: 'local', user: { id: 1 } }, form: { image_model: 'untouched' }, pool: true })
    const fixture = window.fixture = { writes: [], reads: [], confirm: true, fail: null }
    const address = 'https://example.test'
    const pending = { id: '0000000000000001', kind: 'language', base_url: address, name: 'MCP 预填', model: 'sample-model',
      revision: '2222222222222222', configured: false, key_count: 0, active: false, reasoning_compat: false, reply_timeout: 180 }
    const language = { nodes: [pending], current: null }
    const video = { nodes: [], current: { kind: 'video', protocol: 'async_task', model: 'existing', base_url: address, configured: true, key_count: 1 } }
    const ok = data => new Response(JSON.stringify(data))
    window.confirm = () => fixture.confirm
    window.fetch = async (url, opts = {}) => {
      if (!opts.method) {
        fixture.reads.push(url)
        if (url === '/api/language-presets') return ok({ current: { provider: 'custom', model: language.current?.model || 'old' } })
        if (url === '/api/api-keys') return ok({ keys: { language: { provider: 'custom', ...language.current } } })
        if (url === '/api/video-model') return ok({ ...video.current, has_api_key: true })
        if (url === '/api/service-nodes?kind=language') return ok(ws.session.user.id === 1 ? language : { nodes: [], current: null })
        if (url === '/api/service-nodes?kind=video') return ok(video)
        throw Error('unexpected GET ' + url)
      }
      const body = opts.body ? JSON.parse(opts.body) : {}
      fixture.writes.push({ url, method: opts.method, body, revision: opts.headers['If-Match'] })
      if (fixture.fail) return new Response(fixture.error || 'private-error', { status: fixture.fail })
      const target = body.kind === 'language' || url.includes(pending.id) ? language : video
      if (url.endsWith('/capture')) {
        video.nodes.push({ ...video.current, name: body.name, id: '0000000000000002', revision: '3333333333333333', active: true })
      } else if (opts.method === 'PUT') {
        const { api_keys, ...node } = body
        target.nodes = [{ ...node, id: node.id || '0000000000000003', revision: '4444444444444444',
          key_count: api_keys?.length || 0, configured: !!api_keys?.length, active: false }]
      } else if (opts.method === 'DELETE') target.nodes = []
      else if (url.endsWith('/activate')) {
        target.current = target.nodes[0]
        target.current.active = true
      } else throw Error('unexpected write')
      return ok(target)
    }
    createApp({ render: () => h('main', [
      h(Language, { id: 'language', form: ws.form, poolMode: ws.pool, status: ws.status,
        saving: false, saveAccount() {}, onKeys: keys => ws.status = keys.language, onState: data => ws.language = data }),
      h(Video, { id: 'video', onState: data => ws.video = data }),
    ]) }).provide('ocv', ws).mount('#test')
  })
  const lang = '#language .svc-nodes', video = '#video .svc-nodes'
  const button = async (scope, label, disabled = false) => {
    const result = await page.$eval(scope, (el, label) => {
      const b = Array.from(el.querySelectorAll('button')).find(x => x.textContent.trim() === label)
      if (!b) return 'missing'
      if (b.disabled) return 'disabled'
      b.click()
      return 'clicked'
    }, label)
    assert.equal(result, disabled ? 'disabled' : 'clicked', scope + ': ' + label)
  }
  const fill = (selector, value) => page.$eval(selector, (el, v) => {
    el.focus(); el.value = v; el.dispatchEvent(new Event('input', { bubbles: true }))
  }, value)
  const text = scope => page.$eval(scope, el => el.textContent)
  const writes = () => page.evaluate(() => window.fixture.writes)
  const last = async () => (await writes()).at(-1)
  await page.waitForSelector(lang + ' li')
  await page.waitForSelector(video + ' .svc-note')
  assert.equal((await writes()).length, 0)
  await button(lang, '设为当前', true)
  await button(lang, '补填 Key')
  await fill(lang + ' [type=password]', 'dummy-value')
  assert.ok(await page.evaluate(() => ws.language.dirty))
  await button('#language', '＋ 新增模型', true)
  await button(lang, '保存节点')
  assert.equal((await last()).revision, '2222222222222222')
  assert.deepEqual((await last()).body.api_keys, ['dummy-value'])
  assert.equal((await last()).body.reasoning_compat, false)
  assert.equal((await last()).body.reply_timeout, 180)
  assert.equal(await page.evaluate(() => ws.language.dirty), false)
  await button(lang, '设为当前', true)
  await page.evaluate(() => { ws.pool = false })
  await button(lang, '编辑')
  await fill(lang + ' [type=url]', 'https://another.test')
  await button(lang, '保存节点', true)
  assert.match(await text(lang), /地址已改变/)
  await button(lang, '取消')
  await page.evaluate(() => { fixture.fail = 409; fixture.error = '有任务正在运行' })
  await button(lang, '设为当前')
  assert.match(await text(lang), /任务结束/)
  await page.evaluate(() => { fixture.error = null })
  await button(lang, '设为当前')
  assert.match(await text(lang), /冲突/)
  assert.doesNotMatch(await text(lang), /private-error|dummy-value/)
  await page.evaluate(() => { fixture.fail = null })
  await button(lang, '设为当前')
  assert.equal((await last()).revision, '4444444444444444')
  assert.equal((await last()).url, '/api/service-nodes/0000000000000001/activate')
  assert.deepEqual(await page.evaluate(() => [ws.form.language_model, ws.form.image_model]), ['sample-model', 'untouched'])

  await button('#video', '编辑配置')
  await button(video, '＋ 新增节点', true)
  await button('#video .svc-aside', '取消')
  await button(video, '另存当前')
  await fill(video + ' input', '另存一份')
  await button(video, '保存节点')
  assert.deepEqual((await last()).body, { name: '另存一份', kind: 'video' })
  assert.equal((await last()).url, '/api/service-nodes/capture')
  await button(video, '删除')
  assert.equal((await last()).revision, '3333333333333333')
  assert.equal((await last()).method, 'DELETE')
  assert.match(await text('#video .svc-current'), /example\.test/)
  await button(video, '＋ 新增节点')
  await fill(video + ' input', '新节点')
  await fill(video + ' [type=url]', 'https://video.test')
  await fill(video + ' [type=password]', 'dummy-one')
  await button(video, '＋ 再添加一个并行 Key')
  await fill(video + ' [name=ocv-node-video-1]', 'dummy-one')
  await button(video, '保存节点', true)
  await fill(video + ' [name=ocv-node-video-1]', 'dummy-two')
  await button(video, '保存节点')
  assert.deepEqual((await last()).body.api_keys, ['dummy-one', 'dummy-two'])
  assert.equal((await last()).body.model, 'doubao-seedance-2-0-260128')
  assert.equal((await last()).body.protocol, 'async_task')
  assert.match(await text(video), /模型备注：doubao-seedance-2-0-260128/)
  assert.match(await text('#video .svc-current'), /example\.test/)
  await button(video, '设为当前')
  assert.equal((await last()).revision, '4444444444444444')
  assert.match(await text('#video .svc-current'), /video\.test/)
  await button(video, '编辑')
  await button(video, '保存节点')
  assert.equal('api_keys' in (await last()).body, false)
  await button(video, '＋ 新增节点')
  await fill(video + ' input', '不填密钥')
  await fill(video + ' [type=url]', 'https://new.test')
  await button(video, '保存节点')
  assert.equal('api_keys' in (await last()).body, false)
  assert.equal('id' in (await last()).body, false)
  await button(video, '设为当前', true)
  await button(lang, '编辑')
  await button(lang, '替换')
  await fill(lang + ' [type=password]', 'new-dummy')
  await page.evaluate(() => { ws.session.user.id++ })
  assert.equal(await page.$(lang + ' form'), null)
  assert.doesNotMatch(await text(lang), /MCP 预填/)
  assert.deepEqual(errors, [])
  console.log('PASS node library: pending MCP keys, pool, conflicts, drafts, capture, activate, delete, account switch')
} finally {
  await browser?.close()
  await server.close()
}
