import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {test} from 'node:test'

const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
const code=source.slice(source.indexOf('const progressUnavailable='),source.indexOf('const draftKey='))
function fixture(get){
 const ref=value=>({value})
 const project=ref({id:'one',status:'video_generating'})
 const error=ref('')
 const env={ref,watch:()=>{},project,error,busy:ref(false),base:'/api/video-studio',
  imageEditRunning:ref(false),requestJSON:get,acceptImageUpdate:data=>{project.value=data}}
 return {...env,...new Function('env','with(env){'+code+';return {pollProjectProgress,resetProgressPoll,progressUnavailable}}')(env)}
}

test('brief interruptions are tolerated, extended loss pauses progress, recovery is GET only',async()=>{
 let calls=0
 const f=fixture(async(url,options)=>{
  assert.equal(url,'/api/video-studio/one')
  assert.deepEqual(Object.keys(options),['signal'])
  if(++calls<=3)throw new TypeError('Failed to fetch')
  return {id:'one',status:'video_review'}
 })
 for(const expected of [false,false,true,false]){
  await f.pollProjectProgress()
  assert.equal(f.progressUnavailable.value,expected)
 }
 assert.equal(f.project.value.status,'video_review')
 assert.equal(f.error.value,'')
 assert.match(source,/progressUnavailable \? \{status:'unknown',message:progressNotice\}/)
})

test('no overlapping polls or late status from a previous project',async()=>{
 let finish,calls=0
 const f=fixture(()=>new Promise(resolve=>{calls++;finish=resolve}))
 const pending=f.pollProjectProgress()
 await f.pollProjectProgress()
 assert.equal(calls,1)
 f.resetProgressPoll()
 f.project.value={id:'two',status:'video_generating'}
 finish({id:'one',status:'video_review'})
 await pending
 assert.equal(f.project.value.id,'two')
 assert.equal(f.progressUnavailable.value,false)
})

test('explicit permission errors are not reported as transport loss',async()=>{
 const f=fixture(async()=>{throw Object.assign(new Error('请登录'),{status:401})})
 for(let i=0;i<3;i++)await f.pollProjectProgress()
 assert.equal(f.error.value,'请登录')
 assert.equal(f.progressUnavailable.value,false)
})
