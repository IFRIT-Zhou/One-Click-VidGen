<script setup>
// 项目设置 · AI 预算与 AI 操作记录。上限只能在这里由人设置；AI 经 MCP 提交生成前会被检查。
import { computed, ref, watch } from 'vue'
import { requestJSON } from '../api'

const props = defineProps({ projectId: { type: String, required: true }, open: Boolean })
const emit = defineEmits(['summary'])
const KEYS = [['image_requests', '出图', '张'], ['paid_video_shots', '付费动态镜头', '镜'], ['language_tasks', '规划/改写任务', '次']]
const budget = ref(null), items = ref([]), draft = ref({}), busy = ref(''), message = ref(''), error = ref('')
const base = computed(() => '/api/video-studio/' + encodeURIComponent(props.projectId))
const dirty = computed(() => budget.value && KEYS.some(([k]) => (draft.value[k] ?? null) !== (budget.value.limits[k] ?? null)))
const statusText = { submitting: '提交中', submitted: '已提交', failed: '未提交（被拒绝）', unknown: '结果待查' }
const opLabel = row => (row.label || row.operation || '').split(/[，。；]/)[0]

function accept(data) {
  const next = data?.budget || data
  if (!next?.limits || !next?.used || !next?.remaining) { error.value = '暂时读不到 AI 预算（OCV 后台可能需要重启到新版本）。'; return }
  budget.value = next
  if (Array.isArray(data.items)) items.value = data.items
  draft.value = { ...budget.value.limits }
  emit('summary', summary(budget.value))
}
function summary(b) {
  if (!b?.limited) return '未设上限'
  return KEYS.filter(([k]) => b.limits[k] != null).map(([k, label]) => `${label} ${b.used[k]}/${b.limits[k]}`).join(' · ')
}
async function act(kind, fn) {
  const identity = props.projectId
  busy.value = kind; message.value = ''; error.value = ''
  try { await fn() } catch (e) { if(identity === props.projectId) error.value = e.message } finally { if(identity === props.projectId) busy.value = '' }
}
const refresh = () => act('read', async () => { const identity=props.projectId; const data=await requestJSON(base.value + '/agent-activity?limit=50'); if(identity===props.projectId) accept(data) })
const save = () => act('save', async () => {
  const limits = Object.fromEntries(KEYS.map(([k]) => [k, draft.value[k] === '' || draft.value[k] == null ? null : Math.max(0, Math.floor(Number(draft.value[k])))]))
  accept({ ...(await requestJSON(base.value + '/agent-budget', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ limits }) })), items: items.value })
  message.value = '已保存。AI 之后提交生成时会按这个上限检查，超出会被拒绝并提示你。'
})
const reset = () => {
  if (!window.confirm('把已用次数清零？上限不变，操作记录保留。')) return
  act('reset', async () => { accept({ budget: await requestJSON(base.value + '/agent-budget/reset-usage', { method: 'POST' }), items: items.value }); message.value = '已用次数已清零。' })
}
const when = t => { const d = new Date(t * 1000); return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}` }
const units = u => KEYS.filter(([k]) => u?.[k]).map(([k, label, unit]) => `${label} ${u[k]} ${unit}`).join('，')
watch(() => props.projectId, () => { budget.value=null; items.value=[]; draft.value={}; busy.value=''; emit('summary','读取中'); refresh() }, { immediate:true })
watch(() => props.open, open => { if(open) refresh() })
defineExpose({ refresh })
</script>

<template>
  <section class="agent-budget" aria-label="AI 预算与操作记录">
    <header><strong>AI 预算</strong><small>只限制 AI（通过 MCP）提交的生成；你在界面里的操作不受影响。留空表示不限。</small></header>
    <div v-if="budget" class="ab-grid">
      <label v-for="[key, label, unit] in KEYS" :key="key">
        <span>{{ label }}上限</span>
        <span class="ab-input"><input v-model="draft[key]" type="number" min="0" step="1" placeholder="不限" :disabled="!!busy"> {{ unit }}</span>
        <small>已用 {{ budget.used[key] }}{{ budget.limits[key] != null ? '，剩余 ' + budget.remaining[key] : '' }}</small>
      </label>
    </div>
    <p class="ab-note">按请求次数计：出图每张 1 次；动态视频只计视频 API 和集群 H3 的镜头（本机 ComfyUI 不计）；一次分镜规划可能包含多次模型调用，按 1 次任务计。被 OCV 拒绝、没有提交的请求会退回额度。</p>
    <div class="ab-actions">
      <button v-if="dirty" type="button" class="primary-btn" :disabled="!!busy" @click="save">{{ busy === 'save' ? '保存中…' : '保存预算' }}</button>
      <button type="button" class="ab-btn" :disabled="!!busy || !budget" @click="reset">已用清零</button>
      <button type="button" class="ab-link" :disabled="!!busy" @click="refresh">刷新</button>
    </div>
    <p v-if="message" class="ab-ok" role="status">{{ message }}</p>
    <p v-if="error" class="ab-err" role="alert">{{ error }}</p>
    <details class="ab-log" :open="items.length > 0 && items.length <= 8">
      <summary>AI 操作记录（{{ items.length }}）</summary>
      <p v-if="!items.length" class="ab-note">AI 还没有在这个项目里修改或生成过内容。</p>
      <ol v-else>
        <li v-for="row in items" :key="row.id">
          <span class="ab-time">{{ when(row.time) }}</span>
          <span class="ab-what"><b>{{ opLabel(row) }}</b><small v-if="row.shot_ids?.length"> · 镜头 {{ row.shot_ids.slice(0, 6).join('、') }}{{ row.shot_ids.length > 6 ? ' 等 ' + row.shot_ids.length + ' 个' : '' }}</small><small v-if="units(row.units)"> · {{ units(row.units) }}</small></span>
          <span class="ab-status" :class="row.status">{{ statusText[row.status] || row.status }}{{ row.refunded && Object.keys(row.refunded).length ? '，已退回额度' : '' }}</span>
        </li>
      </ol>
    </details>
  </section>
</template>

<style scoped>
.agent-budget{display:grid;gap:10px;padding:16px;border:1px solid var(--border,#35423f);border-radius:12px}
.agent-budget header{display:grid;gap:4px}.agent-budget header small,.ab-note,.ab-grid small{color:var(--muted,#aab8b3);font-size:12px;line-height:1.6}
.ab-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.ab-grid label{display:grid;gap:4px;font-size:13px}.ab-input{display:flex;align-items:center;gap:6px}.ab-input input{width:100px}
.agent-budget .ab-btn{padding:7px 12px;border:1px solid var(--border,#35423f);border-radius:8px;background:transparent;color:var(--text,#eef3f1);cursor:pointer}.agent-budget .ab-btn:disabled{opacity:.45}
.ab-note{margin:0}.ab-actions{display:flex;gap:8px;flex-wrap:wrap}
.agent-budget .ab-link{background:none;border:0;color:var(--muted,#aab8b3);text-decoration:underline;cursor:pointer}
.ab-ok{margin:0;font-size:13px;color:var(--accent,#81d9bd)}.ab-err{margin:0;font-size:13px;color:var(--warning,#e6ba62)}
.ab-log summary{cursor:pointer;font-size:13px}.ab-log ol{list-style:none;margin:8px 0 0;padding:0;display:grid;gap:6px;max-height:320px;overflow:auto}
.ab-log li{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:10px;align-items:baseline;font-size:12px;padding:6px 0;border-bottom:1px solid var(--border,#35423f)}
.ab-time{color:var(--muted,#aab8b3);font-variant-numeric:tabular-nums}.ab-what{min-width:0;overflow-wrap:anywhere}.ab-what small{color:var(--muted,#aab8b3)}
.ab-status{white-space:nowrap;color:var(--muted,#aab8b3)}.ab-status.submitted{color:var(--accent,#81d9bd)}.ab-status.failed,.ab-status.unknown{color:var(--warning,#e6ba62)}
@media(max-width:520px){.ab-log li{grid-template-columns:1fr}.ab-status{white-space:normal}}
</style>
