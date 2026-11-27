<script setup>
// 接口与服务 · 新项目默认出图方式：每个项目单独选择，或选一次以后自动使用。
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '../../api'
import IcanChannelHint from '../IcanChannelHint.vue'
import { ICAN_SIZES } from '../../icanImageSizes'

const props = defineProps({ profiles: { type: Array, default: () => [] } })
const mode = ref('ask'), selection = ref({ channel: 'running', image_profile_id: '', image_resolution: '2k', size: '2560x1440' })
const saved = ref(''), busy = ref(false), msg = ref(''), err = ref(''), loaded = ref(false)
const sizes = ICAN_SIZES['16:9']
const profile = computed(() => props.profiles.find(p => p.id === selection.value.image_profile_id))
const resolutions = computed(() => selection.value.channel === 'personal' ? profile.value?.resolutions || ['1k', '2k', '4k'] : ['1k', '2k', '4k'])
const snapshot = () => JSON.stringify({ mode: mode.value, selection: selection.value })
const dirty = computed(() => loaded.value && snapshot() !== saved.value)
const invalid = computed(() => mode.value === 'default' && selection.value.channel === 'personal' && !profile.value?.configured)

function fixFields() {
  const s = selection.value
  if (s.channel === 'personal' && !profile.value) s.image_profile_id = props.profiles.find(p => p.configured)?.id || ''
  if (s.channel === 'ican' && !Object.values(sizes).includes(s.size)) s.size = sizes['2.5K']
  if (!resolutions.value.includes(s.image_resolution)) s.image_resolution = resolutions.value.includes('2k') ? '2k' : resolutions.value[0] || '2k'
}
watch(() => props.profiles, () => { if (loaded.value) fixFields() })
async function load() {
  try {
    const data = await api.imageRouteDefault()
    mode.value = data.mode || 'ask'
    if (data.selection) selection.value = { ...selection.value, ...data.selection }
    saved.value = snapshot()
  } catch (e) { err.value = '无法读取默认出图方式：' + e.message }
  finally { loaded.value = true }
}
async function save() {
  if (busy.value || invalid.value) return
  busy.value = true; msg.value = ''; err.value = ''
  try {
    const data = await api.saveImageRouteDefault({ mode: mode.value, selection: mode.value === 'default' ? selection.value : (selection.value.channel ? selection.value : null) })
    mode.value = data.mode; if (data.selection) selection.value = { ...selection.value, ...data.selection }
    saved.value = snapshot()
    msg.value = mode.value === 'default' ? '已保存：还没选过出图方式的项目，第一次出图时会自动使用它。' : '已保存：每个项目第一次出图时单独选择。'
  } catch (e) { err.value = e.message }
  finally { busy.value = false }
}
onMounted(load)
</script>

<template>
  <section class="svc-section" aria-labelledby="svc-default-route-title">
    <div class="svc-section-head"><div><h3 id="svc-default-route-title">新项目默认出图方式</h3><p>动态视频项目第一次出图时使用哪种出图方式。已经选过的项目不受影响，之后仍可在项目设置里单独修改。</p></div></div>
    <div class="svc-row default-route">
      <div class="default-route-modes" role="radiogroup" aria-label="新项目出图方式">
        <label><input v-model="mode" type="radio" value="ask" :disabled="busy"> 每个项目单独选择</label>
        <label><input v-model="mode" type="radio" value="default" :disabled="busy" @change="fixFields"> 选一次，以后默认使用</label>
      </div>
      <div v-if="mode === 'default'" class="default-route-fields">
        <label>出图渠道<IcanChannelHint :active="selection.channel === 'ican'"><select v-model="selection.channel" :disabled="busy" @change="fixFields"><option value="ican">ICAN 号池 · GPT Image 2.5</option><option value="running">稳定版号池</option><option value="personal">个人 API</option></select></IcanChannelHint></label>
        <label v-if="selection.channel === 'personal'">模型配置<select v-model="selection.image_profile_id" :disabled="busy" @change="fixFields"><option value="" disabled>请选择已配置的接口</option><option v-for="p in profiles" :key="p.id" :value="p.id" :disabled="!p.configured">{{ p.name }} · {{ p.model_id }}{{ p.configured ? '' : '（缺少 Key）' }}</option></select></label>
        <label v-if="selection.channel === 'ican'">出图尺寸<select v-model="selection.size" :disabled="busy"><option v-for="(pixels, quality) in sizes" :key="pixels" :value="pixels">{{ quality }}</option></select></label>
        <label v-else-if="!(selection.channel === 'personal' && profile?.protocol === 'openai_sync')">图片清晰度<select v-model="selection.image_resolution" :disabled="busy"><option v-for="r in resolutions" :key="r" :value="r">{{ r.toUpperCase() }}</option></select></label>
      </div>
      <p v-if="mode === 'default' && selection.channel === 'ican'" class="svc-row-meta">竖屏项目会自动换成同档清晰度的竖版尺寸。</p>
      <p v-if="invalid" class="svc-error" role="alert">请先选择一个已填好 Key 的个人图像配置。</p>
      <div class="svc-row-actions"><button type="button" :disabled="busy || !dirty || invalid" @click="save">{{ busy ? '保存中…' : '保存默认方式' }}</button></div>
      <p v-if="msg" class="svc-status" role="status">{{ msg }}</p>
      <p v-if="err" class="svc-error" role="alert">{{ err }}</p>
    </div>
  </section>
</template>

<style scoped>
.default-route-modes{display:flex;gap:18px;flex-wrap:wrap}
.default-route-modes label{display:flex;align-items:center;gap:6px;cursor:pointer}
.default-route-fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-top:6px}
.default-route-fields label{display:grid;gap:6px;min-width:0;font-size:13px}
.default-route-fields select{width:100%;min-width:0}
</style>
