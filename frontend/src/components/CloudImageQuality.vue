<script setup>
import { computed, watch } from 'vue'
import { APIZN_SIZES, apiznRatio, imageQualityLabel, imageQualityHint } from '../cloudImageSizes'
const props = defineProps({ form: { type: Object, required: true }, standalone: Boolean, compact: Boolean })
const isApizn = computed(() => props.form.method === 'apizn')
const ratio = computed({
  get: () => props.standalone ? (isApizn.value ? apiznRatio(props.form.size) : props.form.ratio || '16:9') : props.form.video_orientation === 'portrait' ? '9:16' : '16:9',
  set: value => {
    if (!props.standalone) props.form.video_orientation = value === '9:16' ? 'portrait' : 'landscape'
    else if (!isApizn.value) props.form.ratio = value
    if (isApizn.value) props.form.size = APIZN_SIZES[value]
  },
})
const quality = computed({
  get: () => isApizn.value ? '1K' : (props.form.image_resolution || '2k').toUpperCase(),
  set: value => {
    if (!isApizn.value) props.form.image_resolution = value.toLowerCase()
  },
})
const qualities = computed(() => isApizn.value ? ['1K'] : ['1K', '2K', '4K'])
const hint = computed(() => imageQualityHint(props.form.method, ratio.value, quality.value))
watch([() => props.form.video_orientation, () => props.form.method], () => {
  if (props.form.method === 'ican') return
  if (isApizn.value) {
    props.form.size = APIZN_SIZES[ratio.value]
    return
  }
  if (!['1k', '2k', '4k'].includes(props.form.image_resolution)) props.form.image_resolution = '2k'
  if (props.standalone && !['16:9', '9:16', '1:1', '3:2', '2:1', '3:4', '21:9'].includes(props.form.ratio)) props.form.ratio = '16:9'
}, { immediate: true })
</script>
<template>
 <p v-if="form.method==='ican'" role="status">原渠道已停用，选择其他图片渠道后才能继续生成。</p>
 <div v-else class="cloud-quality-grid" :class="{'is-compact':compact}">
  <label><span><strong>{{standalone?'图片画幅':'视频画幅'}}</strong><small>{{standalone?'选择图片比例':'画面和导出视频一致'}}</small></span>
   <select v-model="ratio"><option value="16:9">横屏 16:9</option><option value="9:16">竖屏 9:16</option><template v-if="standalone"><option value="1:1">方形 1:1</option><option value="3:4">竖图 3:4</option><option value="3:2">横图 3:2</option><option v-if="isApizn" value="2:3">竖图 2:3</option><option value="2:1">横图 2:1</option><option v-if="!isApizn" value="21:9">宽屏 21:9</option></template></select>
  </label>
  <label><span><strong>图片清晰度</strong><small>由云端图片号池生成</small></span>
   <select v-model="quality" :disabled="isApizn"><option v-for="name in qualities" :key="name" :value="name">{{imageQualityLabel(form.method, ratio, name)}}</option></select>
   <small class="quality-hint">{{hint}}</small>
  </label>
 </div>
</template>
<style scoped>
.cloud-quality-grid.is-compact{grid-template-columns:minmax(0,1fr)}.cloud-quality-grid.is-compact label{min-width:0;padding:12px;gap:8px;box-sizing:border-box}.cloud-quality-grid.is-compact span{flex-wrap:wrap;gap:4px 12px}.cloud-quality-grid.is-compact select{min-width:0;box-sizing:border-box}
.cloud-quality-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;width:100%}.cloud-quality-grid label{display:grid;gap:14px;padding:20px;border:1px solid var(--ocv-border,#d9e5e7);border-radius:16px;background:var(--ocv-panel,#fbfdfd)}.cloud-quality-grid span{display:flex;justify-content:space-between;gap:12px;align-items:center}.cloud-quality-grid small{color:var(--ocv-muted,#607780);font-size:12px}.cloud-quality-grid select{width:100%;min-height:48px;border-radius:10px}@media(max-width:640px){.cloud-quality-grid{grid-template-columns:1fr}}
</style>
