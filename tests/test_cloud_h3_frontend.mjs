import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {test} from 'node:test'
import {createRequire} from 'node:module'
import {h3MaximumDimensions,fitsH3Dimensions,fitsH3Size} from '../frontend/src/cloudH3Limits.js'
import {planningMaximum,planningPreferences,splitMaximum} from '../frontend/src/shotPlanningLimit.js'
const require=createRequire(new URL('../frontend/package.json',import.meta.url))
const {parse,compileScript}=require('@vue/compiler-sfc')
const {ref,computed,watch,reactive}=require('vue')
const studioSource=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
const vibeHelpers=['isVibe','usesVideoModel'].map(name=>studioSource.split('\n').find(line=>line.startsWith('const '+name+'='))).join('\n')+'\n'+studioSource.slice(studioSource.indexOf('function videoRecovery('),studioSource.indexOf('const canProcessVideo='))
function setup(name,props,requestJSON=async()=>({}),emit=()=>{}){
 const source=readFileSync(new URL('../frontend/src/components/'+name,import.meta.url),'utf8')
 const {descriptor}=parse(source)
 const code=compileScript(descriptor,{id:'h3-test'}).content.replace(/^import .*$/gm,'').replace('export default','return')
 const create=new Function('ref','computed','watch','onMounted','onUnmounted','requestJSON','ModelInstallGuide','CloudH3Options','h3MaximumDimensions','fitsH3Size',code)
 const component=create(ref,computed,watch,()=>{},()=>{},requestJSON,{}, {},h3MaximumDimensions,fitsH3Size)
 return component.setup(props,{expose(){},emit})
}

test('local Tela defaults to 4+2, preserves voice across tiers and never opts into cluster uploads',async()=>{
 const form=reactive({video_generation_backend:'api',comfyui_profile_id:'',comfyui_reference_audio:false})
 const state=setup('ComfyUIVideoSelector.vue',{form})
 state.profiles.value=['ocv-h3-tela-42','ocv-h3-tela-63'].map(id=>({id,kind:'video',engine:'managed',runtime:'tela'}))
 state.chooseRoute('managed')
 assert.equal(form.comfyui_profile_id,'ocv-h3-tela-42')
 form.comfyui_reference_audio=true
 form.comfyui_profile_id='ocv-h3-tela-63'
 await require('vue').nextTick()
 assert.equal(form.comfyui_reference_audio,true)
 assert.equal(form.comfyui_h3_prompt_agent,true)
 assert.equal(planningMaximum({...form,dynamic_max_shot_duration:22}),14)
 state.chooseRoute('cloud_h3')
 assert.equal(form.comfyui_reference_audio,false)
})

test('cluster voice is opt-in, remains on with prompt conversion and clears on API switch',async()=>{
 const form=reactive({video_generation_backend:'comfyui',comfyui_reference_audio:true,comfyui_h3_prompt_agent:false})
 const state=setup('ComfyUIVideoSelector.vue',{form})
 state.chooseRoute('cloud_h3')
 assert.equal(form.comfyui_reference_audio,false)
 form.comfyui_reference_audio=true
 await require('vue').nextTick()
 assert.equal(form.comfyui_h3_prompt_agent,true)
 assert.equal(form.comfyui_reference_audio,true)
 state.chooseRoute('cloud_h3')
 assert.equal(form.comfyui_reference_audio,true)
 state.chooseRoute('api')
 await require('vue').nextTick()
 assert.equal(form.comfyui_reference_audio,false)
})

test('unknown personal API: switching to H3 is a distinct, quoted, single-shot confirmation',async()=>{
 const shot={id:'s',kind:'video',video_request:{},video_backend:'api',video_status:'unknown'}
 const project={value:{id:'p',revision:3,settings:{},shots:[shot]}}
 const posted=[],prompts=[]
 let consent=false,terms=false,checks=0,pricingReads=0
 const code=studioSource.slice(studioSource.indexOf('async function checkH3Terms('),studioSource.indexOf('const selectedOptions='))
 const submit=new Function('env', 'with(env){'+code+';return submitVideoBatch}')({
  usesVideoModel:()=>true,unresolvedApi:()=>true,project,selectedShot:{value:shot},optionsFor:()=>({backend:'cloud_h3'}),
  normalizedOptions:x=>x,shotConfigured:()=>true,confirmLongApiShots:()=>true,generationSummary:()=>'H3',requestedSeconds:()=>10,
  ensureH3Terms:async()=>{checks++;return terms},
  requestJSON:async()=>{pricingReads++;return {pricing:{threshold_seconds:10,first_10_seconds_rate:1,additional_seconds_rate:1}}},
  confirm:m=>{prompts.push(m);return consent},call:async(...args)=>{posted.push(args);return project.value},run:f=>f(),
  shotOptionDrafts:{value:{}},videoLogsOpen:{value:false},
 })
 await submit([shot],{replaceApi:true,automated:true})
 await submit([shot,shot],{replaceApi:true})
 assert.equal(checks,0)
 await submit([shot],{replaceApi:true})
 assert.equal(checks,1)
 assert.equal(pricingReads,0)
 assert.equal(prompts.length,0)
 assert.equal(posted.length,0)
 terms=true
 await submit([shot],{replaceApi:true})
 assert.equal(posted.length,0)
 assert.match(prompts[0],/10\.00 元/)
 assert.match(prompts[0],/不向原视频 API 重发/)
 consent=true
 await submit([shot],{replaceApi:true})
 assert.deepEqual(posted,[['/p/shots/s/replace-api-with-h3','POST',{revision:3,options:{backend:'cloud_h3'}}]])
})

test('unknown or failed task never displays stale running progress from an interrupted session',()=>{
 const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
 const code=source.slice(source.indexOf('const videoStatusLabel='),source.indexOf('const videoBatchSummary='))
 const {videoTask}=new Function('videoRunning',vibeHelpers+code+'\nreturn {videoTask}')({value:false})
 for(const [status,expected] of [['unknown','状态待核实，请继续查询原任务'],['failed','生成失败'],['stopped','已停止']]){
  const task=videoTask({kind:'video',video_status:status,video_progress_message:'running',video_error:'集群任务身份已保留',video_resume_available:true,video_task_id:'h3-job',video_backend:'cloud_h3'})
  assert.equal(task.status,status);assert.equal(task.message,expected)
 }
 assert.equal(videoTask({kind:'video',video_status:'running',video_progress_message:'GPU 正在生成'}).message,'GPU 正在生成')
})
test('pre-submit failure shows its preparation error and offers generation, not a remote query',()=>{
 const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
 const code=source.slice(source.indexOf('const videoStatusLabel='),source.indexOf('const videoBatchSummary='))
 const {videoTask}=new Function('videoRunning',vibeHelpers+code+'\nreturn {videoTask}')({value:false})
 const shot={kind:'video',video_status:'pending',video_not_submitted:true,video_resume_available:false,
  video_terminal:false,video_progress_message:'H3 提示词转换失败，视频任务尚未提交',video_error:'HTTP 500'}
 assert.equal(videoTask(shot).message,shot.video_progress_message)
 const canProcess=source.match(/const canProcessVideo=([^\r\n]+)/)[1]
 assert.equal(new Function('shotRenderLocked',vibeHelpers+'return ('+canProcess+')')(()=>false)(shot),true)
 const button=source.match(/<button v-else-if="canProcessVideo\(selectedShot\)"[^>]*>([^<]+)<\/button>/)[1]
 const label=button.slice(2,-2)
 assert.equal(new Function('selectedShot','videoRunning','selectedLocalVideo','return '+label)(shot,false,false),'重新准备并生成本镜')
 assert.equal(videoTask({...shot,video_backend:'cloud_h3',video_request:{client_job_id:'h3-local'},video_not_submitted:false,video_status:'unknown',video_resume_available:true}).message,'可按原请求编号核对并继续集群任务')
})
test('unknown submission exposes only recoveries supported by the frozen identity',()=>{
 const script=studioSource.slice(studioSource.indexOf('const videoStatusLabel='),studioSource.indexOf('const videoBatchSummary='))
 const guards=['shotRenderLocked','shotAwaitingCheck','canProcessVideo'].map(name=>studioSource.split('\n').find(line=>line.startsWith('const '+name+'='))).join('\n')
 const {videoTask,shotAwaitingCheck,canProcessVideo,recoveryButton}=new Function('videoRunning',vibeHelpers+script+guards+'\nreturn {videoTask,shotAwaitingCheck,canProcessVideo,recoveryButton}')({value:false})
 const base={kind:'video',video_status:'unknown',video_resume_available:true,video_request:{backend:'api',client_job_id:'not-a-provider-id'}}
 for(const shot of [base,{...base,video_task_id:'  '},{...base,video_resume_available:false},{...base,video_backend:'cloud_h3'}]){
  assert.match(videoTask(shot).message,/没有可查询的任务编号/)
  assert.equal(videoTask(shot).show_retry_hint,false)
  assert.equal(shotAwaitingCheck(shot),false);assert.equal(canProcessVideo(shot),false);assert.equal(recoveryButton(shot),'')
 }
 const mismatch={...base,video_task_id:'known',video_resume_available:false}
 assert.match(videoTask(mismatch).message,/已记录任务编号.*无法安全查询/);assert.equal(shotAwaitingCheck(mismatch),false)
 for(const backend of ['api','cloud_h3','comfyui']){
  const shot={...base,video_backend:backend,video_request:{backend},video_task_id:'remote-job'}
  assert.equal(recoveryButton(shot),'继续查询原任务');assert.equal(shotAwaitingCheck(shot),true)
 }
 const fresh={...base,video_not_submitted:true}
 assert.equal(recoveryButton(fresh),'继续生成（尚未提交）');assert.match(videoTask(fresh).message,/尚未提交/);assert.equal(canProcessVideo(fresh),true)
 assert.equal(recoveryButton({...fresh,video_task_id:'existing'}),'继续查询原任务')
 assert.match(studioSource,/v-if="selectedShot.kind==='video'&&selectedShot.video_status==='unknown'&&!videoRecovery\(selectedShot\)"[^>]*>[^<]*核对任务记录[^<]*上传本地视频替换/)
 assert.equal((studioSource.match(/\{\{recoveryButton\(selectedShot\)\}\}/g)||[]).length,2)
})
test('unsubmitted H3 failure stays available to Start and generate-unfinished controls',()=>{
 const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
 const lines=['shotRenderLocked','canProcessVideo'].map(name=>{
  const line=source.split('\n').find(line=>line.startsWith('const '+name+'='))
  assert.ok(line,name+' exists')
  return line
 }).join('\n')
 const {canProcessVideo,shotRenderLocked}=new Function('videoRunning',vibeHelpers+lines+'\nreturn {canProcessVideo,shotRenderLocked}')({value:false})
 for(const backend of ['comfyui','cloud_h3']){
  const shot={kind:'video',video_backend:backend,video_status:'pending',
   video_terminal:false,video_resume_available:false,video_not_submitted:true,
   video_queued:false,video_error:'H3 转换失败'}
  assert.equal(shotRenderLocked(shot),false)
  assert.equal(canProcessVideo(shot),true)
  assert.equal(canProcessVideo({...shot,video_status:'completed'}),false)
  assert.equal(canProcessVideo({...shot,video_status:'unknown',video_not_submitted:false,
   video_request:{client_job_id:'existing'}}),false)
  assert.equal(canProcessVideo({...shot,video_status:'failed',video_terminal:true}),false)
 }
 assert.match(source,/@click="generateVideos\(pendingVideos\)"/)
 assert.match(source,/v-else-if="canProcessVideo\(selectedShot\)"/)
})

test('switching API720 to cluster clears preset but retains unrelated settings',()=>{
 const events=[]
 const state=setup('ShotVideoOptions.vue',{modelValue:{backend:'api',resolution:'720p',profile_id:'old'},profiles:[],ratio:'16:9'},undefined,(name,data)=>events.push(data))
 state.chooseRoute('cloud_h3')
 assert.equal(events[0].backend,'cloud_h3');assert.equal(events[0].resolution,'');assert.equal(events[0].profile_id,'h3-fast')
})
const telaReady={enabled:true,protocol:'ocv-h3/1',engine:'tela',recipe:'4+2',node_ready:true,accepting_jobs:true,audio_supported:true,modes:['image','lip']}
async function cloudService(caps){
 const state=setup('CloudH3Options.vue',{modelValue:{}},async()=>caps)
 await state.refresh()
 return state.service.value
}
test('only a declared Tela lip mode promises lip sync; legacy and rhythm stay distinct',async()=>{
 const legacy=await cloudService({enabled:true,audio_supported:true})
 assert.deepEqual(legacy,{status:'可用',voice:'支持参考配音'})
 for(const [modes,voice] of [
  [['image'],''],[['rhythm'],'配音仅作节奏参考'],[['lip'],'支持讲解员原声对口型'],
  [['image','rhythm','lip'],'支持讲解员原声对口型和节奏参考'],
 ]){
  assert.deepEqual(await cloudService({...telaReady,modes}),{status:'Tela 4+2 可用',voice})
 }
 for(const audio_supported of [false,'true',1,undefined]){
  assert.equal((await cloudService({...telaReady,audio_supported})).voice,'')
 }
})
test('disabled, unready, saturated or incomplete Tela declarations never promise a working service',async()=>{
 for(const override of [{enabled:false},{test_mode:true},{node_ready:false},{accepting_jobs:false},
  {node_ready:undefined},{accepting_jobs:undefined},{protocol:undefined},{engine:'comfyui'},{recipe:'6+3'},{modes:'lip'},{modes:[]}]){
  const service=await cloudService({...telaReady,...override})
  assert.doesNotMatch(service.status,/^(Tela 4\+2 )?可用$/)
  assert.ok(!service.voice)
 }
})
test('refresh drops stale permissions on failure and ignores delayed capability responses',async()=>{
 const calls=[]
 const state=setup('CloudH3Options.vue',{modelValue:{}},(url,options)=>new Promise((resolve,reject)=>calls.push({options,resolve,reject})))
 const first=state.refresh()
 assert.equal(calls[0].options.cache,'no-store')
 calls[0].resolve(telaReady)
 await first
 assert.match(state.service.value.voice,/对口型/)
 const delayed=state.refresh()
 assert.ok(!state.service.value.voice)
 const latest=state.refresh()
 calls[2].reject(new Error('读取失败'))
 await latest
 calls[1].resolve(telaReady)
 await delayed
 assert.equal(state.error.value,'读取失败')
 assert.equal(state.capabilities.value,null)
 assert.ok(!state.service.value.voice)
})

test('cloud size control preserves unsupported saved preset and shows capability default',async()=>{
 const props={modelValue:{backend:'cloud_h3',resolution:'720p'},ratio:'9:16',seconds:2}
 const state=setup('CloudH3Options.vue',props,async()=>({enabled:true,fps:24,frame_divisor:17,frame_remainder:5,resolutions:[{width:640,height:384},{width:384,height:640}],duration_seconds:{min:2,max:10}}))
 await state.refresh()
 assert.equal(state.selected.value,'720p');assert.equal(state.unavailableSelected.value,true)
 assert.deepEqual(state.defaultDimensions.value,{width:384,height:640})
 assert.equal(state.generatedSeconds.value,'2.33')
})
test('cluster defaults to 1664x936 for up to 14 seconds and lists largest sizes first',async()=>{
 const state=setup('CloudH3Options.vue',{modelValue:{resolution:''},seconds:14},async()=>({resolutions:[{width:640,height:384},{width:936,height:1664},{width:1920,height:1080},{width:1664,height:936},{width:1536,height:864}]}))
 await state.refresh()
 assert.equal(state.selected.value,'1664x936')
 assert.deepEqual(state.sizes.value.map(x=>`${x.width}x${x.height}`),['1664x936','936x1664','1536x864','640x384'])
})

test('explicit cloud dimension selection sends exact supported pixels without lowering',async()=>{
 const events=[]
 const state=setup('CloudH3Options.vue',{modelValue:{backend:'cloud_h3',resolution:'custom',width:640,height:384}},async()=>({resolutions:[{width:1280,height:720}]}),(name,data)=>events.push(data))
 await state.refresh()
 state.choose({target:{value:'1280x720'}})
 assert.equal(events[0].resolution,'custom');assert.equal(events[0].width,1280);assert.equal(events[0].height,720)
})

test('cloud default uses declared safe orientation without overwriting explicit saved dimensions',async()=>{
 const resolutions=[{width:640,height:384},{width:384,height:640},{width:1536,height:864},{width:864,height:1536}]
 const defaults={landscape:resolutions[2],portrait:resolutions[3]}
 for(const [ratio,expected] of [['16:9',defaults.landscape],['9:16',defaults.portrait]]){
  const events=[],modelValue={backend:'cloud_h3',resolution:'custom',width:640,height:384}
  const state=setup('CloudH3Options.vue',{modelValue,ratio,seconds:14},async()=>({resolutions,default_resolutions:defaults}),(name,data)=>events.push(data))
  await state.refresh()
  assert.deepEqual(state.defaultDimensions.value,expected)
  assert.equal(state.selected.value,'640x384')
  assert.equal(state.invalidDefault.value,false)
  assert.equal(events.length,0)
 }
})

test('15-second request can edit dimensions; changing size never clears the duration warning',async()=>{
 const resolutions=[{width:1664,height:936},{width:1532,height:832},{width:832,height:1532},{width:2000,height:500}]
 const props=reactive({modelValue:{backend:'cloud_h3',resolution:'custom',width:1664,height:936},ratio:'16:9',seconds:14})
 const events=[]
 const state=setup('CloudH3Options.vue',props,async()=>({resolutions,default_resolutions:{landscape:resolutions[0]}}),(name,data)=>events.push(data))
 await state.refresh()
 assert.equal(state.unavailableSelected.value,false)
 props.seconds=15
 assert.equal(state.durationInvalid.value,true)
 assert.deepEqual(state.sizes.value,resolutions.slice(0,3))
 assert.equal(state.unavailableSelected.value,false)
 assert.equal(state.invalidDefault.value,false)
 assert.equal(state.sizeDisabled.value,false)
 assert.equal(state.selected.value,'1664x936')
 state.choose({target:{value:'1532x832'}})
 assert.equal(events.length,1)
 assert.deepEqual([events[0].width,events[0].height],[1532,832])
 assert.equal(state.durationInvalid.value,true)
 props.seconds=14
 assert.equal(state.durationInvalid.value,false)
 assert.equal(state.unavailableSelected.value,false)
})

test('new clips default to 14-second limits and retain portrait frame alignment',async()=>{
 const resolutions=[{width:1664,height:936},{width:936,height:1664}]
 const default_resolutions={landscape:resolutions[0],portrait:resolutions[1]}
 for(const [ratio,expected] of [['16:9',resolutions[0]],['9:16',resolutions[1]]]){
  const state=setup('CloudH3Options.vue',{modelValue:{resolution:''},ratio,seconds:14},async()=>({resolutions,default_resolutions,fps:24,frame_divisor:17,frame_remainder:5}))
  await state.refresh()
  assert.deepEqual(state.defaultDimensions.value,expected)
  assert.equal(state.invalidDefault.value,false)
  assert.equal(state.generatedSeconds.value,'14.38')
 }
 assert.equal(fitsH3Dimensions(1664,936),true)
 assert.equal(fitsH3Dimensions(1664,936,14),true)
 assert.equal(fitsH3Dimensions(936,1664,14),true)
 assert.equal(fitsH3Dimensions(1664,936,14.01),false)
 assert.equal(fitsH3Dimensions(1532,832,15),false)
 assert.equal(fitsH3Dimensions(640,384,15),false)
 assert.equal(fitsH3Dimensions(1664,937,14),false)
 assert.equal(fitsH3Dimensions(2000,500,14),false)
})

test('overlong shot with no explicit size gets the advertised default, not a capability mismatch',async()=>{
 const hd={width:1664,height:936}
 const props=reactive({modelValue:{resolution:''},seconds:15,ratio:'16:9',disabled:false})
 const state=setup('CloudH3Options.vue',props,async()=>({resolutions:[hd],default_resolutions:{landscape:hd}}))
 assert.equal(state.sizeDisabled.value,true)
 await state.refresh()
 assert.equal(state.sizeDisabled.value,false)
 assert.equal(state.selected.value,'1664x936')
 assert.equal(state.invalidDefault.value,false)
 assert.equal(state.durationInvalid.value,true)
 props.disabled=true
 assert.equal(state.sizeDisabled.value,true)
 const source=readFileSync(new URL('../frontend/src/components/CloudH3Options.vue',import.meta.url),'utf8')
 assert.match(source,/<select :value="selected" :disabled="sizeDisabled"/)
})

test('older cloud capabilities choose largest supported orientation, invalid advertised defaults never fall back',async()=>{
 const resolutions=[{width:640,height:384},{width:384,height:640},{width:1280,height:720},{width:720,height:1280}]
 for(const [ratio,expected] of [['16:9',resolutions[2]],['9:16',resolutions[3]]]){
  const state=setup('CloudH3Options.vue',{modelValue:{resolution:''},ratio},async()=>({resolutions}))
  await state.refresh()
  assert.deepEqual(state.defaultDimensions.value,expected)
 }
 const state=setup('CloudH3Options.vue',{modelValue:{resolution:''},ratio:'16:9'},async()=>({resolutions,default_resolutions:{landscape:{width:1536,height:864}}}))
 await state.refresh()
 assert.equal(state.defaultDimensions.value,undefined)
 assert.equal(state.invalidDefault.value,true)
})

// Exercise the actual batch handlers with in-memory API responses; never submit GPU work.
function batchEditor({fail=false,locked=false,confirmed=true}={}){
 const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
 const code=source.slice(source.indexOf('const batchOptionsLocked='),source.indexOf('const shotConfigured='))
 const project=ref({id:'project-a',revision:7,shots:[
  {id:'a',kind:'video',video_generation_options:{backend:'api',resolution:'720p'},video:'keep.mp4'},
  {id:'b',kind:'video',video_generation_options:{backend:'cloud_h3',resolution:''}},
  {id:'c',kind:'image'}]})
 const shots=computed(()=>project.value.shots.filter(shot=>shot.kind==='video'))
 const drafts=ref({'project-a:a':{backend:'api'},'other-project:a':{backend:'api'}}),calls=[],error=ref('')
 const deps={ref,watch,computed,project,dynamicShots:shots,normalizedOptions:value=>({...value}),optionsFor:shot=>shot.video_generation_options,busy:ref(false),videoRunning:ref(locked),shotRenderLocked:()=>false,confirm:()=>confirmed,error,run:async fn=>{try{await fn()}catch(e){error.value=e.message}},call:async(url,method,body)=>{calls.push({url,method,body});if(fail)throw new Error('保存失败');return {...project.value,revision:8,shots:project.value.shots.map(shot=>shot.kind==='video'?{...shot,video_generation_options:body.options}:shot)}},shotOptionDrafts:drafts,selectedShot:computed(()=>shots.value[0]),comfyProfiles:ref([]),videoModel:ref(null)}
 const state=new Function(...Object.keys(deps),code+'\nreturn {applyAllShotOptions,applyGenerationOptionsToAll,batchOptionsLocked}')( ...Object.values(deps))
 return {...state,project,drafts,calls,error}
}
test('per-shot settings can still apply to all without replacing media',async()=>{
 const state=batchEditor()
 assert.equal(state.calls.length,0)
 assert.equal(state.project.value.shots[0].video_generation_options.backend,'api')
 await state.applyAllShotOptions()
 assert.equal(state.calls.length,1)
 assert.equal(state.calls[0].method,'PUT')
 assert.equal(state.calls[0].url,'/project-a/generation-options')
 assert.equal(state.calls[0].body.revision,7)
 assert.equal(state.project.value.shots[0].video,'keep.mp4')
 assert.equal(state.project.value.shots[2].video_generation_options,undefined)
 assert.equal(state.calls[0].body.options.backend,'api')
 assert.equal(state.drafts.value['project-a:a'],undefined)
 assert.ok(state.drafts.value['other-project:a'])
})
test('failed batch save retains draft and per-shot overrides',async()=>{
 const state=batchEditor({fail:true})
 await state.applyGenerationOptionsToAll({backend:'cloud_h3',resolution:''})
 assert.equal(state.error.value,'保存失败')
 assert.ok(state.drafts.value['project-a:a'])
 assert.equal(state.project.value.revision,7)
})
test('locked or cancelled batch configuration does not write settings',async()=>{
 for(const options of [{locked:true},{confirmed:false}]){
  const state=batchEditor(options)
  await state.applyGenerationOptionsToAll({backend:'cloud_h3'})
  assert.equal(state.calls.length,0)
 }
})

test('only per-shot generation settings remain, with no hidden batch draft blocker',()=>{
 const source=readFileSync(new URL('../frontend/src/components/VideoStudio.vue',import.meta.url),'utf8')
 assert.equal((source.match(/<ShotVideoOptions\b/g)||[]).length,1)
 assert.ok(source.includes('@apply-all="applyAllShotOptions"'))
 assert.ok(!source.includes('batchOptionDraft'))
})

test('planning limit is configurable while actual cluster splitting retains the fourteen-second ceiling',()=>{
 const read=name=>readFileSync(new URL('../frontend/src/'+name,import.meta.url),'utf8')
 assert.ok(read('useWorkspace.js').includes('planningPreferences(form)'))
 const custom={video_generation_backend:'cloud_h3',dynamic_max_shot_duration:30,dynamic_cluster_duration_recommended:false}
 assert.equal(planningMaximum(custom),30)
 assert.equal(planningMaximum({...custom,dynamic_cluster_duration_recommended:true}),14)
 assert.equal(planningPreferences(custom).dynamic_max_shot_duration,30)
 assert.equal(splitMaximum({video_generation_options:{backend:'cloud_h3'}},custom),14)
 assert.equal(splitMaximum({video_generation_options:{backend:'api'}},custom),30)
 for(const name of ['App.vue','Studio.vue']){
  assert.ok(read(name).includes('<ShotPlanningLimit'))
  assert.ok(read(name).includes('v-model:recommended="form.dynamic_cluster_duration_recommended"'))
 }
 assert.ok(read('components/VideoStudio.vue').includes('splitMaximum('))
 const limits=read('components/ShotPlanningLimit.vue')
 assert.ok(limits.includes(':disabled="locked"'))
 assert.ok(limits.includes('采用集群推荐上限：14 秒'))
})
