<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { requestJSON } from '../api'

const props = defineProps({ signedIn: Boolean })
const endpoint = '/api/agent/supervision'
const phases = { plan: '开工方案', progress: '制作进度', delivery: '交片对账' }
const bases = { gen: '生成视频', lip: '对口型', png: '分层画面', code: '程序动画', real: '实拍', hold: '定格', static: '静图' }
const enabled = ref(null), reports = ref([]), selected = ref('')
const busy = ref(''), error = ref(''), notice = ref('')
const keyOf = r => [r.id, r.revision, r.phase].join(':')
const latest = computed(() => reports.value.find(r => keyOf(r) === selected.value))
const original = ref(null)
const report = computed(() => original.value || latest.value)
function timing(shot) {
  const fps = report.value.fps
  if (!fps || !Number.isInteger(shot.start) || !Number.isInteger(shot.end)) return ''
  const clock = frame => {
    const tenths = Math.round(frame / fps * 10)
    return Math.floor(tenths / 600) + ':' + (tenths % 600 / 10).toFixed(1).padStart(4, '0')
  }
  return clock(shot.start) + ' – ' + clock(shot.end)
}
const controller = new AbortController()
onBeforeUnmount(() => controller.abort())

function validReport(r) {
  return typeof r?.id === 'string' && r.id && Number.isInteger(r.revision) && Object.hasOwn(phases, r.phase) &&
    typeof r.summary === 'string' && Array.isArray(r.warnings) && r.warnings.every(w => typeof w === 'string') &&
    Array.isArray(r.shots) && r.shots.every(s => s && typeof s === 'object')
}

async function refresh(planId = '') {
  if (!props.signedIn || busy.value) return
  busy.value = 'read'
  error.value = notice.value = ''
  try {
    const query = planId ? '?' + new URLSearchParams({ id: planId, revision: '1' }) : ''
    const data = await requestJSON(endpoint + query, { cache: 'no-store', signal: controller.signal })
    if (typeof data?.enabled !== 'boolean' || !Array.isArray(data.reports) || !data.reports.every(validReport)) {
      throw Error('Incomplete supervision state')
    }
    enabled.value = data.enabled
    if (planId) {
      const plan = data.reports[0]
      if (plan?.id !== planId || plan.revision !== 1 || plan.phase !== 'plan') throw Error('Invalid plan')
      original.value = plan
      return
    }
    original.value = null
    const followLatest = latest.value === reports.value[0]
    reports.value = data.reports
    if (followLatest || !latest.value) selected.value = reports.value.length ? keyOf(reports.value[0]) : ''
  } catch {
    if (planId) {
      error.value = '未能读取原方案，当前仍显示最新报告。'
      return
    }
    original.value = null
    reports.value = []
    enabled.value = null
    error.value = '未能读取整片监督设置和报告，请确认 OCV 已更新并启动，再点刷新。'
  } finally { busy.value = '' }
}

async function toggle() {
  if (!props.signedIn || enabled.value === null || busy.value) return
  const next = !enabled.value
  busy.value = 'save'
  error.value = notice.value = ''
  try {
    const data = await requestJSON(endpoint, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
      body: JSON.stringify({ enabled: next })
    })
    if (data?.enabled !== next) throw Error('Setting not confirmed')
    enabled.value = next
    notice.value = next ? '已开启整片监督。' : '已关闭整片监督。'
  } catch {
    error.value = '未能确认修改。当前显示的是上次读取的状态，请刷新后核实。'
  } finally { busy.value = '' }
}
onMounted(refresh)
</script>

<template>
  <article id="agent-supervision" tabindex="-1" aria-labelledby="supervision-title">
    <header>
      <h2 id="supervision-title">整片监督 <small v-if="enabled === true">强烈建议开启</small></h2>
      <div class="controls">
        <button v-if="signedIn" type="button" :disabled="!!busy" @click="refresh()">{{ busy === 'read' ? '读取中…' : '刷新报告' }}</button>
        <button v-if="enabled !== null" type="button" role="switch" aria-label="整片监督"
          :aria-checked="enabled" :disabled="!!busy" @click="toggle">
          <span aria-hidden="true"></span>{{ busy === 'save' ? '保存中…' : enabled ? '已开启' : '已关闭' }}
        </button>
      </div>
    </header>
    <p v-if="enabled === false">已按你的选择关闭，不再要求整片分工和交片核对。已有报告仍可查看。</p>
    <template v-else>
      <p>开工前先看镜头方案，制作中查漏镜，交片时按时间线核对：说好要动的镜头，有没有被换成静图？</p>
      <p>人物动作、生活场景等优先推荐 OCV 动态视频；原理、数据等需要精确表达的内容，推荐用 Vibe 图解动画。最终由你决定。</p>
    </template>
    <p>单独出图、配音等不受影响。开启监督不会自动花钱，也不改变预算、权限或确认模式。</p>
    <p v-if="!signedIn">登录工作台后可查看报告和设置开关。</p>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="report">
      <div class="controls">
        <select v-model="selected" aria-label="选择整片监督报告" :disabled="!!busy" @change="original = null">
          <option v-for="(r, index) in reports" :key="keyOf(r)" :value="keyOf(r)">
            {{ index === 0 ? '最新 · ' : '' }}{{ r.title || r.id }} · 第 {{ r.revision }} 版 · {{ phases[r.phase] }}
          </option>
        </select>
        <button v-if="latest.revision > 1" type="button" :disabled="!!busy"
          @click="original ? original = null : refresh(latest.id)">{{ original ? '看最新报告' : '看原方案' }}</button>
      </div>
      <div class="overview">
        <strong>{{ phases[report.phase] }} · 第 {{ report.revision }} 版 · {{ report.title || report.id }}</strong>
        <p>{{ report.summary }}</p>
        <template v-if="report.warnings.length">
          <strong class="attention">需要核对（{{ report.warnings.length }}）</strong>
          <ul><li v-for="(warning, i) in report.warnings" :key="i">{{ warning }}</li></ul>
        </template>
      </div>
      <details v-if="report.shots.length" :key="selected">
        <summary>逐镜分工（{{ report.shots.length }} 镜）</summary>
        <ol>
          <li v-for="shot in report.shots" :key="shot.id">
            <strong>{{ shot.id }} · {{ shot.anchor || '未标原稿位置' }}</strong>
            <div>{{ shot.action || '未说明画面变化' }}</div>
            <small>{{ [timing(shot), bases[shot.base], shot.role === 'overlay' && '叠层', shot.reuse && '复用', shot.route].filter(Boolean).join(' · ') || '制作方式待定' }}</small>
            <div v-if="shot.reason">{{ shot.approved ? '已登记同意替换' : '说明' }}：{{ shot.reason }}</div>
          </li>
        </ol>
      </details>
    </template>
    <p v-else-if="enabled !== null && !busy">还没有整片监督报告。外部剪辑未提供时间线时，实际入片情况无法核实。</p>
  </article>
</template>

<style scoped>
header,.controls,[role=switch]{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header{justify-content:space-between}
small{font-size:13px;font-weight:400;color:var(--muted)}
[role=switch] span{width:30px;padding:3px;border-radius:10px;background:var(--muted);box-sizing:border-box}
[role=switch] span::before{content:"";display:block;background:var(--panel);width:12px;height:12px;border-radius:50%}
[role=switch][aria-checked=true] span{background:var(--accent)}
[role=switch][aria-checked=true] span::before{margin-left:auto}
select{min-width:0;max-width:100%;font:inherit}
.overview{display:grid;gap:6px;background:var(--bg);padding:12px 14px;border-radius:10px}
.overview p{white-space:pre-line;color:var(--text)}
.overview,ol{line-height:1.65;user-select:text}
.overview .attention,[role=alert]{color:var(--warning)}
[role=status]{color:var(--accent)}
ol,ul{display:grid;gap:6px;margin:0;padding-left:20px;max-height:290px;overflow:auto}
ol li{padding-bottom:6px;border-bottom:1px solid var(--edge)}
</style>
