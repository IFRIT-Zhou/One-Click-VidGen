<script setup>
// 插件与设置 · AI 制作桥 · 「给 Cindy 等 AI 客户端的 MCP 入口」。只开关现有入口进程，不改 MCP 权限逻辑。
import { computed, onMounted, ref } from 'vue'
import { requestJSON } from '../api'

const state = ref(null), draft = ref({ auto_start: false, start_at_login: false, port: 8021, allow_generation: false, upload_roots: [] })
const rootsText = computed({ get: () => (draft.value.upload_roots || []).join('\n'), set: v => { draft.value.upload_roots = v.split('\n').map(s => s.trim()).filter(Boolean) } })
const busy = ref(''), message = ref(''), error = ref('')
const running = computed(() => !!state.value?.running)
const otherEntries = computed(() => (state.value?.entries || []).filter(e => e.port !== state.value?.settings?.port))
const current = computed(() => (state.value?.entries || []).find(e => e.port === state.value?.settings?.port))
const dirty = computed(() => state.value && JSON.stringify(draft.value) !== JSON.stringify(state.value.settings))
const locked = computed(() => !state.value?.local_mode || !state.value?.installed)
const json = body => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) })

function accept(result) { state.value = result; draft.value = { ...result.settings, upload_roots: [...(result.settings.upload_roots || [])] } }
async function act(kind, fn) {
  busy.value = kind; message.value = ''; error.value = ''
  try { await fn() } catch (e) { error.value = e.message } finally { busy.value = '' }
}
const refresh = () => act('read', async () => accept(await requestJSON('/api/ocv-mcp-endpoint')))
const save = () => act('save', async () => {
  const portChanged = running.value && draft.value.port !== state.value.settings.port
  accept(await requestJSON('/api/ocv-mcp-endpoint', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(draft.value) }))
  message.value = '已保存。' + (portChanged || running.value ? '端口、生成权限和上传文件夹要在「重启入口」后生效。' : '')
})
const start = () => act('start', async () => { accept(await requestJSON('/api/ocv-mcp-endpoint/start', json())); message.value = '入口已开启。Cindy 里重新连接或新开对话即可使用。' })
const stop = () => act('stop', async () => { accept(await requestJSON('/api/ocv-mcp-endpoint/stop', json())); message.value = '入口已关闭；正在进行的 AI 操作会断开，已提交的生成任务不受影响。' })
const restart = () => act('start', async () => { await requestJSON('/api/ocv-mcp-endpoint/stop', json()); accept(await requestJSON('/api/ocv-mcp-endpoint/start', json())); message.value = '入口已按新设置重启。' })
const copy = () => act('copy', async () => {
  const info = await requestJSON('/api/ocv-mcp-endpoint/connection-info', json())
  const text = `地址（Streamable HTTP）：${info.url}\n请求头：${info.header}: ${info.value}`
  try { await navigator.clipboard.writeText(text); message.value = '已复制地址和令牌，粘贴到 Cindy 的 MCP 设置里。令牌等同于本机 OCV 的操作权限，不要发给别人。' }
  catch { error.value = '浏览器不允许写入剪贴板，请改用桌面浏览器或手动打开 runtime/ocv_mcp/http-token.txt。' }
})
onMounted(refresh)
</script>

<template>
  <section class="mcp-entry" aria-label="AI 客户端 MCP 入口">
    <header>
      <div><strong>AI 客户端连接（MCP 入口）</strong><p>让 Cindy 等 AI 助手直接读取和操作 OCV。只在本机开放，需要令牌才能连接。</p></div>
      <span class="mcp-badge" :class="{ on: running }">{{ !state ? '读取中…' : running ? '● 运行中 · 端口 ' + state.settings.port : '○ 未开启' }}</span>
    </header>
    <template v-if="state">
      <p v-if="!state.local_mode" class="mcp-warn">当前是账号登录模式，入口会以本机用户身份操作 OCV，所以不提供此功能。</p>
      <p v-else-if="!state.installed" class="mcp-warn">还没有安装 MCP 运行环境：请在 OCV 根目录运行 <code>tools/setup_ocv_mcp.ps1</code>，完成后点「刷新」。</p>
      <div class="mcp-fields">
        <label class="mcp-check"><input v-model="draft.auto_start" type="checkbox" :disabled="locked || !!busy"> 随 OCV 自动开启</label>
        <label class="mcp-check" title="电脑开机登录后自动开启入口（不启动 OCV 本身）；AI 需要时会自己把 OCV 启动起来"><input v-model="draft.start_at_login" type="checkbox" :disabled="locked || !!busy"> 开机自动开启（AI 可自行启动 OCV）</label>
        <label>端口 <input v-model.number="draft.port" type="number" min="1024" max="65535" :disabled="locked || !!busy"></label>
        <label class="mcp-check"><input v-model="draft.allow_generation" type="checkbox" :disabled="locked || !!busy"> 允许 AI 提交生成（可能扣费）</label>
      </div>
      <label class="mcp-roots">允许 AI 上传素材的文件夹 <small>每行一个完整路径，例如 D:\下载；AI 只能上传这些文件夹里的图片、音频、视频、字幕。改后需「重启入口」。</small>
        <textarea v-model="rootsText" rows="3" :disabled="locked || !!busy" placeholder="不填则 AI 不能上传本地文件"></textarea></label>
      <p class="mcp-note">端口要和 Cindy 里填的地址一致。不开「允许生成」时，AI 只能读取和编辑，不能出图、出视频。删除始终不开放。</p>
      <div class="mcp-actions">
        <button v-if="dirty" type="button" class="primary" :disabled="locked || !!busy" @click="save">{{ busy === 'save' ? '保存中…' : '保存设置' }}</button>
        <button v-if="!running" type="button" :disabled="locked || !!busy || dirty" @click="start">{{ busy === 'start' ? '开启中…' : '开启入口' }}</button>
        <template v-else>
          <button type="button" :disabled="locked || !!busy || dirty" @click="restart">{{ busy === 'start' ? '重启中…' : '重启入口' }}</button>
          <button type="button" :disabled="locked || !!busy" @click="stop">{{ busy === 'stop' ? '关闭中…' : '关闭入口' }}</button>
        </template>
        <button type="button" :disabled="locked || !!busy" @click="copy">复制连接地址和令牌</button>
        <button type="button" class="mcp-link" :disabled="!!busy" @click="refresh">刷新</button>
      </div>
      <p v-if="running && current && current.allow_generation !== state.settings.allow_generation" class="mcp-warn">正在运行的入口{{ current.allow_generation ? '允许' : '不允许' }}生成，和设置不一致；点「重启入口」生效。</p>
      <p v-if="otherEntries.length" class="mcp-note">本机还有其他端口的入口在运行：{{ otherEntries.map(e => e.port).join('、') }}（可能是之前手动开的，不受这里管理）。</p>
      <p v-if="state.error" class="mcp-warn">{{ state.error }}</p>
    </template>
    <p v-if="message" class="mcp-ok" role="status">{{ message }}</p>
    <p v-if="error" class="mcp-warn" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
.mcp-entry{display:grid;gap:10px;padding:14px 16px;border:1px solid var(--border,#35423f);border-radius:12px}
.mcp-entry header{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.mcp-entry header p,.mcp-note{margin:4px 0 0;font-size:13px;color:var(--muted,#aab8b3);line-height:1.6}
.mcp-badge{font-size:12px;padding:3px 10px;border-radius:999px;border:1px solid var(--border,#35423f);color:var(--muted,#aab8b3);white-space:nowrap}
.mcp-badge.on{color:var(--accent,#81d9bd);border-color:var(--accent,#81d9bd)}
.mcp-fields{display:flex;gap:10px 20px;flex-wrap:wrap;align-items:center;font-size:13px}
.mcp-fields label{display:flex;align-items:center;gap:8px}.mcp-fields input[type=number]{width:96px}
.mcp-check{cursor:pointer}
.mcp-roots{display:grid;gap:6px;font-size:13px}.mcp-roots small{color:var(--muted,#aab8b3)}.mcp-roots textarea{width:100%;box-sizing:border-box;font:inherit;font-size:12px}
.mcp-actions{display:flex;gap:8px;flex-wrap:wrap}
.mcp-entry .mcp-link{background:none;border:0;color:var(--muted,#aab8b3);text-decoration:underline}
.mcp-warn{margin:0;font-size:13px;color:var(--warning,#e6ba62)}.mcp-ok{margin:0;font-size:13px;color:var(--accent,#81d9bd)}
code{font-size:12px}
</style>
