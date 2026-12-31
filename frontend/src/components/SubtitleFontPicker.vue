<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { requestJSON } from '../api'

const props = defineProps({ modelValue: String, disabled: Boolean, readonly: Boolean, restore: Boolean })
const emit = defineEmits(['update:modelValue', 'missing'])
const endpoint = '/api/subtitle-fonts'
const isImported = font => /^OCVFont-[a-f0-9]{64}$/.test(font)
const system = ref(['Microsoft YaHei', 'SimHei', 'SimSun', 'Arial'])
const imported = ref([])
const canImport = ref(false), loading = ref(true), working = ref(false)
const query = ref(''), picker = ref(null)
const notice = ref(''), failures = ref([]), loadError = ref(''), faceError = ref('')
const lifetime = new AbortController()
onBeforeUnmount(() => lifetime.abort())

const current = computed(() => imported.value.find(item => item.font === props.modelValue))
const missing = computed(() => isImported(props.modelValue) && !current.value)
watch(missing, value => emit('missing', value), { immediate: true })
const labels = computed(() => {
  const counts = new Map()
  for (const { label } of imported.value) counts.set(label, (counts.get(label) || 0) + 1)
  return new Map(imported.value.map(({ font, label }) =>
    [font, counts.get(label) > 1 ? label + ' · ' + font.slice(-8) : label]))
})

// The stored value is a family name or a stable library ID, never a file path.
let preferenceKey
function remember(font) {
  if (!preferenceKey) return
  try {
    if (font) localStorage.setItem(preferenceKey, font)
    else localStorage.removeItem(preferenceKey)
  } catch { /* Private browsing may disable storage. */ }
}
function choose(font) {
  if (props.disabled || props.readonly || lifetime.signal.aborted) return
  emit('update:modelValue', font)
  remember(font)
  query.value = ''
  notice.value = ''
  failures.value = []
}
const selection = computed({ get: () => props.modelValue, set: choose })
async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const result = await requestJSON(endpoint, { signal: lifetime.signal })
    if (Array.isArray(result.fonts)) system.value = result.fonts
    canImport.value = Array.isArray(result.imported)
    imported.value = canImport.value ? result.imported.filter(item => isImported(item.font)) : []
    if (Number.isInteger(result.owner_id)) {
      preferenceKey = 'ocv.subtitle.font.' + result.owner_id
      if (props.restore && !props.disabled && !props.readonly) {
        let font
        try { font = localStorage.getItem(preferenceKey) } catch { return }
        if (system.value.includes(font) || imported.value.some(item => item.font === font)) {
          emit('update:modelValue', font)
        }
      }
    }
  } catch (error) {
    loadError.value = '无法读取字体库：' + error.message
  } finally {
    loading.value = false
  }
}
onMounted(load)

const term = computed(() => query.value.trim().toLowerCase())
const matches = name => name.toLowerCase().includes(term.value)
const library = computed(() => imported.value.filter(item => matches(labels.value.get(item.font)) || matches(item.family)))
const installed = computed(() => system.value.filter(matches))
const noResults = computed(() => !library.value.length && !installed.value.length)
const showSelected = computed(() => !installed.value.includes(props.modelValue)
  && !library.value.some(item => item.font === props.modelValue))
function chooseFirst(event) {
  if (event.isComposing) return
  event.preventDefault()
  const font = library.value[0]?.font || installed.value[0]
  if (term.value && font) choose(font)
}

// Only load the active face. Vue runs this cleanup on a switch and on unmount;
// a late response must not re-register an old user's font.
watch(() => current.value?.font, async (font, _, onCleanup) => {
  faceError.value = ''
  if (!font) return
  let face
  const controller = new AbortController()
  onCleanup(() => {
    controller.abort()
    if (face) document.fonts.delete(face)
  })
  try {
    const response = await fetch(endpoint + '/' + font + '/file', { credentials: 'include', signal: controller.signal })
    if (response.status === 404 && !controller.signal.aborted) {
      imported.value = imported.value.filter(item => item.font !== font)
      return
    }
    if (!response.ok) throw new Error()
    face = new FontFace(font, await response.arrayBuffer())
    await face.load()
    if (!controller.signal.aborted) document.fonts.add(face)
  } catch {
    if (!controller.signal.aborted) faceError.value = '示意图无法加载此字体，请生成真实预览帧核对。'
  }
})

async function importFiles(event) {
  const files = Array.from(event.target.files)
  event.target.value = ''
  if (!files.length || props.disabled || props.readonly || working.value) return
  working.value = true
  failures.value = []
  const start = props.modelValue
  const errors = []
  let first, firstNew, duplicates = 0
  try {
    for (const [index, file] of files.entries()) {
      if (lifetime.signal.aborted || props.disabled || props.readonly) return
      notice.value = `正在导入 ${index + 1} / ${files.length}…`
      try {
        if (!/\.(ttf|otf)$/i.test(file.name)) throw new Error('仅支持 TTF、OTF')
        if (!file.size) throw new Error('文件为空')
        if (file.size > 32 * 1024 * 1024) throw new Error('单个文件不能超过 32 MiB')
        const body = new FormData()
        body.append('file', file)
        const item = await requestJSON(endpoint, { method: 'POST', body, signal: lifetime.signal })
        if (!isImported(item.font)) throw new Error('未返回有效的字体编号')
        const exists = imported.value.some(entry => entry.font === item.font)
        if (item.duplicate || exists) duplicates++
        else firstNew ??= item
        if (!exists) imported.value.push(item)
        first ??= item
      } catch (error) {
        errors.push(file.name + '：' + error.message)
      }
    }
    const selected = firstNew || first
    const apply = selected && !props.disabled && !props.readonly && start === props.modelValue
    if (apply) choose(selected.font)
    failures.value = errors
    notice.value = [
      `新增 ${files.length - errors.length - duplicates} 款`,
      duplicates && `重复 ${duplicates} 款`,
      errors.length && `失败 ${errors.length} 个`,
      apply && `已应用「${labels.value.get(selected.font)}」`,
    ].filter(Boolean).join(' · ')
  } finally {
    working.value = false
  }
}

async function removeCurrent() {
  const item = current.value
  if (!item || props.disabled || props.readonly || working.value) return
  const label = labels.value.get(item.font)
  if (!window.confirm(`从字体库删除「${label}」？其他使用此字体的项目也会受影响。再次导出前需重新导入原文件或改选字体。`)) return
  working.value = true
  failures.value = []
  notice.value = ''
  try {
    await requestJSON(endpoint + '/' + item.font, { method: 'DELETE', signal: lifetime.signal })
    imported.value = imported.value.filter(entry => entry.font !== item.font)
    query.value = ''
    notice.value = `已删除「${label}」`
    try {
      if (preferenceKey && localStorage.getItem(preferenceKey) === item.font) remember(null)
    } catch { /* No stored preference. */ }
  } catch (error) {
    failures.value = ['删除失败：' + error.message]
  } finally {
    working.value = false
  }
}
</script>

<template>
  <div class="font-picker">
    <div class="font-bar">
      <span>字体</span>
      <template v-if="canImport && !readonly">
        <input ref="picker" hidden type="file" multiple accept=".ttf,.otf" aria-label="选择字体文件" @change="importFiles">
        <button type="button" :disabled="disabled || working" @click="picker.click()">导入字体</button>
        <button v-if="current" type="button" :disabled="disabled || working" @click="removeCurrent">删除所选</button>
      </template>
    </div>
    <input v-if="!readonly" v-model="query" type="search" aria-label="搜索字体" placeholder="搜索字体名称"
      :disabled="disabled || working || loading" @keydown.enter="chooseFirst">
    <select v-model="selection" aria-label="字幕字体" :disabled="disabled || working || loading">
      <option v-if="showSelected" :value="modelValue">
        {{ labels.get(modelValue) || (missing ? (loading ? '正在读取字体…' : '已导入字体缺失') : modelValue) }}
      </option>
      <optgroup v-if="library.length" label="我的字体">
        <option v-for="item in library" :key="item.font" :value="item.font">{{ labels.get(item.font) }}</option>
      </optgroup>
      <optgroup v-if="installed.length" label="系统字体">
        <option v-for="name in installed" :key="name" :value="name">{{ name }}</option>
      </optgroup>
    </select>
    <small v-if="noResults && term">没有匹配的字体，请更换关键词。</small>
    <small v-else-if="term">匹配 {{ library.length + installed.length }} 款，按回车应用第一项。</small>
    <small v-if="canImport && !readonly">可多选 TTF / OTF，单个不超过 32 MiB。请确认已获使用授权。</small>
    <small v-if="notice" role="status">{{ notice }}</small>
    <div v-if="failures.length" role="alert" class="font-errors">
      <div v-for="(message, index) in failures" :key="index">{{ message }}</div>
    </div>
    <div v-if="loadError" role="alert">{{ loadError }} <button type="button" @click="load">重试</button></div>
    <div v-else-if="!loading && missing" role="alert">此项目使用的字体已缺失。请重新导入原字体文件，或切换到其他字体。</div>
    <div v-else-if="!loading && !current && !system.includes(modelValue)" role="alert">在本机列表中未找到该字体，渲染时可能替换字体。请切换字体或核对真实预览。</div>
    <div v-if="faceError" role="alert">{{ faceError }}</div>
  </div>
</template>

<style scoped>
.font-picker { display:grid; gap:7px; min-width:0; font-size:13px; overflow-wrap:anywhere }
.font-bar { display:flex; align-items:center; flex-wrap:wrap; gap:8px }
.font-bar span { margin-right:auto }
.font-picker button { font-size:12px; padding:5px 10px; min-height:28px }
.font-picker input[hidden] { display:none }
.font-picker input, .font-picker select { box-sizing:border-box; width:100%; min-width:0; text-overflow:ellipsis }
.font-picker small, .font-picker [role="alert"] { font-size:12px; line-height:1.5; color:var(--muted,#a1aaa6) }
.font-picker [role="alert"] { color:var(--warning,#f4bf70) }
.font-picker [role="status"] { color:var(--accent,#85ddc9) }
.font-errors { max-height:7em; overflow:auto }
</style>
