<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { requestJSON } from '../api'
import { ensureH3Terms } from '../h3Terms'

const sources = [
  { key: 'image', label: '角色图', accept: '.jpg,.jpeg,.png,.webp', hint: '单张 JPG、PNG 或 WebP', limit: 30 },
  { key: 'audio', label: '原声或歌曲', accept: '.wav,.mp3,.m4a,.aac,.flac,.ogg', hint: 'WAV、MP3、M4A、AAC、FLAC 或 OGG', limit: 100 },
]
const files = ref({ image: null, audio: null })
const prompt = ref('')
const rights = ref(false)
const exclusive = ref(false)
const check = ref(null)
const device = ref(null)
// Older C engines expose only this fixed format and reject the size_id field.
const legacySize = { ratio: '3:4', width: 1056, height: 1408, base_width: 576, base_height: 768 }
// Keep the user's 4+2 settings when trying single-pass, but never share a preflight.
const hdSizeId = ref('')
const singleSizeId = ref('')
const singleMode = computed(() => !!singleSizeId.value)
const singleSizes = computed(() => device.value?.single_sizes || [])
const isSingleJob = job => singleSizes.value.some(size => size.id === job.size_id)
const sizeId = computed(() => singleSizeId.value || hdSizeId.value)
const sizes = computed(() => singleMode.value ? singleSizes.value : device.value?.sizes || [])
const nativeSize = computed(() => sizes.value.find(size => size.id === sizeId.value) || legacySize)
const aspects = computed(() => [...new Map(sizes.value.map(size => [size.ratio, orientation(size)]))])
const tiers = computed(() => sizes.value.filter(size => size.ratio === nativeSize.value.ratio))
const orientation = size => size.width === size.height ? '方形' : size.width > size.height ? '横屏' : '竖屏'
const dimensions = size => `${size.width} × ${size.height}`
const outputPresets = [
  { id: '720p', width: 1280, height: 720 }, { id: '1080p', width: 1920, height: 1080 },
  { id: '720p-vertical', width: 720, height: 1280 }, { id: '1080p-vertical', width: 1080, height: 1920 },
  { id: 'square', width: 1024, height: 1024 },
]
const supportsOutput = computed(() => !singleMode.value && device.value?.custom_output === true && sizes.value.length > 0)
const hdTarget = ref(null)
const target = computed(() => supportsOutput.value ? hdTarget.value : null)
const sizeError = computed(() => {
  if (!target.value) return ''
  const width = Number(target.value.width), height = Number(target.value.height)
  if (![width, height].every(n => Number.isInteger(n) && n >= 256 && n <= 1920 && n % 2 === 0))
    return '宽和高都需填写 256 到 1920 之间的偶数。'
  if (width * height > 2073600) return '总像素不能超过 1920 × 1080，请减小宽度或高度。'
  if (width > height * 2 || height > width * 2) return '宽高比需在 1:2 到 2:1 之间。'
  return ''
})
const format = computed(() => {
  if (!target.value || sizeError.value) return nativeSize.value
  const width = Number(target.value.width), height = Number(target.value.height)
  let divisor = width, rest = height
  while (rest) [divisor, rest] = [rest, divisor % rest]
  return { id: `custom_${width}x${height}`, width, height, ratio: `${width / divisor}:${height / divisor}` }
})
const matchesSize = result => result?.size_id === format.value.id &&
  result?.width === format.value.width && result?.height === format.value.height
const jobs = ref([])
const selectedId = ref('')
const pending = ref('')
const error = ref('')
const needsRefresh = ref(false)
const labels = { running: '生成中', canceling: '正在取消', canceled: '已取消', failed: '生成失败', completed: '已完成' }
const isActive = job => job.status === 'running' || job.status === 'canceling'
const active = computed(() => jobs.value.find(isActive))
const selected = computed(() => jobs.value.find(job => job.id === selectedId.value))
const previewRatio = computed(() => {
  const source = selected.value?.width && selected.value.height ? selected.value : format.value
  return source.width / source.height
})
const modelReady = computed(() => device.value?.profile === 'c' && device.value.ready === true)
const ready = computed(() => modelReady.value && device.value.gpu?.available === true)
const belowRecommended = computed(() => Number.isFinite(device.value?.gpu?.free_mib) && device.value.gpu.free_mib < 14336)
const canCheck = computed(() => !pending.value && !sizeError.value && rights.value && !!files.value.image && !!files.value.audio)
const canReserve = computed(() => canCheck.value && ready.value && !needsRefresh.value &&
  !active.value && !device.value.busy && check.value?.can_generate === true && matchesSize(check.value) &&
  check.value.duration > 0 && check.value.duration <= 60)
const canGenerate = computed(() => canReserve.value && exclusive.value && prompt.value.length <= 500)
const progress = computed(() => {
  const value = active.value?.progress
  return Number.isFinite(value) ? Math.max(0, Math.min(100, Math.round(value))) : null
})
const clip = job => '/api/realita/jobs/' + encodeURIComponent(job.id) + '/clip'
const seconds = duration => Number(duration).toFixed(2) + ' 秒'
function createdAt(job) {
  const date = new Date(job.created_at)
  return job.created_at && Number.isFinite(date.getTime())
    ? date.toLocaleString('zh-CN', { hour12: false }) : ''
}
const lifetime = new AbortController()
let pollTimer, pollRequest

// Diagnostic reads must not stop progress polling or re-submit a failed job.
const hasDiagnostics = computed(() => selected.value?.diagnostics_available === true)
const logsOpen = ref(false)
const logText = ref('')
const readingLog = ref(false)
const exporting = ref(false)
const exportMessage = ref('')
let logRequest, exportRequest
function resetDiagnostics() {
  logRequest?.abort()
  exportRequest?.abort()
  logsOpen.value = readingLog.value = exporting.value = false
  logText.value = exportMessage.value = ''
}
watch(() => hasDiagnostics.value && selected.value.id, resetDiagnostics, { flush: 'sync' })
watch(() => selected.value?.status, () => {
  if (logsOpen.value && hasDiagnostics.value) loadLogs()
})
async function loadLogs() {
  if (!hasDiagnostics.value || lifetime.signal.aborted) return
  logRequest?.abort()
  logRequest = new AbortController()
  const { signal } = logRequest
  logsOpen.value = readingLog.value = true
  try {
    const result = await requestJSON('/api/realita/jobs/' + encodeURIComponent(selected.value.id) + '/logs',
      { signal, cache: 'no-store' })
    if (signal.aborted) return
    if (!Array.isArray(result?.lines) || result.lines.some(line => typeof line !== 'string')) throw new Error()
    logText.value = result.lines.join('\n') || '暂无阶段记录。'
  } catch {
    if (!signal.aborted) logText.value = '暂时无法读取日志，请刷新设备与任务后再试。'
  } finally {
    if (!signal.aborted) readingLog.value = false
  }
}
async function exportDiagnostics() {
  const job = selected.value
  if (!hasDiagnostics.value || isActive(job) || exporting.value || lifetime.signal.aborted) return
  if (!window.confirm('导出任务 ' + job.id.slice(-8) + ' 的诊断包？\n\n包含程序版本、显卡环境和脱敏任务日志，不包含原图、音频、视频或提示词。仅下载到本机，不会自动上传。分享前请先检查内容。')) return
  exportRequest = new AbortController()
  const { signal } = exportRequest
  exporting.value = true
  exportMessage.value = ''
  try {
    const response = await fetch('/api/realita/jobs/' + encodeURIComponent(job.id) + '/diagnostics',
      { credentials: 'same-origin', signal, cache: 'no-store' })
    if (!response.ok || response.headers.get('content-type')?.split(';')[0] !== 'application/zip') throw new Error()
    const blob = await response.blob()
    if (!blob.size || signal.aborted) throw new Error()
    const link = document.createElement('a')
    const url = URL.createObjectURL(blob)
    try {
      link.href = url
      link.download = 'OCV-Realita-' + job.id + '.zip'
      document.body.appendChild(link)
      link.click()
      exportMessage.value = '已请求下载，请查看浏览器下载记录。诊断包未上传。'
    } finally {
      link.remove()
      window.setTimeout(() => URL.revokeObjectURL(url), 10000)
    }
  } catch {
    if (!signal.aborted) exportMessage.value = '导出失败，请刷新设备与任务后再试。无需重新生成视频。'
  } finally {
    if (!signal.aborted) exporting.value = false
  }
}

function resetPreview() {
  check.value = null
  exclusive.value = false
  selectedId.value = ''
}
function changeMode(single) {
  if (pending.value || singleMode.value === single || !singleSizes.value.length) return
  if (single) {
    const matching = singleSizes.value.find(size => size.ratio === format.value.ratio)
    singleSizeId.value = (matching || singleSizes.value[0]).id
  } else {
    singleSizeId.value = ''
  }
  resetPreview()
}
function changeTarget(id) {
  if (!supportsOutput.value || pending.value) return
  if (id === 'native') hdTarget.value = null
  else if (id === 'manual') hdTarget.value = { id, width: format.value.width, height: format.value.height }
  else {
    const preset = outputPresets.find(p => p.id === id)
    if (!preset) return
    hdTarget.value = { ...preset }
  }
  resetPreview()
}
function changeDimension(key, value) {
  if (pending.value || target.value?.id !== 'manual' || !['width', 'height'].includes(key)) return
  target.value[key] = value
  resetPreview()
}
function changeSize(id) {
  if (pending.value || target.value || id === sizeId.value || !sizes.value.some(size => size.id === id)) return
  if (singleMode.value) singleSizeId.value = id
  else hdSizeId.value = id
  resetPreview()
}
function changeAspect(ratio) {
  const choices = sizes.value.filter(size => size.ratio === ratio)
  changeSize((choices.find(size => size.tier === format.value.tier) || choices[0])?.id)
}

function choose(source, input) {
  const file = input.files?.[0]
  input.value = ''
  if (!file || pending.value) return
  const old = files.value[source.key]
  if (old) URL.revokeObjectURL(old.url)
  files.value[source.key] = null
  rights.value = false
  exclusive.value = false
  check.value = null
  error.value = ''
  if (!source.accept.split(',').some(suffix => file.name.toLowerCase().endsWith(suffix)) ||
      !file.size || file.size > source.limit * 1024 ** 2) {
    error.value = source.label + '格式或大小不符。请选择' + source.hint + '，不超过 ' + source.limit + ' MB。'
    return
  }
  files.value[source.key] = { file, url: URL.createObjectURL(file), id: '' }
  if (source.key === 'image') selectedId.value = ''
}

function stopPolling() {
  clearTimeout(pollTimer)
  pollRequest?.abort()
}
function rememberJob(job) {
  if (!job?.id || !Object.hasOwn(labels, job.status)) throw new Error('未收到有效任务信息。')
  jobs.value = [job, ...jobs.value.filter(item => item.id !== job.id)]
  if (!isActive(job) && !active.value) device.value.busy = false
}
// One in-flight poll at most. A refresh, cancellation or unmount supersedes it.
function schedulePoll() {
  const id = active.value?.id
  if (!id || needsRefresh.value || lifetime.signal.aborted) return
  pollTimer = setTimeout(async () => {
    pollRequest = new AbortController()
    const { signal } = pollRequest
    try {
      const job = await requestJSON('/api/realita/jobs/' + encodeURIComponent(id), { signal })
      if (signal.aborted) return
      if (job?.id !== id) throw new Error('任务编号不匹配。')
      rememberJob(job)
      schedulePoll()
    } catch (e) {
      if (signal.aborted) return
      needsRefresh.value = true
      error.value = '进度查询已暂停：' + e.message
    }
  }, 2000)
}

async function perform(action, work) {
  if (pending.value || lifetime.signal.aborted) return
  pending.value = action
  error.value = ''
  stopPolling()
  try {
    await work()
  } catch (e) {
    if (lifetime.signal.aborted) return
    error.value = e.message
    if (action !== 'check') needsRefresh.value = true
  } finally {
    pending.value = ''
    schedulePoll()
  }
}

function refresh() {
  return perform('status', async () => {
    exclusive.value = false
    const result = await requestJSON('/api/realita/status', { signal: lifetime.signal })
    if (!Array.isArray(result?.jobs)) throw new Error('未能读取本机任务列表。')
    const options = result.sizes || []
    const singles = result.single_sizes || []
    if (!Array.isArray(options) || !Array.isArray(singles) ||
        [...options, ...singles].some(s => !s?.id || !s.ratio || !s.tier ||
          ![s.width, s.height, s.base_width, s.base_height].every(n => Number.isInteger(n) && n > 0))) {
      throw new Error('无法读取数字人输出尺寸，请检查后端版本。')
    }
    const fallback = options.find(size => size.id === result.default_size_id) || options[0]
    const initial = result.gpu?.low_vram === true || result.gpu?.trial16 === true
      ? options.find(size => size.ratio === fallback.ratio && size.tier === '轻量') || fallback
      : fallback
    const preferred = options.find(size => size.id === hdSizeId.value) || initial
    device.value = result
    hdSizeId.value = preferred?.id || ''
    if (!singles.some(size => size.id === singleSizeId.value)) singleSizeId.value = ''
    if (!options.length || result.custom_output !== true) hdTarget.value = null
    if (check.value && !matchesSize(check.value)) check.value = null
    jobs.value = result.jobs
    selectedId.value = active.value?.id || selected.value?.id || (!files.value.image && jobs.value[0]?.id) || ''
    needsRefresh.value = false
  })
}

function submit(path, extra = {}) {
  return requestJSON('/api/realita/' + path, {
    method: 'POST', signal: lifetime.signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      image_id: files.value.image.id, audio_id: files.value.audio.id, confirm_rights: rights.value,
      ...(format.value.id && { size_id: format.value.id }), ...extra,
    }),
  })
}
function preflight() {
  if (!canCheck.value) return
  return perform('check', async () => {
    exclusive.value = false
    check.value = null
    for (const source of sources) {
      const item = files.value[source.key]
      if (item.id) continue
      const body = new FormData()
      body.append('file', item.file)
      const { asset } = await requestJSON('/api/editor/uploads', { method: 'POST', body, signal: lifetime.signal })
      if (!asset?.id) throw new Error(source.label + '尚未存入素材库。')
      item.id = asset.id
    }
    const result = await submit('preflight')
    if (!matchesSize(result)) throw new Error('预检返回的尺寸与所选尺寸不符，请刷新设备后重新预检。')
    check.value = result
  })
}
function generate() {
  if (!canGenerate.value) return
  return perform('generate', async () => {
    exclusive.value = false
    if (!await ensureH3Terms() || lifetime.signal.aborted) return
    const description = prompt.value.trim()
    const job = await submit('jobs', { exclusive_gpu: true, ...(description && { prompt: description }) })
    rememberJob(job)
    selectedId.value = job.id
  })
}
function cancel() {
  const job = active.value
  if (job?.status !== 'running') return
  return perform('cancel', async () => {
    const result = await requestJSON('/api/realita/jobs/' + encodeURIComponent(job.id) + '/cancel',
      { method: 'POST', signal: lifetime.signal })
    if (result?.id !== job.id) throw new Error('取消结果待核对。')
    rememberJob(result)
  })
}

onMounted(refresh)
onUnmounted(() => {
  lifetime.abort()
  stopPolling()
  resetDiagnostics()
  for (const item of Object.values(files.value)) if (item) URL.revokeObjectURL(item.url)
})
</script>

<template>
  <section class="content realita" aria-labelledby="realita-title">
    <div class="page-heading">
      <div>
        <p class="eyebrow">REALITA · TELA</p>
        <h1 id="realita-title">数字人工作室</h1>
        <p class="muted">让角色跟着原声说话或唱歌。最长 60 秒，仅在本机生成。</p>
      </div>
      <button type="button" :disabled="!!pending" @click="refresh">
        {{ pending === 'status' ? '正在检查…' : '刷新设备与任务' }}
      </button>
    </div>

    <div class="device" role="status">
      <span class="indicator" :class="{ ok: modelReady }">C 档模型 · {{ !device ? '待检查' : modelReady ? '已就绪' : '未就绪' }}</span>
      <span class="indicator" :class="{ ok: device?.gpu?.available }">
        显卡 · {{ !device ? '待检查' : device.gpu?.available ? '可用' : '暂不可用' }}
        <template v-if="Number.isFinite(device?.gpu?.free_mib)">（空闲 {{ (device.gpu.free_mib / 1024).toFixed(1) }} GiB）</template>
      </span>
      <span :class="{ warning: belowRecommended }">
        <strong v-if="belowRecommended">当前空闲显存偏低。</strong>
        建议至少留出 14 GB 空闲显存，显存不足可能生成失败。
        <template v-if="!singleMode && (device?.gpu?.low_vram === true || device?.gpu?.trial16 === true || belowRecommended)">
          {{ singleSizes.length ? '可切换到省显存单采模式，先试 4 秒音频。' : '请先用轻量档和 4 秒音频测试。' }}
        </template>
      </span>
      <span v-if="device?.busy || active">本机任务进行中</span>
      <span v-if="device && device.profile !== 'c'" class="warning">当前后端不支持 C 档，请更新本机 OCV 并重启。</span>
      <span v-else-if="!device?.ready && device?.reason" class="warning">{{ device.reason }}</span>
      <span v-if="device && !device.gpu?.available && !active" class="warning">{{ device.gpu?.reason || '显卡暂不可用。' }} 仍可预检素材，空闲后请刷新。</span>
    </div>
    <p v-if="error || needsRefresh" class="notice" role="alert">
      {{ error }} <template v-if="needsRefresh">请刷新设备与任务，核对原任务后再操作。</template>
    </p>

    <div class="realita-layout">
      <section class="pane setup" aria-label="准备生成">
        <h2>准备素材</h2>
        <div v-for="source in sources" :key="source.key" class="source">
          <label class="picker" :class="{ locked: !!pending }">
            <input type="file" :aria-label="'选择' + source.label" :accept="source.accept" :disabled="!!pending"
              @change="choose(source, $event.target)" />
            <img v-if="source.key === 'image' && files.image" :src="files.image.url" alt="角色原图" />
            <svg v-else viewBox="0 0 32 32" aria-hidden="true">
              <g v-if="source.key === 'image'">
                <circle cx="16" cy="11" r="6" />
                <path d="M5 28c0-6 5-9 11-9s11 3 11 9" />
              </g>
              <path v-else d="M4 13v6m5-11v16m5-20v24m5-18v12m5-15v18m5-12v6" />
            </svg>
            <span class="file-info">
              <strong>{{ source.label }}</strong>
              <span v-if="files[source.key]" class="filename" :title="files[source.key].file.name">{{ files[source.key].file.name }}</span>
              <small v-else>{{ source.hint }} · ≤ {{ source.limit }} MB</small>
            </span>
            <span class="pick-action">{{ files[source.key] ? '更换' : '选择' }}</span>
          </label>
          <audio v-if="source.key === 'audio' && files.audio" controls preload="metadata" :src="files.audio.url" aria-label="试听所选音频" />
        </div>
        <div v-if="singleSizes.length" class="render-mode" role="group" aria-label="生成模式">
          <button type="button" :aria-pressed="!singleMode" :disabled="!!pending" @click="changeMode(false)">高清 4+2</button>
          <button type="button" :aria-pressed="singleMode" :disabled="!!pending" @click="changeMode(true)">省显存单采（实验）</button>
          <small v-if="singleMode">单采只跑 4 步，不做二次精修，发丝和五官的细节会少一些。10 GB 是引擎预算，不是显存占用上限。建议先试 4 秒音频。</small>
        </div>
        <div v-if="supportsOutput" class="size-fields target-mode">
          <label>目标分辨率
            <select aria-label="目标分辨率" :value="target?.id || 'native'" :disabled="!!pending"
              @change="changeTarget($event.target.value)">
              <option value="native">原生档位 · 按画幅和清晰度选择</option>
              <option v-for="preset in outputPresets" :key="preset.id" :value="preset.id">
                {{ orientation(preset) }} {{ preset.id === 'square' ? '' : preset.id.split('-')[0] }} · {{ dimensions(preset) }}
              </option>
              <option value="manual">自定义宽高</option>
            </select>
          </label>
        </div>
        <div v-if="target?.id === 'manual'" class="size-fields dimension-fields">
          <label v-for="(name, key) in { width: '宽度', height: '高度' }" :key="key">{{ name }}（像素）
            <input type="number" min="256" max="1920" step="2" inputmode="numeric" :aria-label="'输出' + name"
              :value="target[key]" :disabled="!!pending" :aria-invalid="!!sizeError"
              @input="changeDimension(key, $event.target.value)" />
          </label>
          <small v-if="sizeError" class="warning" role="alert">{{ sizeError }}</small>
          <small v-else>宽高为 256–1920 的偶数，宽高比 1:2–2:1，总像素不超过 1920 × 1080。</small>
        </div>
        <div v-if="sizes.length && !target" class="size-fields">
          <label>画幅
            <select aria-label="画幅" :value="format.ratio" :disabled="!!pending"
              @change="changeAspect($event.target.value)">
              <option v-for="[ratio, label] in aspects" :key="ratio" :value="ratio">
                {{ ratio }} · {{ label }}
              </option>
            </select>
          </label>
          <label v-if="singleMode && tiers.length === 1">原生输出尺寸
            <output aria-label="原生输出尺寸">{{ dimensions(format) }}</output>
          </label>
          <label v-else>输出清晰度
            <select aria-label="输出清晰度" :value="sizeId" :disabled="!!pending"
              @change="changeSize($event.target.value)">
              <option v-for="size in tiers" :key="size.id" :value="size.id">
                {{ size.tier }} · {{ dimensions(size) }}
              </option>
            </select>
          </label>
        </div>
        <small v-if="target">目标分辨率是成片尺寸。引擎会匹配生成尺寸，必要时缩放输出；放大不等于原生高清。</small>
        <small v-else-if="format.tier === '轻量'">轻量档会降低生成分辨率，减少显存占用。</small>
        <p class="muted">点击预检后，图片和音频会存入本机素材库。请使用人声清晰的单轨音频，超过 60 秒需自行剪短。</p>
        <label class="consent">
          <input type="checkbox" v-model="rights" :disabled="!!pending" @change="exclusive = false" />
          我有权使用这张角色图和这段音频制作数字人视频。
        </label>
        <button class="wide" type="button" :disabled="!canCheck" @click="preflight">
          {{ pending === 'check' ? '正在检查素材…' : check ? '重新预检素材' : '预检素材' }}
        </button>
        <div v-if="check" class="report" role="status">
          <strong>{{ seconds(check.duration) }}</strong>
          <span v-if="target && check.native_width && check.native_height">
            引擎生成 {{ check.native_width }} × {{ check.native_height }} →
          </span>
          <span>成片 {{ check.width }} × {{ check.height }} · 目标 {{ check.target_frames }} 帧</span>
          <span v-if="check.duration > 60" class="warning">音频超过 60 秒，请先剪短后重新预检。</span>
          <span v-else-if="!check.can_generate" class="warning">预检未通过，当前素材不可生成。</span>
        </div>
        <div class="divider" />
        <div class="direction">
          <div class="row">
            <label for="realita-prompt">动作与表情 <small>选填</small></label>
            <small>{{ prompt.length }} / 500</small>
          </div>
          <textarea id="realita-prompt" v-model="prompt" maxlength="500" rows="3" :disabled="!!pending"
            placeholder="留空使用默认动作。例如：面向镜头，微笑着轻轻点头。" />
        </div>
        <label class="consent">
          <input type="checkbox" v-model="exclusive" :disabled="!canReserve" />
          <span v-if="device?.gpu?.coordinated === true">
            允许本次生成独占空闲的本机显卡，无需关闭集群。
            <small>生成前会核实集群空闲；若集群收到新任务，本地生成会中止并让出显卡。</small>
          </span>
          <span v-else>我已确认没有集群或其他显卡任务，允许本次独占本机显卡。</span>
        </label>
        <button class="primary wide" type="button" :disabled="!canGenerate" @click="generate">
          {{ pending === 'generate' ? '正在提交…' : active || device?.busy ? '已有任务运行中' : '生成数字人视频' }}
        </button>
      </section>

      <section class="pane output" aria-label="任务与结果">
        <div class="row">
          <h2>{{ selected ? '视频预览' : '取景预览' }}</h2>
          <div class="actions" v-if="selected">
            <button v-if="files.image" type="button" @click="selectedId = ''">查看取景</button>
            <a v-if="selected.status === 'completed'" :href="clip(selected)" :download="'Realita-' + selected.id + '.mp4'">下载 MP4 ↓</a>
          </div>
        </div>
        <div class="screen" :style="{ '--frame-ratio': previewRatio }">
          <video v-if="selected?.status === 'completed'" :key="selected.id" :src="clip(selected)" controls
            playsinline preload="metadata" aria-label="数字人视频预览" />
          <img v-else-if="!selected && files.image && !sizeError" class="crop" :src="files.image.url"
            :alt="'角色图按 ' + format.ratio + ' 居中裁切后的构图'" />
          <div v-else class="screen-state" role="status">
            <svg viewBox="0 0 84 72" aria-hidden="true">
              <path d="M17 5H6v11M67 5h11v11M6 56v11h11m50 0h11V56" />
              <circle cx="42" cy="28" r="13" />
              <path d="M19 57c2-10 10-15 23-15s21 5 23 15M5 31v7m5-11v16m5-12v7m54-7v7m5-11v16m5-12v7" />
            </svg>
            <strong>{{ selected ? labels[selected.status] : sizeError ? '请调整目标分辨率' : '选择一张角色图' }}</strong>
            <span>{{ selected ? selected.error || selected.stage : sizeError || '建议使用正面、脸部居中的半身像' }}</span>
          </div>
        </div>
        <div v-if="!selected && !sizeError" class="format">
          <strong>{{ format.ratio }} {{ orientation(format) }} · {{ dimensions(format) }} · 24 fps</strong>
          <p class="muted">图片自动等比放大或缩小、居中裁剪，透明区域填白。请确认脸和嘴没有被裁掉。</p>
          <p v-if="singleMode" class="muted">单采 · 按所选尺寸直接生成，只有 4 步。</p>
          <p v-else-if="!target" class="muted">4+2 先生成 {{ format.base_width }} × {{ format.base_height }}，再精修至输出尺寸。</p>
        </div>
        <p v-else-if="selected?.width && selected.height" class="format muted">
          <template v-if="isSingleJob(selected)">单采 · </template>
          <template v-if="selected.native_width && selected.native_height &&
            (selected.native_width !== selected.width || selected.native_height !== selected.height)">
            引擎 {{ selected.native_width }} × {{ selected.native_height }} → 输出
          </template>
          {{ dimensions(selected) }} · 24 fps
        </p>
        <section v-if="hasDiagnostics" class="diagnostics" aria-label="任务日志与诊断">
          <div class="row">
            <strong>任务 {{ selected.id.slice(-8) }}</strong>
            <div class="actions">
              <button type="button" :aria-expanded="logsOpen" aria-controls="realita-log"
                @click="logsOpen ? logsOpen = false : loadLogs()">{{ logsOpen ? '收起日志' : '查看日志' }}</button>
              <button v-if="!isActive(selected)" type="button" :disabled="exporting" @click="exportDiagnostics">
                {{ exporting ? '正在导出…' : '导出诊断包' }}
              </button>
            </div>
          </div>
          <p v-if="selected.status === 'failed' && selected.last_stage" class="warning">
            失败前的阶段：{{ selected.last_stage }}
          </p>
          <p v-if="selected.diagnostics_persisted === false" class="warning">
            本机未能保存这份日志，请在关闭 OCV 前导出诊断包。
          </p>
          <p v-if="exportMessage" class="muted" role="status">{{ exportMessage }}</p>
          <div v-show="logsOpen" id="realita-log">
            <div class="row">
              <small>脱敏任务日志</small>
              <button type="button" :disabled="readingLog" @click="loadLogs">{{ readingLog ? '正在读取…' : '刷新日志' }}</button>
            </div>
            <pre :aria-busy="readingLog" tabindex="0">{{ logText }}</pre>
          </div>
        </section>
        <p v-else-if="selected && !isActive(selected)" class="muted">此任务未提供诊断记录，旧版日志无法补录。</p>
        <div v-if="active" class="progress-row">
          <div class="row">
            <div role="status">
              <strong>任务 {{ active.id.slice(-8) }}<template v-if="progress !== null"> · {{ progress }}%</template></strong>
              {{ active.stage || labels[active.status] }}
            </div>
            <button type="button" :disabled="!!pending || active.status === 'canceling' || needsRefresh" @click="cancel">
              {{ pending === 'cancel' || active.status === 'canceling' ? '正在取消…' : '取消生成' }}
            </button>
          </div>
          <progress v-if="progress !== null" aria-label="数字人生成进度" :value="progress" max="100" />
        </div>
        <div class="row history-title">
          <h2>本机记录</h2><span class="muted">{{ jobs.length }} 条</span>
        </div>
        <p v-if="!jobs.length" class="muted">离开页面不会取消已提交的任务，回来时可继续查看。</p>
        <div v-else class="history">
          <button v-for="job in jobs" :key="job.id" type="button" class="job" :title="job.id"
            :aria-pressed="selectedId === job.id" @click="selectedId = job.id">
            <span>任务 {{ job.id.slice(-8) }}<small v-if="job.created_at">{{ createdAt(job) }}</small>
              <small v-if="job.width && job.height">{{ isSingleJob(job) ? '单采 · ' : '' }}{{ dimensions(job) }}</small></span>
            <span class="muted">{{ job.duration ? seconds(job.duration) : '—' }}</span>
            <span :class="{ ok: job.status === 'completed', warning: job.status === 'failed' }">{{ labels[job.status] }}</span>
          </button>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.realita {
  --mint: var(--ocv-accent, #83dec5);
  --faint: var(--ocv-muted, #a0aaa8);
  --rule: color-mix(in srgb, var(--faint) 24%, transparent);
  --surface: var(--ocv-panel, #202526);
  --inset: color-mix(in srgb, var(--ocv-bg, #151719) 68%, var(--surface));
  max-width: 1580px;
  container-type: inline-size;
  line-height: 1.65;
}
.realita .page-heading, .row, .device, .report { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 18px; }
.realita .page-heading, .row { justify-content: space-between; }
.realita h2 { margin: 0; font-size: 17px; font-weight: 600; }
.realita .muted, .realita small, .filename, .screen-state span { color: var(--faint); }
.realita .muted, .realita small, .filename { font-size: 13px; line-height: 1.7; }
.realita p.muted { margin: 0; }
.realita button, .output a { border-radius: 9px; min-height: 38px; padding: 8px 15px; }
.realita button:not(.primary), .output a { border: 1px solid var(--rule); background: var(--surface); }
.realita button:not(.primary, :disabled):hover, .output a:hover, .realita button[aria-pressed=true] {
  background: color-mix(in srgb, var(--mint) 7%, var(--surface));
  border-color: color-mix(in srgb, var(--mint) 60%, transparent);
}
.realita button:disabled, .locked { opacity: .55; }
.output a, .pick-action, .ok, .progress-row strong, .report strong { color: var(--mint); }
.output a { text-decoration: none; font-size: 13px; }
.device { padding: 0 0 18px; font-size: 13px; overflow-wrap: anywhere; }
.indicator { display: inline-flex; align-items: center; gap: 8px; }
.indicator::before { content: ''; width: 7px; height: 7px; border-radius: 100%; background: currentColor; }
.notice, .warning { color: var(--ocv-warning, #d6bc87); overflow-wrap: anywhere; }
.notice { margin: 0 0 18px; padding: 12px 16px; border-radius: 9px; background: #d6bc8710; }
.realita-layout { display: grid; grid-template-columns: minmax(360px, .95fr) minmax(0, 1.05fr); gap: 22px; align-items: start; }
.pane {
  min-width: 0; background: var(--surface); border: 1px solid var(--rule); border-radius: 16px;
  padding: clamp(18px, 2.1cqw, 28px); display: grid; grid-template-columns: minmax(0, 1fr); gap: 16px;
}
.picker {
  display: grid; position: relative; grid-template-columns: 58px minmax(0, 1fr) auto; align-items: center;
  padding: 13px; gap: 12px; border: 1px dashed var(--rule); border-radius: 11px; background: var(--inset);
}
.picker:not(.locked):hover, .picker:focus-within { border-color: var(--mint); }
.picker:focus-within { outline: 2px solid var(--mint); outline-offset: 3px; }
.picker input[type=file] {
  position: absolute; inset: 0; opacity: 0; width: 100%; height: 100%; cursor: pointer; display: block;
}
.picker img, .picker svg { width: 58px; height: 58px; border-radius: 8px; object-fit: contain; }
.realita svg { stroke: currentColor; fill: none; stroke-width: 1.6; stroke-linecap: round; color: var(--mint); }
.picker svg { padding: 11px; background: color-mix(in srgb, var(--mint) 7%, transparent); }
.file-info { display: grid; gap: 3px; min-width: 0; }
.filename { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pick-action { font-size: 13px; }
.source audio { display: block; width: 100%; min-width: 0; margin-top: 10px; height: 38px; color-scheme: dark; }
.render-mode { display: grid; grid-template-columns: 2fr 3fr; gap: 8px; }
.render-mode small { grid-column: 1 / -1; }
.realita .render-mode button { font-size: 14px; padding-inline: 6px; }
.render-mode button[aria-pressed=true] { color: var(--mint); font-weight: 700; }
.size-fields { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 3fr); gap: 12px; }
.size-fields.target-mode { grid-template-columns: minmax(0, 1fr); }
.size-fields.dimension-fields { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.dimension-fields small { grid-column: 1 / -1; }
.size-fields label { display: grid; gap: 6px; font-size: 14px; font-weight: 600; }
.size-fields output { display: flex; align-items: center; min-height: 42px; color: var(--mint); font-size: 16px; }
.size-fields select, .size-fields input[type=number] {
  width: 100%; min-width: 0; min-height: 42px; padding: 8px;
  font-size: 14px; font-weight: 400; color: inherit;
  background-color: var(--inset); border: 1px solid var(--rule); border-radius: 9px;
}
.consent { display: flex; gap: 9px; align-items: flex-start; cursor: pointer; }
.consent small { display: block; margin-top: 3px; }
.consent input[type=checkbox] { flex-shrink: 0; width: 16px; height: 16px; margin: 4px 0 0; }
.realita .wide { width: 100%; min-height: 42px; }
.realita .primary { background: var(--mint); color: #132720; font-weight: 700; }
.report { background: var(--inset); border-radius: 9px; padding: 12px; font-size: 13px; }
.divider { height: 1px; background: var(--rule); margin: 5px 0; }
.realita .direction label { display: flex; align-items: baseline; gap: 8px; font-size: 16px; font-weight: 600; }
.direction small { font-weight: 400; }
.realita .direction textarea {
  display: block; width: 100%; min-height: 80px; margin-top: 8px; padding: 12px;
  resize: vertical; font: inherit; line-height: 1.5; color: inherit;
  background: var(--inset); border: 1px solid var(--rule); border-radius: 9px;
}
.actions { display: flex; flex-wrap: wrap; gap: 8px; font-size: 13px; }
.screen {
  --frame-height: clamp(260px, 46vh, 540px);
  display: grid; grid-template: minmax(0, 1fr) / minmax(0, 1fr); place-items: center; overflow: hidden;
  height: var(--frame-height); width: 100%;
  background: radial-gradient(ellipse at center, #83dec50d, transparent 73%), #101515;
  border: 1px solid var(--rule); border-radius: 11px;
}
.screen video, .screen .crop { display: block; height: 100%; min-height: 0; min-width: 0; }
.screen video { width: 100%; object-fit: contain; }
.screen .crop {
  width: min(100%, calc((var(--frame-height) - 2px) * var(--frame-ratio))); height: auto;
  aspect-ratio: var(--frame-ratio); object-fit: cover; object-position: center; background: white;
}
.format { text-align: center; }
.diagnostics { display: grid; gap: 8px; padding: 12px; border-radius: 10px; background: var(--inset); font-size: 13px; }
.diagnostics button { padding: 6px 10px; font-size: 13px; }
.diagnostics p { margin: 0; overflow-wrap: anywhere; }
.diagnostics pre {
  margin: 6px 0 0; max-height: 220px; overflow-y: auto; white-space: pre-wrap; overflow-wrap: anywhere;
  border-top: 1px solid var(--rule); padding-top: 8px; font: 13px/1.6 Consolas, monospace;
}
.progress-row { overflow-wrap: anywhere; }
.progress-row progress { display: block; width: 100%; margin-top: 8px; height: 8px; accent-color: var(--mint); }
.screen-state { display: grid; justify-items: center; gap: 5px; padding: 20px; text-align: center; overflow-wrap: anywhere; }
.screen-state svg { width: 72px; margin-bottom: 12px; opacity: .82; }
.screen-state strong { font-size: 16px; }
.screen-state span { max-width: 42ch; font-size: 13px; }
.history-title { margin-top: 6px; }
.history { display: grid; gap: 7px; max-height: 280px; overflow: auto; padding: 4px; margin: -4px; }
.realita .job { display: grid; grid-template-columns: 1fr auto auto; gap: 20px; align-items: center; text-align: left; font-size: 13px; font-variant-numeric: tabular-nums; }
.realita .job small { display: block; }
@container (max-width: 800px) {
  .realita-layout { grid-template-columns: minmax(0, 1fr); }
}
@container (max-width: 410px) {
  .size-fields { grid-template-columns: minmax(0, 1fr); }
  .screen { height: auto; aspect-ratio: var(--frame-ratio); min-height: 230px; max-height: var(--frame-height); }
  .picker { grid-template-columns: 40px minmax(0, 1fr) auto; gap: 8px; padding: 10px; }
  .picker img, .picker svg { width: 40px; height: 40px; }
  .picker svg { padding: 6px; }
  .realita .job { gap: 8px; padding-inline: 8px; }
  .pane { padding: 14px; }
}
</style>
