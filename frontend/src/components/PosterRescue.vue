<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '../api.js'

// Studio keys this component by account and job. A late response can only
// update the instance it came from, never the next project.
const props = defineProps({
  jobId: { type: String, required: true },
  message: String,
  busy: Boolean,
})
const rows = ref([])
const pending = computed(() => rows.value.filter(row => !row.resolved))
const loading = ref(true)
const saving = ref(false)
const loadError = ref('')
const error = ref('')
const stale = ref(false)
const dialog = ref(null)
const selected = ref(0)
const current = computed(() => pending.value[selected.value])
const blocking = computed(() => loading.value || saving.value || !!pending.value.length)
defineExpose({ blocking })

const mode = ref('prompt')
const draft = ref('')
const keep = ref([])
const image = ref(null)
const preview = ref('')
watch(image, (file, _, cleanup) => {
  preview.value = file ? URL.createObjectURL(file) : ''
  const url = preview.value
  if (url) cleanup(() => URL.revokeObjectURL(url))
})
const changed = computed(() => current.value && (
  draft.value.trim() !== current.value.prompt.trim()
  || JSON.stringify(keep.value) !== JSON.stringify(current.value.keep)
))
const canSave = computed(() => !props.busy && !saving.value && !stale.value && current.value && (
  mode.value === 'image' ? !!image.value : changed.value && !!draft.value.trim()
))

function caption(row) {
  const part = row.part.match(/part_(\d+)$/)?.[1]
  const shot = row.id.match(/^poster_(\d+)$/)?.[1]
  return (part ? '第 ' + Number(part) + ' 段 · ' : '') + (shot ? '画面 ' + Number(shot) : row.id)
}
function select(index) {
  selected.value = index
  mode.value = 'prompt'
  draft.value = current.value?.prompt || ''
  keep.value = [...(current.value?.keep || [])]
  image.value = null
  error.value = ''
  stale.value = false
}
function choose(event) {
  if ((changed.value || image.value) && !window.confirm('当前画面的修改还没有保存。放弃修改并切换画面？')) {
    event.target.value = String(selected.value)
    return
  }
  select(Number(event.target.value))
}
function apply({ items }) {
  rows.value = items.map(item => ({
    ...item, keep: item.references.map((_, i) => item.keep == null || item.keep.includes(i)),
  }))
  select(0)
}
async function load() {
  loading.value = true
  loadError.value = ''
  try {
    apply(await api.posterRescue(props.jobId))
  } catch (e) {
    loadError.value = e.message || '暂时无法读取失败图片'
  } finally {
    loading.value = false
  }
}
onMounted(load)

function pickImage(event) {
  const file = event.target.files?.[0]
  if (!file) return
  event.target.value = ''
  image.value = null
  error.value = ''
  if (!/\.(jpe?g|png|webp)$/i.test(file.name) || !file.size || file.size > 20 * 1024 * 1024) {
    error.value = '请使用不超过 20 MiB 的 JPG、PNG 或 WebP 图片。'
    return
  }
  image.value = file
}
async function save() {
  if (!canSave.value) return
  const row = current.value
  const data = new FormData()
  for (const name of ['part', 'id', 'revision']) data.append(name, row[name])
  if (mode.value === 'image') {
    data.append('image', image.value)
  } else {
    data.append('prompt', draft.value.trim())
    data.append('keep', JSON.stringify(keep.value.flatMap((yes, i) => yes ? [i] : [])))
  }
  saving.value = true
  error.value = ''
  try {
    apply(await api.savePosterRescue(props.jobId, data))
    if (!pending.value.length) dialog.value?.close()
  } catch (e) {
    stale.value = e.status === 409
    error.value = e.message || '保存失败，请重试。'
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <span v-if="loading" role="status">正在核对失败图片…</span>
  <div v-else-if="loadError">{{ message }} · {{ loadError }}
    <button type="button" @click="load">重新读取</button>
  </div>
  <span v-else-if="!rows.length">{{ message }}</span>
  <template v-else>
    <div class="rescue-status" role="status">
      <strong>{{ pending.length ? pending.length + ' 张图片待处理' : '失败图片已处理，尚未续跑' }}</strong>
      <p>{{ current ? caption(current) + '：' + current.reason : '请点击「断点续跑」。未生成的图片可能发往云端并计费。' }}</p>
    </div>
    <button v-if="current" type="button" class="primary rescue-open" :disabled="busy" @click="dialog.showModal()">处理失败图片</button>
    <dialog ref="dialog" class="rescue-dialog" aria-labelledby="rescue-title" @cancel="saving && $event.preventDefault()">
      <header><h2 id="rescue-title">处理失败图片</h2>
        <button type="button" :disabled="saving" @click="dialog.close()">关闭</button>
      </header>
      <fieldset v-if="current" :disabled="saving || busy">
        <select v-if="pending.length > 1" aria-label="选择失败画面" :value="selected" @change="choose">
          <option v-for="(row, i) in pending" :key="row.part + ':' + row.id" :value="i">{{ caption(row) }}</option>
        </select>
        <strong v-else>{{ caption(current) }}</strong>
        <p class="reason">{{ current.reason }}</p>
        <div class="choices">
          <label><input v-model="mode" type="radio" value="prompt"> 修改提示词或参考图</label>
          <label><input v-model="mode" type="radio" value="image"> 用本地图片替换</label>
        </div>
        <template v-if="mode === 'prompt'">
          <label>画面提示词<textarea v-model="draft" rows="6" maxlength="12000"></textarea></label>
          <template v-if="current.references.length">
            <p>只勾选要保留的参考图。取消后请同步修改提示词中的图号。</p>
            <label v-for="(name, i) in current.references" :key="i">
              <input v-model="keep[i]" type="checkbox"> {{ name }}
            </label>
          </template>
          <p v-if="!changed">请修改提示词或调整参考图后再保存，避免重复提交原内容。</p>
        </template>
        <template v-else>
          <label>选择有权使用的静态图片（JPG、PNG 或 WebP，最多 20 MiB、3200 万像素）
            <input type="file" accept=".jpg,.jpeg,.png,.webp" @change="pickImage">
          </label>
          <img v-if="preview" :src="preview" :alt="image?.name">
          <p>本地图片将直接用于这一镜，不再为这一镜请求生成。</p>
        </template>
        <p class="note">保存后本轮不能再改，不会立即生成。全部处理后请点击「断点续跑」，未生成的图片可能发往云端并计费。</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <button v-if="stale" type="button" @click="dialog.close(); load()">重新读取失败图片</button>
        <button type="button" class="primary rescue-save" :disabled="!canSave" @click="save">
          {{ saving ? '正在保存…' : mode === 'image' ? '保存本地替换' : '保存本镜修改' }}
        </button>
      </fieldset>
    </dialog>
  </template>
</template>

<style scoped>
.rescue-status { min-width: 0; }
.rescue-dialog { box-sizing: border-box; width: min(640px,94vw); max-height: 90dvh; padding: 22px; border: 1px solid var(--ocv-border); border-radius: 16px; background: var(--ocv-panel); color: var(--ocv-text); overflow: auto; }
.rescue-dialog::backdrop { background: #0009; }
.rescue-dialog header, .choices { display: flex; align-items: center; flex-wrap: wrap; gap: 12px; }
.rescue-dialog header { justify-content: space-between; margin-bottom: 12px; }
.rescue-dialog h2 { margin: 0; font-size: 18px; }
.rescue-dialog fieldset { display: grid; grid-template-columns: minmax(0, 1fr); gap: 10px; min-width: 0; padding: 0; margin: 0; border: 0; }
.rescue-dialog p, .rescue-dialog label { font-size: 13px; line-height: 1.6; overflow-wrap: anywhere; }
.rescue-dialog p { color: var(--ocv-muted); margin: 0; }
.rescue-dialog .reason { color: var(--ocv-warning); }
.rescue-dialog [role=alert] { color: var(--ocv-danger); }
.rescue-dialog .choices, .rescue-dialog .note { padding: 10px; border-radius: 10px; background: var(--ocv-bg); }
.rescue-dialog textarea { box-sizing: border-box; display: block; width: 100%; line-height: 1.6; resize: vertical; margin-top: 4px; }
.rescue-dialog input[type=file] { display: block; max-width: 100%; margin-top: 6px; }
.rescue-dialog img { max-width: 100%; max-height: 25vh; justify-self: center; }
.rescue-save { justify-self: end; }
</style>
