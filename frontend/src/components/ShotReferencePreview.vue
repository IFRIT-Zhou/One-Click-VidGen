<script setup>
import {computed,ref,watch} from 'vue'
import {resolvePlannedReferences} from '../plannedReferences.js'
const props=defineProps({shot:{type:Object,required:true},references:{type:Array,default:()=>[]},redrawReferences:{type:Array,default:()=>[]},scene:Object,sceneEnabled:Boolean,referenceUrl:Function,imageUrl:Function,continuity:Object,shots:{type:Array,default:()=>[]}})
const enlarged=ref(null)
const failedUrls=ref(new Set())
const materials=computed(()=>{
 const rows=resolvePlannedReferences(props.shot,props.references,props.redrawReferences,props.referenceUrl)
 if(props.sceneEnabled&&props.scene)rows.push({id:'scene:'+props.scene.id,asset:{file:props.scene.image},name:props.scene.name||'场景参考',purpose:'场景参考 · 自动追加',url:props.scene.image_status==='completed'?props.imageUrl(props.scene):'',state:props.scene.image_status==='failed'?'场景参考生成失败':'场景参考待生成'})
 if(props.continuity){
  const previous=props.shots.find(row=>row.id===props.continuity.shot_id)
  const duplicate=previous?.image&&rows.find(row=>row.asset?.file===previous.image)
  if(duplicate)duplicate.purpose+=' · 承接上一镜'
  else rows.push({id:'previous:'+props.continuity.shot_id,name:previous?`第 ${String(props.continuity.index).padStart(2,'0')} 镜核心图`:'上一镜核心图',purpose:'承接上一镜 · 自动追加',url:previous?.image&&previous.image_status==='completed'&&!['running','queued'].includes(previous.image_task?.status)?props.imageUrl(previous):'',state:props.continuity.error||'等待上一镜核心图完成后生成本镜'})
 }
 return rows
})
watch(()=>props.shot.id,()=>{enlarged.value=null;failedUrls.value=new Set()})
</script>

<template>
 <section class="planned-references" aria-label="本镜规划参考图">
  <header><strong>本镜规划参考图</strong><small>{{materials.length?`${materials.length} 张 · 按出图提交顺序`:'纯文生图 · 未使用参考图'}}</small></header>
  <p v-if="materials.length>9" role="alert">参考图共 {{materials.length}} 张，超过单镜 9 张上限（含自动追加参考）。请调整引用及提示词图号，不会自动删除或截断。</p>
  <p class="reference-help">{{materials.length?'点击图片放大核对；参考图用于约束内容，不代表最终画面。重绘使用所选素材；提示词明确承接上一镜时，会自动追加上一镜核心图。':'本镜仅依据提示词生成，不会自动使用其他镜头或素材库中的图片。'}}</p>
  <div v-if="materials.length" class="planned-reference-grid">
   <button v-for="(row,index) in materials" :key="row.id+':'+index" type="button" :disabled="!row.url||failedUrls.has(row.url)" @click="enlarged=row">
    <img v-if="row.url&&!failedUrls.has(row.url)" :src="row.url" :alt="row.name" @error="failedUrls.add(row.url)"><span v-else class="reference-placeholder">{{failedUrls.has(row.url)?'图片加载失败，请刷新后重试':row.state}}</span>
    <span class="reference-caption"><b>图{{index+1}} · {{row.purpose}}</b><small>{{row.name}}</small></span>
   </button>
  </div>
 </section>
 <Teleport to="body"><div v-if="enlarged" class="planned-reference-overlay" @click.self="enlarged=null" @keydown.esc="enlarged=null"><section role="dialog" aria-modal="true" :aria-label="enlarged.name"><header><strong>{{enlarged.name}}</strong><button type="button" autofocus @click="enlarged=null">关闭</button></header><img :src="enlarged.url" :alt="enlarged.name"></section></div></Teleport>
</template>

<style scoped>
.planned-references{padding:14px;border:1px solid var(--border,#35423f);border-radius:10px;margin-bottom:16px}.planned-references header{display:flex;gap:12px;align-items:center;flex-wrap:wrap}.planned-references small,.reference-help{color:var(--muted,#aab8b3);font-size:12px}.reference-help{margin:8px 0;line-height:1.6}.planned-reference-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}.planned-reference-grid button{padding:0;text-align:left;overflow:hidden;border:1px solid var(--border,#35423f);border-radius:8px;background:var(--panel,#1e2625);color:inherit;max-width:260px}.planned-reference-grid button:disabled{opacity:1;cursor:default}.planned-reference-grid img,.reference-placeholder{width:100%;height:112px;object-fit:contain;background:#0c100f;display:block}.reference-placeholder{display:grid;place-items:center;color:#e6c37d;font-size:12px}.reference-caption{display:block;padding:9px}.reference-caption b,.reference-caption small{display:block;line-height:1.5;overflow-wrap:anywhere}.reference-caption b{font-size:12px}.planned-reference-overlay{position:fixed;inset:0;z-index:10000;background:#000c;display:grid;place-items:center;padding:24px}.planned-reference-overlay section{max-width:1100px;width:100%;background:var(--panel,#1e2625);padding:16px;border-radius:12px;color:var(--text,#eee)}.planned-reference-overlay header{display:flex;justify-content:space-between;align-items:center;gap:16px;margin-bottom:12px}.planned-reference-overlay img{display:block;width:100%;max-height:78vh;object-fit:contain}.planned-reference-overlay button{padding:8px 16px}
</style>
