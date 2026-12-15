<script setup>
import { onMounted, onBeforeUnmount, ref, watch } from 'vue'
import { requestJSON } from '../api'
import { ensureH3Terms } from '../h3Terms'

const emit = defineEmits(['installed'])
const endpoint = '/api/comfyui/managed/tela-migration'
const plan = ref(null), error = ref(''), full = ref(false), pending = ref(false)
const size = n => (n / 2 ** 30).toFixed(2) + ' GiB'
let timer, closed = false, sequence = 0

async function scan() {
  clearTimeout(timer)
  const ticket = ++sequence
  try {
    const next = await requestJSON(endpoint + '?full=' + full.value)
    if (closed || ticket !== sequence) return
    const finished = plan.value?.running && !next.running
    plan.value = next
    error.value = ''
    if (next.running) timer = setTimeout(scan, 1500)
    if (finished) emit('installed')
  } catch (e) {
    if (ticket === sequence) error.value = e.message
  }
}
async function install() {
  const p = plan.value
  if (!p || pending.value || p.running || p.missing.length) return
  if (!await ensureH3Terms() || closed || p !== plan.value) return
  const download = p.download ? '从 ' + p.host + ' 下载最多 ' + size(p.download) : '只使用本机文件，不联网'
  if (!window.confirm(download + '。\n会校验文件、复用旧模型并安装缺失组件，不会删除旧模型。安装时请勿关闭 OCV，是否继续？')) return
  pending.value = true
  try {
    await requestJSON(endpoint, {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({download: p.download, full: p.full})})
    plan.value.running = true
    await scan()
  } catch (e) { error.value = e.message }
  finally { pending.value = false }
}
watch(full, () => { plan.value = null; scan() })
onMounted(scan)
onBeforeUnmount(() => { closed = true; clearTimeout(timer) })
</script>

<template>
  <div class="migration">
    <b>本地 Tela · 旧版模型迁移</b>
    <button type="button" :disabled="pending || plan?.running" @click="scan">重新扫描</button>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="plan">
      <p v-if="plan.message" role="status">{{ plan.message }}</p>
      <p v-if="plan.error" role="alert">{{ plan.error }}</p>
      <template v-if="!plan.running && !plan.complete">
        <p>预计复用 {{ plan.reuse }} 个文件{{ plan.delta ? '，可用旧主模型重建新版' : '' }}。同盘优先硬链接，无法链接时复制。全部复制最多需 {{ size(plan.space) }}，本盘可用 {{ size(plan.free) }}。</p>
        <label><input type="checkbox" v-model="full" :disabled="pending">跳过旧模型，使用完整组件（旧文件校验失败时选）</label>
        <p v-if="plan.conflicts.length">目标文件大小异常，请先移走再扫描：{{ plan.conflicts.join('、') }}</p>
        <template v-else-if="plan.missing.length">
          <p v-if="!full && !plan.delta && plan.missing.some(name => name.endsWith('/minimax_h3_ref2va_pruned_int8_convrot.safetensors'))">未找到可复用的旧版 aiwood 主模型，差分包不能单独安装。只用配音或云端视频可直接跳过，不影响原有功能。</p>
          <p>还需补齐约 {{ size(plan.need) }}。将配套{{ plan.delta ? ' aiwood 差分包' : '组件包' }}解压到 OCV 根目录后重新扫描。组件应位于：</p>
          <code>{{ plan.source }}</code>
          <details><summary>查看缺少的文件（{{ plan.missing.length }}）</summary>
            <ul><li v-for="name in plan.missing" :key="name">{{ name }}</li></ul>
          </details>
        </template>
        <button v-else type="button" :disabled="pending" @click="install">
          {{ plan.download ? '下载并安装 ' + size(plan.download) : '从本机安装并校验' }}
        </button>
      </template>
      <p v-else-if="!plan.running && !plan.error">组件文件已就位；如需核对模型内容，可点击下方完整校验。</p>
    </template>
  </div>
</template>

<style scoped>
.migration{padding:12px;border:1px solid var(--border,#40514a);border-radius:8px;overflow-wrap:anywhere}
.migration b{margin-right:12px}
.migration label{display:block;margin:10px 0}
.migration [role=alert]{color:#ff9990}
.migration summary{cursor:pointer}
</style>
