<script setup>
import {computed,ref,watch,nextTick,onMounted,onUnmounted} from 'vue'
import {requestJSON, api} from '../api'
import { ensureH3Terms } from '../h3Terms'
import {sceneReferenceReadiness} from '../sceneReferenceReadiness'
import {visualPlaybackRange,previewRate} from '../motionTimeline'
import { APIZN_SIZES, imageQualityLabel, imageQualityHint } from '../cloudImageSizes'
import ParameterReview from './ParameterReview.vue'
import VideoShotNavigator from './VideoShotNavigator.vue'
import ShotVideoOptions from './ShotVideoOptions.vue'
import OperationStatus from './OperationStatus.vue'
import LanguageModelPresets from './LanguageModelPresets.vue'
import ProjectImageRoute from './ProjectImageRoute.vue'
import ResizableShotWorkspace from './ResizableShotWorkspace.vue'
import WorkspacePanels from './WorkspacePanels.vue'
import ShotResultOverview from './ShotResultOverview.vue'
import ShotVibePreview from './ShotVibePreview.vue'
import PresenterControls from './PresenterControls.vue'
import StoryboardPreviewExport from './StoryboardPreviewExport.vue'
import {useWorkspaceLayout} from '../workspaceLayout'
import DynamicTextModeSelector from './DynamicTextModeSelector.vue'
import SubtitleStyleEditor from './SubtitleStyleEditor.vue'
import VideoBookends from './VideoBookends.vue'
import ShotReferencePreview from './ShotReferencePreview.vue'
import { normalizeDynamicTextMode, dynamicTextModeLabel } from '../dynamicTextMode'
import { shotPromptNotes, shotHasPromptWarning, promptWarningRows } from '../videoPromptWarnings'
import { createSerialTaskQueue } from '../serialTaskQueue'
import { autoSplitWindow, needsAutoSplit } from '../autoSplitWindow'
import { projectDurationIssues } from '../shotDurationIssues'
import { splitMaximum } from '../shotPlanningLimit'
import { imageRouteSelection, imageRouteLabel } from '../projectImageRoute'
const props=defineProps({pendingImageRoute:Object})
const emit=defineEmits(['new-project','duplicate-config','edit-audio','edit-config','project-change','image-route-applied'])
const imageRouteEditor=ref(null)
const items=ref([]), project=ref(null), selected=ref(0), error=ref(''), busy=ref(false), dirty=ref(false)
const vibePanel=ref(null), vibeRecommendations=ref({})
const vibeTasks=ref({})
let vibeStatusTimer, vibeStatusPending=false
async function refreshVibeTasks(){
 const id=project.value?.id
 if(!id||vibeStatusPending)return
 vibeStatusPending=true
 try{const data=await call('/'+id+'/vibe-active-tasks');if(project.value?.id===id)vibeTasks.value=Object.fromEntries((data.items||[]).map(t=>[t.shot_id,t]))}
 catch{if(project.value?.id===id)vibeTasks.value={}}
 finally{vibeStatusPending=false}
}
watch(()=>project.value?.id,()=>{vibeTasks.value={};void refreshVibeTasks()})
onMounted(()=>{vibeStatusTimer=setInterval(refreshVibeTasks,2500)})
onUnmounted(()=>clearInterval(vibeStatusTimer))
const isVibe=shot=>shot?.kind==='video'&&shot.video_request?.backend==='vibe'
const usesVideoModel=shot=>shot?.kind==='video'&&!isVibe(shot)&&!shot.vibe_reserved
const reservedVibeShots=computed(()=>(project.value?.shots||[]).map((shot,index)=>({shot,index})).filter(({shot})=>shot.vibe_reserved))
async function openVibeShot(index){selected.value=index;view.value='storyboard';productionPanel.value='vibe';await nextTick();await vibePanel.value?.show()}
function acceptVibeUpdate(record){
 if(project.value?.id===record?.id&&record.revision>=project.value.revision)acceptImageUpdate(record)
}
function acceptPreviewUpdate(record){
 if(project.value?.id!==record.id)return
 // Preview completion must not replace unsaved shot drafts or change production status.
 Object.assign(project.value,{storyboard_preview_task:record.storyboard_preview_task,storyboard_preview:record.storyboard_preview})
}
function requestCloudLogin() { window.dispatchEvent(new Event('ocv-cloud-login-required')) }
const view=ref('storyboard'), productionPanel=ref('design')
const workspaceElement=ref(null)
const {state:designLayout}=useWorkspaceLayout('dynamic-storyboard')
async function editSelectedDesign(promptType='image') {
 const id=selectedShot.value?.id
 if(!id||busy.value||shotRenderLocked(selectedShot.value))return
 productionPanel.value='design'
 designLayout.collapsed.prompts=false
 await nextTick()
 const panel=[...(workspaceElement.value?.querySelectorAll('[data-design-shot]')||[])].find(el=>el.dataset.designShot===id)
 const input=panel?.querySelector(promptType==='video'?'.video-prompt-field textarea':'.image-prompt-field textarea')||panel?.querySelector('textarea')
 input?.scrollIntoView({behavior:'smooth',block:'center'})
 input?.focus({preventScroll:true})
}
const autoSplitOpen=ref(false),autoSplitNeighbors=ref(false)
const selectedSplitMaximum=computed(()=>splitMaximum(project.value?.shots?.[selected.value],project.value?.creation_parameters||{}))
const autoSplitTargets=computed(()=>autoSplitWindow(project.value?.shots||[],selected.value,autoSplitNeighbors.value))
const autoSplitMaximum=computed(()=>Math.min(...autoSplitTargets.value.map(({shot})=>splitMaximum(shot,project.value?.creation_parameters||{})),Infinity))
const autoSplitLocked=computed(()=>autoSplitTargets.value.some(({shot})=>shotRenderLocked(shot)||shot.manual_locked||shot.image_task?.status==='running'))
const durationIssues=computed(()=>projectDurationIssues(project.value?.shots||[],project.value?.creation_parameters||{}))
const durationIssueById=computed(()=>Object.fromEntries(durationIssues.value.map(issue=>[issue.shot.id,issue])))
const overlongCloudShots=computed(()=>durationIssues.value.filter(issue=>issue.backend==='cloud_h3'))
function openAutoSplit(index=selected.value){selected.value=index;autoSplitNeighbors.value=false;autoSplitOpen.value=true}
async function applyAutoSplit(){
 if(!selectedShot.value||autoSplitLocked.value)return
 const identity=selectedShot.value.id
 busy.value=true;error.value=''
 try{
  if(dirty.value)await save()
  const result=await call('/'+project.value.id+'/shots/'+identity+'/auto-split','POST',{revision:project.value.revision,include_neighbors:autoSplitNeighbors.value})
  project.value=result;dirty.value=false;sessionStorage.removeItem(draftKey(result.id))
  selected.value=Math.max(0,result.shots.findIndex(s=>s.id===result.auto_split_result?.shot_ids[0]))
  productionPanel.value='design';autoSplitOpen.value=false
  structureFeedback.value=(result.auto_split_result?.fallback?'1C 分工返回不完整，已按字幕边界安全拆分并继续规划，请重点检查子镜表达。':'1C 拆分与提示词规划已完成。')+'请检查后生成新核心图；旧素材可通过撤回结构调整恢复。'
 }catch(e){error.value=e.message}finally{busy.value=false}
}
watch(view,value=>{if(value==='motions'){productionPanel.value='video';view.value='storyboard'}},{flush:'sync'})
watch(selected,value=>{if(value<0)productionPanel.value='design'})
let cloudLoginAlertKey = ''
watch(() => project.value?.cloud_login_required, (required) => {
  if (!required) { cloudLoginAlertKey = ''; return }
  const key = project.value?.id || 'current'
  if (cloudLoginAlertKey !== key) {
    cloudLoginAlertKey = key
    window.dispatchEvent(new Event('ocv-cloud-login-required'))
  }
})

watch(view,value=>{if(value!=='storyboard'&&selected.value<0)selected.value=0})
const exportPreview=ref('raw')
const workspaceTitles={audio:'配音与字幕',storyboard:'分镜与动态制作',motions:'分镜与动态制作',export:'合成与导出',parameters:'参数回顾'}
const workspaceHints={audio:'试听配音、核对字幕；需要调整时进入配音精修。',storyboard:'在同一工作区编辑画面、排队生成和预览视频；生成时可继续调整空闲镜头。',motions:'逐镜试看、重新生成或替换本地视频，满意后合成成片。',export:'预览和下载成片；合成选项可随时调整，不必重新生成镜头。',parameters:'查看本项目保存的配置，也可以用相同配置新建作品。'}
function moveShot(delta){selected.value=Math.max(0,Math.min((project.value?.shots.length||1)-1,selected.value+delta));boundary.value=1;closeBoundaryEditor()}
const motionDrafts=ref({})
async function applyPresenter({ids,enabled,speaker}){
 await run(async()=>{
  if(dirty.value)await save()
  for(const id of ids){
   try{acceptImageUpdate(await call('/'+project.value.id+'/shots/'+encodeURIComponent(id)+'/presenter','POST',{revision:project.value.revision,enabled,speaker}))}
   catch(e){throw new Error('第 '+(project.value.shots.findIndex(s=>s.id===id)+1)+' 镜：'+e.message+'；此前成功的镜头已保存，未处理镜头保持原样。')}
  }
 })
}
function rememberMotionDraft(shot){if(shotEditingStage.value){motionDrafts.value[shot.id]={intent:shot.intent||'',kind:shot.kind,action:shot.action||'',video_prompt:shot.video_prompt||'',reference_audio_enabled:shot.reference_audio_enabled!==false,reference_audio_lipsync:shot.reference_audio_lipsync!==false,presenter_speaking:shot.visual_design?.presenter_speaking??null};dirty.value=true}else dirty.value=true}
function setPresenterSpeaking(shot,enabled){
 shot.visual_design={...(shot.visual_design||{}),presenter_speaking:enabled,...(enabled?{presenter_visible:true}:{})}
 const id=project.value?.context?.video_direction?.presenter?.reference_id||project.value?.creation_parameters?.presenter_reference_id
 if(enabled&&id&&id!=='__shot__'&&!shot.reference_ids.includes(id))shot.reference_ids.push(id)
 rememberMotionDraft(shot)
}
async function saveMotionDrafts(){for(const [id,fields] of Object.entries(motionDrafts.value)){const updated=await call('/'+project.value.id+'/shots/'+encodeURIComponent(id)+'/motion','POST',{revision:project.value.revision,...fields});delete motionDrafts.value[id];acceptImageUpdate(updated)}dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id))}
const autoMotionBusy=ref(false)
async function autoFillMotion(shot){
 autoMotionBusy.value=true
 videoLogsOpen.value=true
 const shotNumber=project.value.shots.findIndex(row=>row.id===shot.id)+1
 project.value.logs.push(`第 ${String(shotNumber).padStart(2,'0')} 镜：正在按核心图规划动态表达与视频模型最终提示词…`)
 try{acceptImageUpdate(await call('/'+project.value.id+'/shots/'+encodeURIComponent(shot.id)+'/refresh-prompts','POST',{revision:project.value.revision,basis:'image',action:shot.action||'',image_prompt:shot.image_prompt||''}))}
 catch(e){project.value.logs.push(`第 ${String(shotNumber).padStart(2,'0')} 镜：动态表达与视频提示词更新失败：${e.message}`);throw e}
 finally{autoMotionBusy.value=false}
}
const motionQueueStates=ref({})
const motionQueue=createSerialTaskQueue(async task=>{
 while(busy.value)await new Promise(resolve=>setTimeout(resolve,50))
 if(project.value?.id!==task.projectId)return
 busy.value=true
 let kindSaved=false
 try{
  const current=project.value.shots.find(row=>row.id===task.shotId)
  if(!current)throw new Error('排队镜头已不存在')
  if(shotEditingStage.value){
   const fields={...(motionDrafts.value[current.id]||{}),kind:task.kind,
    action:current.action||'',video_prompt:current.video_prompt||'',
    reference_audio_enabled:current.reference_audio_enabled!==false,
    reference_audio_lipsync:current.reference_audio_lipsync!==false}
   const updated=await call('/'+task.projectId+'/shots/'+encodeURIComponent(current.id)+'/motion','POST',{revision:project.value.revision,...fields})
   delete motionDrafts.value[current.id]
   acceptImageUpdate(updated)
  }else{current.kind=task.kind;await save()}
  kindSaved=true
  if(task.kind==='video'){
   if(durationIssueById.value[task.shotId])structureFeedback.value='已切换为动态镜头；时长超限，请先自动拆分，再生成视频。尚未调用提示词规划。'
   else await autoFillMotion(project.value.shots.find(row=>row.id===task.shotId))
  }
 }catch(e){
  if(!kindSaved&&task.previousKind){
   const current=project.value.shots.find(row=>row.id===task.shotId)
   if(current)current.kind=task.previousKind
   if(motionDrafts.value[task.shotId])motionDrafts.value[task.shotId].kind=task.previousKind
  }
  error.value='镜头切换/动态规划失败：'+e.message+'；其他排队镜头将继续处理。';throw e
 }
 finally{busy.value=false;dirty.value=Object.keys(motionDrafts.value).length>0}
},(key,state)=>{motionQueueStates.value={...motionQueueStates.value,[key]:state}})
function motionQueueState(shot){return motionQueueStates.value[project.value?.id+':'+shot.id]}
async function changeAdoption(event){
 const shot=selectedShot.value, kind=event.target.value
 if(!shot)return
 const previous=isVibe(shot)||shot.vibe_reserved?'vibe':shot.kind
 event.target.value=previous
 if(kind===previous)return
 if(busy.value||dirty.value||vibeTasks.value[shot.id]||shotRenderLocked(shot))return
 const id=project.value.id, sid=shot.id
 const message=kind==='vibe'?'预留本镜给 Vibe？已有素材保留，不自动生成或采用预览；导出前请确认采用动效。':previous==='vibe'?'撤回 Vibe 采用或预留，并切换本镜制作方式？已有预览保留，不删除素材。':'切换本镜采用方式？不会重新生成画面或视频。'
 if(!window.confirm(message))return
 busy.value=true;error.value=''
 try{
  const endpoint='/'+id+'/shots/'+encodeURIComponent(sid)
  if(isVibe(shot))acceptVibeUpdate(await call(endpoint+'/vibe-undo','POST',{revision:project.value.revision,preview_id:shot.video_request.preview_id}))
  else if(shot.vibe_reserved)acceptVibeUpdate(await call(endpoint+'/vibe-intent','POST',{revision:project.value.revision,enabled:false}))
  if(kind==='vibe'){
   acceptVibeUpdate(await call(endpoint+'/vibe-intent','POST',{revision:project.value.revision,enabled:true}))
   productionPanel.value='vibe'
   await nextTick();await vibePanel.value?.show()
  }else{
   const current=project.value.shots.find(s=>s.id===sid)
   if(current.kind!==kind){
    acceptImageUpdate(await call(endpoint+'/output-kind','POST',{revision:project.value.revision,kind}))
   }
   productionPanel.value=kind==='video'?'video':'design'
  }
 }catch(e){error.value=e.message}finally{busy.value=false}
}
function changeShotKind(shot,event){
 const kind=event.target.value
 if(kind==='vibe'||isVibe(shot)||shot.vibe_reserved){
  event.target.value=isVibe(shot)||shot.vibe_reserved?'vibe':shot.kind
  if(kind!=='vibe')error.value=shot.vibe_reserved?'请先取消 Vibe 预留，再切换制作方式。':'请先撤回本镜已采用的 Vibe 动效，再切换制作方式。'
  openVibeShot(selected.value);return
 }
 if(kind===shot.kind)return
 const previousKind=shot.kind
 shot.kind=kind
 rememberMotionDraft(shot)
 motionQueue.enqueue(project.value.id+':'+shot.id,{projectId:project.value.id,shotId:shot.id,kind,previousKind})
}
const videoStages=['video_generation_ready','video_generating','video_stopping','video_review','exporting','export_failed','completed']
const videoModel=ref(null),videoModelError=ref(''),videoLogsOpen=ref(false)
const comfyProfiles=ref([]),comfyLoading=ref(false),comfyError=ref(''),shotOptionDrafts=ref({})
try{const saved=JSON.parse(sessionStorage.getItem('ocv.shot-options.drafts')||'{}');if(saved&&typeof saved==='object'&&!Array.isArray(saved))shotOptionDrafts.value=saved}catch{}
watch(shotOptionDrafts,value=>{try{sessionStorage.setItem('ocv.shot-options.drafts',JSON.stringify(value))}catch{}},{deep:true})
const apiVideoReady=computed(()=>videoModel.value?.source==='dedicated'&&videoModel.value?.has_api_key)
async function loadComfyProfiles(){comfyLoading.value=true;comfyError.value='';try{const data=await requestJSON('/api/comfyui');comfyProfiles.value=(data.profiles||[]).filter(item=>item.kind==='video')}catch(e){comfyError.value=e.message}finally{comfyLoading.value=false}}
function optionsFor(shot,includeDraft=true){
 const key=project.value.id+':'+shot.id
 if(includeDraft&&shotOptionDrafts.value[key])return shotOptionDrafts.value[key]
 const params=project.value.creation_parameters||{},saved=shot.video_generation_options||{},request=shot.video_request||{}
 const rawProfile=saved.profile_id??request.profile_id??params.comfyui_profile_id??comfyProfiles.value[0]?.id??''
 const nextProfile={'ocv-h3-managed-v1':'ocv-h3-tela-42','ocv-h3-aiwood-v1':'ocv-h3-tela-63'}[rawProfile]||rawProfile
 return {backend:saved.backend||request.backend||(['api','comfyui','cloud_h3'].includes(shot.video_backend)?shot.video_backend:params.video_generation_backend)||'api',profile_id:nextProfile,resolution:saved.resolution??request.resolution??'',width:saved.width??request.width,height:saved.height??request.height,h3_prompt_agent:nextProfile.startsWith('ocv-h3-tela-')?true:saved.h3_prompt_agent??(request.prompt_format==='h3_ref2va'||Boolean(params.comfyui_h3_prompt_agent))}
}
const normalizedOptions=value=>({backend:value.backend,profile_id:['comfyui','cloud_h3'].includes(value.backend)?value.profile_id:'',resolution:value.resolution||'',h3_prompt_agent:['comfyui','cloud_h3'].includes(value.backend)&&Boolean(value.h3_prompt_agent),...(value.resolution==='custom'?{width:value.width,height:value.height}:{})})
const selectedOptionsDirty=computed(()=>Boolean(selectedShot.value)&&JSON.stringify(normalizedOptions(optionsFor(selectedShot.value)))!==JSON.stringify(normalizedOptions(optionsFor(selectedShot.value,false))))
async function saveShotOptions(){const shot=selectedShot.value;if(!shot)return;await run(async()=>{project.value=await call('/'+project.value.id+'/shots/'+encodeURIComponent(shot.id)+'/generation-options','PUT',{revision:project.value.revision,options:normalizedOptions(optionsFor(shot))});delete shotOptionDrafts.value[project.value.id+':'+shot.id]})}
const batchOptionsLocked=computed(()=>busy.value||videoRunning.value||dynamicShots.value.some(shot=>shotRenderLocked(shot)||Boolean(shot.video_request&&!shot.video_terminal&&shot.video_status!=='completed')))
async function applyGenerationOptionsToAll(value){
 if(batchOptionsLocked.value){error.value='当前有任务正在处理或尚未确认结束，暂不能批量修改生成设置。';return}
 if(!dynamicShots.value.length)return
 const options=normalizedOptions(value),shots=[...dynamicShots.value]
 if(!confirm('将当前设置应用到全部 '+shots.length+' 个动态镜头？\n'+generationOptionsSummary(options)+'\n会覆盖各镜头的生成配置（含未保存修改）；现有素材保留，点击不会开始生成。'))return
 await run(async()=>{
  project.value=await call('/'+project.value.id+'/generation-options','PUT',{revision:project.value.revision,options})
  for(const item of shots)delete shotOptionDrafts.value[project.value.id+':'+item.id]
 })
}
async function applyAllShotOptions(){if(selectedShot.value)await applyGenerationOptionsToAll(optionsFor(selectedShot.value))}
function generationSummary(shot){return generationOptionsSummary(optionsFor(shot))}
function generationOptionsSummary(options){const profile=comfyProfiles.value.find(item=>item.id===options.profile_id);return (options.backend==='cloud_h3'?'集群 H3':options.backend==='comfyui'?(profile?.engine==='managed'?'本地 ':'外部 ComfyUI · ')+(profile?.name||'未选择工作流'):'视频 API')+' · '+(options.resolution==='custom'?options.width+' × '+options.height:options.resolution||(options.backend==='cloud_h3'?'跟随集群尺寸':profile?.resolution_preset||(profile?.runtime==='tela'?'跟随画幅':videoModel.value?.resolution)||'跟随设置'))}
const shotConfigured=shot=>{const options=optionsFor(shot);return options.backend==='cloud_h3'?true:options.backend==='comfyui'?comfyProfiles.value.some(item=>item.id===options.profile_id):Boolean(apiVideoReady.value)}
function confirmLongApiShots(shots){
 const invalid=shots.filter(shot=>{
  if(shot.video_request&&!shot.video_terminal&&shot.video_status!=='completed')return false
  const maximum=optionsFor(shot).backend==='cloud_h3'?14:Infinity
  const seconds=Number(shot.generation_duration||Math.max(4,Math.ceil(Number(shot.duration)||0)))
  return !Number.isFinite(seconds)||seconds>maximum||seconds<Number(shot.duration)
 })
 if(invalid.length){error.value='第 '+invalid.map(shot=>project.value.shots.findIndex(item=>item.id===shot.id)+1).join('、')+' 镜时长超出当前生成通道或未覆盖配音。请先拆分或重新规划，再生成视频；配音与字幕会保留。';return false}
 const longShots=shots.filter(shot=>optionsFor(shot).backend==='api'&&Number(shot.generation_duration||Math.max(4,Math.ceil(Number(shot.duration)||0)))>15)
 if(!longShots.length)return true
 const lines=longShots.map(shot=>'第 '+String(project.value.shots.findIndex(item=>item.id===shot.id)+1).padStart(2,'0')+' 镜：请求 '+Number(shot.generation_duration||Math.max(4,Math.ceil(Number(shot.duration)||0)))+' 秒')
 return confirm('长镜头 API 兼容性提醒\n\n'+lines.join('\n')+'\n\n以上镜头超过建议的 15 秒。不同服务商／模型的时长上限不同，请确认当前视频 API 支持这些请求时长。\nOCV 将按原时长提交，不会自动裁短；不支持时可能失败，费用以服务商规则为准。\n\n确认支持并继续？取消后可拆分镜头或更换模型。')
}
async function checkH3Terms(shots, fresh=false){
 const usesH3=shots.some(shot=>{
  const opts=optionsFor(shot)
  if(opts.backend==='cloud_h3')return fresh||!shot.video_task_id||shot.video_terminal
  return opts.backend==='comfyui'&&['ocv-h3-tela-42','ocv-h3-tela-63','ocv-h3-managed-v1','ocv-h3-aiwood-v1'].includes(opts.profile_id)
 })
 if(!usesH3)return true
 const current=project.value,rev=current.revision
 if(!await ensureH3Terms())return false
 if(project.value?.id!==current.id||project.value?.revision!==rev){
  error.value='项目已变化，请重新确认生成设置。'
  return false
 }
 return true
}
async function submitVideoBatch(shots,{automated=false,regenerate=false,replaceApi=false}={}){
 shots=shots.filter(usesVideoModel)
 if(!shots.length)return
 const switchContext=replaceApi?{id:project.value.id,revision:project.value.revision,options:normalizedOptions(optionsFor(shots[0]))}:null
 if(replaceApi&&(automated||regenerate||shots.length!==1||!unresolvedApi(shots[0])||switchContext.options.backend!=='cloud_h3'))return
 const unchecked=shots.filter(shot=>shot.design_needs_review)
 if(unchecked.length){
  const numbers=unchecked.map(shot=>String(project.value.shots.findIndex(item=>item.id===shot.id)+1).padStart(2,'0'))
  error.value='第 '+numbers.join('、')+' 镜字幕范围调整后，设计尚未更新确认。请返回分镜编辑，完整重规划本镜或按核心图更新视频提示词后再生成；本次未提交生成任务。'
  selected.value=project.value.shots.findIndex(item=>item.id===unchecked[0].id)
  return
 }
 if(shots.some(shot=>!shotConfigured(shot))){error.value='部分镜头尚未配置工作流或视频 API，请逐镜检查生成设置。';return}
 if(!confirmLongApiShots(shots))return
 if(!await checkH3Terms(shots,regenerate||replaceApi))return
 const lines=shots.map(shot=>'第 '+String(project.value.shots.findIndex(item=>item.id===shot.id)+1).padStart(2,'0')+' 镜：'+generationSummary(shot))
 const paid=shots.filter(shot=>optionsFor(shot).backend==='api').length
 const h3Shots=shots.filter(shot=>optionsFor(shot).backend==='cloud_h3')
 if(h3Shots.length){
  try{
   const caps=await requestJSON('/api/video-studio/cloud/capabilities'),p=caps.pricing
   if(!p||![p.threshold_seconds,p.first_10_seconds_rate,p.additional_seconds_rate].every(v=>Number.isFinite(Number(v))&&Number(v)>0))throw new Error('无法读取云端 H3 费率，请刷新后重试')
   const amount=h3Shots.reduce((sum,shot)=>{const s=requestedSeconds(shot);return sum+Math.ceil((Math.min(s,Number(p.threshold_seconds))*Number(p.first_10_seconds_rate)+Math.max(s-Number(p.threshold_seconds),0)*Number(p.additional_seconds_rate))*100-1e-8)},0)/100
   lines.push(`集群 H3 共 ${h3Shots.length} 镜，当前预估 ${amount.toFixed(2)} 元；前${p.threshold_seconds}秒${p.first_10_seconds_rate}元/秒，超出部分${p.additional_seconds_rate}元/秒。`)
  }catch(e){error.value=e.message;return}
 }
 if(replaceApi){
  const shot=shots[0]
  if(project.value.id!==switchContext.id||project.value.revision!==switchContext.revision||selectedShot.value?.id!==shot.id||JSON.stringify(normalizedOptions(optionsFor(shot)))!==JSON.stringify(switchContext.options)){error.value='镜头或配置已变化，请重新确认。';return}
  if(!confirm(lines.join('\n')+'\n\n只为本镜新建集群 H3 任务并按报价计费。不向原视频 API 重发，也不取消原单；如果原服务商已接单，那里仍可能收费。确认生成？'))return
  await run(async()=>{project.value=await call('/'+switchContext.id+'/shots/'+encodeURIComponent(shot.id)+'/replace-api-with-h3','POST',{revision:switchContext.revision,options:switchContext.options});delete shotOptionDrafts.value[switchContext.id+':'+shot.id];videoLogsOpen.value=true})
  return
 }
 if(!automated&&!confirm((regenerate?'重新生成全部所选镜头，已有片段会保留到历史记录。':'生成所选未完成镜头。')+'\n按各镜头设置执行；页面内尚未保存的配置也会随本次提交保存。\n\n'+lines.join('\n')+'\n\n'+(paid?paid+' 个镜头使用视频 API，可能产生费用。':'按各镜头配置执行，H3 按云端报价收费；失败或取消释放预留积分。')+'\n是否开始？'))return
 const shot_options=Object.fromEntries(shots.map(shot=>[shot.id,normalizedOptions(optionsFor(shot))]))
 await run(async()=>{if(dirty.value&&h3Shots.length)await save();project.value=await call('/'+project.value.id+'/videos/generate','POST',{revision:project.value.revision,shot_ids:shots.map(shot=>shot.id),shot_options,regenerate_completed:regenerate});for(const shot of shots)delete shotOptionDrafts.value[project.value.id+':'+shot.id];view.value='motions';videoLogsOpen.value=true})
}
const selectedOptions=computed({get:()=>selectedShot.value?optionsFor(selectedShot.value):{backend:'api',resolution:'',profile_id:'',h3_prompt_agent:false},set:value=>{if(selectedShot.value)shotOptionDrafts.value[project.value.id+':'+selectedShot.value.id]=value}})
const selectedLocalVideo=computed(()=>selectedOptions.value.backend==='comfyui')
const selectedVideoConfigured=computed(()=>selectedOptions.value.backend==='cloud_h3'?true:selectedLocalVideo.value?comfyProfiles.value.some(item=>item.id===selectedOptions.value.profile_id):apiVideoReady.value)
const videoRouteMix=computed(()=>{const counts={};for(const shot of dynamicShots.value){const options=optionsFor(shot,false),profile=comfyProfiles.value.find(item=>item.id===options.profile_id);const label=options.backend==='cloud_h3'?'集群 H3':options.backend==='comfyui'?(profile?.name||'本地视频'):'视频 API';counts[label]=(counts[label]||0)+1}return Object.entries(counts).map(([label,count])=>label+' '+count+' 镜').join(' · ')})
const unresolvedApi=shot=>Boolean(shot?.video_request&&(shot.video_request.backend||shot.video_backend)==='api'&&!shot.video_terminal&&['unknown','stopped'].includes(shot.video_status))
const shotOptionsLocked=computed(()=>busy.value||Boolean(selectedShot.value?.video_queued||selectedShot.value?.video_waiting)||(!unresolvedApi(selectedShot.value)&&(shotRenderLocked(selectedShot.value)||Boolean(selectedShot.value?.video_request&&!selectedShot.value?.video_terminal&&selectedShot.value?.video_status!=='completed'))))
const localQueueRunning=computed(()=>videoRunning.value&&['comfyui','mixed'].includes(project.value?.active_video_backend||project.value?.creation_parameters?.video_generation_backend))
const videoStageReady=computed(()=>videoStages.includes(project.value?.status))
const videoRunning=computed(()=>['video_generating','video_stopping'].includes(project.value?.status))
const storyboardStageLabel=computed(()=>({stopping:'正在停止规划…',planning:'正在规划…',generation_ready:'分镜已确认，等待生成核心图',image_generating:'正在生成核心分镜图…',image_stopping:'正在停止核心图生成…',image_review:'请检查核心分镜图',video_generation_ready:'核心图已确认，等待生成动态镜头',video_generating:'动态镜头生成中，可编辑空闲镜头',video_stopping:'动态镜头正在安全停止',video_review:'逐镜编辑、生成与检查'}[project.value?.status]||'分镜确认与编辑'))
const dynamicShots=computed(()=>(project.value?.shots||[]).filter(shot=>shot.kind==='video'))
const modelShots=computed(()=>dynamicShots.value.filter(usesVideoModel))
const completedVideos=computed(()=>dynamicShots.value.filter(shot=>shot.video_status==='completed').length)
const localVideo=computed(()=>project.value?.creation_parameters?.video_generation_backend==='comfyui')
const projectReferenceAudio=computed(()=>{
 const params=project.value?.creation_parameters||{}
 return Boolean(params.presenter_mode)||(params.comfyui_reference_audio===true&&(params.video_generation_backend==='cloud_h3'||(localVideo.value&&(params.comfyui_profile_id?.startsWith('ocv-h3-')||!params.comfyui_h3_prompt_agent))))
})
const videoConfigured=computed(()=>project.value?.creation_parameters?.video_generation_backend==='cloud_h3'?true:localVideo.value?Boolean(project.value?.creation_parameters?.comfyui_profile_id):videoModel.value?.source==='dedicated'&&videoModel.value?.has_api_key)
function videoRecovery(shot){
 if(!shot?.video_resume_available||shot.video_terminal)return ''
 if(String(shot.video_task_id||'').trim())return 'query'
 if(shot.video_not_submitted===true)return 'prepare'
 // H3 can reconcile by its idempotent client ID. A definite miss can still start its first paid job.
 if((shot.video_request?.backend||shot.video_backend)==='cloud_h3'&&String(shot.video_request?.client_job_id||'').trim())return 'cluster'
 return ''
}
const recoveryButton=shot=>({query:'继续查询原任务',prepare:'继续生成（尚未提交）',cluster:'核对并继续集群任务'}[videoRecovery(shot)]||'')
const unknownVideoMessage=shot=>({query:'状态待核实，请继续查询原任务',prepare:'本镜尚未提交，可以继续生成',cluster:'可按原请求编号核对并继续集群任务'}[videoRecovery(shot)]||(String(shot.video_task_id||'').trim()?'已记录任务编号，但 OCV 无法安全查询原任务':'没有可查询的任务编号，暂时无法确认本镜是否生成'))
const canProcessVideo=shot=>usesVideoModel(shot)&&!shotRenderLocked(shot)&&shot.video_status!=='completed'&&!shot.video_terminal&&shot.video_status!=='failed'&&!(shot.video_status==='unknown'&&!videoRecovery(shot))
const pendingVideos=computed(()=>dynamicShots.value.filter(canProcessVideo))
const videoStatusLabel=shot=>shot.vibe_reserved?'Vibe · 待采用':isVibe(shot)&&shot.video_status==='completed'?'已采用 · Vibe':shot.kind==='video'&&shot.video_request?.backend==='agent'&&shot.video_status==='completed'?'已完成 · '+(shot.video_request.agent||'AI')+' 制作':shot.kind!=='video'?'静态画面':shot.video_waiting?'等待提交':shot.video_queued&&videoRunning.value?'已加入队列':shot.video_design_changed&&shot.video_status==='pending'?'设计已更新 · 待重生成':({pending:'等待生成',running:'处理中',completed:'已完成',failed:'生成失败',unknown:'状态待核实',stopped:'已停止'}[shot.video_status]||'等待生成')
const videoTask=shot=>({status:shot.video_queued&&videoRunning.value?'queued':shot.video_status,message:shot.video_queued&&videoRunning.value?'已加入 OCV 队列，等待处理':shot.video_status==='unknown'?unknownVideoMessage(shot):['failed','stopped'].includes(shot.video_status)?videoStatusLabel(shot):shot.video_progress_message||videoStatusLabel(shot),started_at:shot.video_started_at,finished_at:shot.video_finished_at,error:shot.video_error,show_retry_hint:shot.video_status!=='unknown'})
const videoBatchSummary=computed(()=>`已完成 ${completedVideos.value}/${dynamicShots.value.length} 镜 · 处理中 ${dynamicShots.value.filter(s=>s.video_status==='running').length} 镜 · OCV 排队 ${dynamicShots.value.filter(s=>s.video_queued||s.video_waiting).length} 镜`)
const requestedSeconds=shot=>Number(shot.video_request?.duration||shot.generation_duration||Math.max(4,Math.ceil(Number(shot.duration)||0)))
const requestedResolution=shot=>shot.video_request?.width&&shot.video_request?.height?`${shot.video_request.width} × ${shot.video_request.height}`:shot.video_request?.resolution||(shot.video_backend==='comfyui'&&shot.video_request?'旧记录未保存分辨率':shot.video_resolution||'尚未提交')
const videoUrl=shot=>base+'/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'?v='+encodeURIComponent(shot.video_version||project.value.revision)
const historyVideoUrl=(shot,index)=>base+'/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'/history/'+index+'?v='+encodeURIComponent(project.value.revision)
function defaultProjectView(record){return ['exporting','export_failed','completed'].includes(record?.status)?'export':videoStages.includes(record?.status)?'motions':'storyboard'}
const pendingAudioShots=computed(()=>project.value?.shots?.filter(s=>s.audio_timing_adjustment?.needs_review)||[])
watch([()=>project.value?.id,()=>project.value?.audio_version],async([id,version],previous,onCleanup)=>{
 let cancelled=false
 onCleanup(()=>{cancelled=true})
 await nextTick()
 if(cancelled||project.value?.id!==id||project.value?.audio_version!==version)return
 const index=project.value?.shots?.findIndex(s=>s.audio_timing_adjustment?.needs_review)??-1
 if(index>=0){selected.value=index;view.value=defaultProjectView(project.value)}
})
const narrationUrl=computed(()=>project.value?base+'/'+project.value.id+'/audio?v='+encodeURIComponent(project.value.audio_version||project.value.revision):'')
const previewAdaptRate=ref(1)
const selectedPlaybackRange=computed(()=>project.value?.shots?.[selected.value]?visualPlaybackRange(project.value.shots,selected.value,project.value.final_narration?.duration):null)
let motionPreviewStopTimer=null
function nextAudioReview(){const shots=project.value?.shots||[];const indices=shots.map((s,i)=>s.audio_timing_adjustment?.needs_review?i:-1).filter(i=>i>=0);if(indices.length){selected.value=indices.find(i=>i>selected.value)??indices[0];view.value=videoStageReady.value?'motions':'storyboard'}}
async function confirmAudioReview(shot){await run(async()=>{project.value=await call('/'+project.value.id+'/shots/'+encodeURIComponent(shot.id)+'/confirm-audio-timing','POST',{revision:project.value.revision})});if(pendingAudioShots.value.length)nextAudioReview()}
const allVideosReady=computed(()=>Boolean(project.value?.shots.length)&&!project.value.shots.some(s=>s.vibe_reserved||s.video_waiting||s.video_queued||s.design_needs_review)&&videoStageReady.value&&project.value.shots.every(shot=>shot.kind==='video'?shot.video_status==='completed':shot.image_status==='completed'))
const exportRunning=computed(()=>project.value?.status==='exporting')
const useVideoAudio=ref(true)
const exportLayoutSettings=ref({video_orientation:'landscape',subtitle_layouts:{}})
const exportLayoutVariant=ref('both')
const exportBookends=ref({intro_video_id:'',outro_video_id:''})
watch(()=>[project.value?.id,project.value?.creation_parameters?.intro_video_id||'',project.value?.creation_parameters?.outro_video_id||''],(value,old)=>{
 for(const [i,key] of [[1,'intro_video_id'],[2,'outro_video_id']])if(!old||value[0]!==old[0]||exportBookends.value[key]===old[i])exportBookends.value[key]=value[i]
},{immediate:true})
const exportLayoutDirty=computed(()=>JSON.stringify(exportLayoutSettings.value.subtitle_layouts)!==JSON.stringify(project.value?.creation_parameters?.subtitle_layouts||{}))
watch(()=>[project.value?.id,project.value?.creation_parameters?.subtitle_layouts,project.value?.settings?.ratio],(value,old)=>{
 if(!old||value[0]!==old[0]||JSON.stringify(exportLayoutSettings.value.subtitle_layouts)===JSON.stringify(old[1]||{})){
  exportLayoutSettings.value={video_orientation:value[2]==='9:16'?'portrait':'landscape',subtitle_layouts:JSON.parse(JSON.stringify(value[1]||{}))}
 }
 exportLayoutSettings.value.video_orientation=value[2]==='9:16'?'portrait':'landscape'
},{deep:true})
const exportUrl=variant=>base+'/'+project.value.id+'/export/'+variant+'?v='+encodeURIComponent(project.value.revision)
async function exportVideo(automated=false){
 if(!allVideosReady.value)return
 const adjusted=pendingAudioShots.value.find(isVibe)
 if(adjusted){selected.value=project.value.shots.findIndex(s=>s.id===adjusted.id);view.value='motions';error.value='第 '+String(selected.value+1).padStart(2,'0')+' 镜的动效按旧配音设计。请试看并确认沿用，或重新设计并采用，再导出。';return}
 if(pendingAudioShots.value.length&&!confirm(`还有 ${pendingAudioShots.value.length} 个镜头的配音变化尚未检查。确定仍然合成？取消可返回检查。`)){nextAudioReview();return}
 const audioNote=useVideoAudio.value?'动态片段中的原声音效会降低音量后与 TTS 配音混合。':'动态片段原声将被忽略，成片只使用 TTS 配音。'
 if(!automated&&!confirm('将按字幕时间轴裁切动态片段、补齐静态镜头，并生成字幕版与纯净版成片。\n\n'+audioNote+'\n\n是否开始？'))return
 await run(async()=>{project.value=await call('/'+project.value.id+'/export','POST',{revision:project.value.revision,use_video_audio:useVideoAudio.value,subtitle_layouts:exportLayoutSettings.value.subtitle_layouts,...exportBookends.value});view.value='export'})
}
async function openExportFolder(){await run(async()=>{await call('/'+project.value.id+'/export/open','POST')})}
async function loadVideoModel(){
 videoModelError.value=''
 try{videoModel.value=await requestJSON('/api/video-model')}catch(e){videoModelError.value=e.message}
}
async function generateVideos(shots,retryFailed=false,automated=false,singleShot=false){
 shots=shots.filter(usesVideoModel)
 if(!shots.length)return
 if(!singleShot||optionsFor(shots[0]).backend==='cloud_h3')return submitVideoBatch(shots,{automated})
 if(!await checkH3Terms(shots))return
 const options=singleShot?optionsFor(shots[0]):null
 const useLocal=options?options.backend==='comfyui':localVideo.value
 const optionsPayload=options?{options}:{}
 if(useLocal){
  const queueNote=videoRunning.value?'当前已有镜头在生成，本次选择将追加到队列，前一镜完成后自动继续。':'将按镜头顺序提交到本地生成队列。'
  const profile=comfyProfiles.value.find(item=>item.id===(options?.profile_id||project.value.creation_parameters.comfyui_profile_id))
  let resourceNote=''
  if(!automated&&singleShot&&profile){
   try{const query=new URLSearchParams({profile_id:profile.id,ratio:project.value.settings.ratio||'16:9',resolution:options?.resolution||'',seconds:String(requestedSeconds(shots[0])),...(options?.resolution==='custom'?{width:options.width,height:options.height}:{})});const estimate=await requestJSON('/api/comfyui/resource-estimate?'+query);resourceNote=`\n\n本镜粗估：显存 ${estimate.vram_estimate_gb.join('–')} GB（当前空闲 ${estimate.vram_free_gb??'未知'} GB），内存 ${estimate.ram_estimate_gb.join('–')} GB（当前可用 ${estimate.ram_available_gb??'未知'} GB）。${estimate.risk==='high'?'⚠ 资源溢出风险较高，请优先降低分辨率或关闭占用程序。':estimate.risk==='caution'?'资源余量接近上限。':''}\n估算不保证运行时不会溢出。`}
   catch(e){resourceNote='\n\n暂时无法读取资源预估：'+e.message}
  }
  if(!automated&&!confirm(`将使用视频预设「${profile?.name||'项目预设'}」生成 ${shots.length} 个镜头，分辨率：${options?.resolution==='custom'?options.width+' × '+options.height:options?.resolution||profile?.resolution_preset||(profile?profile.default_width+' × '+profile.default_height:'工作流默认')}。\n${queueNote}${resourceNote}\n是否开始？`))return
  await run(async()=>{project.value=await call('/'+project.value.id+'/videos/generate','POST',{revision:project.value.revision,shot_ids:shots.map(shot=>shot.id),retry_failed:retryFailed,...optionsPayload});view.value='motions';videoLogsOpen.value=true});return
 }
 if(!apiVideoReady.value){error.value='请先到“接口与服务”保存视频 API 配置，再开始生成。';return}
 if(!confirmLongApiShots(shots))return
 const lines=shots.map(shot=>{const index=project.value.shots.findIndex(item=>item.id===shot.id)+1;return '第 '+String(index).padStart(2,'0')+' 镜：'+requestedSeconds(shot)+' 秒 · '+(options?.resolution||shot.video_request?.resolution||videoModel.value.resolution)+(shot.video_resume_available&&shot.video_task_id&&!retryFailed?' · 查询原任务，不重新提交':shot.video_not_submitted&&!retryFailed?' · 继续首次付费生成（尚未提交）':' · 新的付费生成')})
 const message=(retryFailed?(shots.every(s=>s.video_not_submitted)?'上次未发起付费生成。本次将提交新的视频任务。':'上次任务已结束。本操作会提交新的付费请求。'):'推荐先试生成 1～2 镜，确认效果后再生成其余镜头。')+'\n\n'+lines.join('\n')+'\n\n静音生成，仅上传本镜已选参考图；费用以你的服务商实际计费为准。是否继续？'
 if(!automated&&!confirm(message))return
 await run(async()=>{project.value=await call('/'+project.value.id+'/videos/generate','POST',{revision:project.value.revision,shot_ids:shots.map(shot=>shot.id),retry_failed:retryFailed,...optionsPayload});view.value='motions';videoLogsOpen.value=true})
}
const rerunQueued=shot=>Boolean(shot.video_waiting||shot.video_queued)
async function cancelVideoQueue(shot){await run(async()=>{acceptImageUpdate(await call('/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'/cancel-queue','POST',{revision:project.value.revision}));productionPanel.value='design'})}
async function resumeVideoQueue(){await run(async()=>{acceptImageUpdate(await call('/'+project.value.id+'/videos/queue/resume','POST',{revision:project.value.revision}))})}
async function regenerateVideo(shot){
 if(!usesVideoModel(shot)){error.value='本镜不使用视频模型；若已选 Vibe，请先撤回采用或取消预留。';return}
 if(rerunQueued(shot)||shot.video_queued)return
 if(!confirmLongApiShots([shot]))return
 if(!await checkH3Terms([shot],true))return
 const options=optionsFor(shot),profile=comfyProfiles.value.find(item=>item.id===options.profile_id)
 const hasReference=shot.reference_audio_enabled!==false&&(shot.presenter_override?.enabled||
   (project.value.creation_parameters?.presenter_mode&&shot.visual_design?.presenter_speaking===true)||
   (project.value.creation_parameters?.comfyui_reference_audio&&(options.backend==='cloud_h3'||profile?.runtime==='tela'||!options.h3_prompt_agent)))
 const audioNote=options.backend!=='api'&&hasReference
  ?'本镜将传入对应配音片段'+(shot.reference_audio_lipsync!==false?'用于对口型。':'用于参考节奏。')
  :'本镜按当前参考音频设置生成。'
 const detail=options.backend==='cloud_h3'?`集群 H3 · ${options.resolution==='custom'?options.width+' × '+options.height:'集群默认尺寸'}`:options.backend==='comfyui'?`视频预设 · ${profile?.name||'所选工作流'} · ${options.resolution==='custom'?options.width+' × '+options.height:options.resolution||profile?.resolution_preset||'工作流默认'}`:`视频 API · ${options.resolution||videoModel.value?.resolution}（可能再次计费）`
 if(!confirm('将按本镜生成设置重新生成：'+detail+'。\n\n'+audioNote+'\n系统自动分配新的生成编号，保留旧任务记录和视频。若原云端任务仍在运行或提交结果未知，新请求可能造成重复扣费，且不会取消原任务。\n新片段生成后将替代旧片段参与合成。确认新建生成？'))return
 await run(async()=>{if(dirty.value&&options.backend==='cloud_h3')await save();acceptImageUpdate(await call('/'+project.value.id+'/videos/generate','POST',{revision:project.value.revision,shot_ids:[shot.id],regenerate_completed:true,options}));productionPanel.value='video';videoLogsOpen.value=true})
}
async function regenerateAllVideos(){
 return submitVideoBatch(modelShots.value,{regenerate:true})
}
async function stopVideos(){if(!confirm('停止后不再提交后续镜头。已经提交的云端任务可能继续执行及计费，停止不会取消扣费；可稍后继续查询原任务。确定停止？'))return;await run(async()=>{project.value=await call('/'+project.value.id+'/videos/stop','POST');videoLogsOpen.value=true})}
async function reopenShot(){productionPanel.value='design';view.value='storyboard'}
const input=ref({name:'动态视频草案',srt:'',style:'生动清晰的简笔画风格',characters:'',world:'',ratio:'16:9',dynamic_text_mode:'visual_first',scene_references_enabled:true})
const boundary=ref(1),boundaryEditor=ref({open:false,mode:'split'}),sourceAudio=ref(null),boundaryAudio=ref(null)
const motionAudio=ref(null),previewNarration=ref(true)
let boundaryStopTimer=null
const redrawReferenceIds=ref([]),useCurrentReference=ref(false),useSceneReference=ref(true),redrawResolution=ref('')
const redrawChannel=computed(()=>imageRouteSelection(project.value?.creation_parameters).channel)
const redrawApizn=computed(()=>redrawChannel.value==='apizn')
const redrawRatio=computed(()=>project.value?.settings?.ratio||'16:9')
const redrawQualities=['1k','2k','4k']
const redrawHint=computed(()=>redrawApizn.value ? imageQualityHint('apizn',redrawRatio.value,'1K')
  : redrawChannel.value==='running'&&redrawResolution.value ? imageQualityHint('running',redrawRatio.value,redrawResolution.value.toUpperCase()) : '')
watch(redrawChannel,()=>{redrawResolution.value=''})
const imagePromptDrafts=ref({}),submittedImagePrompts=ref({})
const sceneAssets=computed(()=>project.value?.scene_assets||[])
const selectedShot=computed(()=>project.value?.shots?.[selected.value]||null)
const storyboardRows=computed(()=>[...(project.value?.scene_assets||[]).map((shot,index)=>({shot,i:-index-1})),...(project.value?.shots||[]).map((shot,i)=>({shot,i}))])
const selectedStoryboardAsset=computed(()=>storyboardRows.value.find(row=>row.i===selected.value)?.shot)
watch(()=>selectedStoryboardAsset.value?.id,()=>hydrateRedrawSelection(selectedStoryboardAsset.value))
const historyPreviewIndex=ref(null)
const selectedVideoHistory=computed(()=>((selectedShot.value?.video_history)||[])
 .map((entry,index)=>({entry,index}))
 .filter(({entry})=>entry?.video&&(entry.video_status==='completed'||entry.video_version)))
watch(()=>selectedShot.value?.id,()=>{historyPreviewIndex.value=null;hydrateRedrawSelection(selectedShot.value)})
function historyVersionLabel(row,position){
 const attempt=Number(row.entry.video_attempt)||0
 const time=Number(row.entry.invalidated_at)||0
 return `历史版本 ${position+1}${attempt?' · 第 '+attempt+' 次生成':''}${time?' · '+new Date(time*1000).toLocaleString():''}`
}
async function uploadReplacementVideo(shot,event){
 const file=event.target.files?.[0];event.target.value='';if(!file)return
 if(!confirm(`将使用本地文件“${file.name}”替换第 ${String(selected.value+1).padStart(2,'0')} 镜的当前动态片段。\n\n现有片段会进入历史记录，其他镜头、配音和分镜不变；最终成片需要重新合成。是否继续？`))return
 await run(async()=>{const data=new FormData();data.append('revision',String(project.value.revision));data.append('file',file);project.value=await requestJSON(base+'/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'/upload',{method:'POST',body:data});historyPreviewIndex.value=null;view.value='motions'})
}
async function adoptHistoryVersion(shot,index){
 if(!confirm('采用这个历史片段作为当前版本？\n\n当前片段会自动进入历史记录，只需重新合成成片，不会重新生成其他镜头。'))return
 await run(async()=>{project.value=await call('/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'/history/'+index+'/adopt','POST',{revision:project.value.revision});historyPreviewIndex.value=null})
}
async function deleteHistoryVersion(shot,index){
 if(!confirm('永久删除这个未采用的历史视频及其本地文件？此操作无法撤回。'))return
 await run(async()=>{project.value=await call('/'+project.value.id+'/videos/'+encodeURIComponent(shot.id)+'/history/'+index+'?revision='+encodeURIComponent(project.value.revision),'DELETE');historyPreviewIndex.value=null})
}
const scenesById=computed(()=>Object.fromEntries((project.value?.scenes||[]).map(scene=>[scene.slide_id,scene])))
const vibePreviewKey=computed(()=>{
 const shot=selectedShot.value;if(!shot)return ''
 const cues=(shot.slide_ids?.length?shot.slide_ids.map(id=>scenesById.value[id]):shot.source_subtitles)||[]
 return JSON.stringify([project.value.id,shot.id,shot.image,shot.image_version,project.value.audio_version,shot.start,shot.end,cues.map(c=>c&&[c.slide_id,c.start,c.end,c.text])])
})
const boundaryPreview=computed(()=>{
 const shot=selectedShot.value;if(!shot)return null
 let own=(shot.slide_ids||[]).map(id=>scenesById.value[id]).filter(Boolean)
 if(boundaryEditor.value.mode==='boundary')own=own.concat((project.value?.shots?.[selected.value+1]?.slide_ids||[]).map(id=>scenesById.value[id]).filter(Boolean))
 if(boundaryEditor.value.mode==='merge'){
  const following=project.value?.shots?.[selected.value+1]
  if(!following)return null
  const right=(following.slide_ids||[]).map(id=>scenesById.value[id]).filter(Boolean)
  return previewSides(own,right)
 }
 const cut=Math.max(1,Math.min(Number(boundary.value)||1,Math.max(1,own.length-1)))
 return previewSides(own.slice(0,cut),own.slice(cut))
})
const sceneReferencesEnabled=computed(()=>{
 const parameters=project.value?.creation_parameters||{},settings=project.value?.settings||{}
 const dynamic=Object.hasOwn(parameters,'dynamic_text_mode')||Object.hasOwn(settings,'dynamic_text_mode')
 return (dynamic||parameters.director_strategy==='enhanced_beta')&&parameters.scene_references_enabled!==false
})
const sceneReferencesBusy=computed(()=>['image_generating','image_stopping'].includes(project.value?.status)&&['planning','generating'].includes(project.value?.scene_references_status))
const sceneReferenceMessage=computed(()=>project.value?.scene_references_message||project.value?.scene_references_error||project.value?.scene_reference_plan?.message||'')
const sceneReadiness=computed(()=>sceneReferenceReadiness(project.value))
const sceneReferencesNeedGeneration=computed(()=>!sceneReadiness.value.can_confirm)
const sceneReferencesBlockConfirm=computed(()=>!sceneReadiness.value.can_confirm)
const allImageAssets=computed(()=>[...(project.value?.shots||[]),...sceneAssets.value])
const sceneAssetFor=shot=>sceneAssets.value.find(asset=>asset.id===shot.scene_reference_id)
const isSceneAsset=asset=>sceneAssets.value.some(scene=>scene.id===asset.id)
function sceneUsageLabel(shot){const asset=sceneAssetFor(shot);if(!asset)return '尚未匹配场景参考';if(!shot.scene_reference_used_version)return '当前核心图尚未使用此场景';return shot.scene_reference_used_version===asset.image_version?'当前核心图已使用此版场景':'场景已更新；重绘本镜头后才会使用新版'}
function sceneUsedByLabel(asset){return (asset.used_by||[]).map(id=>{const index=project.value.shots.findIndex(shot=>shot.id===id);return index>=0?String(index+1).padStart(2,'0'):null}).filter(Boolean).join('、')||'暂无关联镜头'}
function rememberImagePrompt(asset){imagePromptDrafts.value[asset.id]=asset.image_prompt}
function resetProjectImageState(){imagePromptDrafts.value={};submittedImagePrompts.value={};redrawReferenceIds.value=[];useCurrentReference.value=false;useSceneReference.value=true;redrawResolution.value=''}
function acceptImageUpdate(record,discardIds=[]){
 for(const id of discardIds){delete imagePromptDrafts.value[id];delete submittedImagePrompts.value[id]}
 for(const asset of [...(record.shots||[]),...(record.scene_assets||[])]){
  if(Object.hasOwn(submittedImagePrompts.value,asset.id)){
   if(asset.image_task?.status==='completed'){
    if(imagePromptDrafts.value[asset.id]===submittedImagePrompts.value[asset.id])delete imagePromptDrafts.value[asset.id]
    delete submittedImagePrompts.value[asset.id]
   }else if(asset.image_task?.status==='failed')delete submittedImagePrompts.value[asset.id]
  }
  if(Object.hasOwn(imagePromptDrafts.value,asset.id))asset.image_prompt=imagePromptDrafts.value[asset.id]
 }
 for(const shot of record.shots||[]){if(motionDrafts.value[shot.id])Object.assign(shot,motionDrafts.value[shot.id])}
 project.value=record
}
const promptWarnings=computed(()=>shotPromptNotes(selectedShot.value))
const warnedShotRows=computed(()=>promptWarningRows(project.value?.shots))
const warnedShots=computed(()=>warnedShotRows.value.length)
async function showWarning(index){selected.value=index;boundary.value=1;closeBoundaryEditor();await nextTick();const details=document.querySelector('.current-shot-warning');if(details){details.open=true;details.scrollIntoView({behavior:'smooth',block:'center'})}}
const planningCanResume=computed(()=>Boolean(project.value?.planning_resume_available)&&!dirty.value)
const planningButtonLabel=computed(()=>planningCanResume.value?'继续未完成规划':project.value?.shots?.length?'重新规划':'重试规划')
const planningProblemShots=computed(()=>(project.value?.shots||[]).map((shot,index)=>({shot,index})).filter(({shot})=>!shot.image_prompt?.trim()||(shot.kind==='video'&&(!shot.action?.trim()||!shot.video_prompt?.trim()))||String(project.value?.error||'').includes(shot.id)))
// Failed shots get action buttons; merely unfinished shots are listed compactly (they are handled by "继续未完成规划").
const planningFailedShots=computed(()=>planningProblemShots.value.filter(({shot})=>String(project.value?.error||'').includes(shot.id)))
const planningPendingShots=computed(()=>planningProblemShots.value.filter(({shot})=>!String(project.value?.error||'').includes(shot.id)))
function readableShotError(message){let text=String(message||'');for(const [i,shot] of (project.value?.shots||[]).entries()){const label=`第 ${String(i+1).padStart(2,'0')} 镜（${shot.id}）`;if(!text.includes(label))text=text.replaceAll(shot.id,label)}return text}
const replanMode=ref('text_assisted'),replanRegroup=ref(false)
watch(()=>[project.value?.id,project.value?.creation_parameters?.dynamic_text_mode,project.value?.settings?.dynamic_text_mode],()=>{
 replanMode.value=normalizeDynamicTextMode(project.value?.creation_parameters?.dynamic_text_mode??project.value?.settings?.dynamic_text_mode)
 replanRegroup.value=false
})
const sources=ref([]),sourceId=ref(''),importName=ref('')
const newVisual=ref({style:'生动清晰的简笔画风格',characters:'',world:'',ratio:'16:9',dynamic_text_mode:'visual_first',scene_references_enabled:true})
function chooseSource(){const source=sources.value.find(item=>item.id===sourceId.value);importName.value=source?source.name.slice(0,90)+' · 动态版':''}
async function importProject(){await run(async()=>{if(dirty.value)await save();project.value=await call('/from-project','POST',{job_id:sourceId.value,name:importName.value,...newVisual.value});selected.value=0;view.value='storyboard';dirty.value=false;await list()})}
let timer
const progressUnavailable=ref(false)
const progressNotice='暂时收不到任务进度，正在自动重连。请检查 Launcher 是否仍在运行。任务可能还在处理，先不要重复生成。'
let progressPoll=null,progressFailures=0
function resetProgressPoll(){
 progressPoll?.abort()
 progressPoll=null
 progressFailures=0
 progressUnavailable.value=false
}
watch(()=>project.value?.id,resetProgressPoll,{flush:'sync'})
async function pollProjectProgress(){
 const current=project.value
 if(!current?.id||busy.value||progressPoll)return
 if(!['planning','stopping','image_generating','image_stopping','video_generating','video_stopping','exporting'].includes(current.status)&&!imageEditRunning.value){
  resetProgressPoll()
  return
 }
 const controller=new AbortController()
 progressPoll=controller
 const timeout=setTimeout(()=>controller.abort(),10000)
 try{
  const latest=await requestJSON(base+'/'+current.id,{signal:controller.signal})
  if(progressPoll!==controller||project.value!==current||busy.value)return
  progressFailures=0
  progressUnavailable.value=false
  acceptImageUpdate(latest)
 }catch(e){
  if(progressPoll!==controller||project.value!==current)return
  if(e.status&&e.status<500){
   progressFailures=0
   progressUnavailable.value=false
   error.value=e.message
  }else if(++progressFailures>=3||controller.signal.aborted){
   progressUnavailable.value=true
  }
 }finally{
  clearTimeout(timeout)
  if(progressPoll===controller)progressPoll=null
 }
}
const draftKey=id=>'ocv-video-draft:'+id
watch(()=>project.value?.id,(id,previous)=>{if(id!==previous){resetProjectImageState();motionDrafts.value={};productionPanel.value=videoStages.includes(project.value?.status)?'video':'design';useVideoAudio.value=project.value?.export_settings?.use_video_audio!==false}},{flush:'sync'})
watch(()=>project.value?.id,id=>emit('project-change',id||''),{immediate:true})
watch(project,value=>{if(value&&dirty.value){try{sessionStorage.setItem(draftKey(value.id),JSON.stringify(value))}catch{error.value='浏览器无法暂存修改，请使用保存镜头修改按钮。'}}},{deep:true})
const base='/api/video-studio'
// Only re-read recommendations when the saved storyboard has changed, not on
// every status poll or draft keystroke. Stale responses never cross projects.
watch(()=>!dirty.value&&view.value==='storyboard'&&project.value?.shots?.length
 ? JSON.stringify([project.value.id,project.value.revision]) : '',async(key,old,onCleanup)=>{
 let active=true;onCleanup(()=>{active=false})
 if(!key){vibeRecommendations.value={};return}
 const [id]=JSON.parse(key)
 if(!old||JSON.parse(old)[0]!==id)vibeRecommendations.value={}
 try{
  const data=await call('/'+id+'/vibe-recommendations')
  if(active)vibeRecommendations.value=Object.fromEntries((data.items||[]).map(row=>[row.shot_id,row]))
 }catch{if(active)vibeRecommendations.value={}} // older backends still support the normal workflow
},{immediate:true})
async function call(path,method='GET',body){
 return requestJSON(base+path,{method,...(body?{headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{})})
}
async function run(fn){busy.value=true;error.value='';try{await fn()}catch(e){error.value=e.message;if(String(e.message||'').includes('还没有选择出图渠道'))openProjectSettings('image')}finally{busy.value=false;if(project.value?.creation_parameters?.dynamic_auto_advance)setTimeout(advanceAutoPilot,0)}}
async function list(){items.value=(await call('')).items}
async function open(id){await run(async()=>{if(dirty.value)await save();const fresh=await call('/'+id);let cached;try{cached=JSON.parse(sessionStorage.getItem(draftKey(id))||'null')}catch{}dirty.value=false;resetProjectImageState();motionDrafts.value={};project.value=fresh;selected.value=0;view.value=defaultProjectView(fresh);if(cached&&cached.revision===fresh.revision){if(['draft','storyboard_review'].includes(fresh.status)){project.value=cached;dirty.value=true;error.value='已恢复本页暂存的镜头修改，请确认后保存。'}else if(fresh.status==='image_review'){for(const shot of fresh.shots){const draft=cached.shots?.find(row=>row.id===shot.id);if(draft&&(draft.action!==shot.action||draft.video_prompt!==shot.video_prompt)){shot.action=draft.action||'';shot.video_prompt=draft.video_prompt||'';rememberMotionDraft(shot)}}if(dirty.value)error.value='已恢复暂存的动态表达与视频提示词，请确认后保存。'}}})}
async function create(){await run(async()=>{if(dirty.value)await save();project.value=await call('','POST',input.value);selected.value=0;view.value='storyboard';dirty.value=false;await list()})}
const projectLanguageCloud=computed(()=>{
 const params=project.value?.creation_parameters||{}
 return params.language_route==='cloud'||(params.language_route!=='personal'&&Boolean(params.use_cloud_image_pool))
})
async function saveImageRoute(selection){
 if(dirty.value)await save()
 try{
  const updated=await call('/'+project.value.id+'/image-route','POST',{revision:project.value.revision,...selection})
  acceptImageUpdate(updated)
  redrawResolution.value=''
  emit('image-route-applied',updated.id)
 }catch(e){if(e.status===401)requestCloudLogin();throw e}
}
const autoAppliedRoute=ref('')
watch(()=>project.value?.id,()=>{autoAppliedRoute.value=''})
async function applyDefaultImageRoute(){
 // A project that never chose an image route uses the user's saved default (接口与服务), if any.
 const status=await call('/'+project.value.id+'/image-route-status')
 if(status.retired)throw new Error('ICAN 已停用，请先在项目设置中选择新图片渠道。')
 if(status.chosen)return
 const preference=await api.imageRouteDefault().catch(()=>null)
 const chosen=preference?.mode==='default'&&preference.selection
 if(!chosen)return
 const selection={...chosen}
 if(selection.channel==='ican')throw new Error('原默认渠道 ICAN 已停用，请重新选择图片渠道。')
 if(selection.channel==='apizn')Object.assign(selection,{size:APIZN_SIZES[project.value.settings?.ratio||'16:9'],image_resolution:'1k'})
 await saveImageRoute({...selection,from_default:true})
 autoAppliedRoute.value=imageRouteLabel(imageRouteSelection(project.value.creation_parameters||{}),project.value.creation_parameters?.image_profile_snapshot)
}
async function ensureImageRoute(){
 // Wait for the project picker to mount after navigation before any paid action.
 await nextTick()
 if(!imageRouteEditor.value)throw new Error('出图配置尚未载入，请稍后重试')
 await imageRouteEditor.value.ensureSaved()
 await applyDefaultImageRoute()
}
async function changeLanguageRoute(event){
 const route=event.target.value
 await run(async()=>{
  if(dirty.value)await save()
  try{project.value=await call('/'+project.value.id+'/language-route','POST',{revision:project.value.revision,route})}
  catch(e){if(e.status===401)requestCloudLogin();throw e}
 })
 event.target.value=project.value?.creation_parameters?.language_route||'project'
}
async function plan(automated=false){
 const message=planningCanResume.value?'将复用已保存的规划，仅继续未完成的步骤；仍需调用语言 API，是否继续？':(dirty.value?'将先保存当前镜头修改，再重新规划。':'')+(project.value.manual_groups?.length?'将保留已确认的手动字幕分组，重新设计各镜头，会消耗 LLM 额度。是否继续？':'使用当前语言 API 规划分镜，会消耗 LLM 额度。已有镜头将在成功后被替换，是否继续？')
 if(!automated&&!confirm(message))return
 await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/plan','POST');dirty.value=false})
}
async function save(){if(shotEditingStage.value){await saveMotionDrafts();return}project.value=await call('/'+project.value.id,'PUT',{revision:project.value.revision,shots:project.value.shots});dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id))}
async function replanWithCurrentModel(){
 const mode=replanMode.value,regroup=replanRegroup.value
 const grouping=regroup?'按全文语义重新划分全部镜头，镜头编号、数量和动静类型可能变化；':'保留当前分镜边界与动静类型；'
 if(!confirm(`使用当前语言服务，以「${dynamicTextModeLabel(mode)}」重新规划？\n保留配音、字幕文字与时间轴。${grouping}重新设计画面与提示词，消耗语言模型额度。\n成功后需确认新方案，再生成图片和视频，不自动调用素材生成。失败则保留原方案。`))return
 await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/plan?fresh=true&revision='+project.value.revision+'&regroup='+regroup+'&expression_mode='+encodeURIComponent(mode),'POST');dirty.value=false;view.value='storyboard'})
}
function previewSides(left,right){
 const side=rows=>({rows,text:rows.map(row=>row.text).join('\n'),start:Number(rows[0]?.start||0),end:Number(rows.at(-1)?.end||0)})
 const a=side(left),b=side(right)
 return {left:a,right:b,boundary:a.end,combinedDuration:Number((b.end-a.start).toFixed(3))}
}
function openBoundaryEditor(mode){stopBoundaryPreview();mode=mode||(selected.value<project.value.shots.length-1?'boundary':'split');boundaryEditor.value={open:true,mode};if(mode==='boundary')boundary.value=selectedShot.value.slide_ids.length;else if(mode==='split')boundary.value=Math.min(Math.max(1,Number(boundary.value)||1),Math.max(1,(selectedShot.value?.slide_ids?.length||1)-1))}
async function repairDesigns(){if(!confirm('保留当前字幕分组，仅更新受影响镜头的设计，会调用语言 API。继续？'))return;closeBoundaryEditor();await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/plan?repair_only=true','POST')})}
async function confirmDesign(){if(!confirm('确认本镜的核心图、动态表达与视频提示词已检查完毕并沿用？此操作不生成、不扣费。'))return;await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/design/confirm','POST',{revision:project.value.revision,shot_id:selectedShot.value.id})})}
async function confirmVibeDesign(){
 if(!selectedShot.value?.design_needs_review)return true
 const shotId=selectedShot.value.id
 await confirmDesign()
 return selectedShot.value?.id===shotId&&!selectedShot.value.design_needs_review
}
async function undoStructure(){if(!confirm('撤回最近一次结构调整，恢复调整前的镜头与提示词；当前未保存修改会被放弃。继续？'))return;await run(async()=>{project.value=await call('/'+project.value.id+'/structure/undo','POST',{revision:project.value.revision});dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id));selected.value=Math.min(selected.value,project.value.shots.length-1);closeBoundaryEditor()})}
function closeBoundaryEditor(){stopBoundaryPreview();boundaryEditor.value.open=false}
function stopBoundaryPreview(){
 if(boundaryStopTimer){clearTimeout(boundaryStopTimer);boundaryStopTimer=null}
 const audio=boundaryAudio.value;if(audio){audio.pause();audio.ontimeupdate=null}
}
function stopMotionPreviewAudio(){clearTimeout(motionPreviewStopTimer);motionPreviewStopTimer=null;const audio=motionAudio.value;if(audio)audio.pause()}
async function syncMotionPreview(event,phase){
 const deck=sourceAudio.value
 if(deck&&!deck.paused&&event.currentTarget===liveDriven){
  if(phase==='pause'&&!event.currentTarget.ended){const range=liveRange.value,video=event.currentTarget;const target=range?Math.max(0,deck.currentTime-range.start)*previewRate(Number(video.duration),range.duration):0;if(target<(Number(video.duration)||Infinity)-.1)deck.pause()}
  return
 }
 const video=event.currentTarget,audio=motionAudio.value,shot=selectedShot.value
 if(!shot)return
 clearTimeout(motionPreviewStopTimer);motionPreviewStopTimer=null
 const range=selectedPlaybackRange.value
 const targetDuration=Number(range?.duration||shot.duration),sourceDuration=Number(video.duration)
 const rate=previewRate(sourceDuration,targetDuration)
 previewAdaptRate.value=rate
 if(Math.abs(video.playbackRate-rate)>.001)video.playbackRate=rate
 let offset=Math.max(0,Number(video.currentTime)||0)/rate
 // A trimmed source still has unplayed frames; replay starts at the new span.
 if(phase==='play'&&offset>=targetDuration-.025){video.currentTime=0;offset=0}
 if(offset>=targetDuration-.025){if(audio)audio.pause();if(!video.paused)video.pause();return}
 if(!video.paused&&phase!=='ended')motionPreviewStopTimer=setTimeout(()=>{video.pause();audio?.pause()},Math.max(1,(targetDuration-offset)*1000))
 if(!audio||!previewNarration.value){if(audio)audio.pause();return}
 if(phase==='pause'||phase==='ended'){audio.pause();return}
 const target=Number(range?.start??shot.start)+offset
 if(phase==='seeking'||Math.abs(audio.currentTime-target)>.22)audio.currentTime=target
 audio.playbackRate=1
 if(phase==='play'&&audio.paused){try{await audio.play()}catch{error.value='镜头可以播放，但浏览器阻止了配音同步。请再次点击播放，或检查浏览器声音权限。'}}
}
async function playBoundaryRange(start,end){
 const audio=boundaryAudio.value;if(!audio||!project.value?.audio){error.value='当前任务没有可试听的配音。';return}
 if(!Number.isFinite(Number(start))||!Number.isFinite(Number(end))||Number(end)<=Number(start)){error.value='当前字幕试听范围无效，请重新选择切口。';return}
 error.value='';stopBoundaryPreview();sourceAudio.value?.pause();stopMotionPreviewAudio();audio.currentTime=Math.max(0,Number(start));const finish=()=>{if(audio.currentTime>=Number(end)-.03)stopBoundaryPreview()};audio.ontimeupdate=finish
 try{await audio.play();if(audio.ontimeupdate===finish)boundaryStopTimer=setTimeout(stopBoundaryPreview,Math.max(500,(Number(end)-Number(start)+.3)*1000))}catch{stopBoundaryPreview();error.value='配音暂时无法播放，请检查音频文件或浏览器播放权限。'}
}
function playBoundaryPart(part){const preview=boundaryPreview.value;if(!preview)return;const side=preview[part];playBoundaryRange(side.start,side.end)}
function playBoundaryEdge(part){const preview=boundaryPreview.value;if(!preview)return;const point=preview.boundary;if(part==='left')playBoundaryRange(Math.max(preview.left.start,point-5),point);else if(part==='right')playBoundaryRange(point,Math.min(preview.right.end,point+5));else playBoundaryRange(Math.max(preview.left.start,point-3),Math.min(preview.right.end,point+3))}
async function applyBoundaryEdit(){const mode=boundaryEditor.value.mode;if(mode==='merge'&&!confirm('合并后，后一镜头的字幕和时长会并入当前镜头。是否继续？'))return;if(await structure(mode))closeBoundaryEditor()}
async function structure(action){if(action==='delete'&&!confirm('删除此画面并将字幕并入上一镜（第一镜并入下一镜）。配音保留，受影响视频需重生成；超过15秒将暂转静态。继续？'))return false;structureFeedback.value='正在提交分镜调整…';const oldCount=project.value.shots.length;let completed=false;await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/structure','POST',{revision:project.value.revision,action,index:selected.value,boundary:Number(boundary.value)});selected.value=Math.min(action==='delete'?Math.max(0,selected.value-1):selected.value,project.value.shots.length-1);view.value='storyboard';completed=true});structureFeedback.value=completed?`分镜调整已保存：${oldCount} 镜 → ${project.value.shots.length} 镜。配音与字幕保留。`:(error.value||'操作未完成');return completed}
async function review(){await run(async()=>{if(dirty.value)await save();await ensureImageRoute();project.value=await call('/'+project.value.id+'/review','POST',{revision:project.value.revision});project.value=await call('/'+project.value.id+'/images/generate','POST',{revision:project.value.revision})})}
async function generateImages(){await run(async()=>{if(dirty.value)await save();await ensureImageRoute();project.value=await call('/'+project.value.id+'/images/generate','POST',{revision:project.value.revision})})}
async function stopImages(){await run(async()=>{project.value=await call('/'+project.value.id+'/images/stop','POST')})}
async function confirmImages(regenerateShotId=''){
 const unchecked=project.value.shots.map((shot,index)=>shot.design_needs_review?String(index+1).padStart(2,'0'):null).filter(Boolean)
 if(unchecked.length&&!confirm('第 '+unchecked.join('、')+' 镜的字幕范围曾调整。\n\n如果你已检查现有核心图、动态表达与视频提示词，确认后将统一沿用这些设计，返回动态镜头页。\n不会重新规划、生成或扣费。若尚未检查，请取消并继续编辑。\n\n确认沿用并返回？'))return
 await run(async()=>{if(dirty.value)await save();project.value=await call('/'+project.value.id+'/images/confirm','POST',{revision:project.value.revision,confirm_adjusted_designs:Boolean(unchecked.length),...(regenerateShotId?{regenerate_shot_id:regenerateShotId}:{})});view.value='motions';videoLogsOpen.value=true})
}
async function finishShotReedit(shot){
 let reroll=''
 if(shot.kind==='video'&&shot.video_status==='completed'){
  const message='检测到本镜的核心分镜图、动态表达和视频生成提示词均未发生会使原片失效的变化。\n\n是否仍将当前动态片段标记为待重新生成？\n\n确认后只会返回动态镜头页；仍需再次点击生成并确认费用，当前操作不会调用视频 API。'
  if(!confirm(message))return
  reroll=shot.id
 }
 await confirmImages(reroll)
}
const imageUrl=shot=>base+'/'+project.value.id+'/images/'+encodeURIComponent(shot.id)+'?v='+project.value.revision
const redrawReferences=computed(()=>project.value?.redraw_references||[])
const projectRedrawReferences=computed(()=>(project.value?.references||[]).map((asset,index)=>({
 ...asset,origin:'project',displayName:asset.description||asset.label||asset.name||`任务参考图 ${index+1}`
})))
const uploadedRedrawReferences=computed(()=>redrawReferences.value.map((asset,index)=>({
 ...asset,origin:'uploaded',displayName:asset.name||`新增参考图 ${index+1}`
})))
const sceneRedrawReferences=computed(()=>(project.value?.scene_assets||[]).filter(asset=>asset.image_status==='completed').map(asset=>({...asset,origin:'scene',displayName:asset.name||'场景图'})))
const hiddenRedrawIds=ref([])
const showHiddenRedraw=ref(false)
function hideRedrawReference(asset){hiddenRedrawIds.value=[...hiddenRedrawIds.value,asset.id];redrawReferenceIds.value=redrawReferenceIds.value.filter(id=>id!==asset.id)}
const redrawReferenceGallery=computed(()=>[...projectRedrawReferences.value,...sceneRedrawReferences.value,...uploadedRedrawReferences.value].filter(asset=>showHiddenRedraw.value||!hiddenRedrawIds.value.includes(asset.id)))
const redrawReferenceUrl=asset=>base+'/'+project.value.id+'/redraw-references/'+encodeURIComponent(asset.id)+'?v='+project.value.revision
const imageEditRunning=computed(()=>sceneReferencesBusy.value||allImageAssets.value.some(asset=>asset.image_task?.status==='running'))
const imageAssetRunning=asset=>shotRenderLocked(asset)||asset?.image_task?.status==='running'||motionQueueState(asset)==='running'
function sceneReferenceIds(asset){return asset.redraw_selection?.reference_ids??asset.reference_ids??[]}
function toggleSceneMaterial(asset,id){
 const ids=sceneReferenceIds(asset)
 if(!ids.includes(id)&&ids.length>=3){error.value='场景图最多使用 3 张参考素材。';return}
 asset.redraw_selection={...(asset.redraw_selection||{}),reference_ids:ids.includes(id)?ids.filter(value=>value!==id):[...ids,id]}
}
function hydrateRedrawSelection(shot){
 if(!shot)return
 const saved=shot.redraw_selection
 const defaults=Array.isArray(saved?.reference_ids)?saved.reference_ids:(shot.reference_ids||shot.reference_image_ids||[])
 redrawReferenceIds.value=defaults.map(String)
 useCurrentReference.value=Boolean(saved?.use_current_image)
 useSceneReference.value=saved?.use_scene_reference!==false
 if(redrawReferenceIds.value.length+Number(useCurrentReference.value)>8)error.value='本镜规划参考图超出重绘上限，请查看全部已选素材并手动取消；未自动截断。'
}
function redrawReferenceNumber(id){return redrawReferenceIds.value.indexOf(id)+(useCurrentReference.value?2:1)}
function toggleRedrawReference(id){const values=redrawReferenceIds.value;if(values.includes(id))redrawReferenceIds.value=values.filter(value=>value!==id);else if(values.length<8-(useCurrentReference.value?1:0))redrawReferenceIds.value=[...values,id];else error.value='每次重绘最多选择 8 张参考图（包含当前画面），可继续上传到素材库。'}
function toggleCurrentReference(){if(!useCurrentReference.value&&redrawReferenceIds.value.length>=8){error.value='请先取消一张参考图，再选择当前核心图。';return}useCurrentReference.value=!useCurrentReference.value}
async function uploadRedrawReferences(event){const files=[...(event.target.files||[])];event.target.value='';for(const file of files){await run(async()=>{const data=new FormData();data.append('file',file);acceptImageUpdate(await requestJSON(base+'/'+project.value.id+'/redraw-references',{method:'POST',body:data}));const latest=project.value.redraw_references?.at(-1);if(latest&&redrawReferenceIds.value.length<8-(useCurrentReference.value?1:0))redrawReferenceIds.value=[...redrawReferenceIds.value,latest.id]})}}
async function deleteRedrawReference(asset){
 if(asset.origin!=='uploaded'||!confirm(`删除新增参考图“${asset.displayName}”？图片会从本项目素材库移除。`))return
 await run(async()=>{acceptImageUpdate(await requestJSON(base+'/'+project.value.id+'/redraw-references/'+encodeURIComponent(asset.id)+'?revision='+encodeURIComponent(project.value.revision),{method:'DELETE'}));redrawReferenceIds.value=redrawReferenceIds.value.filter(id=>id!==asset.id)})
}
async function clearUploadedRedrawReferences(){
 if(!uploadedRedrawReferences.value.length||!confirm(`清空本项目后加的 ${uploadedRedrawReferences.value.length} 张参考图？创建任务时上传的原始素材不会删除。`))return
 await run(async()=>{acceptImageUpdate(await requestJSON(base+'/'+project.value.id+'/redraw-references?revision='+encodeURIComponent(project.value.revision),{method:'DELETE'}));const originals=new Set(projectRedrawReferences.value.map(asset=>asset.id));redrawReferenceIds.value=redrawReferenceIds.value.filter(id=>originals.has(id))})
}
async function redrawShot(shot){if(!shot.image_prompt?.trim()){error.value='请先填写图片提示词。';return}await run(async()=>{rememberImagePrompt(shot);await ensureImageRoute();const sceneAsset=isSceneAsset(shot),submittedPrompt=shot.image_prompt;const updated=await call('/'+project.value.id+'/images/'+encodeURIComponent(shot.id)+'/redraw','POST',{revision:project.value.revision,prompt:submittedPrompt,reference_ids:redrawReferenceIds.value,use_current_image:useCurrentReference.value,use_scene_reference:sceneAsset?false:useSceneReference.value,image_resolution:redrawApizn.value?null:redrawResolution.value||null,size:redrawApizn.value?APIZN_SIZES[redrawRatio.value]:null});submittedImagePrompts.value[shot.id]=submittedPrompt;acceptImageUpdate(updated);dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id))})}
async function replaceShotImage(event,shot){const file=event.target.files?.[0];event.target.value='';if(!file)return;await run(async()=>{const data=new FormData();data.append('revision',String(project.value.revision));data.append('prompt',shot.image_prompt||'');data.append('file',file);acceptImageUpdate(await requestJSON(base+'/'+project.value.id+'/images/'+encodeURIComponent(shot.id)+'/upload',{method:'POST',body:data}),[shot.id]);dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id))})}
async function undoShot(shot){await run(async()=>{acceptImageUpdate(await call('/'+project.value.id+'/images/'+encodeURIComponent(shot.id)+'/undo','POST',{revision:project.value.revision}),[shot.id]);dirty.value=false})}
async function resetShotPrompt(shot){await run(async()=>{acceptImageUpdate(await call('/'+project.value.id+'/images/'+encodeURIComponent(shot.id)+'/reset-prompt','POST',{revision:project.value.revision}),[shot.id]);dirty.value=false})}
async function refreshShotPrompts(shot,basis){
 const label=basis==='full'?'根据本镜字幕和项目设定，重新设计动态表达、核心图提示词和视频提示词，覆盖本镜已有文字编辑；保留字幕与时长，不自动重绘图片或生成视频':basis==='action'?'根据当前动态表达，只更新本镜的核心图提示词和视频提示词':'根据当前核心图，只更新本镜的视频提示词'
 if(!confirm(label+'，会调用语言 API，其他镜头不变。是否继续？'))return
 await run(async()=>{if(dirty.value)await save();const updated=await call('/'+project.value.id+'/shots/'+encodeURIComponent(shot.id)+'/refresh-prompts','POST',{revision:project.value.revision,basis,action:shot.action||'',image_prompt:shot.image_prompt||''});delete imagePromptDrafts.value[shot.id];delete submittedImagePrompts.value[shot.id];project.value=updated;dirty.value=false;sessionStorage.removeItem(draftKey(project.value.id))})
}
async function generateSceneReferences(){await run(async()=>{await ensureImageRoute();acceptImageUpdate(await call('/'+project.value.id+'/scene-references/generate','POST',{revision:project.value.revision}))})}
async function stopPlanning(){await run(async()=>{project.value=await call('/'+project.value.id+'/stop','POST')})}
async function loadSrt(event){const file=event.target.files[0];if(file)input.value.srt=await file.text()}
function exportPlan(){const blob=new Blob([JSON.stringify(project.value,null,2)],{type:'application/json'});const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=project.value.settings.name+'-分镜草案.json';a.click();URL.revokeObjectURL(url)}
const reviewRequest=computed(()=>{
 const record=project.value||{}, settings=record.settings||{}, saved=record.creation_parameters||{}
 return {...saved,dynamic_video:true,step_mode:true,
  dynamic_text_mode:normalizeDynamicTextMode(saved.dynamic_text_mode??settings.dynamic_text_mode),
  scene_references_enabled:sceneReferencesEnabled.value,
  project_name:settings.name||saved.project_name||'动态视频任务',
  visual_style_prompt:settings.style||saved.visual_style_prompt||'',
  global_character_prompt:settings.characters||saved.global_character_prompt||'',
  story_environment_prompt:settings.world||saved.story_environment_prompt||'',
  video_orientation:settings.ratio==='9:16'?'portrait':(saved.video_orientation||'landscape')}
})
const originalScript=computed(()=>String(reviewRequest.value.script||'').trim())
const finalTranscript=computed(()=>project.value?.scenes?.map(row=>row.text).filter(Boolean).join('\n')||'')
function openClassicEditor(){
 const form=JSON.parse(JSON.stringify(reviewRequest.value))
 emit('edit-config',{id:'rerun-'+crypto.randomUUID(),name:form.project_name,kind:'dynamic',form,
  subtitle:{project_name:form.project_name,source_audio_id:form.source_audio_id||'',reference_text:form.script||'',use_correction:true},
  engine:form.tts_engine==='indextts2'?'indextts25':form.tts_engine||'indextts25',rerun:true,
  source_project_id:project.value.id,source_project_revision:project.value.revision,
  rerun_base:JSON.parse(JSON.stringify(form)),rerun_stages:JSON.parse(JSON.stringify(stageSteps.value)),source_view:view.value})
}
function openStage(stage){if(stage.key==='script'){openClassicEditor();return}view.value=stage.key}
const stageSteps=computed(()=>[
 {key:'script',label:'文案',state:'done'},
 {key:'audio',label:'配音与字幕',state:'done'},
 {key:'storyboard',label:'分镜与动态制作',state:project.value?.status==='completed'?'done':'current'},
 {key:'export',label:'导出',state:project.value?.status==='completed'?'done':(allVideosReady.value||['exporting','export_failed'].includes(project.value?.status))?'current':'upcoming'},
 {key:'parameters',label:'参数回顾',state:'review'},
])
const shotEditingStage=computed(()=>['image_review',...videoStages].includes(project.value?.status)&&project.value?.status!=='exporting')
// An unconfirmed task is locked, but its own "query the original task" exit must stay reachable.
const shotAwaitingCheck=shot=>Boolean(videoRecovery(shot)&&!shot.video_queued&&!shot.video_waiting&&shot.video_status!=='running'&&shot.video_status!=='completed')
const shotRenderLocked=shot=>Boolean(shot?.video_queued||shot?.video_waiting||shot?.video_status==='running'||(shot?.video_request&&['unknown','stopped'].includes(shot?.video_status)&&!shot?.video_terminal&&!shot?.video_not_submitted)||(shot?.asset_kind==='scene_reference'&&videoRunning.value))
const storyboardLocked=computed(()=>['generation_ready','image_generating','image_stopping','image_review',...videoStages,'completed'].includes(project.value?.status))
const canEditStructure=computed(()=>project.value&&!busy.value&&!imageEditRunning.value&&!shotRenderLocked(selectedShot.value)&&!['planning','stopping','image_generating','image_stopping','video_stopping','exporting'].includes(project.value.status))
const structureFeedback=ref('')
function duplicateFromSnapshot(){
 const form=JSON.parse(JSON.stringify(reviewRequest.value))
 form.project_name=String(form.project_name||'动态视频任务').slice(0,65)+' · 副本'
 form.dynamic_video=true;form.step_mode=true
 const subtitle={project_name:form.project_name,source_audio_id:form.source_audio_id||'',reference_text:form.script||'',use_correction:true}
 emit('duplicate-config',{id:'draft-'+crypto.randomUUID(),form,subtitle,engine:form.tts_engine==='indextts2'?'indextts25':form.tts_engine||'indextts25'})
}
function resetFromSnapshot(){
 if(!confirm('重置后会保留当前任务参数，创建一份同名、尚未运行的新草稿。原项目及其成片不会删除。是否继续？'))return
 const form=JSON.parse(JSON.stringify(reviewRequest.value))
 form.project_name=String(form.project_name||'动态视频任务').slice(0,65)
 form.dynamic_video=true;form.step_mode=true
 const subtitle={project_name:form.project_name,source_audio_id:form.source_audio_id||'',reference_text:form.script||'',use_correction:true}
 emit('duplicate-config',{id:'draft-'+crypto.randomUUID(),form,subtitle,engine:form.tts_engine==='indextts2'?'indextts25':form.tts_engine||'indextts25',reset:true})
}
const autoAdvanceBusy=ref(false)
let autoAdvanceKey=''
const autoAdvanceEnabled=computed(()=>project.value?.creation_parameters?.dynamic_auto_advance===true)
async function advanceAutoPilot(){
 if(project.value?.cloud_login_required)return
 const record=project.value
 if(!record||!autoAdvanceEnabled.value||busy.value||autoAdvanceBusy.value||record.error)return
 const status=String(record.status||'')
 if(['planning','stopping','image_generating','image_stopping','video_generating','video_stopping','exporting','completed'].includes(status))return
 if(reservedVibeShots.value.length&&['image_review','video_generation_ready','video_review'].includes(status))return
 if(status==='image_review'){
  if(record.shots.some(shot=>shot.image_status==='failed')){error.value='一键制作已暂停：存在生成失败的核心分镜图，请重试或替换后继续。';view.value='storyboard';return}
  if(record.shots.some(shot=>shot.image_status!=='completed')||sceneReferencesBlockConfirm.value||imageEditRunning.value)return
 }
 if(status==='video_generation_ready'&&modelShots.value.some(shot=>shot.video_status!=='completed'&&!shotConfigured(shot))){error.value='一键制作已暂停：请检查各镜头的工作流或视频 API 配置。';view.value='motions';return}
 if(status==='video_review'&&dynamicShots.value.some(shot=>shot.video_status!=='completed')){error.value='一键制作已暂停：部分动态镜头尚未完成，请在动态镜头页检查后继续。';view.value='motions';return}
 const key=`${record.id}:${record.revision}:${status}`
 if(autoAdvanceKey===key)return
 autoAdvanceKey=key;autoAdvanceBusy.value=true
 try{
  if(status==='draft'&&!record.shots.length){view.value='storyboard';await plan(true)}
  else if(status==='storyboard_review'&&record.shots.length){view.value='storyboard';await review()}
  else if(status==='generation_ready'){view.value='storyboard';await generateImages()}
  else if(status==='image_review'){view.value='storyboard';await confirmImages()}
  else if(status==='video_generation_ready'){if(allVideosReady.value){view.value='export';await exportVideo(true)}else{view.value='motions';await generateVideos(pendingVideos.value,false,true)}}
  else if(status==='video_review'&&allVideosReady.value){view.value='export';await exportVideo(true)}
 }finally{autoAdvanceBusy.value=false}
}
watch(()=>[project.value?.status,project.value?.revision,videoConfigured.value,comfyProfiles.value.length],()=>setTimeout(advanceAutoPilot,0))
onMounted(()=>{
 run(async()=>{
  const id=sessionStorage.getItem('ocv-video-open')
  if(id){
   project.value=await call('/'+id)
   const requestedView=sessionStorage.getItem('ocv-video-view')
   view.value=requestedView&&stageSteps.value.some(stage=>stage.key===requestedView)?requestedView:defaultProjectView(project.value)
   sessionStorage.removeItem('ocv-video-view')
   sessionStorage.removeItem('ocv-video-open')
   const autoPlan=sessionStorage.getItem('ocv-video-autoplan')===id
   if(autoPlan)sessionStorage.removeItem('ocv-video-autoplan')
   // Consume the navigation intent before submission. Reopening or refreshing
   // a project must never trigger another paid planning request.
   if(autoPlan&&project.value.status==='draft'&&!project.value.shots.length){
    project.value=await call('/'+id+'/plan','POST')
   }
  }
  await list()
  if(!project.value)sources.value=(await call('/sources')).items
 })
 loadVideoModel().then(()=>advanceAutoPilot())
 loadComfyProfiles()
 timer=setInterval(pollProjectProgress,2500)
})
watch([selected,view,productionPanel],()=>{stopMotionPreviewAudio();workspaceElement.value?.querySelectorAll('.motion-detail video').forEach(video=>video.pause())})
watch(previewNarration,enabled=>{if(!enabled)stopMotionPreviewAudio()})
onUnmounted(()=>{clearInterval(timer);resetProgressPoll();stopBoundaryPreview();stopMotionPreviewAudio()})
// ---- 分镜与动态制作：顶部配音条 + 制作进度、成片采用、项目设置弹窗（仅界面组织，调用原有函数） ----
const deckElement=ref(null),deckTrack=ref(null),deckPlaying=ref(false),deckNow=ref(0),deckDuration=ref(0),deckScrub=ref(false)
let deckPlayingIndex=null
const deckLength=computed(()=>deckDuration.value||Number(project.value?.shots?.at(-1)?.end||0))
// 时间线按导出用的画面区间（visualPlaybackRange）精确定位，游标与镜头块严格对齐。
function deckSpanStyle(index){const range=visualPlaybackRange(project.value.shots,index,project.value.final_narration?.duration),total=deckLength.value||1;return {left:'calc('+(range.start/total*100)+'% + 1.5px)',width:'max(3px, calc('+(Math.min(range.end,total)-range.start)/total*100+'% - 3px))'}}
const deckClock=value=>{const t=Math.max(0,Number(value)||0),m=Math.floor(t/60);return m+':'+(t-m*60).toFixed(1).padStart(4,'0')}
function deckShotAt(time){
 const shots=project.value?.shots||[]
 for(let i=0;i<shots.length;i++){const range=visualPlaybackRange(shots,i,project.value?.final_narration?.duration);if(time>=range.start&&time<range.end)return i}
 return shots.length&&time>=Number(shots.at(-1).start)?shots.length-1:-1
}
function deckFollow(event){
 const audio=event.currentTarget
 deckNow.value=audio.currentTime
 const seek=event.type==='seeking'||event.type==='seeked'
 const index=deckShotAt(audio.currentTime)
 const following=seek||!(audio.paused||audio.ended)
 if(index>=0&&following){
  const changed=index!==liveIndex.value
  liveIndex.value=index
  if(changed||seek||event.type==='play'){const panel=panelForShot(project.value.shots[index]);if(productionPanel.value!==panel)productionPanel.value=panel}
  if(changed&&!audio.paused)nextTick(beginLiveWait)
 }
 syncLivePreview(seek||event.type==='play')
 if(following&&!audio.paused)prefetchNextShot(audio.currentTime)
 if(!following)return
 if(index<0)return
 if(index!==deckPlayingIndex||seek||event.type==='play'){if(selected.value!==index){selected.value=index;boundary.value=1;closeBoundaryEditor()}}
 deckPlayingIndex=index
}
function toggleDeckAudio(){const audio=sourceAudio.value;if(!audio)return;if(liveWait){endLiveWait(false);return}if(audio.paused){stopMotionPreviewAudio();workspaceElement.value?.querySelectorAll('.motion-detail video, .vibe-detail video').forEach(video=>video.pause());audio.play().catch(()=>{})}else audio.pause()}
// ---- 联动播放：整段配音播放时，页面里的「分镜效果」跟着播放 ----
// 统一停在「动态视频」分页：动态片段和已采用的 Vibe 动效都在这里播放，静态镜头这里显示核心图，不再来回切换分页。
// 只有「动态视频」分页不可用时（尚无配音且未到视频阶段），才按成片采用方式退回原来的分页。
const liveIndex=ref(-1)
const shotHasClip=shot=>Boolean(shot&&shot.kind==='video'&&shot.video_status==='completed'&&shot.video)
const panelForShot=shot=>!shot?'design':(videoStageReady.value||project.value?.audio)?'video':isVibe(shot)||shot.vibe_reserved?'vibe':shot.kind==='video'?'video':'design'
const liveRange=computed(()=>project.value?.shots?.[liveIndex.value]?visualPlaybackRange(project.value.shots,liveIndex.value,project.value.final_narration?.duration):null)
function liveTarget(){
 if(selected.value!==liveIndex.value)return null
 if(productionPanel.value==='video')return workspaceElement.value?.querySelector('.motion-detail .motion-preview video')||null
 if(productionPanel.value==='vibe')return workspaceElement.value?.querySelector('.vibe-detail video')||null
 return null
}
function releaseLiveVideo(video){
 if(!video)return
 if(!video.paused)video.pause()
 if(video.dataset.deckMuted!==undefined){video.muted=video.dataset.deckMuted==='1';delete video.dataset.deckMuted}
}
let liveDriven=null
function syncLivePreview(force=false){
 const audio=sourceAudio.value,range=liveRange.value,video=liveTarget()
 if(liveDriven&&liveDriven!==video){releaseLiveVideo(liveDriven);liveDriven=null}
 if(!audio||!range||!video)return
 if(audio.paused){releaseLiveVideo(video);if(liveDriven===video)liveDriven=null;if(force&&Number.isFinite(video.duration))video.currentTime=Math.min(Math.max(0,audio.currentTime-range.start)*previewRate(Number(video.duration),range.duration),Math.max(0,video.duration-.04));return}
 // 整段配音负责声音：被驱动的视频临时静音，暂停后恢复原设置。
 if(video.dataset.deckMuted===undefined){video.dataset.deckMuted=video.muted?'1':'0';video.muted=true}
 liveDriven=video
 const rate=previewRate(Number(video.duration),range.duration)
 if(Math.abs(video.playbackRate-rate)>.001)video.playbackRate=rate
 const target=Math.max(0,audio.currentTime-range.start)*rate
 const end=Number.isFinite(video.duration)?video.duration-.04:Infinity
 if(target>=end){if(!video.paused)video.pause();return}
 if(force||Math.abs(video.currentTime-target)>.25)video.currentTime=target
 if(video.paused)video.play().catch(()=>{})
}
watch([selected,productionPanel],()=>nextTick(()=>syncLivePreview(true)))
// 切镜加载：电脑够快就 0 延时。先提前预读下一镜的片段；切镜后配音照常走，0.3 秒内画面就绪就直接对齐继续；
// 仍未就绪才让整段配音停一下，画面一可以播放（canplay）立即继续，最多等 1.5 秒。
const deckLoading=ref(false)
let liveWait=null,liveGrace=null
const LIVE_GRACE_MS=300,LIVE_MAX_WAIT_MS=1500
function liveNeedsWait(){if(productionPanel.value==='design'||selected.value!==liveIndex.value)return false;if(productionPanel.value==='video'&&!shotHasClip(project.value?.shots?.[liveIndex.value]))return false;const video=liveTarget();return !video||video.readyState<3}
function endLiveWait(resume){
 clearTimeout(liveGrace);liveGrace=null
 if(!liveWait)return
 clearInterval(liveWait.timer);liveWait.video?.removeEventListener('canplay',liveWait.check)
 liveWait=null;deckLoading.value=false
 if(resume){sourceAudio.value?.play().catch(()=>{})}
}
function beginLiveWait(){
 const audio=sourceAudio.value
 if(!audio||audio.paused||liveWait||liveGrace||!liveNeedsWait())return
 liveGrace=setTimeout(()=>{
  liveGrace=null
  if(!audio||audio.paused||!liveNeedsWait())return
  const wait={since:Date.now(),timer:0,video:null,check:null}
  wait.check=()=>{if(liveWait!==wait)return;const video=liveTarget();if(video&&video!==wait.video){wait.video?.removeEventListener('canplay',wait.check);wait.video=video;video.addEventListener('canplay',wait.check)}if(!liveNeedsWait()||Date.now()-wait.since>LIVE_MAX_WAIT_MS)endLiveWait(selected.value===liveIndex.value)}
  liveWait=wait;deckLoading.value=true;audio.pause()
  // Vibe 播放器要先加载预览信息才出现，所以仍保留低频检查。
  wait.timer=setInterval(wait.check,120);wait.check()
 },LIVE_GRACE_MS)
}
const livePrefetch=typeof document!=='undefined'?document.createElement('video'):null
if(livePrefetch){livePrefetch.preload='auto';livePrefetch.muted=true}
let livePrefetchImage=''
function prefetchNextShot(time){
 const shots=project.value?.shots||[],index=liveIndex.value,next=shots[index+1],range=liveRange.value
 if(!livePrefetch||!next||!range||range.end-time>3)return
 // 已采用的 Vibe 动效也是「动态视频」分页里的片段，一起预读；静态镜头预读核心图。
 if(!shotHasClip(next)){if(next.image&&typeof Image!=='undefined'){const src=imageUrl(next);if(livePrefetchImage!==src){livePrefetchImage=src;new Image().src=src}}return}
 const url=videoUrl(next)
 if(livePrefetch.dataset.url!==url){livePrefetch.dataset.url=url;livePrefetch.src=url;livePrefetch.load()}
}
onUnmounted(()=>{if(livePrefetch){livePrefetch.removeAttribute('src');livePrefetch.load()}})
onUnmounted(()=>endLiveWait(false))
watch(deckPlaying,playing=>{if(!playing){releaseLiveVideo(liveDriven);liveDriven=null}else nextTick(()=>syncLivePreview(true))})
function deckSeek(time){const audio=sourceAudio.value;if(audio)audio.currentTime=Math.max(0,Math.min(Number(time)||0,Math.max(0,deckLength.value-.05)))}
const deckPointer=event=>{const rect=deckTrack.value.getBoundingClientRect();return Math.max(0,Math.min(1,(event.clientX-rect.left)/rect.width))*deckLength.value}
function deckDown(event){if(event.button||!sourceAudio.value)return;deckScrub.value=true;deckTrack.value.setPointerCapture?.(event.pointerId);deckSeek(deckPointer(event))}
function deckMove(event){if(deckScrub.value)deckSeek(deckPointer(event))}
function deckKey(event){const step=event.shiftKey?10:2;if(event.key==='ArrowRight'){event.preventDefault();deckSeek(deckNow.value+step)}else if(event.key==='ArrowLeft'){event.preventDefault();deckSeek(deckNow.value-step)}else if(event.key===' '){event.preventDefault();toggleDeckAudio()}}
watch(narrationUrl,()=>{deckPlaying.value=false;deckNow.value=0;deckDuration.value=0;deckPlayingIndex=null})
function shotTone(shot){
 if(shot.vibe_reserved)return 'warn'
 if(isVibe(shot))return 'ok'
 if(shot.image_status==='failed'||['failed','unknown'].includes(shot.video_status))return 'bad'
 if(shot.video_status==='running'||shot.video_queued||shot.video_waiting||shot.image_status==='running')return 'run'
 if(shot.kind==='video')return shot.video_status==='completed'?'ok':'quiet'
 return shot.image_status==='completed'?'static':'quiet'
}
const imageStage=computed(()=>['image_generating','image_stopping','image_review'].includes(project.value?.status))
const deckRunning=computed(()=>videoRunning.value||['planning','stopping','image_generating','image_stopping','exporting'].includes(project.value?.status))
const completedImages=computed(()=>(project.value?.shots||[]).filter(shot=>shot.image_status==='completed').length)
const deckTitle=computed(()=>{
 if(progressUnavailable.value)return '任务进度暂时无法更新'
 const status=project.value?.status
 if(videoStageReady.value){
  if(videoRunning.value)return status==='video_stopping'?'正在安全停止…':'正在生成动态镜头…'
  if(allVideosReady.value)return dynamicShots.value.length?'全部动态片段已完成':'全部静态画面已就绪'
  return completedVideos.value===dynamicShots.value.length?'动态片段已准备完成':'先试一镜，再决定是否批量生成'
 }
 if(imageStage.value)return status==='image_review'?'核心分镜图等待确认':status==='image_stopping'?'正在安全停止':'正在生成核心分镜图'
 return storyboardStageLabel.value
})
const deckHint=computed(()=>{
 if(progressUnavailable.value)return progressNotice
 if(videoStageReady.value){
  if(videoRunning.value)return '按照“接口与服务”中的并发设置处理，实时进度见日志。停止不会撤销云端已提交或已计费的任务。'
  if(allVideosReady.value)return dynamicShots.value.length?'镜头素材已就绪，可以进入最终合成。':'本项目不需要生成动态片段，可直接用图片与配音合成。'
  return '只有点击生成并确认后才调用视频 API；已完成片段不会重复提交，失败镜头不会自动重新扣费。'
 }
 if(imageStage.value)return '图片确认后，只为动态镜头生成视频。'
 return '所有切分都遵循字幕边界'
})
// First dynamic shot that still blocks export and is not being worked on, so the bar can jump to it.
const firstUnfinishedVideo=computed(()=>{if(!videoStageReady.value)return -1;const shots=project.value?.shots||[];return shots.findIndex(s=>s.kind==='video'&&s.video_status!=='completed'&&s.video_status!=='running'&&!s.video_queued&&!s.video_waiting)})
function goToUnfinishedVideo(){const index=firstUnfinishedVideo.value;if(index<0)return;selected.value=index;productionPanel.value='video'}
const deckCounts=computed(()=>{
 if(progressUnavailable.value)return []
 const shots=project.value?.shots||[]
 if(videoStageReady.value&&dynamicShots.value.length){
  const running=dynamicShots.value.filter(s=>s.video_status==='running').length,queued=dynamicShots.value.filter(s=>s.video_queued||s.video_waiting).length,attention=dynamicShots.value.filter(s=>['failed','unknown','stopped'].includes(s.video_status)).length
  return [{label:'完成 '+completedVideos.value+'/'+dynamicShots.value.length,tone:'ok'},running&&{label:'生成中 '+running,tone:'run'},queued&&{label:'排队 '+queued,tone:'run'},attention&&{label:'需处理 '+attention,tone:'bad'},reservedVibeShots.value.length&&{label:'Vibe 待采用 '+reservedVibeShots.value.length,tone:'warn'}].filter(Boolean)
 }
 if(imageStage.value){const failed=shots.filter(s=>s.image_status==='failed').length;return [{label:'核心图 '+completedImages.value+'/'+shots.length,tone:'ok'},failed&&{label:'失败 '+failed,tone:'bad'}].filter(Boolean)}
 return shots.length?[{label:shots.length+' 镜 · '+dynamicShots.value.length+' 动态',tone:'quiet'}]:[]
})
const deckProgress=computed(()=>videoStageReady.value&&dynamicShots.value.length?Math.round(completedVideos.value/dynamicShots.value.length*100):imageStage.value&&project.value?.shots?.length?Math.round(completedImages.value/project.value.shots.length*100):null)
const adoptionValue=computed(()=>{const shot=selectedShot.value;return !shot?'':isVibe(shot)||shot.vibe_reserved?'vibe':shot.kind})
const adoptionOptions=computed(()=>[{value:'static',label:'静态画面'},{value:'video',label:'动态视频'},...(project.value?.audio?[{value:'vibe',label:'Vibe 动效'}]:[])])
const adoptionLocked=computed(()=>{const shot=selectedShot.value;return !shot||busy.value||dirty.value||!!vibeTasks.value[shot.id]||shotRenderLocked(shot)||imageAssetRunning(shot)||(storyboardLocked.value&&!shotEditingStage.value)})
function setAdoption(kind){if(adoptionLocked.value||kind===adoptionValue.value)return;changeAdoption({target:{value:kind}})}
let deckObserver=null
watch(deckElement,el=>{deckObserver?.disconnect();deckObserver=null;if(!el||typeof ResizeObserver==='undefined')return;const root=el.closest('.dv-root');const update=()=>root?.style.setProperty('--dv-top',Math.ceil(el.getBoundingClientRect().height)+16+'px');deckObserver=new ResizeObserver(update);deckObserver.observe(el);update()})
onUnmounted(()=>deckObserver?.disconnect())
const projectSettingsOpen=ref(''),projectSettingsBody=ref(null)
const videoChannelLabel=computed(()=>project.value?.creation_parameters?.video_generation_backend==='cloud_h3'?'集群 H3':localVideo.value?(project.value.creation_parameters?.comfyui_profile_id?.startsWith('ocv-h3-')?'本地 Tela':'外部 ComfyUI'):'视频 API')
const projectImageRouteSummary=computed(()=>imageRouteLabel(imageRouteSelection(project.value?.creation_parameters||{}),project.value?.creation_parameters?.image_profile_snapshot)||'未设置')
async function openProjectSettings(section){projectSettingsOpen.value=section;await nextTick();projectSettingsBody.value?.querySelector('[data-settings-section="'+section+'"]')?.scrollIntoView({block:'start'})}
watch(()=>[props.pendingImageRoute?.projectId,project.value?.id],([pending,id])=>{if(pending&&pending===id)openProjectSettings('image')},{immediate:true})
</script>
<template>
<section ref="workspaceElement" class="content video-workspace">
 <div v-if="project" class="workspace-project-heading"><div><p class="eyebrow">动态视频工作台</p><h1>{{project.settings.name}}</h1></div><div class="workspace-project-actions"><span v-if="dirty" class="workspace-draft" role="status">有未保存修改</span><StoryboardPreviewExport v-if="project.shots.length" :key="project.id" :project="project" :disabled="busy" :has-drafts="dirty" @update="acceptPreviewUpdate"/><button class="ghost-btn" @click="exportPlan">导出分镜草案</button><button class="ghost-btn" @click="emit('new-project')">＋ 新建项目</button></div></div>
 <nav v-if="project" class="video-stage-nav" aria-label="动态视频任务阶段">
  <button v-for="(stage,index) in stageSteps" :key="stage.key" type="button" :aria-current="view===stage.key?'step':undefined" :class="[stage.state,{active:view===stage.key}]" @click="openStage(stage)">
   <span v-if="stage.state==='done'">✓</span><span v-else-if="stage.state==='upcoming'">{{index+1}}</span><span v-else>•</span>
   <b>{{stage.label}}</b><small>{{stage.state==='done'?'已完成':stage.state==='current'?'当前阶段':stage.state==='upcoming'?'尚未开始':'只读查看'}}</small>
  </button>
 </nav>
 <div class="page-heading workspace-stage-heading"><div><h2>{{project?workspaceTitles[view]||'动态视频':'动态视频'}}</h2><p class="muted">{{project?workspaceHints[view]:'从文案开始制作动态视频，或继续已有任务。'}}</p></div><span v-if="project?.shots.length" class="readonly-badge">{{project.shots.length}} 镜 · {{project.settings.ratio||'16:9'}}</span></div>
 <div v-if="project&&autoAdvanceEnabled&&project.status!=='completed'" class="auto-pilot-status" role="status"><span class="auto-pilot-dot"></span><div><strong>{{autoAdvanceBusy?'一键制作正在进入下一阶段':'一键制作已开启'}}</strong><p>成功的确认步骤会自动继续；失败或需要人工处理时会停留在对应阶段。</p></div></div>
 <div v-if="error" class="studio-notice error"><p>{{error}}</p><button v-if="selectedShot&&/同编号.*视频.*资产/.test(error)" type="button" :disabled="busy||rerunQueued(selectedShot)" @click="regenerateVideo(selectedShot)">确认新建编号并重新生成当前镜头</button></div>
 <section v-if="project&&pendingAudioShots.length" class="single-shot-refresh" role="status">
  <div><strong>配音已更新 · {{pendingAudioShots.length}} 镜待检查</strong><p>时间轴已同步，原画面保留。请试看裁切或降速后的效果；不满意时只重新生成对应镜头。</p></div>
  <button @click="nextAudioReview">下一个待检查</button>
 </section>
 <p v-if="project?.audio_retained_shots?.length" class="notice">字幕合并后，{{project.audio_retained_shots.length}} 个原镜头已无独立字幕区间。当前画面已按新时间轴衔接，原素材与分镜仍保留在配音修改历史，请重点核对合并处。</p>
 <section v-if="selectedShot?.audio_timing_adjustment?.needs_review&&['storyboard','motions'].includes(view)" class="single-shot-refresh">
  <div><strong>第 {{String(selected+1).padStart(2,'0')}} 镜配音发生变化，请检查</strong><p>{{selectedShot.audio_timing_adjustment.previous_duration}} 秒 → {{selectedShot.duration}} 秒。检查动作与叙事是否完整，再决定沿用或重新生成。</p><p v-if="selectedShot.audio_timing_adjustment.text_changed">字幕文字也已修改，请同时核对画面含义。</p></div>
  <button :disabled="!videoStageReady" @click="view='motions'">试看本镜</button>
  <button :disabled="busy" @click="confirmAudioReview(selectedShot)">确认沿用</button>
 </section>
 <div v-if="progressUnavailable" class="studio-notice error" role="alert">{{progressNotice}}</div>
 <OperationStatus v-else-if="project&&(busy||(productionPanel!=='video'&&videoRunning)||['planning','stopping','image_generating','image_stopping','exporting'].includes(project.status))" title="项目运行状态" :pending="busy" :task="{status:'running',message:project.status==='exporting'?'正在合成成片':storyboardStageLabel}" :summary="videoRunning?videoBatchSummary:''"/>
 <section v-if="project&&view==='storyboard'&&overlongCloudShots.length" class="auto-split-notice">
  <div><strong>第 {{overlongCloudShots.map(item=>String(item.index+1).padStart(2,'0')).join('、')}} 镜需要拆分</strong><p>超过集群 14 秒请求上限。配音与字幕保留；选择镜头自动拆分并重新规划提示词。</p></div>
  <div class="auto-split-targets"><button v-for="item in overlongCloudShots" :key="item.shot.id" type="button" :title="item.detail" :disabled="busy||shotRenderLocked(item.shot)" @click="openAutoSplit(item.index)">第 {{String(item.index+1).padStart(2,'0')}} 镜 · {{item.seconds}} 秒</button></div>
 </section>
 <section v-if="reservedVibeShots.length&&['storyboard','motions','export'].includes(view)" class="auto-split-notice">
  <div><strong>{{reservedVibeShots.length}} 镜已预留给 Vibe</strong><p>核心图完成后可设计并预览。采用动效或取消预留后可正式导出；这些镜头不会提交给视频模型。</p></div>
  <div class="auto-split-targets"><button v-for="item in reservedVibeShots" :key="item.shot.id" type="button" @click="openVibeShot(item.index)">查看第 {{String(item.index+1).padStart(2,'0')}} 镜</button></div>
 </section>
 <template v-if="!project&&!busy">
 <div class="video-start">
  <section class="video-card"><h2>新建视频任务</h2><p class="muted">可借用已有作品的配音、字幕和时间戳。画面从头设计，不导入旧图、参考图、画风、人物或旧分镜。</p><label>配音与字幕来源<select v-model="sourceId" @change="chooseSource"><option value="">请选择已完成的项目</option><option v-for="source in sources" :key="source.id" :value="source.id">{{source.name}}</option></select></label><p v-if="!sources.length" class="muted">暂无可导入项目，需要项目已完成，且配音与最终字幕文件完整。</p><label>新项目名称<input v-model="importName" maxlength="100" placeholder="自动填写，可修改"></label><label>新视频比例<select v-model="newVisual.ratio"><option value="16:9">横屏 16:9</option><option value="9:16">竖屏 9:16</option></select></label>
   <DynamicTextModeSelector v-model="newVisual.dynamic_text_mode" />
   <label class="dynamic-scene-reference-toggle"><input type="checkbox" v-model="newVisual.scene_references_enabled">启用场景参考</label><p class="muted">所有表达方式均可使用；为重复场景额外生成参考图并计费，关闭后不生成。</p>
   <details open><summary>新任务画面设定（不继承来源项目）</summary><label>统一画风<textarea v-model="newVisual.style" rows="2"/></label><label>人物设定<textarea v-model="newVisual.characters" rows="2" placeholder="例如：主讲人是红色身体、戴红围巾的火柴人"/></label><label>世界与场景<textarea v-model="newVisual.world" rows="2"/></label></details><button class="primary-btn" :disabled="busy||!sourceId" @click="importProject">新建任务并导入配音字幕</button><p class="muted">独立保存，不影响原作品。直接从文案／音频开始的完整入口将在后续接入。</p></section>
  <section class="video-card"><h2>继续编辑</h2><p class="muted" v-if="!items.length">还没有视频分镜草案。</p><button class="video-record" v-for="item in items" :key="item.id" @click="open(item.id)"><strong>{{item.settings.name}}</strong><span>{{item.scenes.length}} 条字幕 · {{item.shots.length}} 个镜头</span></button></section>
 </div>
 <details class="video-srt-import"><summary>单独导入 SRT（测试入口，不包含配音）</summary>
 <div class="video-start">
  <section class="video-card"><h2>新建分镜草案</h2><label>项目名称<input v-model="input.name" maxlength="100"></label><label>视频比例<select v-model="input.ratio"><option value="16:9">横屏 16:9</option><option value="9:16">竖屏 9:16</option></select></label>
   <DynamicTextModeSelector v-model="input.dynamic_text_mode" />
   <label class="dynamic-scene-reference-toggle"><input type="checkbox" v-model="input.scene_references_enabled">启用场景参考</label><p class="muted">所有表达方式均可使用；为重复场景额外生成参考图并计费，关闭后不生成。</p>
   <label>导入已校对字幕<input type="file" accept=".srt" @change="loadSrt"></label><textarea v-model="input.srt" rows="4" placeholder="粘贴 SRT（保留时间戳），或选择字幕文件"/><details><summary>画风与人物设定</summary><label>统一画风<textarea v-model="input.style" rows="2"/></label><label>人物设定<textarea v-model="input.characters" rows="2"/></label><label>世界与场景<textarea v-model="input.world" rows="2"/></label></details><button class="primary-btn" :disabled="busy||!input.srt" @click="create">创建草案</button></section>
 </div>
 </details>
 </template>
 <section v-if="project&&view==='audio'" class="video-card video-history-panel">
  <button v-if="project.source_project?.id" :disabled="busy||videoRunning||exportRunning" @click="emit('edit-audio',project)">编辑配音与字幕</button>
  <div class="history-heading"><div><p class="eyebrow">阶段 2 · 已完成</p><h2>配音与字幕</h2><p class="muted">这里播放的是本动态任务采用的配音快照；参数均来自创建任务时保存的记录。</p></div><span class="readonly-badge">只读</span></div>
  <audio v-if="project.audio" :key="narrationUrl" controls preload="metadata" :src="narrationUrl"/>
  <p v-else class="studio-notice">这个测试草案没有保存配音文件。</p>
  <div class="readonly-summary-grid"><label>配音执行方<input readonly :value="reviewRequest.tts_engine||'该任务未记录'"/></label><label>音色<input readonly :value="reviewRequest.cluster_voice_id||reviewRequest.qwen_tts_voice||reviewRequest.tts_voice_id||'该任务未记录'"/></label><label>情绪<input readonly :value="reviewRequest.tts_emotion||'参考原音频'"/></label><label>语速<input readonly :value="reviewRequest.tts_speed??'该任务未记录'"/></label></div>
  <details open><summary>最终字幕与时间戳 · 只读</summary><div class="subtitle-review-list"><p v-for="scene in project.scenes" :key="scene.slide_id"><time>{{scene.start.toFixed(1)}}～{{scene.end.toFixed(1)}}s</time><span>{{scene.text}}</span></p></div></details>
 </section>
 <section v-if="project&&view==='export'" class="video-card video-history-panel">
  <VideoBookends :settings="exportBookends" :disabled="busy||exportRunning" />
  <div class="history-heading"><div><p class="eyebrow">阶段 5</p><h2>合成与导出</h2><p class="muted">动态片段按字幕时长裁切，静态镜头自动补帧；旁白和字幕始终沿用本任务确认后的时间轴。</p></div><span class="readonly-badge">{{project.status==='completed'?'已完成':exportRunning?'正在合成':project.status==='export_failed'?'需要重试':'等待合成'}}</span></div>
  <p v-if="project.error" class="studio-notice error">{{readableShotError(project.error)}} <button v-if="project.cloud_login_required" @click="requestCloudLogin">重新登录</button></p>
  <details class="export-layout-panel" v-if="project.shots.length"><summary>调整成片布局与字幕 <span class="muted">{{exportLayoutDirty?'有修改 · 合成时保存':'拖动画面、缩放、调整字幕位置'}}</span></summary>
   <div class="export-layout-content"><div class="export-layout-context"><label>选择预览分镜<select v-model="selected"><option v-for="(shot,index) in project.shots" :key="shot.id" :value="index">第 {{String(index+1).padStart(2,'0')}} 镜 · {{shot.summary||shot.title||shot.id}}</option></select></label><p class="muted">仅切换预览素材，布局统一用于全部镜头。调整后点击“按当前选项重新合成”或“开始合成”保存并生效，不会重新出图或生成视频。</p><label class="export-audio-option"><input type="checkbox" :checked="exportLayoutVariant!=='raw'" @change="exportLayoutVariant=$event.target.checked?'both':'raw'"><span>预览显示字幕（不改变输出版本）</span></label></div>
   <SubtitleStyleEditor :settings="exportLayoutSettings" :variant="exportLayoutVariant" dynamic hide-editions :readonly="exportRunning||busy" :preview-image="selectedShot?.image?imageUrl(selectedShot):''" :preview-shot-id="selectedShot?.id" :preview-url="base+'/'+project.id+'/layout-preview'" />
   </div>
  </details>
  <template v-if="project.status==='completed'&&project.export">
   <div class="export-preview-switch" role="group" aria-label="选择成片预览版本"><button :class="{active:exportPreview==='raw'}" :aria-pressed="exportPreview==='raw'" @click="exportPreview='raw'">纯净版 · 无字幕</button><button :class="{active:exportPreview==='subtitles'}" :aria-pressed="exportPreview==='subtitles'" @click="exportPreview='subtitles'">字幕版</button><span class="muted">仅切换预览，不会重新合成</span></div>
   <video :key="exportPreview" controls playsinline preload="metadata" :src="exportUrl(exportPreview)"></video>
   <div class="export-actions"><a class="primary-btn" :href="exportUrl('subtitles')" download>下载字幕版</a><a class="ghost-btn" :href="exportUrl('raw')" download>下载纯净版</a><button type="button" class="ghost-btn" @click="openExportFolder">打开输出目录</button></div>
   <label class="export-audio-option"><input type="checkbox" v-model="useVideoAudio"><span><strong>使用动态片段声音</strong><small>保留视频模型生成的环境音效，与 TTS 配音混合；关闭后仅使用 TTS 配音。</small></span></label>
   <button type="button" class="ghost-btn" :disabled="busy" @click="exportVideo">按当前选项重新合成</button>
   <p class="muted">输出目录同时包含最终字幕 SRT、配音快照和动态分镜方案。</p>
  </template>
  <template v-else-if="exportRunning"><p class="studio-notice">正在本地合成，请保持 OCV 运行。完成后本页会自动显示预览，无需刷新整个页面。</p><details v-if="project.logs?.length" open class="planning-log"><summary>合成日志</summary><div class="video-logs"><div v-for="(line,index) in project.logs" :key="index">{{line}}</div></div></details></template>
  <template v-else-if="allVideosReady"><label class="export-audio-option"><input type="checkbox" v-model="useVideoAudio"><span><strong>使用动态片段声音</strong><small>保留视频模型生成的环境音效，与 TTS 配音混合；关闭后仅使用 TTS 配音。</small></span></label><button type="button" class="primary-btn" :disabled="busy" @click="exportVideo">{{project.status==='export_failed'||project.status==='completed'?'重新合成':'开始合成字幕版与纯净版'}}</button><p class="muted">该步骤只在本地运行，不调用图像或视频 API，不产生接口费用；可以修改选项后重新合成。</p></template>
  <template v-else><p class="studio-notice">{{reservedVibeShots.length?'请先采用预留镜头的动效，或取消预留并完成原镜头。':'请先完成全部动态镜头。'}}</p><button v-if="videoStageReady" type="button" class="primary-btn" @click="view='motions'">返回动态镜头</button></template>
 </section>
 <ParameterReview v-if="project&&view==='parameters'" :request="reviewRequest" :reference-assets="[]" :status="project.status" :busy="busy" @duplicate="duplicateFromSnapshot" @reset="resetFromSnapshot" />
  <section v-if="project&&view==='storyboard'" class="video-card video-project dv-root">
  <p v-if="project.status==='planning'" class="studio-notice" role="status" aria-live="polite">正在根据配音和字幕规划动静分镜，下方会显示进度；完成后自动展开镜头列表。</p>
  <p v-else-if="!project.shots.length&&(project.error||error)" class="studio-notice">{{planningCanResume?'已有规划进度已保存，点击“继续未完成规划”即可接着处理（会调用 API）。':'分镜规划尚未完成，可以点击“重试规划”重新运行（会调用 API）。'}}</p>
  <section v-if="project.status==='storyboard_review'&&(project.error||project.planning_resume_available)" class="studio-notice planning-recovery" aria-label="规划恢复">
   <div class="planning-recovery-head">
    <div><strong>规划尚未完成，已有结果已保留</strong>
    <p>可继续未完成步骤，或定位到单镜手动修改后保存；单镜重规划调用语言 API，不自动生成图片和视频。发言归属冲突仍需通过校验。</p></div>
    <button v-if="planningCanResume" :disabled="busy" @click="plan">继续未完成规划</button>
   </div>
   <div v-if="planningFailedShots.length" class="planning-recovery-row"><small>校验未通过</small>
    <span v-for="item in planningFailedShots" :key="item.shot.id" class="planning-recovery-shot">
     <button :disabled="busy" @click="selected=item.index">定位第 {{String(item.index+1).padStart(2,'0')}} 镜并手动修改</button>
     <button v-if="item.shot.kind==='video'" :disabled="busy" @click="refreshShotPrompts(item.shot,'full')">只重规划第 {{String(item.index+1).padStart(2,'0')}} 镜</button>
    </span>
   </div>
   <div v-if="planningPendingShots.length" class="planning-recovery-row"><small>尚未规划 {{planningPendingShots.length}} 镜</small>
    <button v-for="item in planningPendingShots" :key="item.shot.id" class="planning-recovery-chip" :disabled="busy" :title="'定位第 '+String(item.index+1).padStart(2,'0')+' 镜'" @click="selected=item.index">{{String(item.index+1).padStart(2,'0')}}</button>
   </div>
  </section>
  <p v-if="project.planning_recovery" class="studio-notice" role="status">{{project.planning_recovery}}</p>
  <div ref="deckElement" class="dv-deck">
   <section v-if="project.audio" class="dv-transport" :class="{'is-portrait':project.settings?.ratio==='9:16'}" aria-label="总配音与镜头时间线">
    <button class="dv-play" type="button" :aria-label="deckPlaying||deckLoading?'暂停总配音':'播放总配音'" @click="toggleDeckAudio"><svg v-if="!deckPlaying&&!deckLoading" viewBox="0 0 24 24" aria-hidden="true"><path d="M8 5.5v13l11-6.5z"/></svg><svg v-else viewBox="0 0 24 24" aria-hidden="true"><path d="M7 5h3.5v14H7zM13.5 5H17v14h-3.5z"/></svg></button>
    <div class="dv-clock"><b>{{deckClock(deckNow)}}</b><span>/ {{deckClock(deckLength)}}<em v-if="deckLoading" class="dv-loading">加载画面…</em></span><small v-if="project.source_project" :title="'配音字幕来源：'+project.source_project.name">来源：{{project.source_project.name}}</small></div>
    <div ref="deckTrack" class="dv-track" role="slider" tabindex="0" aria-label="总配音进度，每块是一个镜头（左右方向键快进快退，空格播放暂停）" :aria-valuemin="0" :aria-valuemax="Math.round(deckLength)" :aria-valuenow="Math.round(deckNow)" :aria-valuetext="deckClock(deckNow)" @pointerdown="deckDown" @pointermove="deckMove" @pointerup="deckScrub=false" @pointercancel="deckScrub=false" @keydown="deckKey">
     <span v-for="(shot,index) in project.shots" :key="shot.id" class="dv-span" :class="['t-'+shotTone(shot),{'is-current':selected===index}]" :style="deckSpanStyle(index)" :title="'第 '+String(index+1).padStart(2,'0')+' 镜 · '+videoStatusLabel(shot)"><img v-if="shot.image_status==='completed'" :src="imageUrl(shot)" alt="" draggable="false" loading="lazy"><b>{{String(index+1).padStart(2,'0')}}</b></span>
     <i class="dv-playhead" :style="{left:(deckLength?deckNow/deckLength*100:0)+'%'}"></i>
    </div>
    <audio ref="sourceAudio" :key="narrationUrl" :src="narrationUrl" preload="metadata" class="dv-audio" @loadedmetadata="deckDuration=Number.isFinite($event.target.duration)?$event.target.duration:0" @play="deckPlaying=true;deckFollow($event)" @pause="deckPlaying=false" @ended="deckPlaying=false" @timeupdate="deckFollow" @seeking="deckFollow" @seeked="deckFollow"/>
   </section>
   <section class="dv-bar" :class="{'is-running':deckRunning,'is-ready':videoStageReady&&allVideosReady}" aria-label="制作进度" role="status">
    <div class="dv-bar-text"><b>{{deckTitle}}</b><span v-if="deckCounts.length" class="dv-counts"><em v-for="item in deckCounts" :key="item.label" :class="'t-'+item.tone">{{item.label}}</em><button v-if="firstUnfinishedVideo>=0" type="button" class="dv-jump" title="跳到这一镜的动态视频分页，查看原因并处理" @click="goToUnfinishedVideo">去第 {{String(firstUnfinishedVideo+1).padStart(2,'0')}} 镜处理 →</button></span><small>{{deckHint}}</small></div>
    <div v-if="deckProgress!==null" class="dv-progress" aria-hidden="true"><i :style="{width:deckProgress+'%'}"></i></div>
    <div class="dv-bar-actions"><button v-if="['draft','storyboard_review'].includes(project.status)" class="primary-btn" :disabled="busy||!project.shots.length" @click="review">确认分镜方案并生成核心图</button><button v-if="['planning','stopping'].includes(project.status)" class="primary-btn" :disabled="busy||project.status==='stopping'" @click="stopPlanning">{{project.status==='stopping'?'正在停止…':'停止规划'}}</button><button v-else-if="project.status==='generation_ready'" class="primary-btn" :disabled="busy" @click="generateImages">开始生成核心分镜图</button><button v-else-if="['image_generating','image_stopping'].includes(project.status)" class="primary-btn" :disabled="busy||project.status==='image_stopping'" @click="stopImages">{{project.status==='image_stopping'?'正在停止…':'停止生成'}}</button><button v-else-if="project.status==='image_review'" :class="{'primary-btn':!project.shots.some(s=>s.image_status==='completed')}" :disabled="busy||project.shots.every(s=>s.image_status==='completed')" @click="generateImages">{{project.shots.some(s=>s.image_status==='completed')?'重试未完成图片':'开始生成核心分镜图'}}</button><button v-else-if="!storyboardLocked" :disabled="busy" @click="plan">{{planningButtonLabel}}</button>
     <template v-if="['image_generating','image_stopping','image_review'].includes(project.status)">   <button v-if="project.status==='image_review'" class="primary-btn" :disabled="busy||imageEditRunning||sceneReferencesBlockConfirm||project.shots.some(s=>s.image_status!=='completed')" @click="confirmImages()">确认核心分镜图，进入动态视频生成</button>
   <button v-else-if="videoStageReady" type="button" class="primary-btn" @click="view='motions'">{{completedVideos?'查看动态镜头':'进入动态镜头生成'}}</button>
   </template>
     <template v-if="videoStageReady&&dynamicShots.length">    <button v-if="videoRunning" type="button" class="primary-btn" :disabled="busy||project.status==='video_stopping'" @click="stopVideos">{{project.status==='video_stopping'?'正在停止…':'停止生成'}}</button>
   <template v-else><button type="button" class="primary-btn" data-action="regenerate-videos" :disabled="busy||videoRunning||!modelShots.length" @click="regenerateAllVideos">全部重新生成（{{modelShots.length}}）</button><button type="button" class="primary-btn" :disabled="busy||!pendingVideos.length" @click="generateVideos(pendingVideos)">生成全部未完成（{{pendingVideos.length}}）</button></template></template>
     <button v-if="videoStageReady" type="button" class="primary-btn" data-action="enter-export" :disabled="!allVideosReady||videoRunning||Boolean(project.video_waiting_queue?.length)" :title="allVideosReady?'':'全部镜头就绪、处理完 Vibe 预留和待确认设计后可进入'" @click="view='export'">下一步：合成与导出 →</button>
     <div v-if="project.shots.some(shot=>shot.design_needs_review)" class="studio-notice" role="alert"><strong>导出前需确认以下镜头的修改：</strong><button v-for="item in project.shots.map((shot,index)=>({shot,index})).filter(item=>item.shot.design_needs_review)" :key="item.shot.id" type="button" class="design-confirm-attention" @click="selected=item.index;productionPanel='design';view='motions'">第 {{String(item.index+1).padStart(2,'0')}} 镜 · 前往确认</button><p>已有素材保留；确认沿用不生成、不扣费。全部确认后，其他素材也就绪时即可导出。</p></div>
    </div>
   </section>
  </div>
  <p v-if="project.error" class="studio-notice error">{{readableShotError(project.error)}} <button v-if="project.cloud_login_required" @click="requestCloudLogin">重新登录</button></p>
  <section v-if="warnedShots" class="prompt-warning-index" aria-label="建议核对的镜头"><div><strong>{{warnedShots}} 个镜头建议核对</strong><p class="muted">可能涉及动作难以完成、文字遗漏或阶段冲突。点击查看建议，不影响继续确认。</p></div><button v-for="row in warnedShotRows" :key="row.shot.id" type="button" :class="{active:selected===row.index}" @click="showWarning(row.index)"><b>第 {{String(row.index+1).padStart(2,'0')}} 镜</b><span>{{row.notes.map(note=>note.label).join('；')}}</span></button></section>
  <details v-if="promptWarnings.length" :key="selected" class="shot-subtitles current-shot-warning"><summary>第 {{String(selected+1).padStart(2,'0')}} 镜{{shotHasPromptWarning(selectedShot)?'核对详情':'措辞比对记录'}} · {{promptWarnings.length}} 条</summary><p class="muted">以下是对动作安排和提示词的检查建议，不代表生成失败。请结合本镜时长和画面判断。</p><p v-for="(note,i) in promptWarnings" :key="i" :class="{'prompt-note-warning':note.severity==='warning'}"><span class="prompt-note-level">{{note.severity==='warning'?'建议核对':'措辞记录'}}</span>{{note.label}}</p></details>
  <details v-if="project.planning_recovery&&project.shots[selected]?.visual_description&&!project.shots[selected]?.image_prompt" open class="shot-subtitles"><summary>当前镜头已保存的核心画面草案（尚未定稿）</summary><p>{{project.shots[selected].visual_description}}</p><p class="muted">可参考此草案，在下方补齐核心分镜图提示词和视频提示词；保存并确认前不会生成图片。</p></details>
  <details v-if="project.logs.length&&!project.shots.length" class="planning-log" open><summary>任务日志 <span class="muted">{{project.logs.length}} 条</span></summary><div class="video-logs" role="log" aria-live="polite"><div v-for="(line,i) in project.logs" :key="i">{{line}}</div></div></details>
  <p v-if="project.status==='image_review'&&sceneReferencesBlockConfirm" class="studio-notice">{{sceneReadiness.blockers.map(item=>item.message).join('；')}}</p>
  <p v-else-if="sceneReferencesBusy||project.scene_references_status==='failed'" class="studio-notice">{{sceneReferenceMessage||'正在准备场景参考…'}}</p>
  <button v-if="sceneReferencesEnabled&&project.status==='image_review'&&sceneReferencesNeedGeneration" :disabled="busy||imageEditRunning" @click="generateSceneReferences">补充 / 重试场景参考（调用 API）</button>
  <template v-if="videoStageReady">     <audio v-if="project.audio" ref="motionAudio" :key="narrationUrl" preload="auto" :src="narrationUrl" class="motion-narration-audio"/>
   <p v-if="videoModelError&&modelShots.some(shot=>shot.video_status!=='completed'&&optionsFor(shot).backend==='api')" class="studio-notice error">{{videoModelError}}</p>
   <p v-if="dynamicShots.some(shot=>shot.video_status!=='completed'&&(shot.video_terminal||shot.video_status==='failed'||(shot.video_status==='unknown'&&!videoRecovery(shot))))" class="duration-repair-note needs-review">批量处理会跳过失败或状态待核实的镜头，请在左侧选择相应镜头查看原因。确认失败的任务需单独点击“重新付费生成”。</p>
   <OperationStatus v-if="!progressUnavailable&&(videoRunning||busy)" title="动态镜头运行状态" :pending="busy" :task="{status:videoRunning?'running':'',message:project.status==='video_stopping'?'正在停止后续处理；已提交的服务端任务可能继续运行':'当前批次正在处理，可切换镜头查看各自状态'}" :summary="videoBatchSummary"/>
   <p v-if="project.error" class="studio-notice error">{{readableShotError(project.error)}}</p>
  </template>
  <div v-if="project.video_waiting_queue?.length&&!videoRunning" class="production-queue-notice"><span>已保存的生成队列待继续，刷新或关闭页面不会丢失。</span><button class="primary-btn" :disabled="busy" @click="resumeVideoQueue">继续等待队列</button></div>
  <div v-if="project.shots.length" class="dv-grid">
   <VideoShotNavigator :shots="project.shots" :selected="selected" :image-url="imageUrl" :has-warning="shotHasPromptWarning" :scene-assets="sceneAssets" :vibe-tasks="vibeTasks" :vibe-recommendations="vibeRecommendations" :duration-issues="durationIssueById" motion :status-label="videoStatusLabel" @select="selected=$event;boundary=1;closeBoundaryEditor()" />
   <div class="dv-center">
   <section class="dv-project-strip" aria-label="项目设置（影响之后的生成，已有素材保留）">
    <b title="影响之后的生成，已有素材保留">项目设置</b>
    <span v-if="videoStageReady&&modelShots.length" class="dv-chip"><small>视频</small><span :title="'视频默认通道：'+videoChannelLabel">{{videoChannelLabel}}</span><button type="button" class="dv-link" :disabled="busy||videoRunning" aria-label="修改视频默认通道" @click="openClassicEditor">修改</button></span>
    <span class="dv-chip"><small>出图</small><span :title="'本项目出图：'+projectImageRouteSummary">{{projectImageRouteSummary}}</span><button type="button" class="dv-link" aria-label="修改本项目出图" @click="openProjectSettings('image')">修改</button></span>
    <span v-if="dynamicShots.length" class="dv-chip"><small>动态</small><span :title="'动态视频：'+videoRouteMix">{{videoRouteMix}}</span></span>
    <span class="dv-chip"><small>规划</small><span :title="'规划渠道：'+(projectLanguageCloud?'云端语言模型号池':'个人 API 配置')">{{projectLanguageCloud?'云端语言模型号池':'个人 API 配置'}}</span><button type="button" class="dv-link" aria-label="修改规划渠道" @click="openProjectSettings('language')">修改</button></span>
    <button type="button" class="dv-corner-btn" :disabled="busy||!canEditStructure" @click="openProjectSettings('language')">重新规划全部画面…</button>
   </section>
   <header v-if="selectedShot" class="dv-head">
    <div class="dv-nav"><button type="button" :disabled="selected<=0" aria-label="上一个镜头" @click="moveShot(-1)">←</button><button type="button" :disabled="selected<0||selected>=project.shots.length-1" aria-label="下一个镜头" @click="moveShot(1)">→</button></div>
    <div class="dv-where"><template v-if="selected>=0"><b>第 {{String(selected+1).padStart(2,'0')}} 镜</b><span>/ {{project.shots.length}}</span><small>{{Number(selectedShot.start).toFixed(1)}}–{{Number(selectedShot.end).toFixed(1)}} 秒 · 使用 {{selectedShot.duration}} 秒<template v-if="selectedShot.kind==='video'"> · 请求 {{requestedSeconds(selectedShot)}} 秒</template></small></template><template v-else><b>场景 {{-selected}}</b><small>场景参考 · 不占视频时长</small></template></div>
    <span v-if="selected>=0" class="dv-lock" :class="{on:shotRenderLocked(selectedShot)}">{{shotRenderLocked(selectedShot)?selectedShot.video_status==='running'?'本镜生成中 · 编辑已锁定':(selectedShot.video_queued||selectedShot.video_waiting)?'本镜已排队 · 可取消后编辑':'本镜任务结果待核实 · '+(recoveryButton(selectedShot)||'请核对原渠道记录'):'本镜可编辑'}}</span>
    <button v-if="selected>=0&&(selectedShot.video_queued||selectedShot.video_waiting)" type="button" :disabled="busy||selectedShot.video_status==='running'" @click="cancelVideoQueue(selectedShot)">取消排队并编辑</button><button v-else-if="selected>=0&&videoStageReady&&shotAwaitingCheck(selectedShot)" type="button" class="primary-btn" :disabled="busy" @click="generateVideos([selectedShot],false,false,true)">{{recoveryButton(selectedShot)}}</button>
   </header>
   <section v-if="selectedShot&&selected>=0" class="dv-adoption" aria-label="成片采用">
    <div><b>成片采用</b><small>导出时这一镜用哪一种。切换不会重新生成，也不删除已有素材。</small></div>
    <div class="dv-seg" role="radiogroup" aria-label="本镜成片采用">
     <button v-for="option in adoptionOptions" :key="option.value" type="button" role="radio" :aria-checked="adoptionValue===option.value" :class="{on:adoptionValue===option.value}" :disabled="adoptionLocked" @click="setAdoption(option.value)"><i aria-hidden="true">{{adoptionValue===option.value?'●':'○'}}</i>{{option.label}}<small v-if="option.value==='vibe'&&selectedShot.vibe_reserved">待采用</small></button>
    </div>
   </section>
   <div class="dv-tabs" role="tablist" aria-label="本镜制作区">
    <button role="tab" :aria-selected="productionPanel==='design'" :class="{active:productionPanel==='design'}" @click="productionPanel='design'">静态画面与提示词<em v-if="selected>=0&&adoptionValue==='static'" class="dv-used">成片采用</em></button>
    <button role="tab" :aria-selected="productionPanel==='video'" :class="{active:productionPanel==='video'}" :disabled="selected<0||(!videoStageReady&&!project.audio)" @click="productionPanel='video'">动态视频<em v-if="selected>=0&&adoptionValue==='video'" class="dv-used">成片采用</em></button>
    <button role="tab" :aria-selected="productionPanel==='vibe'" :class="{active:productionPanel==='vibe'}" :disabled="selected<0||!project.audio" @click="productionPanel='vibe'">Vibe 动效<em v-if="selected>=0&&adoptionValue==='vibe'" class="dv-used">成片采用</em></button>
   </div>
    <article v-if="selectedShot&&selected>=0" v-show="productionPanel==='video'" :key="selectedShot.id" class="video-detail motion-detail">
     <div class="shot-local-navigation"><strong>镜头 {{String(selected+1).padStart(2,'0')}} <span>/ {{project.shots.length}}</span></strong><div><button :disabled="selected===0" @click="moveShot(-1)" aria-label="上一个镜头">← 上一镜</button><button :disabled="selected===project.shots.length-1" @click="moveShot(1)" aria-label="下一个镜头">下一镜 →</button></div></div>
     <ShotResultOverview :shot="selectedShot" :subtitles="selectedShot.slide_ids.map(id=>scenesById[id]?.text).filter(Boolean)" :status-label="videoStatusLabel(selectedShot)" :edit-disabled="busy||shotRenderLocked(selectedShot)" @edit="editSelectedDesign">
      <template #preview>
       <div v-if="selectedShot.kind==='video'&&selectedShot.video_status==='completed'" class="motion-preview"><video :key="selectedShot.id+':'+selectedShot.video_version+':'+project.audio_version" controls muted playsinline preload="metadata" :src="videoUrl(selectedShot)" :poster="imageUrl(selectedShot)" @loadedmetadata="syncMotionPreview($event,'metadata')" @play="syncMotionPreview($event,'play')" @pause="syncMotionPreview($event,'pause')" @ended="syncMotionPreview($event,'ended')" @seeking="syncMotionPreview($event,'seeking')" @timeupdate="syncMotionPreview($event,'timeupdate')" @ratechange="syncMotionPreview($event,'seeking')"></video></div>
       <div v-else-if="selectedShot.image" class="storyboard-result motion-result-image"><img :src="imageUrl(selectedShot)" :alt="'第 '+(selected+1)+' 镜分镜效果'"><span v-if="selectedShot.kind==='video'" class="motion-image-caption">核心分镜图 · 动态片段尚未就绪</span></div>
       <p v-else class="motion-result-placeholder">本镜暂无画面，可先编辑提示词，再生成核心分镜图。</p>
      </template>
      <template #motion>
      </template>
      <template v-if="videoStageReady" #auxiliary>
       <template v-if="videoStageReady">
       <div class="motion-secondary-tools">
        <template v-if="selectedShot.kind==='video'&&selectedShot.video_status==='completed'">
         <label v-if="project.audio" class="motion-audio-toggle"><input type="checkbox" v-model="previewNarration">同步播放本镜配音</label>
         <a :href="videoUrl(selectedShot)" :download="'镜头'+String(selected+1).padStart(2,'0')+'.mp4'" class="motion-download">↓ 下载本镜原片</a>
        </template>
        <label v-if="selectedShot.kind==='video'" class="motion-upload-button" :class="{disabled:busy||videoRunning}">上传本地视频替换<input type="file" accept="video/mp4,.mp4" :disabled="busy||videoRunning" @change="uploadReplacementVideo(selectedShot,$event)"></label>
       </div>
       <p v-if="selectedShot.kind==='video'" class="motion-preview-note muted">使用 {{selectedShot.duration}} 秒 · 请求 {{requestedSeconds(selectedShot)}} 秒 · {{requestedResolution(selectedShot)}}。试看与导出按本镜配音时长裁切或降速。</p>
       <p v-if="selectedShot.audio_timing_adjustment" class="motion-preview-note">当前试听与导出均使用新版配音：{{previewAdaptRate<1?'画面降速至 '+previewAdaptRate.toFixed(2)+' 倍':'画面按新时长裁切'}}，目标 {{Number(selectedPlaybackRange?.duration||selectedShot.duration).toFixed(2)}} 秒。播放器进度显示原片时间。<strong v-if="previewAdaptRate<0.8">降速较明显，建议重点检查，必要时重新生成本镜。</strong></p>
       <p v-if="selectedShot.kind!=='video'" class="motion-preview-note muted">静态镜头使用已确认图片，不提交视频 API，也不产生视频生成费用。</p>
       </template>
       <OperationStatus v-if="selectedShot.kind==='video'" title="本镜运行状态" :task="progressUnavailable ? {status:'unknown',message:progressNotice} : videoTask(selectedShot)"/>
       <div v-if="selectedShot.video_error" class="studio-notice error"><p>{{selectedShot.video_error}}</p><button v-if="/同编号.*视频.*资产/.test(selectedShot.video_error)" type="button" :disabled="busy||rerunQueued(selectedShot)" @click="regenerateVideo(selectedShot)">确认新建编号并重新生成</button></div>
       <p v-if="selectedShot.video_task_id" class="motion-task-id muted">云端任务编号：<code>{{selectedShot.video_task_id}}</code><span v-if="selectedShot.video_attempt"> · 第 {{selectedShot.video_attempt}} 次请求</span></p>
       <p v-if="selectedShot.kind==='video'&&selectedShot.video_status==='unknown'&&!videoRecovery(selectedShot)" class="duration-repair-note needs-review">请在原视频渠道核对任务记录及扣费记录，核实前不要向原渠道重复提交。若已经生成，可下载 MP4，点击本镜的“上传本地视频替换”，无需再生成。</p>
       <details v-if="selectedShot.kind==='video'&&selectedVideoHistory.length" class="motion-history"><summary>历史生成结果 · {{selectedVideoHistory.length}} 个</summary><p class="muted">重生成和本地替换都不会覆盖旧片段。可先预览，再决定采用或删除。</p><div class="motion-history-list"><div v-for="(row,position) in selectedVideoHistory" :key="row.index+':'+(row.entry.video_version||row.entry.video)" class="motion-history-row"><span><b>{{historyVersionLabel(row,position)}}</b><small>{{row.entry.invalidated_reason||'此前生成的动态片段'}}</small></span><div class="actions"><button type="button" @click="historyPreviewIndex=historyPreviewIndex===row.index?null:row.index">{{historyPreviewIndex===row.index?'收起':'预览'}}</button><button type="button" class="primary-btn" :disabled="busy||videoRunning" @click="adoptHistoryVersion(selectedShot,row.index)">采用</button><button type="button" :disabled="busy||videoRunning" @click="deleteHistoryVersion(selectedShot,row.index)">删除</button></div><video v-if="historyPreviewIndex===row.index" controls muted playsinline preload="metadata" :src="historyVideoUrl(selectedShot,row.index)"></video></div></div></details>
       <details v-if="selectedShot.kind==='video'&&selectedShot.video_status==='completed'&&selectedShot.image" class="motion-core-reference"><summary>查看核心分镜图</summary><div class="storyboard-result"><img :src="imageUrl(selectedShot)" :alt="'第 '+(selected+1)+' 镜核心分镜图'"></div></details>
       <details class="planning-log motion-result-log"><summary>任务日志 · {{project.logs?.length||0}} 条</summary><div class="video-logs" role="log" aria-live="polite"><div v-for="(line,index) in project.logs" :key="index">{{line}}</div><p v-if="!project.logs?.length">暂无任务日志</p></div></details>
      </template>
      <template v-if="videoStageReady" #presenter><PresenterControls :shot="selectedShot" :shots="project.shots" :disabled="busy||shotRenderLocked(selectedShot)||imageAssetRunning(selectedShot)" @apply="applyPresenter" /></template>
      <template v-if="selectedShot.kind==='video'" #settings>
       <details v-if="selectedShot.kind==='video'" class="motion-generation-settings" open>
        <summary>本镜视频生成方式 · {{generationOptionsSummary(selectedOptions)}} <span>{{selectedOptionsDirty?'有未保存配置':'下次生成使用'}}</span></summary>
        <p v-if="!videoStageReady" class="muted">可以在核心图阶段提前设好：普通镜头用本地模型、重点镜头用云端 API。保存后，确认核心分镜图并生成动态视频时按这里的配置执行。</p>
        <ShotVideoOptions v-if="selectedShot.kind==='video'" v-model="selectedOptions" :profiles="comfyProfiles" :loading="comfyLoading" :disabled="shotOptionsLocked" :dirty="selectedOptionsDirty" :saved="Boolean(selectedShot.video_generation_options)" :save-disabled="shotOptionsLocked" :api-ready="Boolean(apiVideoReady)" :api-resolution="videoModel?.resolution||'720p'" :ratio="project.settings.ratio||'16:9'" :seconds="requestedSeconds(selectedShot)" :image-src="imageUrl(selectedShot)" @refresh="loadComfyProfiles" @save="saveShotOptions" @apply-all="applyAllShotOptions"/>
        <p v-if="selectedShot.video_request" class="muted">当前片段实际使用：{{isVibe(selectedShot)?'Vibe 本地图层合成':selectedShot.video_request.backend==='agent'?(selectedShot.video_request.agent||'AI')+' 自行制作'+(selectedShot.video_request.method?'（'+selectedShot.video_request.method+'）':''):selectedShot.video_request.backend==='cloud_h3'?'集群 H3':selectedShot.video_request.backend==='comfyui'?'视频预设 · '+(comfyProfiles.find(item=>item.id===selectedShot.video_request.profile_id)?.name||selectedShot.video_request.profile_id):'视频 API'}} · {{requestedResolution(selectedShot)}}。修改配置不会改变已有片段。</p>
        <p v-if="selectedLocalVideo&&comfyError" class="studio-notice error">工作流读取失败：{{comfyError}}</p>
       </details>
     <div v-if="videoStageReady&&usesVideoModel(selectedShot)&&unresolvedApi(selectedShot)&&selectedOptions.backend==='cloud_h3'" class="motion-shot-actions">
      <span>已选集群 H3 作为下次生成方式。保存配置不会发单，也不会取消原 API 任务。</span>
      <button type="button" class="primary-btn" :disabled="shotOptionsLocked||videoRunning" @click="submitVideoBatch([selectedShot],{replaceApi:true})">仅用集群 H3 生成本镜…</button>
     </div>
     <div v-else-if="videoStageReady&&selectedShot.kind==='video'&&(!shotRenderLocked(selectedShot)||shotAwaitingCheck(selectedShot))" class="motion-shot-actions">
      <button v-if="selectedShot.video_status==='completed'" type="button" class="primary-btn" :disabled="busy||isVibe(selectedShot)||rerunQueued(selectedShot)||selectedShot.video_queued||!selectedVideoConfigured" @click="regenerateVideo(selectedShot)">{{isVibe(selectedShot)?'已采用 Vibe · 撤回后可用视频模型':rerunQueued(selectedShot)?'已加入重生成队列':videoRunning?'加入重生成队列':'按此配置重新生成本镜'}}</button>
      <button v-else-if="selectedShot.video_terminal" type="button" class="primary-btn" :disabled="busy||!selectedVideoConfigured" @click="generateVideos([selectedShot],true,false,true)">{{selectedLocalVideo||selectedOptions.backend==='cloud_h3'?'重新生成本镜':'重新付费生成本镜'}}</button>
      <button v-else-if="videoRecovery(selectedShot)" type="button" class="primary-btn" :disabled="busy||!selectedVideoConfigured||(unresolvedApi(selectedShot)&&selectedOptions.backend!=='api')" @click="generateVideos([selectedShot],false,false,true)">{{recoveryButton(selectedShot)}}</button>
      <button v-else-if="canProcessVideo(selectedShot)" type="button" class="primary-btn" :disabled="busy||!selectedVideoConfigured||Boolean(videoRunning&&selectedShot.video_queued)" @click="generateVideos([selectedShot],false,false,true)">{{videoRunning&&selectedShot.video_queued?'已加入生成队列':selectedLocalVideo&&videoRunning?'加入本地生成队列':selectedShot.video_not_submitted?'重新准备并生成本镜':'试生成当前镜头'}}</button>
     </div>
      </template>
     </ShotResultOverview>
    </article>

<article v-if="selectedShot&&selected>=0&&project.audio" v-show="productionPanel==='vibe'" class="video-detail vibe-detail">
<div v-if="selectedShot.design_needs_review" class="studio-notice" role="alert"><strong>本镜修改尚未确认，因此暂不能采用动效或导出项目。</strong><p>这不是旧云端任务失败导致的；检查当前画面与提示词后，可在这里直接确认。已有转场预览保留，不会重新生成或扣费。</p><button type="button" class="design-confirm-attention" :disabled="busy||imageAssetRunning(selectedShot)||shotRenderLocked(selectedShot)" @click="confirmDesign">确认本镜修改，解锁采用与导出</button></div>
<div class="shot-local-navigation"><strong>镜头 {{String(selected+1).padStart(2,'0')}} · Vibe 动效</strong><span>两镜并行设计 · 单路本地渲染</span></div>
       <ShotVibePreview ref="vibePanel" v-if="project.audio" :key="vibePreviewKey" :project-id="project.id" :shot-id="selectedShot.id" :image-src="selectedShot.image?imageUrl(selectedShot):''" :before-adopt="confirmVibeDesign" :revision="project.revision" :number="selected+1" :duration="Number(selectedShot.duration)" :active="productionPanel==='vibe'" :unsaved="dirty" :ready="!!selectedShot.image&&selectedShot.image_status==='completed'" :reserved="!!selectedShot.vibe_reserved" :reserve-locked="busy||imageAssetRunning(selectedShot)||!['storyboard_review','generation_ready','image_review','video_generation_ready','video_review','completed','export_failed'].includes(project.status)" :adopted="isVibe(selectedShot)?selectedShot.video_request.preview_id:''" :recommendation="vibeRecommendations[selectedShot.id]" :design-locked="busy||imageAssetRunning(selectedShot)" :edit-locked="busy||shotRenderLocked(selectedShot)||!['image_review','video_generation_ready','video_generating','video_review','completed','export_failed'].includes(project.status)" @update="acceptVibeUpdate"><template #narration><div class="shot-subtitles"><strong>本镜文案</strong><p v-for="id in selectedShot.slide_ids" :key="id">{{scenesById[id]?.text}}</p></div></template></ShotVibePreview>
</article>
   <div v-if="selected>=0&&selectedShot&&!isVibe(selectedShot)&&needsAutoSplit(selectedShot,selectedSplitMaximum)" class="auto-split-notice"><div><strong>本镜超过 {{selectedSplitMaximum}} 秒</strong><p>可拆分本镜或连同前后动态镜头重规划；也可单独更换支持该时长的生成通道。</p></div><button type="button" :disabled="!canEditStructure" @click="openAutoSplit()">自动拆分并重规划</button></div>
   <template v-if="selected>=0&&selectedShot&&productionPanel==='design'"><div class="structure-toolbar"><strong>局部返修</strong><button type="button" :disabled="!canEditStructure||selected===0" @click="selected-=1;openBoundaryEditor('boundary')">与上一镜调整字幕</button><button type="button" :disabled="!canEditStructure||selected===project.shots.length-1" @click="openBoundaryEditor('boundary')">与下一镜调整字幕</button><button type="button" :disabled="!canEditStructure||selectedShot.slide_ids.length<2" @click="openBoundaryEditor('split')">拆分 / 新增分镜</button><button v-if="project.structure_history?.length" type="button" :disabled="!canEditStructure||videoRunning||Boolean(project.video_waiting_queue?.length)" @click="undoStructure">撤回结构调整</button><button v-if="shotEditingStage&&selectedShot.design_needs_review" class="design-confirm-attention" type="button" :disabled="busy||imageEditRunning" @click="confirmDesign">确认本镜修改</button><span v-else-if="selectedShot.design_review_confirmed" class="muted">修改已确认</span></div></template>
   <div v-for="{shot,i} in storyboardRows" :key="shot.id" :data-design-shot="shot.id" v-show="i===selected&&productionPanel==='design'" class="video-detail">
    <div class="shot-local-navigation"><strong>{{i<0?'场景 '+(-i):'镜头 '+String(i+1).padStart(2,'0')}} <span v-if="i>=0">/ {{project.shots.length}}</span></strong><div v-if="i>=0"><button :disabled="selected===0" @click="moveShot(-1)" aria-label="上一个镜头">← 上一镜</button><button :disabled="selected===project.shots.length-1" @click="moveShot(1)" aria-label="下一个镜头">下一镜 →</button></div></div>
    <p v-if="i>=0&&storyboardLocked" class="readonly-stage-note">{{shotEditingStage?'字幕分组与时长已经确认；你仍可切换动静态、修改本镜提示词、重绘或替换图片。切换类型自动保存，不会重新生成图片。':'本阶段已经确认，以下内容仅供回顾，不会提供修改入口。'}}</p>
    <p v-if="i<0" class="readonly-stage-note">场景参考 · 用于镜头 {{sceneUsedByLabel(shot)}}。不占用视频时长；相关镜头下次重绘才采用新版场景。</p>
    <div @input="i>=0&&!storyboardLocked&&(dirty=true)">
     <WorkspacePanels scope="dynamic-storyboard" :log-count="project.logs.length">
      <template #preview><fieldset :disabled="busy||['planning','stopping'].includes(project.status)">
     <details v-if="i>=0" open class="shot-subtitles"><summary>对应字幕（只读）</summary><p v-for="id in shot.slide_ids" :key="id">{{project.scenes.find(s=>s.slide_id===id)?.text}}</p></details>
     <div v-if="shot.image_status" class="storyboard-result" :class="shot.image_status"><img v-if="shot.image_status==='completed'" :src="imageUrl(shot)" :alt="'核心分镜图 '+(i+1)"><div v-else><strong>{{shot.image_status==='running'?'正在生成核心分镜图':shot.image_status==='failed'?'生成失败':'等待生成'}}</strong><p v-if="shot.image_error">{{shot.image_error}}</p></div></div>
      </fieldset></template>
      <template #prompts><fieldset :disabled="busy||imageAssetRunning(shot)||['planning','stopping'].includes(project.status)">
     <label v-if="i>=0">这一镜头想表达什么<input v-model="shot.intent" :disabled="busy||imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)" @input="rememberMotionDraft(shot)"></label>
     <div v-if="i>=0" class="video-row"><div v-if="shot.kind==='video'&&projectReferenceAudio" class="shot-audio-settings"><span>参考音频</span><label><input type="checkbox" :checked="shot.reference_audio_enabled!==false" :disabled="imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)" @change="shot.reference_audio_enabled=$event.target.checked;rememberMotionDraft(shot)">本镜启用</label><label :class="{disabled:shot.reference_audio_enabled===false}"><input type="checkbox" :checked="shot.reference_audio_lipsync!==false" :disabled="shot.reference_audio_enabled===false||imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)" @change="shot.reference_audio_lipsync=$event.target.checked;rememberMotionDraft(shot)">人物对口型</label></div><p class="muted">使用 {{shot.duration}} 秒<span v-if="shot.kind==='video'"> · 请求 {{Math.max(4,Math.ceil(shot.duration))}} 秒</span></p></div>
     <p v-if="shot.audio_timing_adjustment&&!shot.design_needs_review" class="image-edit-status completed">新配音时长已同步：已有动态片段继续复用；导出时会自动裁切较长片段，或匀速放慢较短片段以贴合本镜配音。</p>
     <p v-if="shot.duration_repair?.note" class="duration-repair-note" :class="{'needs-review':['boundary_fallback','single_subtitle_static'].includes(shot.duration_repair.method)}">{{shot.duration_repair.note}}</p>
     <p v-if="shot.warning" class="studio-notice">{{shot.warning}}</p>
     <label v-if="shot.kind==='video'" class="motion-field">动态表达<textarea v-model="shot.action" rows="3" @input="rememberMotionDraft(shot)" :disabled="imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)"/></label>
     <PresenterControls v-if="i>=0" :shot="shot" :shots="project.shots" :disabled="busy||imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)" @apply="applyPresenter" />
     <label class="image-prompt-field">{{i<0?'场景图提示词':'核心分镜图提示词'}} <small v-if="project.status==='image_review'" class="muted">修改后点击“按当前提示词重绘”提交，当前图片不会自动变化。</small><textarea v-model="shot.image_prompt" rows="4" :disabled="imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)" @input="shotEditingStage&&rememberImagePrompt(shot)"/></label>
     <label v-if="shot.kind==='video'" class="video-prompt-field">视频模型最终提示词<textarea v-model="shot.video_prompt" rows="5" @input="rememberMotionDraft(shot)" :disabled="imageAssetRunning(shot)||(storyboardLocked&&!shotEditingStage)"/></label>
     <p v-if="motionQueueState(shot)" role="status" class="muted">{{({queued:'本镜已排队，可继续切换其他镜头。',running:'正在处理本镜动静态切换及动态提示词规划…',completed:'本镜切换与规划已完成。',failed:'本镜切换或规划失败，可检查后重试；其他镜头继续处理。'})[motionQueueState(shot)]}} 不会生成图片或视频。</p>
     <p v-else-if="autoMotionBusy" role="status" class="muted">正在按核心图规划动态表达与视频模型最终提示词…不会生成图片或视频。</p>
     <button v-if="shotEditingStage&&shot.kind==='video'&&!shot.action?.trim()" type="button" :disabled="busy||imageEditRunning||autoMotionBusy" @click="run(()=>autoFillMotion(shot))">自动补写动态表达与视频提示词</button>
     <button v-if="shotEditingStage&&Object.keys(motionDrafts).length" type="button" :disabled="busy||imageEditRunning" @click="run(save)">保存动态表达与视频提示词</button>
     <p v-if="shotEditingStage&&shot.kind==='video'&&!shot.video_prompt?.trim()" class="muted">本镜尚未填写视频提示词。可直接按核心图生成，或先填写动态表达，再更新两个提示词；不会自动重绘图片。</p>
     <p v-if="shot.prompt_refresh_note" class="image-edit-status completed">{{shot.prompt_refresh_note}}</p>
     <p v-if="shot.image_prompt_out_of_sync" class="duration-repair-note needs-review">核心图提示词已经更新，但当前图片还是上一版。请按新提示词重绘，或改用“按当前核心图更新视频提示词”。</p>
      </fieldset></template>
      <template #logs><div v-if="i===selected" class="video-logs" role="log" aria-live="polite"><div v-for="(line,index) in project.logs" :key="index">{{line}}</div><p v-if="!project.logs.length">暂无任务日志</p></div></template>
     </WorkspacePanels>
    </div>
    <details class="shot-design-references" open>
     <summary>{{i<0?'场景参考素材':'本镜参考素材'}} <span>规划参考图与场景设置</span></summary>
     <fieldset>
      <ShotReferencePreview :shot="shot" :references="project.references||[]" :redraw-references="project.redraw_references||[]" :scene="sceneAssetFor(shot)" :scene-enabled="sceneReferencesEnabled" :reference-url="redrawReferenceUrl" :image-url="imageUrl" :continuity="project.image_continuity?.[shot.id]" :shots="project.shots" />
      <div v-if="sceneAssetFor(shot)" class="shot-scene-reference">
       <img v-if="sceneAssetFor(shot).image_status==='completed'" :src="imageUrl(sceneAssetFor(shot))" :alt="sceneAssetFor(shot).name||'场景参考'">
       <div><strong>场景参考 · {{sceneAssetFor(shot).name||sceneAssetFor(shot).id}}</strong><p class="muted">{{sceneUsageLabel(shot)}}</p><label v-if="project.status==='image_review'" class="scene-reference-toggle"><input type="checkbox" v-model="useSceneReference" :disabled="imageAssetRunning(shot)||sceneAssetFor(shot).image_status!=='completed'">重绘时使用场景参考</label><p v-if="sceneAssetFor(shot).image_status!=='completed'" class="muted">场景图尚未完成，可在上方场景参考资产中查看或重试。</p></div>
      </div>
     </fieldset>
    </details>
    <section v-if="shot.kind==='video'&&(shotEditingStage||project.status==='storyboard_review')" class="single-shot-refresh">
     <div><strong>重新规划本镜</strong><p class="muted">完整重规划从字幕与项目设定重新设计；局部更新沿用当前编辑内容。均不改变字幕、时长或其他镜头。</p></div>
     <button type="button" :disabled="busy||imageAssetRunning(shot)" @click="refreshShotPrompts(shot,'full')">完整重规划本镜</button>
     <button type="button" :disabled="busy||imageAssetRunning(shot)||!shot.action?.trim()" @click="refreshShotPrompts(shot,'action')">按动态表达更新两个提示词</button>
     <button type="button" :disabled="busy||imageAssetRunning(shot)||!shot.image_prompt?.trim()" @click="refreshShotPrompts(shot,'image')">按核心图更新视频提示词</button>
     <p v-if="shot.image_origin==='reference_redraw'||shot.image_origin==='upload'" class="muted">当前图片来自{{shot.image_origin==='upload'?'本地替换':'参考模式重绘'}}；第二个按钮会先识别最终图片，再更新视频提示词。</p>
    </section>
    <section v-if="shotEditingStage" class="storyboard-edit-tools">
     <div class="storyboard-edit-heading"><div><strong>{{i<0?'修正这张场景图':'修正这张核心分镜图'}}</strong><p class="muted">提示词修改只在点击重绘时提交；核心图重绘最多选择 8 张参考图，编号按下方选中顺序传给图像模型。</p><p v-if="!useCurrentReference&&!redrawReferenceIds.length" class="muted">当前没有选择参考图，本次只按提示词重绘。</p><p v-if="sceneAssetFor(shot)&&useSceneReference" class="muted">场景图自动附在这些参考素材之后，只约束空间布局。</p></div><span v-if="redrawApizn">{{imageQualityLabel('apizn',redrawRatio,'1K')}}</span><span v-else-if="redrawChannel==='ican'">ICAN 已停用，请切换渠道</span><select v-else v-model="redrawResolution" aria-label="重绘分辨率"><option value="">跟随任务清晰度</option><option v-for="quality in redrawQualities" :key="quality" :value="quality">{{imageQualityLabel('running',redrawRatio,quality.toUpperCase())}}</option></select></div>
     <p v-if="redrawHint" class="muted">{{redrawHint}}</p>
     <div class="storyboard-reference-library">
      <div class="reference-library-heading"><div><strong>本次重绘参考图</strong><p class="muted">点击图片选择或取消；绿色卡片会按图号顺序传给图像模型。</p></div><div><label class="file-action">＋ 上传新参考图<input type="file" accept="image/jpeg,image/png,image/webp" multiple :disabled="busy||imageEditRunning" @change="uploadRedrawReferences"></label><button v-if="uploadedRedrawReferences.length" type="button" :disabled="busy||imageEditRunning" @click="clearUploadedRedrawReferences">清空新增图</button></div></div>
      <p class="muted">素材上传不受当前选择数量限制；单次最多选择 8 张（含当前核心图），实际支持数量以接口为准。收起仅整理本次列表，不删除文件或解除其他镜头绑定。</p>
      <button v-if="hiddenRedrawIds.length" type="button" @click="hiddenRedrawIds=[];showHiddenRedraw=false">恢复已收起的 {{hiddenRedrawIds.length}} 张素材</button>
      <div class="storyboard-reference-grid">
       <article v-if="shot.image_status==='completed'" class="reference-image-card" :class="{active:useCurrentReference}">
        <button type="button" :disabled="busy||imageAssetRunning(shot)" @click="toggleCurrentReference"><img :src="imageUrl(shot)" alt="当前核心分镜图"><span><b>当前核心图</b><small>重绘前的本图</small></span><em>{{useCurrentReference?'图1 · 正在使用':'未选择'}}</em></button>
       </article>
       <article v-for="asset in redrawReferenceGallery" :key="asset.origin+':'+asset.id" class="reference-image-card" :class="{active:redrawReferenceIds.includes(asset.id)}">
        <button type="button" :disabled="busy||imageAssetRunning(shot)" @click="toggleRedrawReference(asset.id)"><img :src="redrawReferenceUrl(asset)" :alt="asset.displayName"><span><b>{{asset.displayName}}</b><small>{{asset.origin==='project'?'创建任务时上传':asset.origin==='scene'?'项目场景资产':'本页后来上传'}}</small></span><em>{{redrawReferenceIds.includes(asset.id)?'图'+redrawReferenceNumber(asset.id)+' · 正在使用':'未选择'}}</em></button>
        <button type="button" class="reference-card-delete" :disabled="busy||imageEditRunning" title="从当前列表收起并取消本次选择；原文件和已有镜头绑定保留" @click.stop="hideRedrawReference(asset)">收起</button>
       </article>
       <p v-if="!redrawReferenceGallery.length" class="reference-library-empty">创建任务时没有上传参考图；可在右上角补充新图片。</p>
      </div>
     </div>
     <OperationStatus title="本镜图片状态" :task="shot.image_task||{status:shot.image_status,message:shot.image_status==='running'?'正在生成核心图':''}"/>
     <div class="storyboard-edit-actions">
      <button type="button" class="primary-btn" :disabled="busy||imageAssetRunning(shot)||!shot.image_prompt?.trim()" @click="redrawShot(shot)">▶ 按当前提示词重绘</button>
      <label class="file-action">↕ 替换本地图片<input type="file" accept="image/jpeg,image/png,image/webp" :disabled="busy||imageAssetRunning(shot)" @change="replaceShotImage($event,shot)"></label>
      <button type="button" :disabled="busy||imageAssetRunning(shot)||!shot.image_history?.length" @click="undoShot(shot)">↶ 撤回上一版</button>
      <button type="button" :disabled="busy||imageAssetRunning(shot)||!shot.baseline_image_prompt" @click="resetShotPrompt(shot)">恢复初始提示词</button>
     </div>
    </section>
    <section v-if="!storyboardLocked&&!['planning','stopping'].includes(project.status)&&(project.manual_groups?.length||shot.design_needs_review||shot.previous_designs?.length)" class="video-actions">
     <span v-if="project.manual_groups?.length" class="muted">手动字幕分组已锁定，重新规划也会保留。</span>
     <template v-if="shot.design_needs_review"><p>字幕范围已调整，原提示词保留为草稿，请按新字幕更新设计，或检查修改后确认沿用。</p><button :disabled="busy" @click="repairDesigns">只更新受影响镜头设计</button><button class="design-confirm-attention" :disabled="busy" @click="confirmDesign">确认沿用当前设计</button></template>
     <details v-if="shot.previous_designs?.length"><summary>查看调整前的设计</summary><article v-for="(old,index) in shot.previous_designs" :key="index"><b>{{old.intent}}</b><p>{{old.action}}</p><p>{{old.image_prompt}}</p><p>{{old.video_prompt}}</p></article></details>
    </section>
    <div v-if="i>=0&&canEditStructure" class="video-actions"><button v-if="!storyboardLocked" class="primary-btn" :disabled="busy||!dirty||['planning','stopping'].includes(project.status)" @click="run(save)">保存镜头修改</button><button :disabled="busy||(shot.slide_ids.length<2&&i===project.shots.length-1)||['planning','stopping'].includes(project.status)" @click="openBoundaryEditor()">调整分镜…</button><button v-if="!storyboardLocked&&project.structure_history?.length" :disabled="busy||['planning','stopping'].includes(project.status)" @click="undoStructure">撤回结构调整</button><button :disabled="busy||shot.slide_ids.length<2||['planning','stopping'].includes(project.status)" @click="openBoundaryEditor('split')">新增分镜（选择字幕切口）</button><button :disabled="busy||project.shots.length<2||['planning','stopping'].includes(project.status)" @click="structure('delete')">删除画面并合并字幕</button></div>
    <p v-if="structureFeedback" class="studio-notice" :class="{error:!!error}" role="status">{{structureFeedback}}</p>
    <p v-if="structureFeedback && project.duration_check" class="studio-notice" role="status">{{project.duration_check.passed?'拆分后时长复核通过：全部动态镜头均在各自通道时限内。检查并确认变更镜头的设计后即可继续生成。':'时长复核：'+project.duration_check.blockers.map(item=>'第 '+item.index+' 镜：'+item.message).join('；')}}</p>
   </div>
   </div>
  </div>
 </section>
 <div v-if="project" v-show="projectSettingsOpen" class="dv-settings-overlay" @click.self="projectSettingsOpen=''">
  <section class="dv-settings" role="dialog" aria-modal="true" aria-label="项目设置">
   <header><div><b>项目设置</b><small>只影响这个动态视频项目之后的规划和生成；已有配音、图片和视频保留。</small></div><button type="button" aria-label="关闭项目设置" @click="projectSettingsOpen=''">×</button></header>
   <div ref="projectSettingsBody" class="dv-settings-body">
    <div data-settings-section="image">
 <ProjectImageRoute v-if="project" ref="imageRouteEditor" :project="project" :pending="props.pendingImageRoute" :disabled="busy||!canEditStructure||videoRunning" :save-route="saveImageRoute" :auto-applied="autoAppliedRoute" />
    </div>
    <div data-settings-section="language">
 <section v-if="project" class="language-presets project-language-route">
  <label>本项目规划渠道 <select :value="project.creation_parameters?.language_route||'project'" :disabled="busy||!canEditStructure||videoRunning" @change="changeLanguageRoute">
   <option value="project">沿用项目号池设置</option><option value="cloud">云端语言模型号池</option><option value="personal">个人 API 配置</option>
  </select></label>
  <p>当前使用：{{projectLanguageCloud?'云端语言模型号池':'个人 API 配置'}}。选择后保存到本项目，影响分镜规划和 H3 提示词转换，暂停自动继续，请手动重试；已有配音、图片和视频保留。首页号池开关不修改已有项目，H3 视频渠道与规划渠道分别设置。</p>
  <p v-if="projectLanguageCloud">请保持云端登录，语言模型调用按号池规则结算。</p>
 </section>
 <LanguageModelPresets v-if="project" :disabled="busy||!canEditStructure" :cloud-pool="projectLanguageCloud">
  <template #actions="{unavailable,pendingSwitch}">
   <div class="replan-description"><strong>重新规划画面</strong><small class="muted">保留配音与字幕时间轴。确认新方案后再生成素材，不自动重做。</small><small v-if="pendingSwitch" class="muted">请先点击“使用此模型”，再重新规划。</small>
    <details class="replan-options"><summary>规划选项 · {{ dynamicTextModeLabel(replanMode) }} · {{ replanRegroup?'重新划分镜头':'保留镜头边界' }}</summary>
     <fieldset :disabled="busy||!canEditStructure||unavailable"><DynamicTextModeSelector v-model="replanMode" />
      <label class="replan-regroup"><input type="checkbox" v-model="replanRegroup">同时重新划分镜头</label>
      <small class="muted">仅重规划时生效。勾选后不保留手动分组，按完整语义重新选择边界和动静类型；配音、字幕不变。未勾选时，如需把动态循环改为静态，可单独修改镜头类型。</small>
     </fieldset>
    </details>
   </div>
   <button type="button" :disabled="busy||!canEditStructure||unavailable" @click="replanWithCurrentModel">重新规划</button>
  </template>
 </LanguageModelPresets>
    </div>
   </div>
  </section>
 </div>
</section>
 <Teleport to="body">
  <div v-if="autoSplitOpen&&project&&selectedShot" class="structure-overlay" @click.self="!busy&&(autoSplitOpen=false)">
   <section class="structure-dialog auto-split-dialog" role="dialog" aria-modal="true" aria-labelledby="auto-split-title" :aria-busy="busy">
    <header><div><strong id="auto-split-title">自动拆分超长镜头</strong><p class="muted">沿现有字幕边界重组，每镜请求最多 {{autoSplitMaximum}} 秒。核心子镜可继承原表达，其余子镜围绕各自字幕补充画面，不重复演一遍。</p></div><button type="button" :disabled="busy" @click="autoSplitOpen=false">关闭</button></header>
    <div class="auto-split-choices" role="group" aria-label="重规划范围">
     <button type="button" :disabled="busy" :aria-pressed="!autoSplitNeighbors" :class="{active:!autoSplitNeighbors}" @click="autoSplitNeighbors=false"><strong>仅处理本镜</strong><small>其他镜头保持不变</small></button>
     <button type="button" :disabled="busy" :aria-pressed="autoSplitNeighbors" :class="{active:autoSplitNeighbors}" @click="autoSplitNeighbors=true"><strong>连同前后镜头</strong><small>最多三个相邻动态镜头一起重组</small></button>
    </div>
    <div class="auto-split-targets"><span v-for="item in autoSplitTargets" :key="item.shot.id">第 {{String(item.index+1).padStart(2,'0')}} 镜 · {{Number(item.shot.duration).toFixed(2)}} 秒</span></div>
    <p class="muted">不会跨过静态镜头。配音、字幕和总时长不变；范围外镜头保留。此次会调用语言模型，按当前规划渠道计费，不生成图片或视频，并暂停自动继续。旧素材可撤回恢复。</p>
    <p v-if="autoSplitLocked" class="studio-notice error">所选范围包含正在生成、排队或锁定的镜头，请先取消排队或缩小范围。</p>
    <p v-if="busy" role="status" class="studio-notice">正在拆分并重新规划提示词，请稍候；全部校验通过后才会替换原分镜。</p>
    <p v-if="error" role="alert" class="studio-notice error">{{error}}</p>
    <footer><button type="button" :disabled="busy" @click="autoSplitOpen=false">取消</button><button type="button" class="primary-btn" :disabled="busy||autoSplitLocked||!canEditStructure" @click="applyAutoSplit">{{busy?'规划中…':'确认范围并自动拆分'}}</button></footer>
   </section>
  </div>
  <div v-if="boundaryEditor.open&&project&&selectedShot" class="structure-overlay" @click.self="!busy&&closeBoundaryEditor()">
   <audio v-if="project.audio" ref="boundaryAudio" :key="narrationUrl" :src="narrationUrl" preload="metadata" />
    <section v-if="selected>=0&&boundaryEditor.open&&boundaryPreview" class="video-boundary-editor structure-dialog" role="dialog" aria-modal="true" aria-label="调整字幕与分镜">
     <header><div><strong>调整字幕与分镜 · 第 {{String(selected+1).padStart(2,'0')}} 镜</strong><p class="muted">按现有字幕切口调整。配音保持连续；受影响镜头需检查设计与素材，其他镜头保留。</p></div><button type="button" @click="closeBoundaryEditor">关闭</button></header>
     <div class="boundary-modes" role="group" aria-label="选择分镜调整方式">
      <button type="button" :aria-pressed="boundaryEditor.mode==='boundary'" :class="{active:boundaryEditor.mode==='boundary'}" :disabled="busy||selected===project.shots.length-1" @click="openBoundaryEditor('boundary')">调整字幕归属</button>
      <button type="button" :aria-pressed="boundaryEditor.mode==='split'" :class="{active:boundaryEditor.mode==='split'}" :disabled="busy||selectedShot.slide_ids.length<2" @click="openBoundaryEditor('split')">拆分 / 新增分镜</button>
      <button type="button" :aria-pressed="boundaryEditor.mode==='merge'" :class="{active:boundaryEditor.mode==='merge'}" :disabled="busy||selected===project.shots.length-1" @click="openBoundaryEditor('merge')">合为一镜</button>
     </div>
     <p class="boundary-mode-help muted">{{boundaryEditor.mode==='boundary'?'在当前镜头与后一个镜头之间移动字幕，镜头数量不变。':boundaryEditor.mode==='split'?'在当前镜头内选择字幕切口，一个镜头拆成两个。':'将当前镜头与后一个镜头合并，以下显示合并前的两段内容。'}}</p>
     <label v-if="boundaryEditor.mode!=='merge'" class="video-boundary-slider"><span>{{boundaryEditor.mode==='boundary'?'调整相邻镜头边界':'选择切口'}}：第 {{boundary}} 条字幕之后 · {{boundaryPreview.boundary.toFixed(2)}} 秒</span><input v-model.number="boundary" type="range" min="1" :max="selectedShot.slide_ids.length+(boundaryEditor.mode==='boundary'?(project.shots[selected+1]?.slide_ids.length||0):0)-1" step="1"></label>
     <div class="video-boundary-grid">
      <article><div><b>{{boundaryEditor.mode==='split'?'拆分后的前镜头':'当前镜头'}}</b><span>{{(boundaryPreview.left.end-boundaryPreview.left.start).toFixed(2)}} 秒</span></div><p v-for="row in boundaryPreview.left.rows" :key="row.slide_id">{{row.text}}</p><button type="button" @click="playBoundaryPart('left')">▶ 试听整段</button></article>
      <article><div><b>{{boundaryEditor.mode==='split'?'拆分后的后镜头':'后一镜头'}}</b><span>{{(boundaryPreview.right.end-boundaryPreview.right.start).toFixed(2)}} 秒</span></div><p v-for="row in boundaryPreview.right.rows" :key="row.slide_id">{{row.text}}</p><button type="button" @click="playBoundaryPart('right')">▶ 试听整段</button></article>
     </div>
     <div class="video-boundary-listen"><button type="button" @click="playBoundaryEdge('left')">▶ 试听前段末尾</button><button type="button" @click="playBoundaryEdge('right')">▶ 试听后段开头</button><button type="button" @click="playBoundaryEdge('continuous')">▶ 连续试听交界</button><span>共同边界 {{boundaryPreview.boundary.toFixed(2)}} 秒</span></div>
     <p v-if="boundaryEditor.mode==='merge'&&boundaryPreview.combinedDuration>15" class="duration-repair-note needs-review">合并后共 {{boundaryPreview.combinedDuration.toFixed(2)}} 秒，超过建议的 15 秒；建议拆分，也可保留并按工作流能力尝试。</p>
     <p v-else-if="boundaryEditor.mode!=='merge'&&(boundaryPreview.left.end-boundaryPreview.left.start>15||boundaryPreview.right.end-boundaryPreview.right.start>15)" class="duration-repair-note needs-review">调整后仍有镜头超过建议的 15 秒，可能增加资源占用；你可以继续保留，也可保存后拆分。</p>
     <p class="muted">保存后返回动态分镜检查：受影响的现有图片保留，新镜头需要生成图片；受影响视频存入历史，需按新字幕范围重新生成。此操作不调用生成 API。</p>
     <p v-if="error" class="studio-notice error" role="alert">{{error}}</p><footer><button type="button" @click="closeBoundaryEditor">取消</button><button class="primary-btn" type="button" :disabled="busy||!canEditStructure" @click="applyBoundaryEdit">{{boundaryEditor.mode==='boundary'?'确认调整边界':boundaryEditor.mode==='split'?'确认拆成两个镜头':'确认合并镜头'}}</button></footer>
    </section>
  </div>
 </Teleport>
</template>
<style scoped>
.video-workspace button.design-confirm-attention{border:1px solid var(--warning,#d6bc87);border-left:3px solid var(--warning,#d6bc87);background:color-mix(in srgb,var(--warning,#d6bc87) 18%,var(--panel,#1e2625));color:var(--warning,#d6bc87);font-weight:700}
.video-workspace button.design-confirm-attention:hover:not(:disabled){background:color-mix(in srgb,var(--warning,#d6bc87) 28%,var(--panel,#1e2625))}
.video-workspace button.design-confirm-attention:focus-visible{outline:2px solid var(--warning,#d6bc87);outline-offset:3px}
.video-workspace button.design-confirm-attention:disabled{opacity:.45;cursor:not-allowed}
.adoption-selector{display:flex;align-items:center;gap:8px;font-size:13px}.adoption-selector select{min-width:130px;padding:8px 10px}.vibe-detail>.shot-subtitles{margin:16px 0}.vibe-detail .shot-local-navigation span{font-size:12px;color:var(--muted)}
.shot-design-references{padding:13px 15px;border:1px solid var(--border,#35423f);border-radius:10px;margin:0 0 16px}.shot-design-references>summary{cursor:pointer;font-size:13px;font-weight:650}.shot-design-references>summary span{font-weight:400;font-size:12px;color:var(--muted,#aab8b3);margin-left:10px}.shot-design-references[open]>summary{margin-bottom:14px}.shot-design-references :deep(.planned-references){margin-bottom:0}.shot-design-references .shot-scene-reference{margin:12px 0 0}@media(max-width:600px){.shot-design-references>summary span{display:block;margin:6px 0 0}}
.motion-detail .motion-preview{display:block;margin:0}.motion-detail .motion-preview video{max-height:min(48vh,480px);margin:0}.motion-result-image{position:relative;border-radius:12px;overflow:hidden}.video-workspace .motion-result-image img{display:block;max-height:min(48vh,480px);width:100%;object-fit:contain}.motion-image-caption{display:block;padding:8px 12px;font-size:12px;color:var(--muted,#aab8b3);background:var(--panel,#1e2625)}.motion-result-placeholder{display:grid;place-items:center;min-height:190px;padding:24px;border:1px dashed var(--border,#35423f);border-radius:12px;color:var(--muted,#aab8b3);text-align:center;line-height:1.7}.motion-secondary-tools{display:flex;align-items:center;gap:10px 16px;flex-wrap:wrap}.motion-secondary-tools .motion-upload-button{margin-left:auto}.motion-generation-settings{padding:13px 15px;border:1px solid var(--border,#35423f);border-radius:10px;margin:16px 0}.motion-generation-settings>summary{cursor:pointer;font-size:13px;font-weight:650}.motion-generation-settings>summary span{font-size:12px;font-weight:400;margin-left:10px;color:var(--muted,#aab8b3)}.motion-generation-settings[open]>summary{margin-bottom:14px}.motion-result-log{margin-bottom:0!important}.motion-core-reference{margin-top:14px}.motion-secondary-tools .motion-download{margin:0}@media(max-width:600px){.motion-secondary-tools{align-items:flex-start}.motion-secondary-tools .motion-upload-button{margin-left:0}.motion-detail .motion-preview video{min-height:140px}.motion-generation-settings>summary span{display:block;margin:6px 0 0}}
.auto-split-dialog header>button{flex-shrink:0;white-space:nowrap}
.auto-split-notice{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:14px 16px;margin:12px 0;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 45%,var(--border,#35423f));border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 7%,var(--panel,#1e2625))}.auto-split-notice p{margin:5px 0 0;font-size:13px;color:var(--muted)}.auto-split-dialog{max-width:680px}.auto-split-dialog header{display:flex;align-items:flex-start;justify-content:space-between;gap:14px}.auto-split-dialog p{line-height:1.65}.auto-split-choices{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:18px 0}.auto-split-choices button{display:grid;text-align:left;gap:7px;padding:16px;border:1px solid var(--border,#35423f);border-radius:12px;color:inherit;background:transparent}.auto-split-choices button.active{border-color:var(--accent,#81d9bd);background:color-mix(in srgb,var(--accent,#81d9bd) 10%,transparent)}.auto-split-choices small{color:var(--muted)}.auto-split-targets{display:flex;gap:8px;flex-wrap:wrap}.auto-split-targets span{padding:6px 10px;border-radius:8px;background:var(--bg,#141918);font-size:13px}@media(max-width:600px){.auto-split-choices{grid-template-columns:1fr}.auto-split-notice{align-items:stretch;flex-direction:column}}
.production-toolbar{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;padding:16px;margin-bottom:16px;background:color-mix(in srgb,var(--accent) 7%,var(--panel));border:1px solid var(--border);border-radius:14px}
.production-tabs{display:flex;gap:4px;padding:4px;border-radius:10px;background:var(--bg,#111a25);border:1px solid var(--border)}
.production-tabs button{border:1px solid transparent!important;background:transparent!important;color:var(--muted);padding:10px 18px!important;border-radius:8px;font-weight:650}
.production-tabs button.active{color:var(--text)!important;background:color-mix(in srgb,var(--accent) 22%,var(--panel))!important;border-color:var(--accent)!important}
.production-tabs button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.production-shot-state{display:flex;align-items:center;gap:10px;font-size:12px;color:var(--muted)}
.production-shot-state .locked{color:var(--warning,#d6bc87)}
.production-shot-state button{border-color:var(--warning,#d6bc87);color:var(--warning,#d6bc87)}
.production-queue-notice{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:14px 18px;border:1px solid var(--border);border-radius:12px;margin:14px 0;background:color-mix(in srgb,var(--accent) 8%,var(--panel))}
@media(max-width:700px){.production-toolbar,.production-queue-notice{align-items:stretch;flex-direction:column}.production-tabs button{flex:1;padding:10px!important}.production-shot-state{justify-content:space-between}}
.structure-toolbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:12px;margin:12px 0;border:1px solid var(--border,#35423f);border-radius:10px}.structure-toolbar strong{margin-right:8px}.structure-overlay{position:fixed;inset:0;z-index:2000;background:#000a;display:flex;align-items:center;justify-content:center;padding:20px}.structure-dialog{width:min(940px,100%);max-height:90vh;overflow:auto;box-sizing:border-box;background:var(--panel,#1e2625);color:var(--text,#eef3f1);padding:24px;border:1px solid var(--border,#35423f);border-radius:16px}.structure-dialog button{cursor:pointer}.structure-dialog button:disabled{opacity:.45;cursor:default}.structure-dialog footer{display:flex;gap:10px;justify-content:flex-end;margin-top:20px}
.motion-batch-actions button:first-child:not(.primary-btn){color:var(--accent);border:1px solid var(--accent);background:color-mix(in srgb,var(--accent) 18%,var(--panel));font-weight:650}
.motion-batch-actions button:first-child:not(.primary-btn):hover:not(:disabled){background:color-mix(in srgb,var(--accent) 30%,var(--panel));box-shadow:0 0 0 2px color-mix(in srgb,var(--accent) 15%,transparent)}
.motion-batch-actions button:first-child:not(.primary-btn):focus-visible{outline:2px solid var(--accent);outline-offset:3px}
.replan-description{flex:1}
.replan-options{margin-top:8px;max-width:780px}
.replan-options summary{cursor:pointer;font-size:13px;line-height:1.7}
.replan-options fieldset{border:0;padding:14px 0 0;margin:0;min-width:0}
.replan-options fieldset:disabled{opacity:.6}
.replan-options .replan-regroup{display:flex;align-items:center;gap:8px;margin:16px 0 6px;font-size:13px}
.replan-regroup input{width:16px;height:16px;margin:0;accent-color:var(--accent,#81d9bd)}
.export-layout-panel{margin:18px 0;padding:16px 20px;border:1px solid var(--line,#394440);border-radius:14px;background:#19211f}.export-layout-panel>summary{cursor:pointer;font-weight:600;display:flex;gap:12px;flex-wrap:wrap;align-items:center}.export-layout-panel>summary span{font-size:12px;font-weight:400}.export-layout-content{max-width:760px;margin:24px auto 8px;display:grid;gap:20px}.export-layout-context{display:grid;gap:10px;border-bottom:1px solid #394440;padding-bottom:16px}.export-layout-context label{display:grid;gap:8px}.export-layout-context select{width:100%;min-width:0}.export-layout-context p{font-size:13px;line-height:1.7}
.prompt-note-level{display:inline-block;margin-right:8px;color:var(--muted,#aab8b3);font-size:12px}.prompt-note-warning .prompt-note-level{color:#e6ba62}.current-shot-warning p{overflow-wrap:anywhere}
.video-card label.dynamic-scene-reference-toggle{display:flex;align-items:center;gap:8px;margin-top:14px}.video-card .dynamic-scene-reference-toggle input{width:16px;height:16px;margin:0;accent-color:var(--accent,#81d9bd)}.video-card :deep(.dynamic-text-mode-row){grid-template-columns:1fr}.video-card :deep(.dynamic-text-mode-row .director-strategy-options){justify-self:start}
.motion-heading,.motion-generation-bar,.motion-shot-heading{display:flex;align-items:center;justify-content:space-between;gap:18px}.motion-heading h2,.motion-shot-heading h3{margin:3px 0 7px}.motion-heading p,.motion-shot-heading p{margin:0;line-height:1.55}.motion-generation-bar{padding:15px 17px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 45%,var(--border,#35423f));border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 7%,var(--panel,#1e2625));margin-bottom:15px}.motion-generation-bar p{margin:5px 0 0;line-height:1.6}.motion-generation-bar>button{flex-shrink:0}.motion-batch-actions{display:flex;justify-content:flex-end;gap:10px;flex-shrink:0;flex-wrap:wrap}.motion-shot-heading{align-items:flex-start;margin-bottom:14px}.motion-shot-heading .readonly-badge{white-space:normal;line-height:1.5}.motion-preview{display:grid;gap:12px;margin:16px 0}.motion-preview video{display:block;width:100%;max-height:560px;background:#070b0a;border:1px solid var(--border,#35423f);border-radius:12px}.motion-download{justify-self:start;display:inline-flex;padding:9px 13px;border:1px solid var(--border,#35423f);border-radius:8px;color:var(--accent,#81d9bd);text-decoration:none}.motion-progress{padding:25px;text-align:center;border:1px solid var(--border,#35423f);border-radius:12px;background:var(--bg,#141918);color:var(--muted,#aab8b3)}.motion-progress p{margin-bottom:0}.motion-task-id{font-size:12px;overflow-wrap:anywhere}.motion-shot-actions{display:flex;gap:10px;flex-wrap:wrap;margin:15px 0}.motion-preview-note{font-size:13px;line-height:1.65}.motion-core-reference,.motion-request-review{padding:14px;border:1px solid var(--border,#35423f);border-radius:11px}.motion-core-reference .storyboard-result{margin-bottom:0}.motion-request-review p{line-height:1.65;overflow-wrap:anywhere}.motion-final-prompt{white-space:pre-wrap;color:var(--text,#eef3f1);font-size:14px}.motion-editor aside button.motion-failed{border-left:3px solid #d8aa4b}.motion-detail{min-width:0}
@media(max-width:900px){.motion-heading,.motion-generation-bar,.motion-shot-heading{align-items:flex-start;flex-direction:column}.motion-generation-bar>button,.motion-batch-actions,.motion-batch-actions button{width:100%}}
.single-shot-refresh{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin:14px 0;padding:14px 16px;border:1px solid var(--border,#35423f);border-radius:11px;background:color-mix(in srgb,var(--accent,#81d9bd) 5%,var(--panel,#1e2625))}.single-shot-refresh>div{flex:1 1 320px}.single-shot-refresh>div p{margin:5px 0 0}.single-shot-refresh>p{flex-basis:100%;margin:2px 0 0}
.prompt-warning-index{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:14px 0;padding:14px 16px;border:1px solid color-mix(in srgb,#d8aa4b 62%,var(--border,#35423f));border-radius:11px;background:color-mix(in srgb,#d8aa4b 7%,var(--panel,#1e2625))}.prompt-warning-index>div{flex:1 1 360px}.prompt-warning-index p{margin:5px 0 0;line-height:1.6}.prompt-warning-index button{display:grid;gap:3px;text-align:left;max-width:320px}.prompt-warning-index button span{font-size:12px;color:var(--muted,#aab8b3);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.prompt-warning-index button.active{border-color:#d8aa4b}.video-editor aside button.warning b{display:flex;align-items:center;justify-content:space-between;gap:6px}.video-editor aside button.warning em{font-size:11px;font-style:normal;color:#e6ba62;border:1px solid color-mix(in srgb,#d8aa4b 55%,transparent);border-radius:999px;padding:2px 6px}
.boundary-modes{display:flex;gap:4px;padding:4px;margin-top:16px;border:1px solid var(--border,#35423f);border-radius:10px;background:var(--bg,#141918);max-width:480px}.boundary-modes button{flex:1;min-width:0;padding:10px 8px;border:1px solid transparent;border-radius:7px;background:transparent;color:inherit}.boundary-modes button.active{background:color-mix(in srgb,var(--accent,#81d9bd) 16%,var(--panel,#1e2625));border-color:var(--accent,#81d9bd);color:var(--accent,#81d9bd)}.boundary-mode-help{margin:10px 0 14px;line-height:1.6;font-size:13px}.boundary-modes button:focus-visible{outline:2px solid var(--accent,#81d9bd);outline-offset:2px}.export-actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:18px;align-items:center}.export-actions a{text-decoration:none;display:inline-flex;align-items:center;justify-content:center}.video-history-panel>video{display:block;width:100%;max-height:68vh;margin-top:18px;background:#080b0c;border-radius:10px}
.video-workspace{max-width:2400px}.video-workspace .motion-detail{container-type:inline-size}.video-start{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-bottom:24px}.video-card{border:1px solid var(--border,#35423f);background:var(--panel,#1e2625);border-radius:18px;padding:24px;min-width:0}.video-card h2{margin:0 0 16px}.video-card label{display:grid;gap:8px;margin-bottom:14px}.video-card input,.video-card textarea,.video-card select{width:100%;box-sizing:border-box;color:inherit;background:var(--bg,#141918);border:1px solid var(--border,#35423f);border-radius:9px;padding:10px}.video-card textarea{resize:vertical}.video-card details{margin:14px 0}.video-card summary{cursor:pointer;margin-bottom:12px}.video-record{display:grid;text-align:left;gap:6px;width:100%;padding:14px;margin-bottom:8px}.video-project header,.video-row{display:flex;align-items:center;justify-content:space-between;gap:20px}.video-editor{display:grid;grid-template-columns:220px minmax(0,1fr);gap:24px;margin-top:20px}.video-editor aside{max-height:780px;overflow:auto}.video-editor aside button{display:grid;gap:8px;text-align:left;width:100%;padding:14px;margin:0 0 8px}.video-editor aside button.active{border-color:var(--accent,#81d9bd);background:#30443c}.video-detail fieldset{border:0;padding:0;margin:0;min-width:0}.video-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:18px;align-items:center}.video-actions select{width:auto}.video-logs{background:#101514;border-radius:10px;padding:14px;line-height:1.8;margin-top:15px;color:#9fbbb1}.video-card button{cursor:pointer}.video-card button:disabled{opacity:.4;cursor:default}@media(max-width:900px){.video-start,.video-editor{grid-template-columns:1fr}.video-editor aside{max-height:220px}.video-project header{align-items:start;flex-wrap:wrap}}
.video-stage-nav{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;margin:18px 0 22px;padding:7px;border:1px solid var(--border,#35423f);border-radius:14px;background:var(--panel,#1e2625)}
.video-stage-nav button{display:grid;grid-template-columns:auto 1fr;grid-template-rows:auto auto;column-gap:9px;align-items:center;text-align:left;min-width:0;padding:11px 13px;border:1px solid transparent;border-radius:10px;background:transparent;color:var(--muted,#aab8b3);cursor:pointer}
.video-stage-nav button>span{grid-row:1/3;display:grid;place-items:center;width:25px;height:25px;border-radius:50%;background:var(--bg,#141918);color:inherit}.video-stage-nav b{color:inherit}.video-stage-nav small{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.video-stage-nav button.done{color:var(--accent,#81d9bd)}.video-stage-nav button.current{color:var(--text,#eef3f1)}.video-stage-nav button.upcoming{opacity:.62}.video-stage-nav button.active{border-color:color-mix(in srgb,var(--accent,#81d9bd) 58%,var(--border,#35423f));background:color-mix(in srgb,var(--accent,#81d9bd) 10%,transparent);color:var(--text,#eef3f1)}
.video-history-panel{margin-top:0}.history-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:16px;margin-bottom:20px}.history-heading h2{margin:3px 0 6px}.history-heading p{margin:0}.readonly-badge{flex:0 0 auto;padding:6px 10px;border:1px solid var(--border,#35423f);border-radius:999px;color:var(--muted,#aab8b3);font-size:12px}.video-history-panel textarea{line-height:1.65;resize:vertical}.video-history-panel audio{width:min(560px,100%);margin-bottom:18px}.readonly-summary-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.subtitle-review-list{display:grid;gap:8px;max-height:440px;overflow:auto}.subtitle-review-list p{display:grid;grid-template-columns:110px minmax(0,1fr);gap:12px;margin:0;padding:10px 12px;border:1px solid var(--border,#35423f);border-radius:9px}.subtitle-review-list time{color:var(--muted,#aab8b3);font-variant-numeric:tabular-nums}
.readonly-stage-note{margin:0 0 14px;padding:10px 12px;border:1px solid var(--border,#35423f);border-radius:9px;color:var(--muted,#aab8b3);background:var(--bg,#141918)}
@media(max-width:900px){.video-stage-nav{grid-template-columns:1fr 1fr}.readonly-summary-grid{grid-template-columns:1fr 1fr}.subtitle-review-list p{grid-template-columns:1fr}}
.video-header-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px}
@media(max-width:900px){.video-header-actions{width:100%;justify-content:flex-start;flex-wrap:wrap}}
.video-workspace .video-detail{min-width:0}
.video-workspace .video-card textarea{min-height:0;height:auto;line-height:1.6}
.video-workspace .video-detail textarea{height:136px;min-height:80px;max-height:380px;overflow-y:auto}
.video-workspace .video-detail .motion-field textarea{height:88px}
.video-workspace .video-detail .video-prompt-field textarea{height:152px}
.video-workspace .video-editor{align-items:start;gap:20px}
.video-workspace .video-editor aside{min-width:0;overflow-x:hidden;overflow-y:auto;max-height:620px}
.video-workspace .video-editor aside button{box-sizing:border-box;min-width:0;max-width:100%;white-space:normal;gap:5px}
.video-workspace .video-editor aside button span{min-width:0;overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;line-height:1.5}
.video-workspace .video-row label{margin-bottom:10px}
.shot-audio-settings{display:flex;align-items:center;gap:10px;padding:8px 11px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 32%,var(--border,#35423f));border-radius:9px;background:#202c28}.shot-audio-settings>span{font-size:11px;color:var(--muted,#9fb0aa)}.video-card .shot-audio-settings label{display:flex;align-items:center;gap:6px;margin:0;white-space:nowrap;font-size:12px}.video-card .shot-audio-settings input{width:15px;height:15px;margin:0;padding:0}.shot-audio-settings label.disabled{opacity:.45}
.duration-repair-note{margin:0 0 14px;padding:9px 12px;border-left:3px solid var(--accent,#81d9bd);border-radius:0 7px 7px 0;background:color-mix(in srgb,var(--accent,#81d9bd) 6%,transparent);color:var(--muted,#aab8b3);font-size:13px;line-height:1.6}.duration-repair-note.needs-review{border-left-color:#d8b86d;background:color-mix(in srgb,#d8b86d 7%,transparent)}
.video-workspace .planning-log{margin:12px 0 0;border-top:1px solid var(--border,#35423f);padding-top:12px}
.video-workspace .planning-log summary{display:list-item;font-size:13px;margin:0}
.video-workspace .planning-log .video-logs{max-height:160px;overflow:auto;margin-top:10px;font-size:13px}
.motion-api-summary{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:11px 13px;margin-bottom:12px;border:1px solid var(--border,#35423f);border-radius:10px;background:var(--panel,#1e2625)}.motion-api-summary span{color:var(--muted,#aab8b3);margin-right:auto}.motion-api-summary button{padding:6px 10px}
.video-workspace .video-source-summary audio{height:36px;max-width:100%}
.video-workspace .video-actions{border-top:1px solid var(--border,#35423f);padding-top:14px;margin-top:12px}
.video-boundary-editor{margin:18px 0 6px;padding:16px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 55%,var(--border,#35423f));border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 6%,var(--bg,#141918))}.video-boundary-editor>header,.video-boundary-editor>footer,.video-boundary-listen,.video-boundary-grid article>div{display:flex;align-items:center;justify-content:space-between;gap:12px}.video-boundary-editor>header p{margin:5px 0 0}.video-boundary-editor>footer{justify-content:flex-end;margin-top:14px;padding-top:13px;border-top:1px solid var(--border,#35423f)}.video-boundary-slider{margin:16px 0!important;padding:12px;border:1px solid var(--border,#35423f);border-radius:9px;background:var(--panel,#1e2625)}.video-boundary-slider input{padding:0!important;accent-color:var(--accent,#81d9bd)}.video-boundary-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}.video-boundary-grid article{min-width:0;padding:14px;border:1px solid var(--border,#35423f);border-radius:10px;background:var(--panel,#1e2625)}.video-boundary-grid article span{color:var(--muted,#aab8b3);font-variant-numeric:tabular-nums}.video-boundary-grid article p{margin:9px 0;line-height:1.65;overflow-wrap:anywhere}.video-boundary-grid article button{margin-top:7px}.video-boundary-listen{justify-content:flex-start;flex-wrap:wrap;margin-top:12px}.video-boundary-listen span{margin-left:auto;color:var(--muted,#aab8b3);font-size:13px;font-variant-numeric:tabular-nums}
.video-workspace .shot-subtitles{margin:0 0 18px;padding:14px 16px;border:1px solid var(--border,#35423f);border-radius:10px;background:color-mix(in srgb,var(--panel,#1e2625) 72%,var(--bg,#141918))}
.video-workspace .shot-subtitles summary{margin:0;font-weight:700}.video-workspace .shot-subtitles[open] summary{margin-bottom:9px}.video-workspace .shot-subtitles p{margin:5px 0;line-height:1.65}
.video-workspace .video-next-stage{display:flex;align-items:center;justify-content:space-between;gap:18px;margin:16px 0 4px;padding:14px 16px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 52%,var(--border,#35423f));border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 9%,var(--panel,#1e2625))}.video-workspace .video-next-stage p{margin:5px 0 0;color:var(--muted,#aab8b3);line-height:1.55}.video-workspace .video-next-stage span{flex:0 0 auto;padding:8px 11px;border-radius:8px;background:var(--bg,#141918);color:var(--muted,#aab8b3);font-size:13px}
.video-workspace .storyboard-result{display:grid;place-items:center;min-height:180px;margin:0 0 18px;border:1px solid var(--border,#35423f);border-radius:12px;overflow:hidden;background:#080d0c;text-align:center}.video-workspace .storyboard-result img{display:block;width:100%;max-height:520px;object-fit:contain}.video-workspace .storyboard-result.failed{padding:18px;border-color:#85504f;color:#ffaaa7}.video-workspace .storyboard-result.running{padding:18px;color:var(--accent,#81d9bd)}
.storyboard-edit-tools{margin-top:14px;padding:16px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 38%,var(--border,#35423f));border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 6%,var(--bg,#141918))}.storyboard-edit-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}.storyboard-edit-heading p{margin:5px 0 0}.storyboard-edit-heading select{width:auto;min-width:150px;padding:8px 10px;color:inherit;background:var(--bg,#141918);border:1px solid var(--border,#35423f);border-radius:8px}.storyboard-reference-list,.storyboard-edit-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:13px}.storyboard-reference-list button.active{border-color:var(--accent,#81d9bd);background:color-mix(in srgb,var(--accent,#81d9bd) 18%,var(--panel,#1e2625));color:var(--text,#eef3f1)}.file-action{display:inline-flex!important;align-items:center;justify-content:center;width:auto!important;margin:0!important;padding:8px 12px;border:1px solid var(--border,#35423f);border-radius:8px;background:var(--panel,#1e2625);cursor:pointer}.file-action input{display:none}.image-edit-status{margin:12px 0 0;padding:9px 11px;border-radius:8px;background:var(--panel,#1e2625);color:var(--muted,#aab8b3)}.image-edit-status.running{color:var(--accent,#81d9bd)}.image-edit-status.failed{color:#ffaaa7}
.storyboard-reference-library{margin-top:14px;padding:13px;border:1px solid var(--border,#35423f);border-radius:11px;background:var(--bg,#141918)}.reference-library-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}.reference-library-heading p{margin:4px 0 0}.reference-library-heading>div:last-child{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}.storyboard-reference-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(165px,1fr));gap:10px;margin-top:12px}.reference-image-card{position:relative;min-width:0;border:1px solid var(--border,#35423f);border-radius:10px;overflow:hidden;background:var(--panel,#1e2625)}.reference-image-card.active{border-color:var(--accent,#81d9bd);box-shadow:0 0 0 2px color-mix(in srgb,var(--accent,#81d9bd) 22%,transparent)}.reference-image-card>button:first-child{display:grid;width:100%;height:100%;padding:0;border:0;border-radius:0;background:transparent;text-align:left;overflow:hidden}.reference-image-card img{display:block;width:100%;height:112px;object-fit:cover;background:#080d0c}.reference-image-card span{display:grid;gap:3px;padding:9px 10px 5px;min-width:0}.reference-image-card b,.reference-image-card small{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.reference-image-card small{color:var(--muted,#aab8b3);font-size:11px}.reference-image-card em{margin:0 10px 10px;padding:4px 7px;border-radius:6px;background:var(--bg,#141918);color:var(--muted,#aab8b3);font-size:11px;font-style:normal;justify-self:start}.reference-image-card.active em{background:color-mix(in srgb,var(--accent,#81d9bd) 18%,var(--bg,#141918));color:var(--accent,#81d9bd)}.reference-card-delete{position:absolute;top:7px;right:7px;min-height:26px!important;padding:4px 7px!important;border-color:#7b4646!important;background:#241817dd!important;color:#ffb3af!important;font-size:11px!important}.reference-library-empty{grid-column:1/-1;margin:0;padding:18px;text-align:center;color:var(--muted,#aab8b3);border:1px dashed var(--border,#35423f);border-radius:8px}
.video-workspace .scene-reference-assets{margin:18px 0 0;padding:16px;border:1px solid var(--border,#35423f);border-radius:12px;background:color-mix(in srgb,var(--accent,#81d9bd) 4%,var(--bg,#141918))}.scene-reference-assets>summary{margin-bottom:0}.scene-reference-assets>summary>.muted{display:inline-block;margin-left:12px;font-size:13px}.scene-reference-assets[open]>summary{margin-bottom:14px}.scene-reference-heading{display:flex;align-items:flex-start;justify-content:space-between;gap:20px}.scene-reference-heading p{margin:0 0 8px;line-height:1.6}.scene-reference-heading>button{flex:0 0 auto}.scene-cost-note{font-size:13px;margin:5px 0 12px}.scene-assets-grid{display:grid;gap:12px}.video-card .scene-asset-card{margin:0;padding:12px;border:1px solid var(--border,#35423f);border-radius:10px;background:var(--panel,#1e2625)}.scene-asset-card>summary{display:flex;align-items:center;gap:12px;margin:0}.scene-asset-card[open]>summary{margin-bottom:14px}.scene-asset-card>summary>img,.scene-thumbnail-placeholder{display:block;flex:0 0 76px;width:76px;height:50px;object-fit:cover;border:1px solid var(--border,#35423f);border-radius:6px;background:#080d0c}.scene-thumbnail-placeholder{display:grid;place-items:center;color:var(--muted,#aab8b3);font-size:12px}.scene-asset-card summary small{display:block;margin-top:5px}.scene-asset-state{margin-left:auto;color:var(--muted,#aab8b3);font-size:12px;white-space:nowrap}.scene-asset-card summary::after{content:'⌄';color:var(--muted,#aab8b3);font-size:20px}.scene-asset-card[open] summary::after{transform:rotate(180deg)}.scene-asset-card .storyboard-result img{max-height:360px}.scene-asset-card textarea{min-height:100px;max-height:360px}.shot-scene-reference{display:flex;align-items:center;gap:14px;padding:12px;margin:0 0 16px;border:1px solid var(--border,#35423f);border-radius:10px;background:color-mix(in srgb,var(--accent,#81d9bd) 5%,var(--bg,#141918))}.shot-scene-reference>img{display:block;width:112px;height:72px;object-fit:cover;border-radius:7px;flex:0 0 auto}.shot-scene-reference p{margin:5px 0;line-height:1.5;font-size:13px}.video-card label.scene-reference-toggle{display:flex;align-items:center;gap:8px;margin:8px 0 0;font-size:13px}.video-card .scene-reference-toggle input{width:15px;height:15px;margin:0;accent-color:var(--accent,#81d9bd)}
@media(max-width:900px){.video-workspace .video-editor aside{max-height:240px}}
@media(max-width:900px){.video-workspace .video-next-stage{align-items:flex-start;flex-direction:column}.storyboard-edit-heading{flex-direction:column}.storyboard-edit-heading select{width:100%}.scene-reference-heading{flex-direction:column;gap:8px}.scene-reference-assets>summary>.muted{display:block;margin:7px 0 0}.shot-scene-reference{align-items:flex-start}.shot-scene-reference>img{width:88px;height:60px}.scene-asset-state{display:none}.video-boundary-grid{grid-template-columns:1fr}.video-boundary-listen span{width:100%;margin-left:0}.video-boundary-editor>header{align-items:flex-start}}
.motion-narration-audio{display:none}.motion-audio-toggle{justify-self:start;display:flex;align-items:center;gap:8px}.motion-audio-toggle input{width:auto;margin:0}
.export-audio-option{display:flex;align-items:flex-start;gap:10px;margin:16px 0;padding:12px 14px;border:1px solid var(--border,#35423f);border-radius:10px;background:#1d2825}.export-audio-option input{width:17px;height:17px;margin:2px 0 0}.export-audio-option span{display:grid;gap:3px}.export-audio-option small{color:var(--muted,#aab8b3);line-height:1.5}
.motion-heading-actions{display:flex;align-items:center;justify-content:flex-end;gap:10px;flex-wrap:wrap}
.motion-upload-button{display:inline-flex;align-items:center;padding:9px 13px;border:1px solid var(--border,#35423f);border-radius:8px;cursor:pointer;font-size:13px;color:var(--text,#eef3f1);background:var(--panel,#1e2625)}.motion-upload-button:hover{border-color:var(--accent,#81d9bd)}.motion-upload-button.disabled{opacity:.5;cursor:not-allowed}.motion-upload-button input{display:none}.motion-history{padding:14px;border:1px solid var(--border,#35423f);border-radius:11px;margin:14px 0}.motion-history>summary{cursor:pointer;font-weight:700}.motion-history-list{display:grid;gap:10px;margin-top:12px}.motion-history-row{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:12px;align-items:center;padding:12px;border:1px solid var(--border,#35423f);border-radius:9px;background:var(--bg,#141918)}.motion-history-row>span{display:grid;gap:4px}.motion-history-row small{color:var(--muted,#aab8b3)}.motion-history-row video{grid-column:1/-1;width:100%;max-height:480px;background:#070b0a;border-radius:8px}.motion-history-row .actions{display:flex;gap:8px;flex-wrap:wrap}
.reference-image-card img{height:128px;object-fit:contain}
</style>
<style scoped>
/* Dynamic workspace: persistent navigation, bounded previews and a single reading column. */
.video-workspace{max-width:2400px;margin-inline:auto;padding-bottom:40px;--workspace-gap:24px}
.workspace-project-heading{display:flex;align-items:center;justify-content:space-between;gap:20px;margin-bottom:18px}.workspace-project-heading h1{margin:4px 0;font-size:25px;line-height:1.35;overflow-wrap:anywhere}.workspace-project-heading .eyebrow{margin:0;font-size:11px;letter-spacing:.12em;color:var(--muted)}.workspace-project-actions{display:flex;align-items:center;justify-content:flex-end;gap:8px;flex-wrap:wrap;flex-shrink:0}.workspace-draft{font-size:12px;color:#e6ba62}
.video-stage-nav{position:sticky;top:12px;z-index:15;margin:0 0 24px;box-shadow:0 8px 24px #0002;background:var(--panel,#1e2625)}.video-stage-nav button{padding:10px;transition:background .15s,border-color .15s}.video-stage-nav button:hover{background:color-mix(in srgb,var(--accent,#81d9bd) 7%,transparent)}.video-stage-nav b{font-size:13px}.video-stage-nav small{font-size:10px;margin-top:3px}
.workspace-stage-heading{display:flex;justify-content:space-between;align-items:center;gap:18px;margin-bottom:18px}.workspace-stage-heading h2{margin:0 0 6px;font-size:20px}.workspace-stage-heading p{margin:0;font-size:13px;line-height:1.65}.video-card{padding:22px;border-radius:14px}.video-card .muted{line-height:1.65}.video-workspace button:focus-visible,.video-workspace summary:focus-visible{outline:2px solid var(--accent,#81d9bd);outline-offset:3px}.video-workspace button{min-height:36px}.video-workspace .video-editor{grid-template-columns:248px minmax(0,1fr);gap:var(--workspace-gap);padding-top:20px;border-top:1px solid var(--border,#35423f)}
.video-workspace .video-editor>.shot-navigator{max-height:calc(100vh - 132px);overflow:hidden}.video-detail{background:color-mix(in srgb,var(--bg,#141918) 25%,transparent);padding:20px;border:1px solid var(--border,#35423f);border-radius:12px}.shot-local-navigation{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:16px}.shot-local-navigation strong{font-size:14px}.shot-local-navigation strong span{font-weight:400;color:var(--muted);font-size:12px}.shot-local-navigation>div{display:flex;gap:6px}.shot-local-navigation button{font-size:12px;padding:6px 10px;min-height:30px}
.video-workspace .shot-subtitles{padding:12px 14px;margin-bottom:16px;font-size:13px;background:var(--panel,#1e2625)}.shot-subtitles[open]{max-height:230px;overflow:auto}.video-workspace .shot-subtitles p{line-height:1.8}.video-workspace .storyboard-result{min-height:120px;background:#0c100f}.video-workspace .storyboard-result img{max-height:min(56vh,560px);width:100%;object-fit:contain}.motion-preview video{max-height:58vh;min-height:180px}.video-workspace .video-detail label{font-size:13px;line-height:1.5}.video-workspace .video-detail textarea{font-size:13px;line-height:1.8;padding:12px;min-height:96px;height:148px}.video-workspace .video-detail .motion-field textarea{height:112px}.video-workspace .video-detail .video-prompt-field textarea{height:160px}.video-workspace .video-detail input{font-size:13px}.video-row{flex-wrap:wrap}.video-row>p{margin-left:auto;font-size:12px}
.motion-heading{padding-bottom:15px;margin-bottom:14px;border-bottom:1px solid var(--border,#35423f)}.motion-heading .eyebrow{display:none}.motion-heading h2{font-size:16px}.motion-heading p{font-size:12px}.motion-generation-bar{padding:14px;gap:16px}.motion-generation-bar strong{font-size:14px}.motion-generation-bar p{font-size:12px;max-width:580px}.motion-batch-actions button{font-size:13px;white-space:nowrap}.motion-shot-heading{flex-direction:column;gap:12px}.motion-shot-heading h3{font-size:16px}.motion-shot-heading p{font-size:13px}.motion-heading-actions{width:100%;justify-content:flex-start;gap:8px}.motion-heading-actions .readonly-badge{margin-right:auto}.motion-heading-actions button,.motion-upload-button{font-size:12px}.motion-preview{grid-template-columns:minmax(0,1fr) auto;align-items:center}.motion-preview video{grid-column:1/-1}.video-card label.motion-audio-toggle{display:flex;align-items:center;margin:0;gap:8px}.video-card .motion-audio-toggle input{width:16px;height:16px;padding:0;accent-color:var(--accent,#81d9bd)}.motion-download{font-size:12px;padding:7px 10px}.motion-task-id{font-size:11px}.motion-preview-note{font-size:12px;line-height:1.7}.motion-core-reference,.motion-request-review,.motion-history{font-size:13px;background:var(--panel,#1e2625)}
.video-workspace .planning-log{padding:10px 12px;border:1px solid var(--border,#35423f);border-radius:8px;margin:12px 0;background:var(--bg,#141918)}.video-workspace .planning-log .video-logs{max-height:120px;line-height:1.7;font-size:12px}.video-workspace .video-source-summary{display:flex;align-items:center;justify-content:space-between;gap:16px;padding-bottom:14px;margin-bottom:16px;border-bottom:1px solid var(--border,#35423f)}.video-source-summary p{font-size:12px;margin:0}.video-source-summary audio{width:290px;flex-shrink:0}.video-project>header h2{font-size:16px;margin:0 0 6px}.video-project>header p{font-size:12px;margin:0}.video-header-actions{flex-wrap:wrap}.video-workspace .video-next-stage{font-size:13px}.video-next-stage button{font-size:13px;flex-shrink:0}.video-workspace .scene-reference-assets{padding:12px;font-size:13px}.readonly-stage-note{font-size:12px;line-height:1.6}.storyboard-edit-tools,.single-shot-refresh{font-size:13px}.single-shot-refresh button,.storyboard-edit-actions button{font-size:12px}.prompt-warning-index{font-size:13px}.prompt-warning-index>button{max-width:200px}.export-preview-switch{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:14px}.export-preview-switch button.active{background:color-mix(in srgb,var(--accent,#81d9bd) 12%,var(--panel,#1e2625));border-color:var(--accent,#81d9bd);color:var(--accent,#81d9bd)}.export-preview-switch span{font-size:12px;margin-left:auto}.video-history-panel>video{margin-top:0;max-height:62vh}.video-card label.export-audio-option{display:flex;gap:10px}.video-card .export-audio-option input{width:17px;flex-shrink:0}
@media(min-width:1500px){.video-workspace .video-editor{grid-template-columns:270px minmax(0,1fr)}.video-detail{padding:24px}}
@media(max-width:1100px){.workspace-project-heading{align-items:flex-start}.workspace-project-actions{max-width:280px}.motion-generation-bar{align-items:flex-start;flex-direction:column}.motion-batch-actions{width:100%}.video-workspace .video-editor{grid-template-columns:210px minmax(0,1fr);gap:16px}.video-detail{padding:14px}}
@media(max-width:900px){.video-stage-nav{top:0;display:flex;overflow-x:auto;gap:4px;padding:5px;border-radius:10px}.video-stage-nav button{flex:0 0 125px}.video-workspace .video-editor{grid-template-columns:1fr}.video-workspace .video-editor>.shot-navigator{max-height:none}.workspace-project-heading{flex-direction:column;gap:10px}.workspace-project-actions{max-width:none;justify-content:flex-start}.video-card{padding:16px}.video-workspace .video-source-summary{align-items:flex-start;flex-direction:column;gap:8px}.motion-preview{grid-template-columns:1fr}.motion-download{justify-self:start}.motion-batch-actions button{width:auto;flex:1}.video-next-stage button{width:100%}.workspace-stage-heading .readonly-badge{display:none}.video-workspace .shot-subtitles{max-height:260px}.motion-history-row{grid-template-columns:1fr}.export-preview-switch span{width:100%;margin:4px 0}.video-row>p{margin-left:0}}
@media(prefers-reduced-motion:reduce){.video-workspace *{transition:none!important;scroll-behavior:auto!important}}
.auto-pilot-status{display:flex;align-items:center;gap:12px;margin:-4px 0 18px;padding:11px 14px;border:1px solid color-mix(in srgb,var(--accent,#81d9bd) 42%,var(--border,#35423f));border-radius:10px;background:color-mix(in srgb,var(--accent,#81d9bd) 7%,var(--panel,#1e2625))}.auto-pilot-dot{width:9px;height:9px;flex:0 0 auto;border-radius:50%;background:var(--accent,#81d9bd);box-shadow:0 0 0 5px color-mix(in srgb,var(--accent,#81d9bd) 14%,transparent)}.auto-pilot-status strong{font-size:13px}.auto-pilot-status p{margin:3px 0 0;color:var(--muted,#aab8b3);font-size:11px}
</style>
<style scoped>
/* 分镜与动态制作：吸顶配音条 + 制作进度；镜头列表 / 当前镜头 / 文案与项目设置三栏。颜色全部来自主题。 */
.video-stage-nav{position:static!important;box-shadow:none}
.dv-root{--dv-line:color-mix(in srgb,var(--ocv-text,#eef3f1) 13%,transparent);--dv-soft:color-mix(in srgb,var(--ocv-text,#eef3f1) 5%,transparent);--dv-accent-soft:color-mix(in srgb,var(--ocv-accent,#81d9bd) 14%,var(--ocv-panel,#1e2625));--dv-top:150px;container-type:inline-size}
.dv-deck{position:sticky;top:0;z-index:12;display:grid;gap:8px;margin:0 0 14px}
.dv-transport{display:grid;grid-template-columns:auto auto minmax(0,1fr);align-items:center;gap:14px;padding:10px 14px;border:1px solid var(--dv-line);border-radius:14px;background:color-mix(in srgb,var(--ocv-panel,#1e2625) 92%,transparent);backdrop-filter:blur(10px);box-shadow:0 10px 30px color-mix(in srgb,var(--ocv-bg,#141918) 60%,transparent)}
.video-workspace .dv-play{width:44px;height:44px;min-height:0;border-radius:50%;display:grid;place-items:center;padding:0;border:0;background:var(--ocv-accent,#81d9bd);color:var(--ocv-bg,#141918);cursor:pointer;box-shadow:0 6px 18px color-mix(in srgb,var(--ocv-accent,#81d9bd) 30%,transparent)}
.dv-play svg{width:21px;height:21px;fill:currentColor}
.dv-clock{display:grid;font-variant-numeric:tabular-nums;white-space:nowrap;min-width:0}.dv-clock b{font-size:17px}.dv-clock span{color:var(--ocv-muted,#aab8b3);font-size:12px}.dv-clock small{font-size:10px;color:var(--ocv-muted,#aab8b3);max-width:160px;overflow:hidden;text-overflow:ellipsis}
.dv-track{position:relative;display:block;height:48px;cursor:pointer;touch-action:none;border-radius:8px;outline-offset:3px;min-width:0}
.dv-span{position:absolute;top:0;bottom:0;border-radius:6px;overflow:hidden;opacity:.6;outline:2px solid transparent;outline-offset:-2px;border-bottom:3px solid var(--dv-line);background:var(--dv-soft)}
.dv-span img{width:100%;height:100%;object-fit:cover;display:block;pointer-events:none}
.dv-transport.is-portrait .dv-track{height:112px}.dv-transport.is-portrait .dv-span img{object-position:center 30%}
.dv-span b{position:absolute;left:5px;top:3px;font-size:10px;color:#fff;text-shadow:0 1px 2px #000}
.dv-span.is-current{opacity:1;outline-color:var(--ocv-accent,#81d9bd)}
.dv-span.t-ok{border-bottom-color:var(--ocv-accent,#81d9bd)}.dv-span.t-run{border-bottom-color:var(--ocv-accent,#81d9bd);animation:dv-blink 1.4s infinite}.dv-span.t-bad{border-bottom-color:var(--ocv-danger,#ed9292)}.dv-span.t-warn{border-bottom-color:var(--ocv-warning,#d6bc87)}.dv-span.t-static{border-bottom-color:color-mix(in srgb,var(--ocv-text,#eef3f1) 35%,transparent)}
@keyframes dv-blink{50%{opacity:.35}}
.dv-playhead{position:absolute;top:-5px;bottom:-5px;width:2px;margin-left:-1px;background:var(--ocv-text,#eef3f1);border-radius:2px;pointer-events:none;box-shadow:0 0 0 1px var(--ocv-bg,#141918)}
.dv-audio{display:none}
.dv-loading{font-style:normal;margin-left:8px;color:var(--ocv-accent,#81d9bd)}
.dv-bar{display:flex;align-items:center;gap:10px 16px;flex-wrap:wrap;padding:10px 14px;border-radius:12px;border:1px solid var(--dv-line);background:color-mix(in srgb,var(--ocv-panel,#1e2625) 94%,transparent);backdrop-filter:blur(10px)}
.dv-bar.is-running{border-color:color-mix(in srgb,var(--ocv-accent,#81d9bd) 45%,transparent);background:color-mix(in srgb,var(--dv-accent-soft) 94%,transparent)}
.dv-bar.is-ready{border-color:color-mix(in srgb,var(--ocv-accent,#81d9bd) 45%,transparent)}
.dv-bar-text{flex:1;min-width:240px;display:flex;align-items:center;gap:6px 10px;flex-wrap:wrap;font-size:13px}.dv-bar-text small{flex-basis:100%;color:var(--ocv-muted,#aab8b3);font-size:11px;line-height:1.5}
.dv-counts{display:flex;gap:6px;flex-wrap:wrap}
.video-workspace .dv-counts .dv-jump{font-size:11px;line-height:1.4;min-height:0;padding:2px 9px!important;border-radius:999px;border:1px solid color-mix(in srgb,var(--ocv-danger,#ff8f8f) 45%,transparent)!important;background:color-mix(in srgb,var(--ocv-danger,#ff8f8f) 12%,transparent)!important;color:var(--ocv-danger,#ff8f8f)!important;cursor:pointer;white-space:nowrap}.video-workspace .dv-counts .dv-jump:hover{background:color-mix(in srgb,var(--ocv-danger,#ff8f8f) 22%,transparent)!important}
.video-workspace .dv-counts em,.video-workspace .dv-used{font-style:normal;font-size:11px;padding:2px 7px;border-radius:999px;background:var(--dv-soft);color:var(--ocv-muted,#aab8b3);white-space:nowrap}
.video-workspace .dv-counts em.t-ok{color:var(--ocv-accent,#81d9bd);background:color-mix(in srgb,var(--ocv-accent,#81d9bd) 13%,transparent)}
.video-workspace .dv-counts em.t-run{color:var(--ocv-accent,#81d9bd);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--ocv-accent,#81d9bd) 45%,transparent)}
.video-workspace .dv-counts em.t-bad{color:var(--ocv-danger,#ed9292);background:color-mix(in srgb,var(--ocv-danger,#ed9292) 13%,transparent)}
.video-workspace .dv-counts em.t-warn{color:var(--ocv-warning,#d6bc87);background:color-mix(in srgb,var(--ocv-warning,#d6bc87) 14%,transparent)}
.dv-progress{width:160px;height:6px;border-radius:9px;background:var(--dv-line);overflow:hidden}.dv-progress i{display:block;height:100%;background:var(--ocv-accent,#81d9bd);transition:width .4s}
.dv-bar-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:flex-end}
.dv-bar-actions button{white-space:nowrap}
/* grid */
.dv-grid{display:grid;grid-template-columns:1fr;gap:16px;align-items:start;margin-top:14px}
.dv-center{display:grid;gap:12px;min-width:0}
.dv-head{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.dv-nav{display:flex;gap:4px}.video-workspace .dv-nav button{width:34px;height:34px;min-height:0;padding:0}
.dv-where{display:flex;align-items:baseline;gap:6px;flex-wrap:wrap;flex:1;min-width:0}.dv-where b{font-size:18px}.dv-where span,.dv-where small{color:var(--ocv-muted,#aab8b3);font-size:12px}.dv-where small{margin-left:8px;font-variant-numeric:tabular-nums}
.dv-lock{font-size:12px;color:var(--ocv-muted,#aab8b3)}.dv-lock.on{color:var(--ocv-warning,#d6bc87)}
.dv-adoption{display:flex;align-items:center;gap:12px 18px;flex-wrap:wrap;padding:12px 14px;border-radius:12px;border:1px solid color-mix(in srgb,var(--ocv-accent,#81d9bd) 30%,transparent);background:linear-gradient(100deg,var(--dv-accent-soft),var(--ocv-panel,#1e2625) 65%)}
.dv-adoption>div:first-child{flex:1;min-width:220px;display:grid;gap:2px}.dv-adoption small{color:var(--ocv-muted,#aab8b3);font-size:12px}
.dv-seg{display:flex;gap:4px;padding:4px;border-radius:10px;background:color-mix(in srgb,var(--ocv-bg,#141918) 50%,var(--ocv-panel,#1e2625));flex-wrap:wrap}
.video-workspace .dv-seg button{display:flex;align-items:center;gap:6px;border:1px solid transparent;background:none;color:var(--ocv-muted,#aab8b3);padding:7px 12px;border-radius:8px;min-height:0;cursor:pointer;font-size:13px;white-space:nowrap}
.dv-seg button i{font-style:normal;font-size:10px}.dv-seg button small{font-size:11px;color:var(--ocv-warning,#d6bc87)}
.video-workspace .dv-seg button.on{background:var(--ocv-accent,#81d9bd);color:var(--ocv-bg,#141918);font-weight:600}.dv-seg button.on small{color:inherit}
.dv-seg button:disabled{opacity:.45;cursor:not-allowed}
.dv-tabs{display:flex;gap:2px;border-bottom:1px solid var(--dv-line);overflow-x:auto}
.video-workspace .dv-tabs button{display:flex;align-items:center;gap:8px;border:0;border-bottom:2px solid transparent;background:none;color:var(--ocv-muted,#aab8b3);padding:10px 14px;min-height:0;border-radius:0;white-space:nowrap;cursor:pointer;font-size:13px}
.video-workspace .dv-tabs button.active{color:var(--ocv-text,#eef3f1);border-bottom-color:var(--ocv-accent,#81d9bd);font-weight:600}
.video-workspace .dv-used{color:var(--ocv-accent,#81d9bd);background:color-mix(in srgb,var(--ocv-accent,#81d9bd) 13%,transparent);font-weight:500}
.dv-center .shot-local-navigation{display:none}
.dv-center .video-detail{padding:16px}
.dv-card{border:1px solid var(--dv-line);border-radius:12px;background:var(--ocv-panel,#1e2625);padding:14px 16px;min-width:0}
.dv-card>header{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:10px}.dv-card>header small{color:var(--ocv-muted,#aab8b3);font-size:12px}
.dv-script{margin:0 0 6px;font-size:14px;line-height:1.8}
.dv-project-settings dl{display:grid;grid-template-columns:auto 1fr;gap:8px 12px;margin:0;font-size:13px}.dv-project-settings dt{color:var(--ocv-muted,#aab8b3)}.dv-project-settings dd{margin:0;display:flex;gap:8px;justify-content:space-between;align-items:baseline;min-width:0}.dv-project-settings dd span{overflow-wrap:anywhere}
.video-workspace .dv-link{background:none;border:0;padding:0;min-height:0;color:var(--ocv-accent,#81d9bd);cursor:pointer;font-size:12px;white-space:nowrap}.dv-link:hover:not(:disabled){text-decoration:underline;text-underline-offset:3px}.dv-link:disabled{opacity:.45}
.dv-project-strip{display:flex;align-items:center;gap:6px 10px;flex-wrap:wrap;padding:6px 10px;border:1px solid var(--dv-line);border-radius:10px;background:color-mix(in srgb,var(--ocv-panel,#1e2625) 70%,transparent);font-size:12px;min-width:0}
.dv-project-strip>b{font-size:12px;color:var(--ocv-muted,#aab8b3);font-weight:600}
.dv-chip{display:inline-flex;align-items:baseline;gap:6px;min-width:0;max-width:min(360px,100%);padding:3px 9px;border-radius:999px;background:color-mix(in srgb,var(--ocv-bg,#141918) 55%,transparent)}
.dv-chip>small{color:var(--ocv-muted,#aab8b3);font-size:11px;flex:0 0 auto}.dv-chip>span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.dv-chip>.dv-link{flex:0 0 auto}
.dv-project-strip>.dv-corner-btn{margin-left:auto}
.video-workspace .dv-corner-btn{background:none;border:0;padding:4px 0;min-height:0;font-size:12px;color:var(--ocv-muted,#aab8b3);cursor:pointer}.video-workspace .dv-corner-btn:hover:not(:disabled){color:var(--ocv-accent,#81d9bd);text-decoration:underline;text-underline-offset:3px}.dv-corner-btn:disabled{opacity:.4}
.dv-settings-overlay{position:fixed;inset:0;z-index:1900;background:#000a;display:flex;justify-content:flex-end}
.dv-settings{width:min(760px,100%);height:100dvh;display:flex;flex-direction:column;background:var(--ocv-panel,#1e2625);color:var(--ocv-text,#eef3f1);border-left:1px solid var(--dv-line);box-shadow:-20px 0 60px #0006}
.dv-settings>header{display:flex;align-items:flex-start;justify-content:space-between;gap:16px;padding:20px 24px;border-bottom:1px solid var(--dv-line)}.dv-settings>header>div{display:grid;gap:4px}.dv-settings>header b{font-size:18px}.dv-settings>header small{color:var(--ocv-muted,#aab8b3);font-size:12px;line-height:1.6}
.video-workspace .dv-settings>header button{background:none;border:0;font-size:24px;padding:0 6px;min-height:0;color:inherit}
.dv-settings-body{flex:1;overflow:auto;padding:20px 24px;display:grid;gap:22px;align-content:start}
@container (max-width:620px){.dv-deck{position:static}.dv-progress{display:none}.dv-where small{margin-left:0}}
@container (max-width:760px){.dv-transport{grid-template-columns:auto auto}.dv-track{grid-column:1/-1}}
@container (min-width:900px){
 .dv-grid{grid-template-columns:250px minmax(0,1fr)}
 .dv-grid :deep(.shot-navigator){position:sticky;top:var(--dv-top);max-height:calc(100vh - var(--dv-top) - 16px)}
}
@container (min-width:1560px){
 .dv-grid{grid-template-columns:270px minmax(0,1fr)}
}
@container (min-width:2000px){.dv-grid{grid-template-columns:300px minmax(0,1fr);gap:20px}}
@media(prefers-reduced-motion:reduce){.dv-span.t-run{animation:none}}
</style>
<style scoped>
.planning-recovery{flex-direction:column;align-items:stretch;gap:10px}
.planning-recovery-head{display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.planning-recovery-head>div{flex:1 1 320px;min-width:0}
.planning-recovery-head p{margin:2px 0 0}
.planning-recovery .planning-recovery-head>button{margin-left:auto}
.planning-recovery-row{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px}
.planning-recovery-row>small{flex:0 0 auto;opacity:.75;margin-right:4px}
.planning-recovery-shot{display:inline-flex;flex-wrap:wrap;gap:6px;padding-right:6px}
.planning-recovery .planning-recovery-row button{margin-left:0;padding:5px 10px}
.planning-recovery .planning-recovery-row .planning-recovery-chip{padding:3px 8px;min-width:34px;font-variant-numeric:tabular-nums}
</style>
