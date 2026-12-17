<script setup>
// AI 预算与操作记录（全局，不绑定项目）。上限只能在这里由人设置；AI 经 MCP 提交生成前会被检查。
import { computed, onMounted, ref } from 'vue'
import { requestJSON } from '../api'
import { ensureH3Terms } from '../h3Terms'

const KEYS = [['image_requests', '出图（总）', '张'], ['vibe_image_requests', '其中 Vibe 动效出图', '张'], ['paid_video_shots', '付费动态视频', '镜'],
  ['paid_tts_requests', '付费配音', '次'], ['language_tasks', '规划/改写任务', '次'], ['full_jobs', '整期制作', '期']]
const HINTS = { image_requests: '所有出图合计，包含下面的 Vibe 动效出图', vibe_image_requests: 'Vibe 原图分层等提取背景、素材的出图；同时计入总出图', paid_video_shots: '视频 API 和集群 H3；本地 Tela 和外部工作流不计',
  paid_tts_requests: 'AI 单独调用的集群或 Qwen 配音，每次请求计 1 次；本机 IndexTTS 不计',
  language_tasks: '一次规划可能多次调用模型，仍按 1 次计', full_jobs: '整期制作或续跑按 1 期计，不按其中的图片张数计' }
const PERIODS = [['daily', '每天上限', '每天 0 点重计'], ['total', '累计上限', '持续累计，直到手动清零']]
const PRESETS = [
  ['不限制', { daily: {}, total: {} }],
  ['谨慎试用', { daily: { image_requests: 10, vibe_image_requests: 2, paid_video_shots: 2, paid_tts_requests: 5, language_tasks: 5, full_jobs: 1 }, total: {} }],
  ['日常制作', { daily: { image_requests: 60, vibe_image_requests: 10, paid_video_shots: 10, paid_tts_requests: 30, language_tasks: 30, full_jobs: 3 }, total: {} }],
]
const KIND = { video: '动态视频', job: '图文/任务', image_studio: '图片工作室' }
const STATUS = { submitting: '提交中', submitted: '已提交', failed: '未提交（被拒绝）', unknown: '结果待查' }

const budget = ref(null), items = ref([]), projects = ref([]), totals = ref({}), count = ref(0)
const draft = ref({ daily: {}, total: {} }), filter = ref(''), showEdits = ref(true)
const busy = ref(''), message = ref(''), error = ref(''), activityError = ref('')
const norm = v => (v === '' || v == null) ? null : Number(v)
const invalid = computed(() => PERIODS.some(([p]) => KEYS.some(([k]) => {
  const value = norm(draft.value[p][k])
  return value != null && (!Number.isInteger(value) || value < 0 || value > 100000)
})))
const dirty = computed(() => budget.value && PERIODS.some(([p]) => KEYS.some(([k]) => norm(draft.value[p][k]) !== (budget.value.limits[p][k] ?? null))))
const summary = computed(() => {
  const b = budget.value
  if (!b?.limited) return '未设上限'
  const counts = PERIODS.map(([p, label]) => {
    const count = KEYS.filter(([k]) => b.limits[p][k] != null).length
    return count ? `${count} 项设有${label}` : ''
  })
  return counts.filter(Boolean).join(' · ')
})

function restoreDraft() {
  const limits = budget.value.limits
  draft.value = { daily: { ...limits.daily }, total: { ...limits.total } }
  message.value = ''
}
function acceptBudget(b, keepDraft = false) {
  if (PERIODS.some(([p]) => !b?.limits?.[p] || !b?.used?.[p] || !b?.remaining?.[p])) { error.value = '暂时读不到 AI 预算，请刷新重试。'; return false }
  budget.value = b
  if (!keepDraft) restoreDraft()
  return true
}
async function act(kind, fn) {
  busy.value = kind; message.value = ''; error.value = ''
  try { await fn() } catch (e) { error.value = e.message } finally { busy.value = '' }
}
const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })
async function load() {
  const q = new URLSearchParams({ limit: '200', include_edits: String(showEdits.value) })
  if (filter.value) q.set('project', filter.value)
  const data = await requestJSON('/api/agent/activity?' + q)
  // 筛选和刷新仍要更新已用次数，但不应把用户正在填写的上限换回旧值。
  if (!acceptBudget(data?.budget, dirty.value)) return
  items.value = Array.isArray(data.items) ? data.items : []
  count.value = data.count || 0
  totals.value = data.totals || {}
  if (!filter.value) projects.value = Array.isArray(data.projects) ? data.projects : []
}
async function refresh() {
  activityError.value = ''
  await act('read', load)
  activityError.value = error.value
}
const save = () => act('save', async () => {
  const body = Object.fromEntries(PERIODS.map(([p]) => [p, Object.fromEntries(KEYS.map(([k]) => [k, norm(draft.value[p][k])]))]))
  if (acceptBudget(await requestJSON('/api/agent/budget', json('PUT', body)))) message.value = '预算已保存，下一次 AI 提交时生效。'
})
function applyPreset(limits) {
  draft.value = Object.fromEntries(PERIODS.map(([p]) => [p, Object.fromEntries(KEYS.map(([k]) => [k, limits[p][k] ?? null]))]))
  message.value = dirty.value ? '' : '当前预算已与这个预设一致。'
}
function reset(period) {
  if (!window.confirm(period === 'daily' ? '把今天的已用次数清零？' : '把累计已用次数清零？上限不变，操作记录保留。')) return
  act('reset', async () => { if (acceptBudget(await requestJSON('/api/agent/budget/reset-usage', json('POST', { period })), dirty.value)) message.value = '已清零。' })
}
const when = t => { const d = new Date(t * 1000); return `${d.getMonth() + 1}/${d.getDate()} ${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}` }
const units = u => KEYS.filter(([k]) => u?.[k]).map(([k, name, unit]) => `${name} ${u[k]} ${unit}`).join('，')
const opLabel = row => (row.label || row.operation || '').split(/[，。；]/)[0]
const short = id => (id || '').length > 12 ? id.slice(0, 8) + '…' : id
onMounted(refresh)
</script>

<template>
  <section class="agent-budget" aria-label="AI 预算与操作记录">
    <article id="agent-budget" class="ab-card" tabindex="-1">
      <header>
        <div><h2>AI 预算</h2><p>这里限制的是 AI 能提交多少张图、多少段视频等，不是金额。所有项目共用，不影响你手动制作。</p></div>
        <span class="ab-summary" :class="{ on: budget?.limited }">{{ budget ? '当前生效：' + summary : error ? '未能读取' : '读取中…' }}</span>
      </header>
      <div class="ab-presets"><span>快速设置：</span><button v-for="[name, limits] in PRESETS" :key="name" type="button" class="ab-btn" :disabled="!!busy || !budget" @click="applyPreset(limits)">{{ name }}</button><span>第一次用？选「谨慎试用」，核对后点「保存预算」。</span></div>
      <p class="ab-note">留空表示不限，填 0 会拦下该项请求。每天和累计上限都设置时，任一项超限就不提交。</p>
      <form v-if="budget" id="agent-budget-fields" @submit.prevent="save">
       <div class="ab-table" role="table" aria-label="AI 预算上限">
        <div class="ab-row ab-head" role="row"><span role="columnheader">类别</span><span v-for="[p, label, hint] in PERIODS" :key="p" role="columnheader">{{ label }}<small>{{ hint }}</small></span></div>
        <div v-for="[key, name, unit] in KEYS" :key="key" class="ab-row" :class="{ 'ab-sub': key === 'vibe_image_requests' }" role="row">
          <span role="rowheader"><b>{{ name }}</b><small>{{ HINTS[key] }}</small></span>
          <label v-for="[p, label] in PERIODS" :key="p" class="ab-cell" role="cell">
            <span class="ab-period">{{ label }}</span>
            <span class="ab-input"><input v-model="draft[p][key]" type="number" min="0" max="100000" step="1" placeholder="不限" :disabled="!!busy" :aria-label="name + label" @input="message = ''"> {{ unit }}</span>
            <small>已用 {{ budget.used[p][key] ?? 0 }}{{ budget.limits[p][key] != null ? '，剩余 ' + (budget.remaining[p][key] ?? '待刷新') : '' }}</small>
          </label>
        </div>
       </div>
      </form>
      <div class="ab-actions">
        <button type="submit" form="agent-budget-fields" class="primary-btn" :disabled="!!busy || !dirty || invalid">{{ busy === 'save' ? '保存中…' : '保存预算' }}</button>
        <button v-if="dirty" type="button" class="ab-btn" :disabled="!!busy" @click="restoreDraft">撤销更改</button>
        <button type="button" class="ab-btn" :disabled="!!busy || !budget" @click="reset('daily')">今天已用清零</button>
        <button type="button" class="ab-btn" :disabled="!!busy || !budget" @click="reset('total')">累计已用清零</button>
        <button type="button" class="ab-link" :disabled="!!busy" @click="refresh">刷新</button>
      </div>
      <p v-if="invalid" class="ab-err" role="alert">请填 0 到 100000 之间的整数，或留空表示不限。</p>
      <p v-else-if="dirty" class="ab-err" role="status">点「保存预算」后更改才会生效。剩余次数仍按当前上限计算。</p>
      <p v-if="message" class="ab-ok" role="status">{{ message }}</p>
      <p v-if="error" class="ab-err" role="alert">{{ error }}</p>
      <p class="ab-note">请求被 OCV 拒绝时会退回次数，已提交后失败则不会自动退回。清零只重置次数，不会退款或删除记录。</p>
      <div class="ab-terms"><button type="button" class="ab-btn" @click="ensureH3Terms(true)">MiniMax H3 使用条件</button><span>用本地 Tela 或集群 H3 做视频前请先查看。确认使用条件不会开启 AI 生成权限。</span></div>
    </article>

    <article id="agent-activity" class="ab-card" tabindex="-1">
      <header>
        <div><h2>AI 操作记录</h2><p>查看 AI 在 OCV 里改了什么、提交了哪些任务。「已提交」不代表已生成成功或已扣费。</p><p v-if="units(totals)">当前范围内的用量（含提交中和结果待查）：{{ units(totals) }}。</p></div>
        <div class="ab-filters">
          <select v-model="filter" aria-label="按项目筛选" :disabled="!!busy" @change="refresh"><option value="">全部项目</option><option v-for="p in projects" :key="p.id" :value="p.id">{{ KIND[p.kind] || '项目' }} · {{ short(p.id) }}</option></select>
          <label><input v-model="showEdits" type="checkbox" :disabled="!!busy" @change="refresh"> 显示普通修改</label>
          <button type="button" class="ab-btn" :disabled="!!busy" @click="refresh">{{ busy === 'read' ? '读取中…' : '刷新记录' }}</button>
        </div>
      </header>
      <p v-if="activityError" class="ab-err" role="alert">未能刷新记录：{{ activityError }}</p>
      <p v-else-if="budget && !items.length" class="ab-note">{{ filter || !showEdits ? '当前筛选条件下没有记录。' : '还没有 AI 操作记录。只检查连接不会留下记录，修改内容或提交任务后再来刷新。' }}</p>
      <ol v-else-if="items.length" class="ab-log">
        <li v-for="row in items" :key="row.id">
          <span class="ab-time">{{ when(row.time) }}</span>
          <span class="ab-what"><b>{{ opLabel(row) }}</b>
            <small v-if="row.project"> · {{ KIND[row.project_kind] || '项目' }} {{ short(row.project) }}</small>
            <small v-if="row.shot_ids?.length"> · 镜头 {{ row.shot_ids.slice(0, 5).join('、') }}{{ row.shot_ids.length > 5 ? ' 等 ' + row.shot_ids.length + ' 个' : '' }}</small>
            <small v-if="units(row.units)"> · {{ units(row.units) }}</small></span>
          <span class="ab-status" :class="row.status">{{ STATUS[row.status] || row.status }}{{ row.refunded && Object.keys(row.refunded).length ? '，已退回额度' : '' }}</span>
        </li>
      </ol>
      <p v-if="!activityError && count > items.length" class="ab-note">只显示最近 {{ items.length }} 条，共 {{ count }} 条。</p>
    </article>
  </section>
</template>

<style scoped>
.agent-budget{display:grid;gap:18px;min-width:0;container-type:inline-size}
.ab-card{display:grid;gap:14px;padding:20px;border:1px solid var(--border,#35423f);border-radius:14px;background:var(--panel,#1e2625);min-width:0;scroll-margin-top:16px}
.ab-card>header{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap}
.ab-card h2{margin:0 0 4px;font-size:17px}.ab-card header p{margin:0;font-size:13px;color:var(--muted,#aab8b3);line-height:1.6;max-width:760px}
.ab-summary{font-size:12px;padding:4px 10px;border-radius:999px;border:1px solid var(--border,#35423f);color:var(--muted,#aab8b3);max-width:100%}
.ab-summary.on{color:var(--accent,#81d9bd);border-color:color-mix(in srgb,var(--accent,#81d9bd) 60%,transparent)}
.ab-presets,.ab-terms{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:13px;color:var(--muted,#aab8b3)}
.ab-terms{border-top:1px solid var(--border,#35423f);padding-top:14px;font-size:12px}
.ab-table{display:grid;border:1px solid var(--border,#35423f);border-radius:10px;overflow:hidden}
.ab-row{display:grid;grid-template-columns:minmax(180px,1.3fr) repeat(2,minmax(150px,1fr));gap:12px;align-items:center;padding:10px 14px;border-top:1px solid var(--border,#35423f)}
.ab-row:first-child{border-top:0}.ab-head{background:color-mix(in srgb,var(--bg,#141918) 50%,transparent);font-size:12px;color:var(--muted,#aab8b3)}
.ab-row.ab-sub>span:first-child{padding-left:18px;position:relative}.ab-row.ab-sub>span:first-child::before{content:'└';position:absolute;left:0;color:var(--muted,#aab8b3)}
.ab-row small{display:block;font-size:11px;color:var(--muted,#aab8b3);line-height:1.5}.ab-row b{font-size:13px}
.ab-cell{display:grid;gap:3px;font-size:13px;min-width:0}.ab-period{display:none}.ab-input{display:flex;align-items:center;gap:6px}.ab-input input{width:96px;max-width:calc(100% - 22px);min-width:0}
.ab-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.agent-budget .ab-btn{padding:7px 12px;border:1px solid var(--border,#35423f);border-radius:8px;background:transparent;color:var(--text,#eef3f1);cursor:pointer;font-size:13px}
.agent-budget .ab-btn:disabled{opacity:.45;cursor:default}
.agent-budget .ab-link{background:none;border:0;color:var(--muted,#aab8b3);text-decoration:underline;cursor:pointer}
.ab-note{margin:0;font-size:12px;color:var(--muted,#aab8b3);line-height:1.6}
.ab-ok{margin:0;font-size:13px;color:var(--accent,#81d9bd)}.ab-err{margin:0;font-size:13px;color:var(--warning,#e6ba62)}
.ab-filters{display:flex;gap:12px;align-items:center;flex-wrap:wrap;font-size:13px;max-width:100%}.ab-filters select{width:auto;max-width:100%}.ab-filters label{display:flex;gap:6px;align-items:center}
.ab-log{list-style:none;margin:0;padding:0;display:grid;max-height:560px;overflow:auto}
.ab-log li{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:12px;align-items:baseline;font-size:13px;padding:8px 0;border-bottom:1px solid var(--border,#35423f)}
.ab-time{color:var(--muted,#aab8b3);font-variant-numeric:tabular-nums;font-size:12px}.ab-what{min-width:0;overflow-wrap:anywhere}.ab-what small{color:var(--muted,#aab8b3)}
.ab-status{white-space:nowrap;font-size:12px;color:var(--muted,#aab8b3)}.ab-status.submitted{color:var(--accent,#81d9bd)}.ab-status.failed,.ab-status.unknown{color:var(--warning,#e6ba62)}
@container (max-width:640px){
  .ab-card{padding:16px}
  .ab-row{grid-template-columns:repeat(2,minmax(0,1fr));padding:10px}
  .ab-row>span:first-child{grid-column:1/-1}
  .ab-head{display:none}.ab-period{display:block;font-size:12px}
  .ab-log li{grid-template-columns:1fr;gap:4px}.ab-status{white-space:normal}
}
</style>
