<script setup>
import CloudImageChannel from './CloudImageChannel.vue'
import { APIZN_SIZES, apiznRatio } from '../cloudImageSizes'
import CloudImageQuality from './CloudImageQuality.vue'
import {ref,computed,reactive,onMounted,onUnmounted,watch} from 'vue'
import {requestJSON} from '../api'
import {isRhProfile,isRhPreset,rhLabels} from '../serviceDraft'
const props=defineProps({initialPreset:Object})
const emit=defineEmits(['preset-consumed'])
const prompt=ref(''),provider=ref('custom'),method=ref('running'),size=ref('1280x720'),profileId=ref(''),profiles=ref([]),ratio=ref('2:1'),resolution=ref(''),refs=ref([null,null,null,null]),items=ref([]),error=ref(''),busy=ref(false),preview=ref('')
const cloudImageForm=reactive({size,method,ratio,image_resolution:resolution})
const running=computed(()=>items.value.some(x=>['running','queued'].includes(x.status)))
const selectedProfile=computed(()=>profiles.value.find(x=>x.id===profileId.value)||null)
const rhModel=ref('profile'), transparentBackground=ref(false)
const canUseRhPreset=computed(()=>provider.value==='custom' && isRhProfile(selectedProfile.value))
const activeRh=computed(()=>canUseRhPreset.value && isRhPreset(rhModel.value))
const flare=computed(()=>activeRh.value && rhModel.value==='flare_2_6')
// Reset overrides when changing accounts/channels; synchronous so history reuse can restore them afterwards.
watch([provider,profileId,canUseRhPreset],()=>{rhModel.value='profile';transparentBackground.value=false},{flush:'sync'})
watch(rhModel,model=>{if(!isRhPreset(model))transparentBackground.value=false},{flush:'sync'})
const url=(id,name='result.png')=>`/api/image-studio/${id}/files/${name}`
let timer
const loginNeeded = item => String(item?.message || '').includes('[CLOUD_LOGIN_REQUIRED]')
const recoverable = item => !!item.remote_task_id && ['failed','awaiting_result','paused'].includes(item.status)
async function resumeImage(item) {
 busy.value = true
 try { await requestJSON('/api/image-studio/'+item.id+'/resume', {method:'POST'}); await refresh() }
 catch(e) { error.value = e.message; if(e.status===401) requestCloudLogin() }
 finally { busy.value = false }
}
function requestCloudLogin() { window.dispatchEvent(new Event('ocv-cloud-login-required')) }
async function cancelQueue(item){try{await requestJSON('/api/image-studio/'+item.id+'/cancel-queue',{method:'POST'});await refresh()}catch(e){error.value=e.message}}
const alerted = new Set()
watch(items, rows => {
  for (const item of rows || []) if (loginNeeded(item) && !alerted.has(item.id)) {
    alerted.add(item.id)
    requestCloudLogin()
  }
})

async function refresh(){try{items.value=(await requestJSON('/api/image-studio')).items}catch(e){error.value=e.message}}
async function loadProfiles(initial){
  try {
    profiles.value=(await requestJSON('/api/image-profiles')).profiles||[]
    if(initial){
      if(!isRhPreset(initial.model) || !isRhProfile(profiles.value.find(p=>p.id===initial.profileId))){
        error.value='该 RH 配置已不可用，请在接口与服务中检查；未切换到其他配置。';return
      }
      profileId.value=initial.profileId
      rhModel.value=initial.model
    } else if(!profiles.value.some(x=>x.id===profileId.value)){
      profileId.value=profiles.value.find(x=>x.configured)?.id||''
    }
  }catch(e){error.value=e.message}
}
function add(item){const i=refs.value.findIndex(x=>!x);if(i<0){error.value='最多4张参考图，请先移除一张';return}refs.value[i]=item;error.value=`已添加为图${i+1}`}
async function upload(e){busy.value=true;try{for(const file of e.target.files){if(refs.value.every(Boolean))throw Error('最多4张参考图');const body=new FormData();body.append('file',file);const {asset}=await requestJSON('/api/editor/uploads',{method:'POST',body});add({id:asset.id,url:asset.url||`/api/editor/uploads/${asset.id}`})}}catch(e){error.value=e.message}finally{busy.value=false;e.target.value=''}}
async function generate(){
  const last=refs.value.findLastIndex(Boolean)
  if(refs.value.slice(0,last+1).some(x=>!x)){error.value='请补齐参考图空位，确保图号与实际提交一致';return}
  if(provider.value==='custom'&&!profileId.value){error.value='请先选择一个图像模型配置';return}
  if(activeRh.value && Array.from(prompt.value.trim()).length<2){error.value='RH 图片模型提示词至少需要两个字符';return}
  const channel = provider.value === 'pool' ? method.value : 'running'
  if(channel === 'ican'){error.value='ICAN 已停用，请先选择新的图片生成渠道。';return}
  const payload={prompt:prompt.value,provider:provider.value,method:channel,size:size.value,
    profile_id:provider.value==='custom'?profileId.value:null,ratio:ratio.value,resolution:resolution.value,
    references:refs.value.filter(Boolean).map(x=>x.id)}
  if(channel === 'apizn'){
    payload.ratio = apiznRatio(size.value)
    payload.size = APIZN_SIZES[payload.ratio]
    payload.resolution = '1k'
  }
  if(activeRh.value) Object.assign(payload,{method:'running',rh_model:rhModel.value,...(flare.value?{resolution:''}:{}),transparent_background:transparentBackground.value})
  busy.value=true;error.value=''
  try{await requestJSON('/api/image-studio',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});await refresh()}
  catch(e){error.value=e.message}finally{busy.value=false}
}
async function remove(id=''){if(!confirm('删除'+(id?'这条':'全部')+'历史及本地图片？已下载的副本不受影响。'))return;try{await requestJSON('/api/image-studio'+(id?'?identity='+id:''),{method:'DELETE'});refs.value=refs.value.map(x=>x?.id.startsWith('history:')&&(!id||x.id.split(':')[1]===id)?null:x);await refresh()}catch(e){error.value=e.message}}
function reuse(item){
  if(isRhPreset(item.rh_model) && (item.provider!=='custom' || !isRhProfile(profiles.value.find(p=>p.id===item.profile_id)))){
    error.value='此记录原用的 RH 模型配置不可用，无法复用参数；请先恢复原配置。';return
  }
  error.value='';prompt.value=item.prompt;provider.value=item.provider;method.value=item.method||'running';size.value=item.size||'1280x720'
  profileId.value=item.profile_id||profileId.value
  rhModel.value=isRhPreset(item.rh_model)?item.rh_model:'profile'
  transparentBackground.value=activeRh.value && item.transparent_background===true
  ratio.value=item.ratio;resolution.value=['1k','2k','4k'].includes(item.resolution)?item.resolution:''
  refs.value=[null,null,null,null];item.references.forEach((name,i)=>refs.value[i]={id:`history:${item.id}:${name}`,url:url(item.id,name)})
  window.scrollTo({top:0,behavior:'smooth'})
}
const usageLabel=usage=>Object.entries({thirdPartyConsumeMoney:'三方 API 金额',consumeMoney:'运行金额',consumeCoins:'RH 币'}).filter(([key])=>usage[key]!=null).map(([key,label])=>label+' '+usage[key]).join(' · ')
const historyChannel=item=>item.provider==='pool'?(item.method==='ican'?'ICAN':item.method==='apizn'?'智纽':'稳定版'):
  isRhPreset(item.rh_model)?'RH · '+rhLabels[item.rh_model]+(item.transparent_background?' · 透明 PNG':''):'自己的 API'
onMounted(()=>{const initial=props.initialPreset;if(initial)emit('preset-consumed');refresh();loadProfiles(initial);timer=setInterval(refresh,3000)});onUnmounted(()=>clearInterval(timer))
</script>
<template>
<section class="content image-workspace">
 <div class="page-heading"><div><p class="eyebrow">IMAGE STUDIO</p><h1>图片工作室</h1><p class="muted">可连续提交，并发生成；超出额度自动排队。共用“接口与服务”的图像配置。</p></div></div>
 <div class="image-layout">
 <div class="image-compose-col">
 <div class="compose"><label>提示词<textarea v-model="prompt" rows="6" maxlength="20000" placeholder="描述你想生成的图片，可直接提及图1、图2……" /></label>
 <div class="options"><label>图像服务<select v-model="provider"><option value="custom">自己的 API</option><option value="pool">OCV 号池</option></select></label><label v-if="provider==='pool'">图片生成渠道<CloudImageChannel v-model="method" /></label><label v-if="provider==='custom'">模型配置<select v-model="profileId"><option value="">请选择</option><option v-for="p in profiles" :key="p.id" :value="p.id" :disabled="!p.configured">{{p.name}} · {{p.model_id}}</option></select></label><label v-if="provider!=='pool'">图片比例<select v-model="ratio"><option>2:1</option><option>16:9</option><option>3:2</option><option>1:1</option><option>3:4</option><option>9:16</option><option>21:9</option></select></label><label v-if="provider!=='pool' && !flare">分辨率<select v-model="resolution"><option value="">跟随所选配置</option><option v-for="r in (selectedProfile?.resolutions||['1k','2k','4k'])" :key="r" :value="r">{{r.toUpperCase()}}</option></select></label></div>
<CloudImageQuality v-if="provider==='pool'" :form="cloudImageForm" standalone />
 <div v-if="canUseRhPreset" class="rh-preset">
   <label>本次 RH 出图模型<select v-model="rhModel"><option value="profile">跟随所选配置</option><option v-for="(label,model) in rhLabels" :key="model" :value="model">{{label}} · {{model==='flare_2_6'?'省量设置':'官方 Token 渠道'}}</option></select></label>
   <template v-if="activeRh">
     <small v-if="flare" class="muted">一次一张，低质量、低规划强度；按画幅使用不足 100 万像素的固定尺寸，不沿用 2K/4K。</small>
     <label class="transparent-option"><input type="checkbox" v-model="transparentBackground" />透明背景 PNG</label>
     <small class="muted">使用所选配置的 RH 企业级-共享 API Key，由 RunningHub 按实际用量计费；不会更改项目默认模型。</small>
   </template>
 </div>
 <div class="refs"><div v-for="(r,i) in refs" :key="i" class="ref"><span>图{{i+1}}</span><template v-if="r"><button @click="preview=r.url"><img :src="r.url" :alt="'图'+(i+1)" /></button><button @click="refs[i]=null">移除</button></template><small v-else>空位</small></div><label>上传参考图<input type="file" accept="image/png,image/jpeg,image/webp" multiple :disabled="busy" @change="upload" /></label></div>
 <p class="muted">参考图可选，最多4张，点击放大。移除后保留编号，新图片优先填补空位。</p><div class="actions"><span class="muted">提示词原样提交；失败报错，不自动重试。</span><button class="primary" :disabled="busy||!prompt.trim()||(provider==='pool'&&method==='ican')" @click="generate">{{busy?'正在提交…':running?'继续添加生成任务':'生成图片'}}</button></div></div>
 <p v-if="error" role="alert" class="studio-notice">{{error}}<button @click="error=''">×</button></p>
 </div>
 <div class="image-history-col">
 <div class="section-heading"><h2>生成历史 <small>{{items.length}}</small></h2><button :disabled="running||!items.length" @click="remove()">清空历史</button></div>
 <div v-for="item in items.filter(recoverable)" :key="'recover-'+item.id" class="studio-notice"><span>{{historyChannel(item)}} 原任务 {{item.id.slice(0,8)}}：{{item.remote_status==='QUEUED'?'云端排队中':'本地等待已停止，远端结果待核对'}}</span><button :disabled="busy" @click="resumeImage(item)">继续查询原任务（不重复出图）</button></div>
 <div class="history"><article v-for="item in items" :key="item.id" :class="['is-'+item.status,{'has-transparency':item.transparent_background}]"><button v-if="item.status==='completed'" class="result" :aria-label="'放大查看：'+(item.prompt||'生成结果').slice(0,40)" @click="preview=url(item.id)"><img :src="url(item.id)" alt="生成结果" loading="lazy" /></button><div v-else class="result-placeholder" :class="'is-'+item.status" aria-hidden="true"><span>{{({running:'生成中…',queued:'排队中',failed:'生成失败',paused:'已暂停',awaiting_result:'等待结果',cancelled:'已取消'})[item.status]||item.status}}</span></div><p>{{item.message}} <button v-if="loginNeeded(item)" @click="requestCloudLogin">重新登录</button></p><small class="muted">{{new Date(item.created_at*1000).toLocaleString()}} · {{historyChannel(item)}} · {{item.ratio}} · {{item.rh_size || item.resolution?.toUpperCase()}}<template v-if="item.width"> · {{item.width}} × {{item.height}}</template></small><small v-if="item.rh_usage" class="muted">RH 用量回执：{{usageLabel(item.rh_usage)}}</small><details><summary>提示词与参考图</summary><p class="prompt">{{item.prompt}}</p><div class="refs"><button v-for="(name,i) in item.references" :key="name" @click="preview=url(item.id,name)">图{{i+1}}<img :src="url(item.id,name)" width="64" /></button></div></details><div class="actions"><template v-if="item.status==='completed'"><a :href="url(item.id)" :download="'OCV-'+item.id+'.png'">下载图片</a><button @click="add({id:'history:'+item.id,url:url(item.id)})">用作参考图</button></template><button v-if="isRhPreset(item.rh_model) && item.status==='awaiting_result' && item.remote_task_id" :disabled="busy" @click="resumeImage(item)">继续查询原任务</button><button v-if="item.status==='paused'" :disabled="busy" @click="resumeImage(item)">登录后继续此图片</button><button v-if="item.status==='queued'" @click="cancelQueue(item)">取消排队</button><button @click="reuse(item)">复用参数</button><button :disabled="['running','queued'].includes(item.status)" @click="remove(item.id)">删除</button></div></article></div>
 <p v-if="!items.length" class="history-empty muted">还没有生成记录。在左侧填写提示词并点「生成图片」，结果会出现在这里。</p>
 </div>
 </div>
 <div v-if="preview" class="preview" @click.self="preview=''"><button @click="preview=''">关闭 ×</button><img :src="preview" alt="图片预览" /></div>
</section>
</template>
<style scoped>
.rh-preset{display:grid;gap:10px;margin:12px 0 18px}.rh-preset>label{justify-self:start}.rh-preset .transparent-option{display:flex;align-items:center;gap:8px}
.history .has-transparency .result img{background:repeating-conic-gradient(#434843 0 25%,#343934 0 50%) 0 0 / 18px 18px}
.compose,article{border:1px solid var(--ocv-border,#35433e);border-radius:16px;padding:24px;background:var(--ocv-panel,#202825)}label{display:grid;gap:8px}textarea{width:100%;resize:vertical;margin-top:8px}.options,.refs,.actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center}.options{margin:20px 0}.options select{min-width:150px}.ref{display:grid;gap:5px;justify-items:center;min-width:90px;padding:8px;border:1px solid #425048;border-radius:9px}.ref img{width:76px;height:64px;object-fit:contain}.ref button{padding:4px}input[type=file]{max-width:240px}.actions{margin-top:16px}.actions>.primary{margin-left:auto}.history{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:20px}.result{width:100%;padding:0!important;overflow:hidden}.result img{width:100%;height:240px;object-fit:contain}.prompt{white-space:pre-wrap;overflow-wrap:anywhere}.preview{position:fixed;inset:0;z-index:10000;background:#000d;display:flex;align-items:center;justify-content:center}.preview>img{max-width:92vw;max-height:88vh;object-fit:contain}.preview>button{position:absolute;right:25px;top:20px}.section-heading{margin-top:30px}
/* Wide screens: compose panel sticky on the left, history gallery on the right. */
.image-layout{display:flex;flex-direction:column;gap:0}.image-compose-col,.image-history-col{min-width:0}.history-empty{padding:28px;border:1px dashed var(--ocv-border,#35433e);border-radius:14px;text-align:center}
@media(min-width:1200px){.image-workspace{max-width:2400px}.image-layout{display:grid;grid-template-columns:clamp(420px,30vw,600px) minmax(0,1fr);gap:28px;align-items:start}.image-compose-col{position:sticky;top:16px}.image-compose-col .compose{padding:20px}.image-compose-col .options{margin:16px 0}.image-history-col .section-heading{margin-top:0}.history{grid-template-columns:repeat(auto-fill,minmax(300px,1fr))}}
/* History cards: same image area for every state so the gallery lines up. */
.history article{display:grid;gap:8px;padding:12px;align-content:start;border-radius:14px}.history article>p{margin:2px 0 0;font-size:13px;line-height:1.5}.history article>small{line-height:1.5}.history article .actions{margin-top:2px;gap:6px}.history article .actions>a,.history article .actions>button{font-size:12px;padding:6px 10px}
.result img,.result-placeholder{display:block;width:100%;height:auto;aspect-ratio:16/10;object-fit:contain;border-radius:10px;background:#0000004d}.result{border:0;background:none;border-radius:10px}.result:focus-visible{outline:2px solid var(--ocv-accent,#83dec5);outline-offset:2px}
.result-placeholder{display:grid;place-items:center;border:1px dashed var(--ocv-border,#35433e);color:var(--ocv-muted,#9aa6a1);font-size:13px}.result-placeholder.is-running{border-style:solid;border-color:color-mix(in srgb,var(--ocv-accent,#83dec5) 45%,transparent);color:var(--ocv-accent,#83dec5);animation:imgPulse 1.8s ease-in-out infinite}.result-placeholder.is-failed{color:var(--ocv-danger,#ed9292);border-color:color-mix(in srgb,var(--ocv-danger,#ed9292) 40%,transparent)}
@keyframes imgPulse{50%{background:color-mix(in srgb,var(--ocv-accent,#83dec5) 8%,#0000004d)}}@media (prefers-reduced-motion:reduce){.result-placeholder.is-running{animation:none}}
</style>
