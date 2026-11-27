import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
const source=readFileSync(new URL('../src/useStudio.js',import.meta.url),'utf8')
const body=source.split('  async function cancelStudioGuidedWorkflow() {')[1].split('  const rerunTtsKeys=')[0]
const request={script:'保留文案',tts_engine:'drama3',tts_voice_id:'upload:short.wav',drama3_reference_text:'参考文字稿',project_name:'原项目'}
let opened=null
const ctx={creationDefaults:Object.fromEntries(Object.keys(request).map(k=>[k,''])),typeOf:()=> 'video',newProject:(kind,draft)=>{opened={kind,draft}},w:{cancelGuidedWorkflow:async cb=>cb({request})}}
const cancel=new Function('ctx','with(ctx){return async function(){'+body+'}')(ctx)
await cancel()
assert.deepEqual(opened.draft.form,request)
assert.equal(opened.draft.engine,'drama3')
assert.equal(opened.kind,'video')
opened=null
ctx.w.cancelGuidedWorkflow=async()=>{}
await cancel()
assert.equal(opened,null,'Dismissing cancellation must not navigate')
ctx.w.cancelGuidedWorkflow=async()=>{throw Error('取消失败')}
await assert.rejects(cancel(),/取消失败/)
assert.equal(opened,null)
console.log('Guided cancel navigation and preserved inputs: passed')
