<script setup>
import { computed, inject, onMounted, ref } from 'vue'
import { requestJSON } from '../api'
import AgentPromptCard from './AgentPromptCard.vue'
import AgentProductionReceipt from './AgentProductionReceipt.vue'
import AgentSupervision from './AgentSupervision.vue'

const props = defineProps({ onboarding: Boolean })
const workspace = inject('ocv', null)
const session = computed(() => workspace?.session)
const endpoint = '/api/ocv-mcp-endpoint'
const state = ref(null), draft = ref({}), rootsText = ref('')
const busy = ref(''), message = ref(''), error = ref(''), manualCopy = ref('')
const promptFeedback = ref(null), permissionsSaved = ref(false)
const web = ref(false), registered = ref(null), legacyRootsChanged = ref(false)
const uploadClient = ref('codex'), upgradeResult = ref(null)
const uploadClients = { codex: 'Codex', workbuddy: 'WorkBuddy', cursor: 'Cursor', 'claude-desktop': 'Claude 桌面版' }
const checkUploads = '只读检查本次对话的 OCV 素材授权。先调用 ocv_guide(topic="start")，再实际调用 ocv_connection。确认 connected、live_uploads、accepts_import_uri 是否都为 true。缺项或工具不可用就如实说明，不要展示路径或凭据，不要上传、生成、付费或改动任何设置。'
const running = computed(() => !!state.value?.running)
const otherEntries = computed(() => (state.value?.entries || []).filter(e => e.port !== state.value?.settings?.port))
const current = computed(() => (state.value?.entries || []).find(e => e.port === state.value?.settings?.port))
const local = computed(() => state.value?.local_client)
const locked = computed(() => !state.value?.local_mode || !state.value?.installed)
const canImport = computed(() => props.onboarding && !locked.value && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname))
const picker = ref(null), pending = ref([]), imports = ref([]), batchUris = ref(new Set())
const batch = computed(() => imports.value.filter(item => !item.stale && batchUris.value.has(item.uri)))
const importNotice = ref(null)
const settings = computed(() => ({ ...draft.value, upload_roots: rootsText.value.split('\n').map(s => s.trim()).filter(Boolean) }))
const dirty = computed(() => state.value && JSON.stringify(settings.value) !== JSON.stringify(state.value.settings))
const blocked = computed(() => locked.value || !!busy.value || dirty.value)
const changedGeneration = computed(() => state.value && draft.value.allow_generation !== state.value.settings.allow_generation)
const changedRoots = computed(() => state.value && JSON.stringify(settings.value.upload_roots) !== JSON.stringify(state.value.settings.upload_roots))
const changedPermissions = computed(() => changedGeneration.value || changedRoots.value)
const changedWeb = computed(() => state.value && (draft.value.auto_start !== state.value.settings.auto_start || draft.value.port !== state.value.settings.port))
const saveLabel = computed(() => changedWeb.value ? (changedPermissions.value ? '保存权限和网址设置' : '保存网址设置') : '保存权限')
const needsRestart = computed(() => running.value && (legacyRootsChanged.value ||
  (current.value && current.value.allow_generation !== state.value.settings.allow_generation)))
const setupCommand = computed(() => 'powershell -NoProfile -ExecutionPolicy Bypass -File .\\tools\\setup_ocv_mcp.ps1' + (web.value ? ' -NoRegister' : ''))
const statusText = { registered: '已登记', already_registered: '已登记过', not_installed: '未检测到', skipped: '已跳过', failed: '登记失败' }
const json = () => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })

function jump(id) {
  const target = document.getElementById(id)
  target?.focus({ preventScroll: true })
  target?.scrollIntoView({ block: 'start' })
}
function resetFeedback() {
  message.value = ''; error.value = ''; manualCopy.value = ''
  upgradeResult.value = null
  promptFeedback.value = null
  permissionsSaved.value = false
  importNotice.value = null
}
function chooseRoute(byUrl) {
  web.value = byUrl
  resetFeedback()
}
function accept(result) {
  state.value = result
  draft.value = { ...result.settings }
  rootsText.value = (result.settings.upload_roots || []).join('\n')
  if (!result.running || current.value?.live_uploads) legacyRootsChanged.value = false
  if (!canImport.value) {
    imports.value = []; pending.value = []; batchUris.value.clear()
  }
}
async function act(kind, fn) {
  if (busy.value) return
  busy.value = kind
  resetFeedback()
  try { await fn() } catch (e) {
    if (kind === 'imports') importNotice.value = { error: e.message }
    else error.value = e.message
  } finally { busy.value = '' }
}
const refresh = () => act('read', async () => {
  accept(await requestJSON(endpoint))
  if (canImport.value) await loadImports()
})
const save = () => act('save', async () => {
  const generation = changedGeneration.value, roots = changedRoots.value
  if (!Number.isInteger(draft.value.port) || draft.value.port < 1024 || draft.value.port > 65535) {
    error.value = '请在「网址连接」中填写 1024 到 65535 之间的整数端口。'
    return
  }
  accept(await requestJSON(endpoint, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(settings.value) }))
  if (roots && running.value && !current.value?.live_uploads) legacyRootsChanged.value = true
  permissionsSaved.value = generation || roots
  if (generation) message.value = '已保存。生成权限变更后，请重新连接 AI 工具或重启工具，再检查实际权限。'
  else if (roots) message.value = '已保存素材文件夹。新版连接会自动刷新；固定目录的旧连接仅重启不会生效，请到「AI 助手 → 本机直连」检查旧连接。'
  else message.value = '网址设置已保存。'
})
const start = (restart = false) => act('start', async () => {
  // 若重启的第二步失败，仍显示已停止的真实状态，并允许再次开启。
  if (restart) accept(await requestJSON(endpoint + '/stop', json()))
  accept(await requestJSON(endpoint + '/start', json()))
  if (running.value) message.value = restart ? '网址入口已重启，请在客户端重新连接。' : '入口已开启，请在客户端填写连接信息。'
  else error.value = '尚未确认网址入口已运行，请刷新状态。'
})
const stop = () => act('stop', async () => {
  accept(await requestJSON(endpoint + '/stop', json()))
  if (!running.value) message.value = '网址入口已关闭。已提交的生成任务不受影响。'
  else error.value = '网址入口仍在运行，请刷新状态。'
})
const registerClients = () => act('register', async () => {
  registered.value = null
  registered.value = await requestJSON(endpoint + '/register-clients', json())
})
function upgradeUploads(dryRun) {
  const client = uploadClient.value
  if (!canImport.value || web.value || blocked.value) return
  if (!dryRun && (upgradeResult.value?.status !== 'would_upgrade' || upgradeResult.value.target !== client)) return
  return act('upgrade-uploads', async () => {
    const result = await requestJSON(endpoint + '/upgrade-uploads', {
      method: 'POST', headers: { 'Content-Type': 'application/json', 'X-OCV-Upgrade': '1' },
      body: JSON.stringify({ client, dry_run: dryRun })
    })
    if (result.status === 'upgraded') registered.value = null
    upgradeResult.value = { ...result, target: client }
  })
}

const importUrl = endpoint + '/imports'
const importHeaders = { 'X-OCV-Import': '1' }
const fileTypes = {
  图片: ['png', 'jpg', 'jpeg', 'webp'],
  音频: ['wav', 'mp3', 'm4a', 'aac', 'flac', 'ogg'],
  视频: ['mp4', 'mov', 'webm', 'mkv', 'avi', 'm4v'],
  字幕: ['srt', 'ass', 'vtt']
}
const acceptedFiles = Object.values(fileTypes).flat().map(ext => '.' + ext).join(',')
const fileType = name => Object.keys(fileTypes).find(type => fileTypes[type].some(ext => name.toLowerCase().endsWith('.' + ext)))
const fileSize = bytes => bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + ' MiB' : Math.ceil(bytes / 1024) + ' KiB'
async function loadImports() {
  try { imports.value = (await requestJSON(importUrl, { cache: 'no-store' })).items }
  catch (e) {
    imports.value = []
    importNotice.value = { error: '未能读取本机副本，请刷新列表。' + e.message }
  }
}
function selectFiles(event) {
  if (!canImport.value || busy.value || !event.target.files.length) return
  resetFeedback()
  pending.value = Array.from(event.target.files)
  event.target.value = ''
  batchUris.value.clear()
}
const storeFiles = () => act('imports', async () => {
  if (!canImport.value) return
  const added = new Map(), failures = []
  for (const [index, file] of pending.value.entries()) {
    importNotice.value = { message: '正在存入本机 ' + (index + 1) + ' / ' + pending.value.length + '…' }
    try {
      if (!fileType(file.name)) throw Error('不支持这种文件格式。')
      if (file.size > 100 * 1024 * 1024) throw Error('文件超过 100 MiB。')
      const body = new FormData()
      body.append('file', file)
      const item = await requestJSON(importUrl, { method: 'POST', headers: importHeaders, body })
      added.set(item.uri, item)
    } catch (e) { failures.push(file.name + '：' + e.message) }
  }
  pending.value = []
  // 相同内容可能复用已有引用。按引用去重，只合并本次成功存入的文件。
  imports.value = [...added.values(), ...imports.value.filter(item => !added.has(item.uri))]
  batchUris.value = new Set(added.keys())
  importNotice.value = {
    message: added.size ? '本次已备好 ' + added.size + ' 个本机副本，尚未复制引用。' : '',
    error: failures.join('；')
  }
})
const revokeImport = item => act('imports', async () => {
  if (!canImport.value) return
  const result = await requestJSON(importUrl + '/revoke', {
    method: 'POST', headers: { ...importHeaders, 'Content-Type': 'application/json' }, body: JSON.stringify({ uri: item.uri })
  })
  imports.value = result.items
  batchUris.value.delete(item.uri)
  importNotice.value = {
    message: (result.warning ? '已撤销引用：' : '已撤销引用并删除本机副本：') + item.name,
    warning: result.warning
  }
})
const copyImports = items => act('imports', async () => {
  if (!canImport.value || !items.length) return
  // 文件名可能包含隐私或指令，不放进给 AI 的文本。
  const lines = items.map(({ name, uri }) => {
    if (!/^ocv:\/\/imports\/[a-f0-9]{32}$/.test(uri)) throw Error('文件引用无效，请刷新列表。')
    return (fileType(name) || '素材') + '：' + uri
  })
  const text = '以下是本次任务的 OCV 素材引用。发给外部服务、生成或付费前，等我确认。\n' + lines.join('\n')
  try {
    await navigator.clipboard.writeText(text)
    importNotice.value = { message: '已复制 ' + items.length + ' 个引用，请粘贴到当前可信的 AI 对话里。' }
  } catch {
    importNotice.value = { error: '复制失败，请勿直接粘贴。手动选中下方内容复制。', manual: text }
  }
})

const copyConfig = (text, tip) => act('copy', async () => {
  try { await navigator.clipboard.writeText(text); message.value = tip }
  catch { error.value = '复制失败，请手动选中下方内容复制。'; manualCopy.value = text }
})
// 同一个剪贴板只保留一处反馈，避免复制令牌后另一张卡还提示把内容发给 AI。
const copyPrompt = text => act('prompt', async () => {
  try { await navigator.clipboard.writeText(text); promptFeedback.value = { text } }
  catch { promptFeedback.value = { text, failed: true } }
})
// 只在明确点击后读取凭据。不要把令牌放进响应式数据、页面或剪贴板失败提示。
const copyWeb = (part) => act('credentials', async () => {
  const info = await requestJSON(endpoint + '/connection-info', json())
  const combined = part === 'all'
  try {
    await navigator.clipboard.writeText(combined ? `地址（Streamable HTTP）：${info.url}\n请求头：${info.header}: ${info.value}` : info.value)
    message.value = combined ? '已复制地址和请求头。仅用于客户端设置，不要粘贴到对话。' : '已复制含 Bearer 前缀的值。只粘贴到 Authorization 的值栏，不要发到对话里。'
  } catch { error.value = '复制失败，请允许浏览器写入剪贴板再试。' }
})
onMounted(refresh)
</script>

<template>
  <section class="mcp-entry" aria-label="连接 AI 助手">
    <header v-if="onboarding" class="ai-heading">
      <div>
        <h1>AI 助手</h1>
        <p>在你常用的 AI 对话里提需求，让 OCV 补一段素材，或从文案开始做整片。</p>
      </div>
      <nav aria-label="AI 助手快捷入口">
          <button type="button" @click="jump('agent-permissions')">AI 权限<template v-if="!locked">{{ state.settings.allow_generation ? ' · 允许生成' : ' · 未开放生成' }}</template></button>
        <button type="button" @click="jump('agent-budget')">AI 预算</button>
        <button type="button" @click="jump('agent-receipt')">制作回执</button>
        <button type="button" @click="jump('agent-supervision')">整片监督</button>
        <button type="button" @click="jump('agent-activity')">操作记录</button>
      </nav>
    </header>

    <div class="mcp-connect" :class="{ guided: onboarding }">
      <article class="connection-card">
        <div class="mcp-row">
          <h2><span v-if="onboarding" class="step">01</span>连接我的 AI</h2>
          <button type="button" class="quiet" :disabled="!!busy || !!dirty" @click="refresh">{{ busy === 'read' ? '读取中…' : '刷新状态' }}</button>
        </div>
        <div class="route-picker" role="group" aria-label="选择 AI 连接方式">
          <button type="button" :aria-pressed="!web" :disabled="!!busy" @click="chooseRoute(false)">
            <strong>本机直连</strong><small>WorkBuddy、Codex、Claude、Cursor</small>
          </button>
          <button type="button" :aria-pressed="web" :disabled="!!busy" @click="chooseRoute(true)">
            <strong>网址连接</strong><small>Cindy 等{{ running ? ' · 入口已开启' : '' }}</small>
          </button>
        </div>
        <template v-if="state">
          <p v-if="!state.local_mode" class="warn">当前为账号登录模式。连接程序会以本机用户身份操作 OCV，只能在本机免登录模式下设置。</p>
          <template v-else-if="!state.installed">
            <p class="warn">这台电脑还缺少 AI 连接组件。请在 OCV 安装文件夹内打开终端，运行下面的安装命令，完成后点「刷新状态」。</p>
            <p v-if="!web">命令也会把 OCV 登记到检测到的本机 AI 工具中。</p>
            <div><button type="button" :disabled="!!busy" @click="copyConfig(setupCommand, '已复制，请在 OCV 安装文件夹的终端中运行。')">复制安装命令</button></div>
            <code>{{ setupCommand }}</code>
          </template>
          <template v-else-if="!web">
            <p>适用于同一台电脑上的 WorkBuddy、Codex、Claude Code、Claude 桌面版和 Cursor。<strong>不用开启网址入口。</strong>用手机遥控时，登记到执行任务的电脑上。</p>
            <div>
              <button class="primary register-clients" type="button" :disabled="blocked" @click="registerClients">{{ busy === 'register' ? '正在登记…' : '登记到本机 AI 工具' }}</button>
              <p class="caption">会给检测到的所有上述工具添加 OCV，不覆盖同名配置。{{ state.settings.allow_generation ? '当前已允许 AI 提交生成，可能产生费用。' : '未开放生成时，AI 仍可读取和编辑项目。' }}</p>
            </div>
            <div v-if="registered" class="reg-results" role="status">
              <strong>本次登记结果 · 还需在 AI 里验证</strong>
              <ul>
                <li v-for="row in registered.clients" :key="row.client" :class="{ warn: row.differs || row.unverified || ['failed','skipped'].includes(row.status) }">
                  {{ row.client }}：{{ row.differs ? '原配置不同，未覆盖' : row.unverified ? '已有配置，尚未核实' : statusText[row.status] || row.status }}
                  <span v-if="row.reason">（{{ row.reason }}）</span>
                </li>
              </ul>
              <p>已登记？在 AI 里新开任务，发送第 2 步的检查指令。没看到你的工具？先打开它再登记，或按下方说明手动添加。</p>
            </div>
            <details v-if="local">
              <summary>没检测到 WorkBuddy，或只想连接一个工具？手动配置</summary>
              <p><strong>WorkBuddy：</strong>电脑端打开「插件 → MCP 服务器 → 配置 MCP」，用下方 JSON 添加 <code>ocv</code>。已有其他服务时，只合并 <code>mcpServers</code> 里的 <code>ocv</code> 一项，不要覆盖原文件。保存后确认该服务已启用。</p>
              <p>只选一项，不重复添加，<strong>不要把配置发到聊天里。</strong>Claude Code 命令在终端执行，Codex 配置合并到 ~/.codex/config.toml。</p>
              <div class="mcp-actions">
                <button type="button" :disabled="!!busy || !local.claude_code" @click="copyConfig(local.claude_code, '已复制 Claude Code 命令。')">复制 Claude Code 命令</button>
                <button type="button" :disabled="!!busy || !local.codex" @click="copyConfig(local.codex, '已复制 Codex 配置。')">复制 Codex 配置</button>
                <button class="copy-mcp-json" type="button" :disabled="!!busy || !local.json" @click="copyConfig(local.json, '已复制 JSON，请合并到 MCP 设置，不要粘贴到聊天里。')">复制 WorkBuddy / 通用 JSON</button>
              </div>
            </details>
            <details v-if="canImport" class="upgrade-uploads">
              <summary>素材授权未生效？检查旧连接</summary>
              <p>旧连接可能只认固定目录，重启 OCV 也不会更新。先检查一个工具，确认升级前不会修改配置。</p>
              <div class="mcp-actions">
                <select v-model="uploadClient" aria-label="检查哪个 AI 工具" :disabled="!!busy" @change="resetFeedback">
                  <option v-for="(name, key) in uploadClients" :key="key" :value="key">{{ name }}</option>
                </select>
                <button type="button" class="check-uploads" :disabled="blocked" @click="upgradeUploads(true)">检查旧连接</button>
              </div>
              <p v-if="busy === 'upgrade-uploads'" role="status">正在处理 {{ uploadClients[uploadClient] }} 的素材授权…</p>
              <div v-else-if="upgradeResult" class="reg-results" role="status">
                <template v-if="upgradeResult.status === 'would_upgrade'">
                  <strong>可升级 · 只备份并修改 {{ uploadClients[uploadClient] }} 的连接配置</strong>
                  <p>升级后，还可使用「AI 权限」里手选导入的文件和已保存的文件夹，以后也会跟随这里的修改。</p>
                  <ul v-if="state.settings.upload_roots?.length">
                    <li v-for="folder in state.settings.upload_roots" :key="folder">{{ folder }}</li>
                  </ul>
                  <p>原有固定目录和单文件授权独立保留，清空本页不能撤销。生成和删除权限不变。</p>
                  <div class="mcp-actions">
                    <button type="button" class="primary confirm-uploads" :disabled="blocked" @click="upgradeUploads(false)">确认升级 {{ uploadClients[uploadClient] }} 素材授权</button>
                    <button type="button" :disabled="!!busy" @click="resetFeedback">取消</button>
                  </div>
                </template>
                <template v-else-if="['upgraded', 'already_live'].includes(upgradeResult.status)">
                  <strong class="ok">{{ upgradeResult.status === 'upgraded' ? '已备份并升级配置' : '已配置为跟随素材授权' }} · 还需在 AI 里验证</strong>
                  <p>重启 {{ uploadClients[uploadClient] }}，在新对话发送检查指令。确认 <code>live_uploads</code> 和 <code>accepts_import_uri</code> 都为 true。新文件夹仍需在下方「AI 权限」中保存。</p>
                  <div><button type="button" class="verify-uploads" :disabled="!!busy" @click="copyConfig(checkUploads, '已复制素材检查指令，请重启 AI 工具后在新对话里发送。')">复制素材检查指令</button></div>
                </template>
                <p v-else class="warn">{{ upgradeResult.reason }}</p>
              </div>
            </details>
          </template>
          <template v-else>
            <div class="mcp-row">
              <strong :class="{ ok: running }">网址入口{{ running ? '已开启 · 端口 ' + state.settings.port : '未开启' }}</strong>
              <div class="mcp-actions">
                <button v-if="!running" class="primary" type="button" :disabled="blocked" @click="start()">{{ busy === 'start' ? '开启中…' : '开启入口' }}</button>
                <template v-else>
                  <button type="button" :disabled="blocked" @click="start(true)">{{ busy === 'start' ? '重启中…' : '重启入口' }}</button>
                  <button type="button" :disabled="blocked" @click="stop">{{ busy === 'stop' ? '关闭中…' : '关闭入口' }}</button>
                </template>
              </div>
            </div>
            <p>保持 OCV 打开。在同一台电脑的 Cindy 里添加 MCP 服务，选择 <strong>Streamable HTTP</strong>，分两次复制并填写：</p>
            <div class="web-fields">
              <div class="mcp-row"><span>地址</span><button type="button" :disabled="blocked" @click="copyConfig('http://127.0.0.1:' + state.settings.port + '/mcp', '已复制，请粘贴到客户端的网址栏。')">复制地址</button></div>
              <div class="mcp-row"><span>请求头名称：<code>Authorization</code></span><button type="button" :disabled="blocked" @click="copyWeb('header')">复制请求头的值</button></div>
            </div>
            <p class="warn">请求头含操作 OCV 的令牌，只能贴到可信客户端的设置里。不要发到聊天或分享给别人。</p>
            <details>
              <summary>自动开启、端口与完整连接信息</summary>
              <div class="mcp-actions">
                <label><input type="checkbox" v-model="draft.auto_start" :disabled="!!busy"> 随 OCV 自动开启</label>
                <label>端口 <input type="number" min="1024" max="65535" v-model.number="draft.port" :disabled="!!busy || running"></label>
              </div>
              <p>修改端口前先关闭入口，保存后重新开启并更新客户端地址。关闭 OCV 后入口也会关闭。</p>
              <button type="button" :disabled="blocked" @click="copyWeb('all')">复制连接地址和令牌</button>
            </details>
          </template>
          <p v-if="otherEntries.length" class="warn">其他端口也有网址入口在运行：{{ otherEntries.map(e => e.port).join('、') }}。这里的开关不管理它们。</p>
          <p v-if="state.error" class="warn">{{ state.error }}</p>
          <p v-if="needsRestart" class="warn">运行中的网址入口仍在用旧权限。请在「网址连接」里点「重启入口」。</p>
          <div v-if="dirty" class="mcp-actions">
            <button v-if="changedWeb" type="button" class="primary" :disabled="locked || !!busy" @click="save">{{ saveLabel }}</button>
            <button v-else type="button" @click="jump('agent-permissions')">前往保存 AI 权限</button>
            <button type="button" :disabled="!!busy" @click="accept(state); resetFeedback()">放弃修改</button>
            <span>设置尚未保存，请先保存或放弃修改。</span>
          </div>
        </template>
        <p v-if="error" class="warn" role="alert">{{ error }}</p>
        <pre v-if="manualCopy">{{ manualCopy }}</pre>
        <p v-if="message" class="ok" role="status">{{ message }}</p>
      </article>

      <AgentPromptCard v-if="onboarding" check :web="web" :busy="!!busy" :feedback="promptFeedback" @copy="copyPrompt" />
    </div>
    <AgentPromptCard v-if="onboarding" :busy="!!busy" :feedback="promptFeedback" @copy="copyPrompt" @clear="promptFeedback = null" />

    <AgentSupervision v-if="onboarding" :key="session?.auth_mode + ':' + session?.user?.id"
      :signed-in="session?.user?.id != null" />

    <article id="agent-permissions" class="permissions" tabindex="-1">
      <div class="mcp-row">
        <h2>AI 权限</h2>
        <span>本机直连和网址连接共用 · 不影响手动制作</span>
      </div>
      <template v-if="state">
        <label class="check-generation"><input type="checkbox" v-model="draft.allow_generation" :disabled="locked || !!busy" @change="resetFeedback">
          <strong>允许 AI 提交生成（可能产生费用）</strong>
        </label>
        <p>只检查连接，不用勾选。关闭时，跟随此开关的连接仍可读取和编辑，不能提交生成。仅升级素材授权的旧连接保留原生成权限。开启前建议先设好{{ onboarding ? '下方的' : '「AI 助手」页的' }}预算；这里不开放删除。</p>
        <section v-if="canImport" class="file-imports" aria-label="只给这次用的文件">
          <div class="mcp-row">
            <strong>只给这次用的文件 <small>可选</small></strong>
            <button type="button" class="quiet" :disabled="!!busy" @click="act('imports', loadImports)">刷新列表</button>
          </div>
          <p>可一起选人物图和配音。只在本机保存所选文件的副本，不授权整个文件夹，也不代表允许发给外部服务。复制引用后，粘贴到当前 AI 对话里。</p>
          <div class="mcp-actions">
            <input ref="picker" hidden type="file" multiple :accept="acceptedFiles" :disabled="!!busy" @change="selectFiles">
            <button type="button" :disabled="!!busy" @click="picker.click()">{{ pending.length ? '重新选择' : '选择本机文件' }}</button>
            <span>图片、音频、视频或字幕，每个最多 100 MiB。独立视频的图片和配音每个最多 30 MiB。</span>
          </div>
          <template v-if="pending.length">
            <p class="pending">待存入：{{ pending.map(f => f.name + '（' + fileSize(f.size) + '）').join('、') }}</p>
            <div class="mcp-actions">
              <button type="button" class="store-files" :disabled="!!busy" @click="storeFiles">确认存入本机（{{ pending.length }}）</button>
              <button type="button" :disabled="!!busy" @click="pending = []">取消</button>
            </div>
          </template>
          <p v-if="importNotice?.message" class="ok" role="status">{{ importNotice.message }}</p>
          <p v-if="importNotice?.warning" class="warn" role="alert">{{ importNotice.warning }}</p>
          <p v-if="importNotice?.error" class="warn" role="alert">{{ importNotice.error }}</p>
          <pre v-if="importNotice?.manual">{{ importNotice.manual }}</pre>
          <div v-if="imports.length" class="mcp-row">
            <strong>本机副本 · {{ imports.length }}</strong>
            <button v-if="batch.length > 1" type="button" class="copy-batch" :disabled="!!busy" @click="copyImports(batch)">一起复制本次 {{ batch.length }} 个引用</button>
          </div>
          <ul v-if="imports.length" class="import-list">
            <li v-for="item in imports" :key="item.uri" class="mcp-row">
              <div><small v-if="batchUris.has(item.uri)" class="ok">本次 · </small>{{ item.name }} <small>{{ fileSize(item.bytes) }}</small></div>
              <div class="mcp-actions">
                <small v-if="item.stale" class="warn">副本失效，请撤销后重选</small>
                <button v-else type="button" :disabled="!!busy" @click="copyImports([item])">复制引用</button>
                <button type="button" :disabled="!!busy" @click="revokeImport(item)">撤销</button>
              </div>
            </li>
          </ul>
          <small>相同文件会复用引用。引用不会自动过期，用完请撤销。撤销会删除本机副本，不影响原件和已提交的任务或结果。</small>
        </section>
        <label class="roots">长期使用：允许 AI 从哪些文件夹上传素材？
          <small>可选。每行填一个专用素材文件夹的完整路径，最多 8 个。不要填整个磁盘。保存前请移除已失效的路径或重新连接对应磁盘。留空仍可复用 OCV 已有素材。</small>
          <textarea v-model="rootsText" rows="2" :disabled="locked || !!busy" placeholder="例如 D:\视频素材\本期" @input="resetFeedback"></textarea>
        </label>
        <div class="mcp-actions">
          <button type="button" class="primary" :disabled="locked || !!busy || !changedPermissions" @click="save">{{ busy === 'save' ? '保存中…' : changedPermissions ? saveLabel : '保存权限' }}</button>
          <span>使用 OCV 权限设置的新版直连工具、由 OCV 启动的新版网址入口会自动刷新文件夹。修改生成开关后需重新连接 AI 工具，已开启的网址入口需重启。</span>
        </div>
        <p v-if="permissionsSaved" class="ok" role="status">{{ message }}</p>
        <p v-if="error && dirty" class="warn" role="alert">{{ error }}</p>
        <p v-if="needsRestart" class="warn">请重启网址入口，让新权限生效。</p>
      </template>
      <p v-else>{{ error ? '未能读取权限，请回到上方刷新状态。' : '读取权限中…' }}</p>
    </article>

    <AgentProductionReceipt v-if="onboarding" :busy="!!busy" :feedback="promptFeedback" @copy="copyPrompt" @clear="promptFeedback = null" />
  </section>
</template>

<style scoped>
.mcp-entry{--edge:var(--border,#35423f);display:grid;gap:18px;grid-template-columns:minmax(0,1fr);min-width:0;overflow-wrap:anywhere;font-size:13px;color:var(--text);container-type:inline-size}
.ai-heading,.mcp-row{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px}
.ai-heading h1{font-size:24px;margin:0 0 5px;letter-spacing:-.02em}
.mcp-entry nav,.mcp-actions,.mcp-entry label{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.mcp-entry article{padding:20px;border-radius:14px;background:var(--panel);border:1px solid var(--edge);min-width:0;display:grid;grid-template-columns:minmax(0,1fr);align-content:start;gap:12px;scroll-margin-top:18px}
.mcp-entry :deep(h2){display:flex;align-items:center;gap:10px;font-size:17px;line-height:1.5;margin:0}
.mcp-entry :deep(.step){display:inline-grid;place-items:center;min-width:28px;height:27px;background:color-mix(in srgb,var(--accent) 12%,transparent);color:var(--accent);border-radius:8px;font-size:13px;font-weight:700}
.mcp-entry :deep(p){margin:0;color:var(--muted);font-size:13px;line-height:1.7}
.mcp-entry :deep(strong){color:var(--text)}
.mcp-entry :deep(button){background:var(--bg-2,var(--panel));border:1px solid var(--edge);border-radius:8px;font-size:13px;font-weight:500;color:var(--text);cursor:pointer;padding:8px 13px;height:auto;min-height:34px;line-height:1.4;white-space:normal}
.mcp-entry :deep(button:hover:not(:disabled)){border-color:var(--accent)}
.mcp-entry :deep(button:focus-visible),.mcp-entry :deep(summary:focus-visible){outline:2px solid var(--accent);outline-offset:3px}
.mcp-entry :deep(button:disabled){opacity:.5;cursor:default}
.mcp-entry button.primary{background:var(--accent);color:var(--ocv-on-accent,#122720);border-color:transparent;font-weight:650}
.mcp-entry button.primary:hover:not(:disabled){filter:brightness(1.08)}
.mcp-entry button.quiet{color:var(--muted);border:0;background:none;padding:0;min-height:0}
.mcp-entry :deep(summary){font-size:13px;color:var(--accent);cursor:pointer}
.mcp-entry :deep(details[open]>:not(summary)){margin-top:10px}
.mcp-connect{display:grid;grid-template-columns:minmax(0,1fr);align-items:start;gap:18px}
.route-picker{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.route-picker button{text-align:left;display:grid;gap:2px;padding:10px 12px}
.route-picker button[aria-pressed=true]{background:color-mix(in srgb,var(--accent) 9%,var(--panel));border-color:var(--accent)}
.route-picker [aria-pressed=true] strong{color:var(--accent)}
.mcp-entry small,.mcp-actions span,.permissions .mcp-row span,.mcp-entry .caption{color:var(--muted);font-size:12px;line-height:1.6}
.mcp-entry .caption{margin-top:6px}
.reg-results,.web-fields{display:grid;gap:8px;background:var(--bg);padding:12px;border-radius:10px}
.reg-results ul{margin:0;padding-left:18px;line-height:1.7}
.upgrade-uploads select{width:auto;max-width:100%;min-height:34px;font:inherit}
.mcp-entry .ok{color:var(--accent)}
.mcp-entry .warn{color:var(--warning)}
.mcp-entry pre,.mcp-entry code{white-space:pre-wrap;word-break:break-all;user-select:text;font-size:12px}
.mcp-entry input[type=number]{width:96px}
.mcp-entry input[type=checkbox]{width:16px;height:16px;margin:0;accent-color:var(--accent)}
.mcp-entry label{color:var(--text);font-size:13px}
.mcp-entry .roots,.file-imports{display:grid;grid-template-columns:minmax(0,1fr);gap:6px;border-top:1px solid var(--edge);padding-top:14px}
.file-imports{gap:10px}
.file-imports .pending{color:var(--text)}
.file-imports .store-files,.file-imports .copy-batch{color:var(--accent);border-color:var(--accent)}
.import-list{display:grid;gap:8px;margin:0;padding:12px;border-radius:10px;background:var(--bg);max-height:260px;overflow:auto}
.import-list li>div:first-child{flex:1 1 210px;min-width:0}
.roots textarea{width:100%;box-sizing:border-box;font:inherit;resize:vertical;min-height:68px}
@container (min-width:820px){.mcp-connect.guided{grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);align-items:stretch}}
@container (max-width:460px){.mcp-entry article{padding:15px}.route-picker button{padding:8px}.mcp-entry .mcp-row{gap:6px}.web-fields .mcp-row{display:grid}}
</style>
