<script setup>
import {computed,ref,nextTick} from 'vue'
const props=defineProps({vibeTasks:{type:Object,default:()=>({})},shots:{type:Array,default:()=>[]},sceneAssets:{type:Array,default:()=>[]},vibeRecommendations:{type:Object,default:()=>({})},durationIssues:{type:Object,default:()=>({})},selected:Number,imageUrl:Function,motion:Boolean,statusLabel:Function,hasWarning:Function})
const emit=defineEmits(['select'])
const filter=ref('all')
const listElement=ref(null)
const needsAttention=shot=>props.durationIssues[shot.id]||shot.audio_timing_adjustment?.needs_review||props.hasWarning?.(shot)||['failed','unknown','stopped'].includes(shot.video_status)||shot.image_status==='failed'
const splitRows=computed(()=>props.shots.map((shot,index)=>({shot,index,issue:props.durationIssues[shot.id]})).filter(row=>row.issue))
const rows=computed(()=>props.shots.map((shot,index)=>({shot,index})).filter(({shot})=>filter.value==='all'||(filter.value==='vibe'?(shot.vibe_reserved||props.vibeRecommendations[shot.id]?.route==='vibe'||shot.video_request?.backend==='vibe'):filter.value==='attention'?needsAttention(shot):filter.value==='split'?props.durationIssues[shot.id]:shot.kind===filter.value)))
async function selectSplit(index){
 if(!rows.value.some(row=>row.index===index))filter.value='all'
 emit('select',index)
 await nextTick()
 listElement.value?.querySelector(`[data-shot-index="${index}"]`)?.scrollIntoView({behavior:'instant',block:'nearest',inline:'nearest'})
}
</script>
<template>
 <aside class="shot-navigator" aria-label="镜头导航">
  <div class="navigator-heading"><strong>镜头列表</strong><span>{{shots.length}} 镜</span></div>
  <select v-model="filter" aria-label="筛选镜头"><option value="all">全部镜头</option><option value="video">动态镜头</option><option value="static">静态镜头</option><option v-if="Object.values(vibeRecommendations).some(r=>r.route==='vibe')||shots.some(s=>s.vibe_reserved||s.video_request?.backend==='vibe')" value="vibe">Vibe 动效（含推荐）</option><option value="attention">需要留意</option><option v-if="splitRows.length||filter==='split'" value="split">需拆分（{{splitRows.length}}）</option></select>
  <div ref="listElement" class="navigator-list">
   <button v-for="(asset,index) in sceneAssets" :key="asset.id" type="button" :class="{active:selected===-index-1}" @click="emit('select',-index-1)"><img v-if="asset.image_status==='completed'" :src="imageUrl(asset)" alt=""><span v-else class="thumbnail-placeholder">场景</span><div class="shot-copy"><b>场景 {{index+1}}</b><span class="shot-intent">{{asset.name}}</span><small>参考资产 · 不占视频时长</small></div></button>
   <button v-for="{shot,index} in rows" :key="shot.id" :data-shot-index="index" type="button" :aria-current="selected===index?'true':undefined" :class="{'vibe-running':!!vibeTasks[shot.id],active:selected===index,'pending-design':shot.design_needs_review,'queue-shot':shot.video_queued||shot.video_waiting,'running-shot':shot.video_status==='running',warning:needsAttention(shot)}" @click="emit('select',index)">
    <img v-if="shot.image_status==='completed'&&imageUrl" :src="imageUrl(shot)" loading="lazy" alt=""><span v-else class="thumbnail-placeholder">{{String(index+1).padStart(2,'0')}}</span>
    <div class="shot-copy"><b>{{String(index+1).padStart(2,'0')}} <small>{{shot.vibe_reserved?'Vibe 待采用':shot.video_request?.backend==='vibe'?'Vibe 动效':shot.kind==='video'&&shot.video_request?.backend==='agent'?'AI 制作':shot.kind==='video'?'动态':'静态'}}</small><small v-if="vibeRecommendations[shot.id]?.route==='vibe'&&!shot.vibe_reserved&&shot.video_request?.backend!=='vibe'" :title="vibeRecommendations[shot.id].reason">推荐动效</small></b><small v-if="shot.audio_timing_adjustment?.needs_review" class="design-review-label">{{shot.audio_timing_adjustment.text_changed?'配音文案已变 · 待核对':'配音时长已变 · 待核对'}}</small><small v-if="shot.design_needs_review" class="design-review-label">已变动，待确认</small><small v-else-if="shot.design_review_confirmed">修改已确认</small><time>{{shot.start.toFixed(1)}}–{{shot.end.toFixed(1)}}s</time><small v-if="durationIssues[shot.id]" class="split-required-label" :title="durationIssues[shot.id].detail">{{durationIssues[shot.id].label}}</small><span class="shot-intent">{{shot.intent||'待设计镜头'}}</span><em v-if="vibeTasks[shot.id]" class="vibe-running-label" role="status" :title="vibeTasks[shot.id].message">Vibe 进行中</em><em v-else-if="motion">{{statusLabel?.(shot)}}</em><em v-else-if="hasWarning?.(shot)">待核对</em><em v-else-if="shot.image_status==='failed'">图片生成失败</em></div>
   </button>
   <p v-if="!rows.length" class="navigator-empty">没有符合条件的镜头</p>
  </div>
  <section v-if="splitRows.length" class="navigator-split-summary" aria-label="需要拆分的镜头">
   <strong>需拆分 · {{splitRows.length}} 镜</strong>
   <div><button v-for="{shot,index,issue} in splitRows" :key="shot.id" type="button" :title="issue.detail" @click="selectSplit(index)">第 {{String(index+1).padStart(2,'0')}} 镜 · {{issue.seconds}} 秒</button></div>
  </section>
 </aside>
</template>
<style scoped>
.shot-copy .split-required-label{color:var(--warning,#d8aa4b);font-weight:600}.navigator-list{min-height:0}.navigator-split-summary{flex-shrink:0;border-top:1px solid var(--border,#35423f);padding-top:10px;color:var(--warning,#d8aa4b);font-size:12px}.navigator-split-summary>div{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;max-height:120px;overflow:auto}.shot-navigator .navigator-split-summary button{padding:6px 8px;font-size:11px;white-space:normal;text-align:left;border:1px solid var(--border,#35423f);border-radius:6px;background:transparent;color:inherit}
.shot-navigator .navigator-list button.queue-shot{border-left:3px solid var(--warning,#d6bc87)}.shot-navigator .navigator-list button.running-shot{border-left:3px solid var(--accent);background:color-mix(in srgb,var(--accent) 8%,var(--panel))}.running-shot .shot-copy em{color:var(--accent);font-weight:600}.queue-shot .shot-copy em{color:var(--warning,#d6bc87)}
.shot-navigator .navigator-list button.pending-design{border-color:var(--warning,#d6bc87);background:color-mix(in srgb,var(--warning,#d6bc87) 10%,var(--panel));border-left:3px solid var(--warning,#d6bc87)}.shot-copy .design-review-label{color:var(--warning,#d6bc87)}
.shot-navigator{position:sticky;top:100px;align-self:start;display:flex;flex-direction:column;gap:12px;max-height:calc(100vh - 132px);min-width:0!important;overflow:hidden!important}.navigator-heading{display:flex;justify-content:space-between;align-items:center;font-size:14px}.navigator-heading>span{font-size:12px;color:var(--muted)}.shot-navigator select{width:100%;font-size:12px;padding:8px 10px!important}.navigator-list{overflow-y:auto;overflow-x:hidden;scrollbar-width:thin;padding-right:4px}.shot-navigator .navigator-list button{display:grid!important;grid-template-columns:64px minmax(0,1fr);gap:10px!important;padding:11px!important;margin-bottom:8px!important;width:100%;text-align:left;border:1px solid var(--border,#35423f);border-radius:10px;background:transparent;color:inherit}.navigator-list button.active{background:color-mix(in srgb,var(--accent,#81d9bd) 12%,var(--panel,#1e2625));border-color:var(--accent,#81d9bd)}.navigator-list button.warning{border-left:3px solid #d8aa4b}.navigator-list img,.thumbnail-placeholder{width:64px;height:52px;object-fit:contain;background:#111917;border-radius:6px;align-self:start}.thumbnail-placeholder{display:grid!important;place-items:center;color:var(--muted);font-size:20px}.shot-copy{min-width:0;display:grid;gap:4px}.shot-copy b{display:flex;align-items:center;gap:7px;font-size:14px}.shot-copy small,.shot-copy time,.shot-copy em{font-size:11px;font-style:normal;color:var(--muted)}.shot-copy .shot-intent{display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;font-size:12px;line-height:1.6}.navigator-empty{font-size:13px;color:var(--muted);padding:16px 0}
.shot-navigator .navigator-list button.vibe-running{border:2px solid #c1a2ff;border-left:4px solid #c1a2ff;background:color-mix(in srgb,#b394ff 16%,var(--panel,#1e2625));box-shadow:inset 0 0 0 1px #c1a2ff22}.shot-copy .vibe-running-label{color:#d4beff;font-weight:700}
@media(max-width:900px){.shot-navigator{position:static;max-height:none!important}.navigator-list{display:flex;gap:8px;overflow-x:auto}.shot-navigator .navigator-list button{flex:0 0 215px;margin-bottom:3px!important}.shot-navigator select{max-width:180px}.navigator-heading{display:none}}
</style>
