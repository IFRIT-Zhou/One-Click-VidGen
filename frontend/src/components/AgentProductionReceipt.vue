<script setup>
import { computed, onMounted, ref } from 'vue'
import { requestJSON } from '../api'

const props = defineProps({ busy: Boolean, feedback: Object })
const emit = defineEmits(['copy', 'clear'])
const reports = ref([]), selected = ref(''), loading = ref(false), failed = ref(false)
const report = computed(() => reports.value.find(r => r.id === selected.value))
const hasData = computed(() => report.value && (report.value.items.length || report.value.external.length || report.value.missing))
const notice = '生成的素材不一定用在成片里。用量不是扣费金额，实际费用请查账单。'
const recentNote = '这里汇总最近 50 项制作记录，可能来自不同作品，并非单条视频的分工。'
const askAI = '请核对刚才这条作品的制作分工：哪些由 OCV 实际完成（列任务号），哪些是你在 OCV 外完成的，哪些尚不能核实？没用 OCV 就直说。请只查原任务，不要重新生成、上传或付费。已连接且可写时，可用 ocv_agent_production_receipt_save 在本机记录本次分工并给我回执编号。'
const status = item => ({ completed: '已完成', pending: '未完成', failed: '未成功' })[item.status] || '待核实'
const dateTime = time => new Date(time * 1000).toLocaleString('zh-CN', { hour12: false })
const itemText = item => [item.detail, item.channel, item.cost, item.time && dateTime(item.time), item.ref && '编号 ' + item.ref].filter(Boolean).join(' · ')
const label = r => r.id === 'recent' ? '最近的制作记录（最多 50 项）'
  : dateTime(r.time) + ' · ' + r.id

function summarize(items) {
  const counts = new Map()
  for (const { stage } of items) counts.set(stage, (counts.get(stage) || 0) + 1)
  return Array.from(counts, ([name, n]) => n === 1 ? name : name + ' × ' + n).join('、')
}
const completed = computed(() => summarize(report.value.items.filter(i => i.status === 'completed')) || '暂无已核实的结果')
const outside = computed(() => report.value.external.join('、') || '未收到说明，不能判断')
const unresolved = computed(() => {
  const { items, missing } = report.value
  return [summarize(items.filter(i => i.status !== 'completed')), missing && missing + ' 项未找到记录'].filter(Boolean).join('、')
})
// 只复制回执的展示字段，不拼接原始响应、操作参数、错误正文或文件路径。
const copyText = computed(() => {
  const r = report.value
  if (!hasData.value) return ''
  return ['AI 制作回执 · ' + label(r), r.id === 'recent' ? recentNote : '回执编号：' + r.id,
    'OCV 已完成（有记录可查）：' + completed.value, '你的 AI 在 OCV 外完成（自述，未经 OCV 核实）：' + outside.value,
    unresolved.value && '未完成或待核实：' + unresolved.value,
    ...r.items.map(i => [status(i), i.stage, itemText(i)].filter(Boolean).join(' · ')), notice].filter(Boolean).join('\n')
})
const feedback = computed(() => props.feedback?.text === copyText.value ? props.feedback : null)

async function refresh() {
  if (loading.value) return
  loading.value = true
  failed.value = false
  emit('clear')
  try {
    const { reports: saved, recent } = await requestJSON('/api/agent/production-receipts', { cache: 'no-store' })
    if (!Array.isArray(saved) || recent?.id !== 'recent' || ![...saved, recent].every(r =>
      r.id && Array.isArray(r.items) && Array.isArray(r.external))) throw Error('Invalid receipt')
    const previousLatest = reports.value[0]?.id
    reports.value = recent.time > saved[0]?.time ? [recent, ...saved] : [...saved, recent]
    if (selected.value === previousLatest || !report.value) selected.value = reports.value[0].id
  } catch {
    reports.value = []
    failed.value = true
  } finally { loading.value = false }
}
onMounted(refresh)
</script>

<template>
  <article id="agent-receipt" tabindex="-1" aria-labelledby="receipt-heading" :aria-busy="loading">
    <header>
      <h2 id="receipt-heading">AI 制作回执</h2>
      <div class="receipt-actions">
        <select v-if="reports.length > 1" v-model="selected" aria-label="选择制作回执" :disabled="busy || loading" @change="emit('clear')">
          <option v-for="r in reports" :key="r.id" :value="r.id">{{ label(r) }}</option>
        </select>
        <button type="button" class="refresh-receipt" :disabled="busy || loading" @click="refresh">{{ loading ? '读取中…' : '刷新回执' }}</button>
        <button v-if="hasData" type="button" class="copy-receipt" :disabled="busy || loading" @click="emit('copy', copyText)">复制回执</button>
        <button v-if="report?.id === 'recent'" type="button" class="ask-receipt" :disabled="busy || loading" @click="emit('copy', askAI)">复制提问，向 AI 核对</button>
      </div>
    </header>
    <p v-if="failed" role="alert">未能读取回执，暂时无法判断制作分工。请确认 OCV 已更新并启动，再刷新回执。</p>
    <template v-else-if="hasData">
      <p v-if="selected === 'recent'" class="receipt-scope">最近一次提交：{{ dateTime(report.time) }}。{{ recentNote }}</p>
      <p v-else class="receipt-scope">回执编号：{{ selected }} · 由你的 AI 指明本次涉及的任务，OCV 按本机记录核实。</p>
      <div class="receipt-summary">
        <div class="confirmed"><h3>OCV 已完成 <small>有记录可查</small></h3><strong>{{ completed }}</strong></div>
        <div class="external"><h3>你的 AI 在 OCV 外完成 <small>自述，未经 OCV 核实</small></h3><strong>{{ outside }}</strong></div>
        <div v-if="unresolved" class="unresolved"><h3>未完成或待核实</h3><strong>{{ unresolved }}</strong></div>
      </div>
      <details v-if="report.items.length" :key="selected">
        <summary>查看任务明细（{{ report.items.length }} 项）</summary>
        <ol>
          <li v-for="(item, index) in report.items" :key="index">
            <span :class="item.status">{{ status(item) }}</span>
            <strong>{{ item.stage }}</strong>
            <span>{{ itemText(item) }}</span>
          </li>
        </ol>
      </details>
      <p>{{ notice }}</p>
      <template v-if="feedback?.failed">
        <p role="alert">复制失败，请勿直接粘贴。请手动选中下方回执复制。</p>
        <pre>{{ copyText }}</pre>
      </template>
      <p v-else-if="feedback" role="status">已复制制作回执。</p>
    </template>
    <p v-else-if="report">当前账号还没有可查的 AI 制作记录。只连接 OCV 不会生成回执。若已有成片，请让你的 AI 提供 OCV 任务号，并说明哪些步骤在别处完成。</p>
    <template v-if="report?.id === 'recent' && props.feedback?.text === askAI">
      <template v-if="props.feedback.failed"><p role="alert">请手动复制以下提问：</p><pre>{{ askAI }}</pre></template>
      <p v-else role="status">已复制，请发给制作这条作品的 AI。</p>
    </template>
  </article>
</template>

<style scoped>
header,.receipt-actions{display:flex;flex-wrap:wrap;align-items:center;gap:8px;max-width:100%}
header{justify-content:space-between}
select{width:auto;max-width:100%;min-width:0;font-size:13px}
.receipt-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,245px),1fr));gap:10px}
.receipt-summary>div{padding:12px 14px;border-radius:10px;line-height:1.6;background:var(--bg);color:var(--muted)}
.receipt-summary .confirmed,.receipt-summary .unresolved{background:color-mix(in srgb,currentColor 8%,var(--panel))}
.receipt-summary .confirmed,.completed,p[role=status]{color:var(--accent)}
.receipt-summary .unresolved,.pending,.unverified,p[role=alert]{color:var(--warning)}
.failed{color:var(--danger)}
h3{font-size:13px;margin:0 0 4px;color:inherit}
small{font-weight:400}
.receipt-summary strong{font-size:15px}
.receipt-scope,ol,pre{user-select:text}
ol,pre{display:grid;gap:6px;margin:0;padding:0;max-height:260px;overflow:auto;color:var(--muted)}
li{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 12px;font-size:13px;line-height:1.6}
li span:last-child{flex:1 1 280px;min-width:0}
</style>
