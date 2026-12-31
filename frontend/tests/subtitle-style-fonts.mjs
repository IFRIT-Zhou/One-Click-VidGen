// node frontend/tests/subtitle-style-fonts.mjs <Chrome/Edge executable> [local TTF]
// Isolated test fixture: no OCV service, API proxy or real uploads.
import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { createServer } from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'

const fontPath = [process.argv[3], 'C:/Windows/Fonts/arial.ttf', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
  '/System/Library/Fonts/Supplemental/Arial.ttf'].find(path => path && existsSync(path))
assert.ok(fontPath, 'Pass a local TTF as the second test argument')
const face = readFileSync(fontPath)
const item = { font: 'OCVFont-' + 'a'.repeat(64), label: '测试字形', family: 'Test Family' }
const otherVersion = { ...item, font: 'OCVFont-' + 'b'.repeat(64) }
const fonts = ['Microsoft YaHei', 'Arial', 'SimSun']
const api = '/api/subtitle-fonts'
let owner = 1, legacy = false, exists = false, sameLabel = false, fileMissing = false, deleted = 0, preview
const uploads = []
const fixture = {
  name: 'subtitle-font-fixture',
  configureServer(server) {
    server.middlewares.use(async (req, res, next) => {
      const json = (data, status = 200) => {
        res.writeHead(status, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify(data))
      }
      if (req.url === api && req.method === 'GET') {
        const imported = exists ? [item] : []
        if (sameLabel) imported.push(otherVersion)
        return json(legacy ? { fonts } : { fonts, owner_id: owner, imported })
      }
      if (req.url === api && req.method === 'POST') {
        const request = new Request('http://localhost/', { method: 'POST', body: req, headers: req.headers, duplex: 'half' })
        const file = (await request.formData()).get('file')
        uploads.push(file.name)
        if (file.name === 'broken.ttf') return json({ detail: '字体损坏' }, 400)
        if (file.name === 'other.otf') {
          json({ ...otherVersion, duplicate: sameLabel })
          sameLabel = true
          return
        }
        json({ ...item, duplicate: exists })
        exists = true
        return
      }
      if (req.url === api + '/' + item.font && req.method === 'DELETE') {
        deleted++
        exists = false
        return json({ ok: true })
      }
      if (req.url === api + '/' + item.font + '/file' || req.url === api + '/' + otherVersion.font + '/file') {
        if (!exists || fileMissing) return json({}, 404)
        res.writeHead(200, { 'Content-Type': 'font/ttf', 'Cache-Control': 'no-store' })
        return res.end(face)
      }
      if (req.url === '/api/subtitle-style-preview') {
        preview = await new Response(req).json()
        return json({ image: 'data:image/svg+xml,<svg xmlns="http://www.w3.org/2000/svg"/>', engine: 'fixture' })
      }
      if (req.url.startsWith('/api/')) return json({}, 404)
      next()
    })
  },
}
const server = await createServer({
  root: fileURLToPath(new URL('../', import.meta.url)), configFile: false, plugins: [vue(), fixture],
  cacheDir: '../runtime/temp/vite-subtitle-fonts-test', server: { host: '127.0.0.1', port: 5198, hmr: false },
})
let browser
try {
  await server.listen()
  browser = await puppeteer.launch({ executablePath: process.argv[2], headless: true, args: ['--disable-gpu'] })
  const page = await browser.newPage()
  const errors = []
  page.on('pageerror', error => errors.push(error.message))
  const select = '.font-picker select'
  const input = '.font-picker input[type=file]'
  const alert = '.font-picker [role=alert]'
  const previewButton = '.preview-actions button'
  const open = async params => {
    await page.goto(server.resolvedUrls.local[0] + 'tests/subtitle-style.html?' + params, { waitUntil: 'networkidle0' })
    await page.waitForSelector(select)
  }
  const selected = () => page.$eval(select, el => el.value)
  const settings = () => page.evaluate(() => JSON.parse(JSON.stringify(window.testSettings.subtitle_layouts)))
  const upload = names => page.$eval(input, (el, names) => {
    const files = new DataTransfer()
    for (const name of names) {
      const data = name === 'large.otf' ? new Uint8Array(32 * 1024 * 1024 + 1) : 'sample'
      files.items.add(new File([data], name))
    }
    el.files = files.files
    el.dispatchEvent(new Event('change', { bubbles: true }))
  }, names)
  const faceReady = (id = item.font) => page.waitForFunction(font => [...document.fonts].some(f => f.family === font && f.status === 'loaded'), {}, id)

  await open('new&static')
  await upload(['unsupported.ttc', 'large.otf', 'broken.ttf', 'regular.TTF', 'duplicate.otf'])
  await faceReady()
  assert.deepEqual(uploads, ['broken.ttf', 'regular.TTF', 'duplicate.otf'])
  assert.match(await page.$eval('.font-picker [role=status]', el => el.textContent), /新增 1 款.*重复 1 款.*失败 3 个.*测试字形/)
  assert.match(await page.$eval(alert, el => el.textContent), /TTF.*32 MiB.*字体损坏/)
  assert.equal(await selected(), item.font)
  assert.equal((await settings()).portrait.font, item.font)
  assert.equal(await page.$eval('svg text[font-family]', el => el.getAttribute('font-family')), item.font)
  assert.equal(await page.$$eval('optgroup[label="我的字体"] option', els => els.length), 1)
  await page.click(previewButton)
  await page.waitForSelector('.subtitle-preview img')
  assert.equal(preview.subtitle_layouts.portrait.font, item.font)
  await page.select(select, 'Arial')
  await page.waitForSelector('.subtitle-preview svg')
  assert.equal(await page.evaluate(() => document.fonts.size), 0)
  await page.type('.font-picker input[type=search]', 'test family')
  await page.keyboard.press('Enter')
  await faceReady()
  assert.equal(await selected(), item.font)

  await open('new') // Dynamic creation, same account
  assert.equal((await settings()).portrait.font, item.font)
  await upload(['duplicate.ttf', 'other.otf'])
  await faceReady(otherVersion.font)
  assert.equal((await settings()).portrait.font, otherVersion.font)
  assert.deepEqual(await page.$$eval('optgroup[label="我的字体"] option', els => els.map(el => el.textContent)),
    ['测试字形 · aaaaaaaa', '测试字形 · bbbbbbbb'])
  await page.select(select, item.font)
  sameLabel = false
  owner = 2
  await open('new')
  assert.deepEqual(await settings(), {})
  owner = 1
  for (const params of ['', 'new&draft', 'new&readonly', 'new&variant=raw']) {
    await open(params)
    assert.deepEqual(await settings(), {}, params)
    if (params.includes('readonly')) assert.equal(await page.$(input), null)
  }
  await open('new&font=Arial')
  assert.equal(await selected(), 'Arial')
  await page.setViewport({ width: 360, height: 860 })
  await open('font=' + item.font)
  assert.equal(await page.$eval('.subtitle-design', el => el.scrollWidth > el.clientWidth + 1), false)
  const remove = '.font-bar button:last-child'
  page.once('dialog', dialog => dialog.dismiss())
  await page.click(remove)
  assert.equal(deleted, 0)
  page.once('dialog', dialog => dialog.accept())
  await page.click(remove)
  await page.waitForSelector(alert)
  assert.equal(deleted, 1)
  assert.equal((await settings()).portrait.font, item.font)
  assert.match(await page.$eval(alert, el => el.textContent), /重新导入/)
  assert.equal(await page.$eval(previewButton, el => el.disabled), true)
  await upload(['regular.ttf'])
  await faceReady()
  assert.equal(await page.$eval(previewButton, el => el.disabled), false)
  fileMissing = true
  await open('font=' + item.font)
  assert.match(await page.$eval(alert, el => el.textContent), /重新导入/)
  legacy = true
  await open('new')
  assert.equal(await page.$(input), null)
  await page.select(select, 'SimSun')
  assert.equal((await settings()).portrait.font, 'SimSun')
  assert.deepEqual(errors, [])
  console.log('Subtitle fonts: upload, dedup, errors, search, SVG, preview, owner/draft isolation, delete, missing and legacy passed')
} finally {
  await browser?.close()
  await server.close()
}
