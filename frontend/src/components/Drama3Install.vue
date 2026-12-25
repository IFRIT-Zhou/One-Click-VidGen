<template>
  <section class="drama3-install" aria-label="Drama 3 本地安装">
    <strong>安装 Drama 3 · 本地 GPU</strong>
    <p>从上游下载约 20 GiB，建议在 OCV 所在磁盘预留 24 GiB。中断后可继续下载，不使用集群。</p>
    <p class="drama3-links">
      <a href="https://huggingface.co/fishaudio/drama-3" target="_blank" rel="noopener noreferrer">Fish Audio 原模型</a> ·
      <a href="https://huggingface.co/Jmica/Drama-3-GGUF" target="_blank" rel="noopener noreferrer">Jmica 量化版</a> ·
      <a href="https://github.com/0xShug0/audio.cpp" target="_blank" rel="noopener noreferrer">audio.cpp 引擎</a> ·
      <a href="https://huggingface.co/fishaudio/drama-3/blob/main/LICENSE" target="_blank" rel="noopener noreferrer">Fish Audio 社区许可 ↗</a>
    </p>
    <p role="status">{{ status.message || '正在检查本地组件…' }}</p>
    <div v-if="status.installing || status.downloaded_bytes" class="local-tts-progress-block">
      <div><span>{{ status.installing ? '请保持 OCV 运行，可切换页面。' : '已下载' }}</span><span>{{ progress }}%</span></div>
      <div class="local-tts-progress" role="progressbar" aria-label="Drama 3 下载进度" :aria-valuenow="progress">
        <i :style="{ width: progress + '%' }"></i>
      </div>
    </div>
    <p v-if="error" class="local-tts-install-error" role="alert">{{ error }}</p>
    <template v-if="canInstall">
      <label class="drama3-consent">
        <input type="checkbox" v-model="accepted" :disabled="busy" />
        <span>我已阅读并同意 Fish Audio 社区许可及使用限制，确认有权下载、使用模型，仅使用已获授权的声音。</span>
      </label>
      <button class="ghost-btn compact-btn" type="button" :disabled="!accepted || busy" @click="update(true)">
        {{ busy ? '请稍候…' : status.downloaded_bytes ? '继续下载并安装' : '下载并安装 Drama 3' }}
      </button>
    </template>
    <button v-if="!status.ready && (!status.installing || error)" class="ghost-btn compact-btn" type="button"
      :disabled="busy" @click="update()">重新检查</button>
  </section>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '../api.js'

const emit = defineEmits(['ready'])
const accepted = ref(false)
const busy = ref(false)
const error = ref('')
const status = ref({})
const canInstall = computed(() => Boolean(status.value.state) && status.value.state !== 'blocked'
  && !status.value.installing && !status.value.ready && !error.value)
const progress = computed(() => {
  const { downloaded_bytes: bytes, estimated_total_bytes: total } = status.value
  return bytes > 0 && total > 0 ? Math.min(100, Math.floor(100 * bytes / total)) : 0
})
let timer, disposed = false

async function update(install = false) {
  if (disposed || busy.value || status.value.ready) return
  if (install && (!accepted.value || !canInstall.value)) return
  clearTimeout(timer)
  busy.value = true
  error.value = ''
  try {
    const next = install ? await api.installDrama3Component(accepted.value) : await api.drama3Component()
    if (disposed) return
    status.value = next
    if (next.ready) emit('ready')
    else if (next.installing) timer = setTimeout(() => update(), 2500)
  } catch (err) {
    if (!disposed) error.value = err.message || '无法确认安装状态，请重新检查。'
  } finally {
    busy.value = false
  }
}

onMounted(() => update())
onUnmounted(() => {
  disposed = true
  clearTimeout(timer)
})
</script>

<style scoped>
.drama3-install { margin-block: 10px; padding: 14px; border: 1px solid #839b923d; border-radius: 10px; font-size: 13px; line-height: 1.6; }
.drama3-install p { margin: 6px 0; }
.drama3-links a { color: inherit; text-decoration: underline; text-underline-offset: 3px; }
.drama3-install .drama3-consent { display: flex; flex-direction: row; align-items: flex-start; gap: 8px; margin-block: 12px; cursor: pointer; }
.drama3-consent input[type="checkbox"] { flex: none; width: 16px; height: 16px; margin: 2px 0; }
.drama3-install button { margin: 4px 8px 0 0; }
</style>
