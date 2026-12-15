// Run with Vite available locally. No real account, generation, or cloud access.
import assert from 'node:assert/strict'
import { createServer } from 'vite'
import puppeteer from 'puppeteer-core'
import { fileURLToPath } from 'node:url'

process.chdir(fileURLToPath(new URL('../', import.meta.url)))
let accepted = false, count = 0
const posted = []
const mock = {name:'h3-test-api',configureServer(vite){
  vite.middlewares.use(async (req,res,next)=>{
    if(req.url==='/terms-test'){
      res.setHeader('Content-Type','text/html')
      return res.end('<!doctype html><body></body>')
    }
    if(req.url!=='/api/comfyui/managed/h3-terms')return next()
    if(req.method==='POST'){
      let raw=''
      for await(const chunk of req)raw+=chunk
      posted.push({headers:req.headers,body:JSON.parse(raw)})
      accepted = true
      count++
    }
    res.setHeader('Content-Type','application/json')
    res.end(JSON.stringify({binding:'test',accepted,terms:'许可',license:'Exhibit A'}))
  })
}}
const server = await createServer({plugins:[mock],server:{host:'127.0.0.1',port:0,open:false}})
let browser
try {
  await server.listen()
  browser = await puppeteer.launch({executablePath:process.argv[2], headless:true, args:['--disable-gpu']})
  const page = await browser.newPage()
  page.setDefaultTimeout(6500)
  await page.setViewport({width:390,height:780})
  const errors = []
  page.on('pageerror', e=>errors.push(String(e)))
  const origin = server.resolvedUrls.local[0]
  await page.goto(origin+'terms-test')
  await page.evaluate(async()=>{
    window.check=(await import('/src/h3Terms.js')).ensureH3Terms
    window.first=window.check()
  })
  await page.waitForSelector('dialog[open]')
  assert.equal(await page.evaluate(()=>window.check()),false)
  await page.select('dialog select','excluded')
  assert.equal(await page.$eval('dialog button.primary-btn', el=>el.disabled),true)
  await page.keyboard.press('Escape')
  assert.equal(await page.evaluate(()=>window.first),false)
  assert.equal(count,0)
  await page.evaluate(()=>{ window.second=window.check() })
  await page.waitForSelector('dialog[open]')
  await page.select('dialog select','allowed')
  await page.click('dialog input')
  await page.click('dialog .primary-btn')
  assert.equal(await page.evaluate(()=>window.second),true)
  assert.equal(await page.evaluate(()=>window.check()),true)
  assert.equal(await page.$('dialog'),null)
  assert.equal(count,1)
  assert.equal(posted[0].headers['x-ocv-dialog'],'h3')
  assert.equal(posted[0].headers['sec-fetch-site'],'same-origin')
  assert.deepEqual(posted[0].body,{binding:'test',permitted_region:true,accepted:true})
  assert.deepEqual(errors,[])
  console.log('H3 consent: blocked / cancel / double click / confirm once / reuse passed')
} finally {
  await browser?.close()
  await server.close()
}
