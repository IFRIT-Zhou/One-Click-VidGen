<script setup>
import { computed, ref, watch } from 'vue'
import { api } from '../api.js'

const props = defineProps({
  jobId: { type: String, required: true },
  userId: [Number, String],
  advance: { type: Function, required: true },
  busy: Boolean,
  message: String,
})
const rows = ref([])
const revision = ref('')
const selected = ref(0)
const current = computed(() => rows.value[selected.value])
const scenes = computed(() => rows.value.filter(r => r.kind === 'scene').length)
const changed = computed(() => rows.value.filter(r => r.draft !== r.prompt))
const invalid = computed(() => rows.value.findIndex(r => !r.draft.trim() || (r.draft !== r.prompt && r.draft.length > 12000)))
const loading = ref(false)
const submitting = ref(false)
const error = ref('')
const retry = ref(0)
const storageWarning = ref(false)
const draftKey = computed(() => 'ocv.prompt-review:' + JSON.stringify([props.userId, props.jobId, revision.value]))
const list = ref(null)

watch([() => props.jobId, () => props.userId, retry], async ([id, user], _, onCleanup) => {
  let obsolete = false
  onCleanup(() => { obsolete = true })
  rows.value = []
  revision.value = ''
  selected.value = 0
  error.value = ''
  storageWarning.value = false
  loading.value = true
  try {
    if (!id || user == null) throw new Error('请先登录，再查看本次分镜。')
    const plan = await api.stepWorkflowPrompts(id)
    if (obsolete) return
    if (!plan.revision || !plan.items?.length) throw new Error('未读取到提示词，请刷新任务后重试。')
    revision.value = plan.revision
    // Keep only unsent edits, scoped to the signed-in account, project and exact plan.
    let saved
    try { saved = JSON.parse(sessionStorage.getItem(draftKey.value)) } catch { storageWarning.value = true }
    let poster = 0, scene = 0
    rows.value = plan.items.map(item => ({
      ...item,
      title: item.kind === 'scene' ? `场景参考 ${++scene}` : `画面 ${++poster}`,
      draft: typeof saved?.[item.id] === 'string' ? saved[item.id] : item.prompt,
    }))
  } catch (e) {
    if (!obsolete) error.value = e.message || '提示词读取失败，请重试。'
  } finally {
    if (!obsolete) loading.value = false
  }
}, { immediate: true })

function edits() {
  return Object.fromEntries(changed.value.map(r => [r.id, r.draft]))
}
function edit(value) {
  if (props.busy || submitting.value) return
  current.value.draft = value
  try {
    if (changed.value.length) sessionStorage.setItem(draftKey.value, JSON.stringify(edits()))
    else sessionStorage.removeItem(draftKey.value)
    storageWarning.value = false
  } catch { storageWarning.value = true }
}
function select(index) {
  selected.value = index
  list.value?.children[index]?.scrollIntoView({ block: 'nearest' })
}
async function approve() {
  if (props.busy || loading.value || submitting.value || !revision.value || !rows.value.length || invalid.value !== -1) return
  submitting.value = true
  const key = draftKey.value
  try {
    const ok = await props.advance('confirm_prompts', { jobId: props.jobId, revision: revision.value, updates: edits() })
    if (ok) {
      try { sessionStorage.removeItem(key) } catch { /* storage may be disabled */ }
    }
  } finally { submitting.value = false }
}
</script>

<template>
  <section class="prompt-review" aria-label="出图前核对提示词">
    <p v-if="loading" role="status">正在读取提示词…</p>
    <div v-else-if="error" role="alert">{{ error }} <button type="button" class="ghost-btn" @click="retry++">重新读取</button></div>
    <template v-else-if="current">
      <header>
        <div>
          <h2>出图前核对提示词</h2>
          <p>{{ rows.length - scenes }} 张画面<span v-if="scenes">，另生成 {{ scenes }} 张场景参考图</span>。尚未提交出图，确认后将按所选渠道生成，可能计费。</p>
        </div>
        <button class="primary-btn" type="button" :disabled="busy || submitting || invalid !== -1" @click="approve">
          {{ submitting ? '正在提交…' : `确认提示词，生成 ${rows.length} 张图` }}
        </button>
      </header>
      <p v-if="message" role="alert">{{ message }}</p>
      <button v-if="invalid !== -1" class="ghost-btn issue" type="button" @click="select(invalid)">
        {{ rows[invalid].title }} 的提示词{{ rows[invalid].draft.trim() ? '超过 12000 字' : '不能为空' }}，点击定位 →
      </button>
      <div class="review-grid">
        <nav ref="list" aria-label="待生成的画面">
          <button v-for="(row, i) in rows" :key="row.id" type="button" :aria-current="i === selected" @click="select(i)">
            <b>{{ row.title }}</b><small v-if="row.part > 1">第 {{ row.part }} 段</small>
            <small v-if="row.draft !== row.prompt">已改</small>
            <span>{{ row.text || row.draft }}</span>
          </button>
        </nav>
        <article>
          <header>
            <strong>{{ current.title }} · {{ selected + 1 }} / {{ rows.length }}</strong>
            <div class="actions">
              <button type="button" class="ghost-btn" :disabled="!selected" @click="select(selected - 1)">上一条</button>
              <button type="button" class="ghost-btn" :disabled="selected === rows.length - 1" @click="select(selected + 1)">下一条</button>
            </div>
          </header>
          <p v-if="current.kind === 'scene'" class="hint">这是多张画面共用的无人场景参考图，不计入成片画面数。请只描述环境，不要加入人物。</p>
          <p v-if="current.text" class="script">{{ current.text }}</p>
          <label :for="'prompt-' + selected">提示词 · 可直接修改</label>
          <textarea :key="current.id" :id="'prompt-' + selected" :value="current.draft" rows="10"
            :disabled="busy || submitting" @input="edit($event.target.value)" />
          <footer>
            <small>{{ current.draft.length }} / 12000</small>
            <button type="button" class="ghost-btn" :disabled="busy || submitting || current.draft === current.prompt" @click="edit(current.prompt)">恢复本条原稿</button>
          </footer>
        </article>
      </div>
      <p v-if="storageWarning" role="alert">浏览器无法暂存编辑，请勿切换页面或刷新。</p>
      <p v-else-if="changed.length">已修改 {{ changed.length }} 条，仅暂存在当前浏览器标签页，确认出图后提交。</p>
    </template>
    <footer v-if="$slots.default"><slot /></footer>
  </section>
</template>

<style scoped>
.prompt-review { display: grid; gap: 14px; min-width: 0; padding: 18px; background: var(--ocv-panel,var(--panel)); border: 1px solid var(--line); border-radius: 14px; }
header, footer, .actions { display: flex; gap: 9px; align-items: center; justify-content: space-between; flex-wrap: wrap; }
h2, p { margin: 0; }
h2 { font-size: 18px; margin-bottom: 5px; }
p, small { color: var(--ocv-muted,var(--muted)); line-height: 1.7; }
p { font-size: 13px; }
[role=alert], .issue { color: var(--ocv-danger,var(--danger)); }
.review-grid { display: grid; grid-template-columns: minmax(190px, 25%) minmax(0, 1fr); gap: 18px; }
nav { display: grid; align-content: start; gap: 6px; max-height: 57vh; overflow-y: auto; padding-right: 4px; }
nav button { display: block; text-align: left; white-space: normal; min-width: 0; height: auto; padding: 11px; background: transparent; border: 1px solid var(--line); border-radius: 9px; }
nav button[aria-current=true] { border-color: var(--ocv-accent,var(--accent)); background: color-mix(in srgb,var(--ocv-accent,var(--accent)) 9%, transparent); }
nav small { margin-left: 8px; color: var(--ocv-accent,var(--accent)); }
nav span { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; margin-top: 4px; color: var(--ocv-muted,var(--muted)); font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
article { display: grid; gap: 10px; min-width: 0; align-content: start; }
.script { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 20vh; overflow-y: auto; padding: 10px 14px; background: var(--ocv-bg,var(--bg)); border-radius: 8px; color: var(--ocv-text,var(--text)); }
.hint { color: var(--ocv-accent,var(--accent)); }
textarea { width: 100%; min-height: 200px; resize: vertical; line-height: 1.75; font-size: 14px; }
@media (max-width: 850px) {
  .review-grid { grid-template-columns: minmax(0,1fr); }
  nav { max-height: 155px; }
}
</style>
