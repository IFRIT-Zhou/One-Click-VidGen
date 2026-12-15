<script setup>
import {computed,onMounted,ref,watch} from 'vue'
import {requestJSON} from '../api'
import ModelInstallGuide from './ManagedComfyUI.vue'

const props=defineProps({form:{type:Object,required:true}})
const emit=defineEmits(['open-workbench'])
const profiles=ref([]),loading=ref(false),error=ref('')
const videoProfiles=computed(()=>profiles.value.filter(item=>item.kind==='video'))
const selected=computed(()=>videoProfiles.value.find(item=>item.id===props.form.comfyui_profile_id))
const route=computed(()=>props.form.video_generation_backend==='cloud_h3'?'cloud_h3':props.form.video_generation_backend!=='comfyui'?'api':selected.value?.engine==='managed'||props.form.comfyui_profile_id?.startsWith('ocv-h3-')?'managed':'external')
const routeProfiles=computed(()=>videoProfiles.value.filter(item=>(item.engine==='managed')===(route.value==='managed')))
function chooseRoute(value){
 if(value==='cloud_h3'){
  // Local reference audio isn't consent to upload speech to the cluster.
  if(route.value!=='cloud_h3')props.form.comfyui_reference_audio=false
  props.form.video_generation_backend='cloud_h3'
  props.form.comfyui_profile_id='h3-fast'
  props.form.comfyui_h3_prompt_agent=true
  return
 }
 if(value==='api'){chooseBackend('api');return}
 const previousRoute=route.value
 const items=videoProfiles.value.filter(item=>(item.engine==='managed')===(value==='managed'))
 if(!items.length){error.value=value==='managed'?'未读取到 Tela 档位，请刷新页面并确认后端已更新。':'请先到工作台添加外部视频工作流。';return}
 props.form.video_generation_backend='comfyui'
 props.form.comfyui_profile_id=items.find(item=>item.id===props.form.comfyui_profile_id)?.id||items[0].id
 error.value=''
 if(previousRoute!==value)props.form.comfyui_reference_audio=false
 if(value==='managed')props.form.comfyui_h3_prompt_agent=true
}
const supportsReferenceAudio=computed(()=>Boolean(selected.value?.mappings?.audio?.node_id&&selected.value?.mappings?.audio?.input_name))
const audioProfiles=computed(()=>routeProfiles.value.filter(item=>item.mappings?.audio?.node_id&&item.mappings?.audio?.input_name))
async function load(){loading.value=true;error.value='';try{const data=await requestJSON('/api/comfyui');profiles.value=data.profiles||[]}catch(e){error.value=e.message}finally{loading.value=false}}
function chooseBackend(value){props.form.video_generation_backend=value;if(value==='comfyui'&&!props.form.comfyui_profile_id&&videoProfiles.value.length)props.form.comfyui_profile_id=videoProfiles.value[0].id}
// Refreshing must not silently replace a saved external workflow with a builtin.
// Keep the user's reference-audio intent while changing profiles. An
// incompatible saved profile is shown as invalid until a compatible profile
// is selected; silently clearing the switch made a later valid selection lose
// the setting before it could be saved.
watch(()=>props.form.video_generation_backend,value=>{if(value!=='comfyui'&&value!=='cloud_h3')props.form.comfyui_reference_audio=false})
watch(()=>props.form.comfyui_h3_prompt_agent,enabled=>{if(enabled&&route.value==='external')props.form.comfyui_reference_audio=false})
watch(()=>props.form.comfyui_profile_id,id=>{
 const migrated={'ocv-h3-managed-v1':'ocv-h3-tela-42','ocv-h3-aiwood-v1':'ocv-h3-tela-63'}[id]
 if(migrated)props.form.comfyui_profile_id=migrated
 if(id?.startsWith('ocv-h3-'))props.form.comfyui_h3_prompt_agent=true
},{immediate:true})
function toggleReferenceAudio(event){
 const enabled=Boolean(event.target.checked)
 if(enabled&&!supportsReferenceAudio.value){
  const candidate=audioProfiles.value[0]
  if(!candidate){props.form.comfyui_reference_audio=false;error.value='还没有配置参考音频节点的跑视频预设，请先前往工作台配置。';return}
  props.form.comfyui_profile_id=candidate.id
 }
 props.form.comfyui_reference_audio=enabled
}
onMounted(load)
</script>

<template>
 <section class="comfy-video-selector">
  <div class="selector-copy"><div class="sidebar-label">动态镜头生成</div><strong>选择视频由哪里生成</strong><small>此选择会保存进当前项目；以后修改全局配置不会悄悄切换已创建项目。</small></div>
  <div class="backend-options" role="group" aria-label="动态镜头生成方式"><button type="button" :class="{active:route==='cloud_h3'}" @click="chooseRoute('cloud_h3')"><b>集群 H3</b><small>配音完成后，由集群按需生成动态镜头</small></button><button type="button" :class="{active:route==='managed'}" :disabled="loading" @click="chooseRoute('managed')"><b>本地 Tela</b><small>默认均衡 4+2，可选高品质 6+3，单镜最长 14 秒</small></button><button type="button" :class="{active:route==='external'}" :disabled="loading" @click="chooseRoute('external')"><b>外部 ComfyUI</b><small>使用自配服务地址，需自行启动</small></button><button type="button" :class="{active:route==='api'}" @click="chooseRoute('api')"><b>视频 API</b><small>使用“接口与服务”中的视频模型</small></button></div>
  <p v-if="route==='managed'||route==='cloud_h3'"><strong>MiniMax H3</strong> · 使用前请确认符合<a href="https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE" target="_blank" rel="noopener noreferrer">模型许可及地区限制</a>。<template v-if="route==='managed'">本地运行另适用 <a href="https://github.com/sfumato-ai/tela/blob/v0.5.20/LICENSE" target="_blank" rel="noopener noreferrer">Tela 许可</a>。</template></p>
  <p v-if="route==='cloud_h3'">单镜最长 14 秒，尺寸上限为 1664 × 936，竖屏交换宽高。实际尺寸在动态镜头步骤逐镜选择。</p>
  <label v-if="route==='cloud_h3'" class="h3-agent-option">
   <input v-model="form.comfyui_reference_audio" type="checkbox">
   <span><b>使用本镜配音对口型</b><small>可以使用 IndexTTS-2.5 生成的配音，也可以上传已有配音。生成时自动裁切并上传本镜配音，可逐镜关闭。</small></span>
  </label>
  <ModelInstallGuide v-if="route==='managed'" :profile-id="form.comfyui_profile_id" />
  <small v-if="form.presenter_mode" class="selected-note">讲解员模式会为讲解镜头传入配音。{{route==='api'?'请选择本地 Tela、集群 H3 或支持参考音频的外部工作流。':route==='cloud_h3'||supportsReferenceAudio?'所选生成方式支持参考音频。':'当前工作流缺少参考音频节点，请切换预设。'}}</small>
  <div v-if="form.video_generation_backend==='comfyui'" class="local-profile-row"><label><span>{{route==='managed'?'采样档位':'外部工作流'}}</span><select v-model="form.comfyui_profile_id" :disabled="loading||!routeProfiles.length"><option disabled value="">{{loading?'正在读取…':'请选择工作流预设'}}</option><option v-if="form.comfyui_profile_id&&!selected" :value="form.comfyui_profile_id" disabled>原工作流不可用，请重新选择</option><option v-for="item in routeProfiles" :key="item.id" :value="item.id">{{item.name}}</option></select></label><button type="button" @click="load">刷新</button><button v-if="route==='external'" type="button" @click="emit('open-workbench')">引擎与工作流 →</button></div>
  <label v-if="form.video_generation_backend==='comfyui'&&!form.comfyui_h3_prompt_agent" class="h3-agent-option">
   <input v-model="form.comfyui_h3_prompt_agent" type="checkbox">
   <span><b>启用 H3 提示词转换 Agent</b><small>提交本地工作流前，按官方 H3 Skill 把通用视频提示词转换为 H3 六段式专用提示词。通用稿不会被覆盖。</small></span>
  </label>
  <label v-if="form.video_generation_backend==='comfyui'" class="h3-agent-option">
   <input :checked="form.comfyui_reference_audio" :disabled="!supportsReferenceAudio&&!audioProfiles.length" type="checkbox" @change="toggleReferenceAudio">
   <span><b>{{route==='managed'?'使用本镜配音对口型':'传入本镜 TTS 参考音频'}}</b><small v-if="route==='managed'">仅在本机读取已确认的配音，自动裁切本镜片段。两档都支持，最终合成仍用原配音。</small><small v-else>按镜头时间范围裁剪已确认配音，注入工作流的参考音频节点，供模型参考节奏与动作。最终合成仍使用原配音。</small><small v-if="!supportsReferenceAudio" class="selector-warning-inline">{{audioProfiles.length?'开启后将自动切换到“'+audioProfiles[0].name+'”。':'当前没有映射参考音频节点的跑视频预设。'}}</small></span>
  </label>
  <div v-if="form.video_generation_backend==='comfyui'&&!loading&&!videoProfiles.length" class="selector-warning">还没有“跑视频”预设。请先到 ComfyUI 工作台保存工作流。</div>
  <small v-else-if="selected&&form.video_generation_backend==='comfyui'" class="selected-note">当前项目将使用：{{selected.name}}<template v-if="route==='external'"> · {{selected.nodes?.length||0}} 个节点</template></small><small v-if="error" class="selector-error">{{error}}</small>
 </section>
</template>

<style scoped>
.backend-options{grid-template-columns:1fr!important}.backend-options button{grid-template-columns:1fr;min-width:0}.local-profile-row{grid-template-columns:minmax(0,1fr) auto!important}.local-profile-row label{grid-column:1/-1}.local-profile-row select{min-width:0}
.comfy-video-selector{display:grid;gap:13px;padding:15px;border:1px solid var(--border,#34403e);border-radius:10px;background:color-mix(in srgb,var(--panel,#1c2221) 84%,#000)}.selector-copy{display:grid;gap:4px}.selector-copy small,.selected-note{color:var(--muted,#9aaba5);line-height:1.6}.backend-options{display:grid;grid-template-columns:1fr 1fr;gap:9px}.backend-options button{display:grid;gap:5px;text-align:left;padding:12px;background:transparent}.backend-options button.active{border-color:var(--accent,#83dec5);background:#25352f}.backend-options small{color:var(--muted,#9aaba5);white-space:normal}.local-profile-row{display:grid;grid-template-columns:minmax(0,1fr) auto auto;gap:8px;align-items:end}.local-profile-row label{display:grid;gap:6px;font-size:12px}.local-profile-row select{width:100%}.h3-agent-option{display:flex;gap:10px;align-items:flex-start;padding:12px;border:1px solid color-mix(in srgb,var(--accent,#83dec5) 28%,var(--border,#34403e));border-radius:9px;background:#202b28;cursor:pointer}.h3-agent-option input{margin-top:3px}.h3-agent-option span{display:grid;gap:4px}.h3-agent-option small{color:var(--muted,#9aaba5);line-height:1.55}.h3-agent-option.disabled{opacity:.7;cursor:not-allowed}.h3-agent-option .selector-warning-inline{color:#e7bf87}.selector-warning{padding:10px 12px;border-radius:8px;background:#3b3025;color:#e7bf87;font-size:12px}.selector-error{color:#e6a08d}@media(max-width:680px){.backend-options{grid-template-columns:1fr}.local-profile-row{grid-template-columns:1fr}.local-profile-row button{width:100%}}
</style>
