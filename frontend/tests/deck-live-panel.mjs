// 整段配音联动播放时，静态镜头与动态镜头都停在「动态视频」分页（不来回切换分页）。
// node frontend/tests/deck-live-panel.mjs —— 本机 Vite 夹具，不连接 OCV 服务。
import assert from 'node:assert/strict'
import {execFileSync} from 'node:child_process'
import {existsSync} from 'node:fs'
import path from 'node:path'
import {createServer} from 'vite'
import vue from '@vitejs/plugin-vue'
import puppeteer from 'puppeteer-core'
const root=process.cwd()
const chrome=['C:/Program Files/Google/Chrome/Application/chrome.exe','C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(existsSync)
const ff=path.resolve(root,'../tools/ffmpeg/bin/ffmpeg.exe')
const wav=execFileSync(ff,['-v','error','-f','lavfi','-i','sine=frequency=300:duration=14','-ar','8000','-f','wav','pipe:1'],{maxBuffer:1e8})
const clip=execFileSync(ff,['-v','error','-f','lavfi','-i','color=c=teal:s=64x36:r=10:d=7','-c:v','libx264','-pix_fmt','yuv420p','-movflags','empty_moov+frag_keyframe','-f','mp4','pipe:1'],{maxBuffer:1e8})
const server=await createServer({root,configFile:false,logLevel:'error',cacheDir:'node_modules/.cache/live-panel',server:{host:'127.0.0.1',port:0,hmr:false},plugins:[vue(),{name:'media',configureServer(s){s.middlewares.use((req,res,next)=>{const u=req.url.split('?')[0];if(!u.startsWith('/api/'))return next();if(u.endsWith('audio.wav')||u.includes('/audio')){res.writeHead(200,{'Content-Type':'audio/wav','Content-Length':wav.length});return res.end(wav)}if(u.includes('clip1')||u.includes('/videos/')){res.writeHead(200,{'Content-Type':'video/mp4','Content-Length':clip.length});return res.end(clip)}res.writeHead(404);res.end()})}}]})
await server.listen()
const origin='http://127.0.0.1:'+server.httpServer.address().port
const browser=await puppeteer.launch({executablePath:chrome,headless:true,args:['--disable-gpu','--autoplay-policy=no-user-gesture-required']})
try{
 const page=await browser.newPage();await page.setViewport({width:1600,height:1000})
 await page.setRequestInterception(true)
 page.on('request',r=>{const u=new URL(r.url());if(u.pathname.endsWith('/audio')||u.pathname.endsWith('audio.wav'))return r.respond({status:200,contentType:'audio/wav',body:wav});if(u.pathname.includes('/videos/')||u.pathname.includes('clip1'))return r.respond({status:200,contentType:'video/mp4',body:clip});if(u.origin!==origin)return r.respond({status:404,body:''});r.continue()})
 await page.goto(origin+'/tests/shot-result-overview.html',{waitUntil:'networkidle0'})
 await page.waitForSelector('.dv-audio')
 const tab=()=>page.$eval('.dv-tabs [aria-selected="true"]',e=>e.firstChild.textContent.trim())
 await page.evaluate(()=>[...document.querySelectorAll('.dv-tabs button')].find(b=>b.textContent.includes('静态画面')).click())
 assert.equal(await tab(),'静态画面与提示词')
 await page.waitForFunction(()=>document.querySelector('.dv-audio').readyState>=1,{timeout:8000})
 const at=t=>page.evaluate(t=>{const a=document.querySelector('.dv-audio');Object.defineProperty(a,'currentTime',{configurable:true,get:()=>t,set:()=>{}});a.dispatchEvent(new Event('seeking'))},t)
 await at(8)
 await page.waitForFunction(()=>document.querySelector('.dv-where b')?.textContent.includes('02'),{timeout:5000})
 await new Promise(r=>setTimeout(r,300))
 assert.equal(await tab(),'动态视频','static shot shows in the 动态视频 tab')
 assert.ok(await page.$eval('.motion-detail .motion-result-image img',e=>e.offsetParent!==null),'static core image visible there')
 await at(1)
 await page.waitForFunction(()=>document.querySelector('.dv-where b')?.textContent.includes('01'),{timeout:5000})
 assert.equal(await tab(),'动态视频')
 assert.ok(await page.$('.motion-detail .motion-preview video'),'clip player present')
 console.log('PASS: playback stays on 动态视频 for static and video shots')
}finally{await browser.close();await server.close()}
