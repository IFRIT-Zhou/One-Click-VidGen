<script setup>
// The node library is a set of independent snapshots, not the active provider form.
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { requestJSON } from '../../api'
import { snapshotDraft } from '../../serviceDraft'
import SecretField from './SecretField.vue'

const props = defineProps({
  kind: { type: String, required: true }, current: Object,
  blocked: Boolean, poolMode: Boolean, reloadCurrent: { type: Function, required: true },
})
const emit = defineEmits(['dirty', 'lock'])
const workspace = inject('ocv', null)
const language = props.kind === 'language'
const title = language ? '自定义语言节点' : '视频 API 节点'
const endpoint = '/api/service-nodes'
const protocols = { async_task: '兼容异步接口', ark: '火山方舟', runninghub_workflow: 'RunningHub 工作流' }
const list = ref([]), current = ref(null), loaded = ref(false)
const draft = ref(null), baseline = ref(''), capture = ref(false), firstField = ref(null)
const busy = ref(''), message = ref(''), error = ref('')
const editing = computed(() => list.value.find(n => n.id === draft.value?.id))
const dirty = computed(() => !!draft.value && snapshotDraft(draft.value) !== baseline.value)
const locked = computed(() => props.blocked || !!busy.value)
const hasKeys = computed(() => !!editing.value?.key_count)
const addressChanged = computed(() => hasKeys.value && draft.value.base_url !== editing.value.base_url)
const keys = computed(() => draft.value?.api_keys?.map(v => v.trim()).filter(Boolean) || [])
watch(dirty, value => emit('dirty', value))
watch(() => !!draft.value || (!!busy.value && busy.value !== 'read'), value => emit('lock', value))
const description = row => language ? row.model : row.protocol === 'runninghub_workflow'
  ? '工作流 ' + row.workflow?.workflow_id : row.protocol === 'ark' ? '方舟 · ' + row.model
    : '异步 · ' + row.submit_path + '（模型备注：' + row.model + '）'

function makeDraft(row = {}) {
  const common = { id: row.id, name: row.name || '', base_url: row.base_url || '', api_keys: [''] }
  if (language) return { ...common, model: row.model || '', thinking: row.thinking || 'follow',
    reasoning_compat: row.reasoning_compat ?? true, reply_timeout: row.reply_timeout ?? 120 }
  const ark = row.protocol === 'ark'
  return { ...common, protocol: row.protocol || 'async_task', model: row.model || 'doubao-seedance-2-0-260128',
    base_url: row.base_url ?? (ark ? 'https://ark.cn-beijing.volces.com' : ''),
    submit_path: row.submit_path || (ark ? '/api/v3/contents/generations/tasks' : '/openapi/v2/model/multimodal-video'),
    query_path: row.query_path || (ark ? '/api/v3/contents/generations/tasks' : '/openapi/v2/query'),
    upload_path: row.upload_path || (ark ? '/api/v3' : '/openapi/v2/media/upload/binary'),
    resolution: row.resolution || '720p', concurrency_mode: row.concurrency_mode || 'auto',
    per_key_concurrency: row.per_key_concurrency ?? (ark ? 3 : 1), total_concurrency: row.total_concurrency ?? 3,
    workflow: row.workflow }
}
function chooseProtocol() {
  draft.value = makeDraft({ protocol: draft.value.protocol, name: draft.value.name })
}
function edit(row, saveCurrent = false) {
  if (locked.value || draft.value || !loaded.value) return
  error.value = message.value = ''
  capture.value = saveCurrent
  draft.value = saveCurrent ? { name: '' } : makeDraft(row)
  baseline.value = snapshotDraft(draft.value)
  nextTick(() => firstField.value?.focus())
}
function close() {
  draft.value = null
  baseline.value = ''
  capture.value = false
  error.value = ''
}

const issue = computed(() => {
  const d = draft.value
  if (!d?.name.trim()) return '请填写节点名称。'
  if (capture.value) return ''
  let url
  try { url = new URL(d.base_url) } catch { return '请填写完整的 API Base URL。' }
  if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password || /[?#\\\s]/.test(d.base_url))
    return '地址仅限 HTTP(S)，不要附带账号、密钥、查询参数或锚点。'
  if (!/^[A-Za-z0-9_.:@/+-]+$/.test(d.model) || d.model.includes('..') || !/[A-Za-z0-9]/.test(d.model))
    return '请填写接口文档里的模型 ID，不要填写中文展示名或空格。'
  if (d.protocol === 'ark') {
    if (url.origin !== 'https://ark.cn-beijing.volces.com') return '火山方舟官方接口请使用 https://ark.cn-beijing.volces.com。'
    if (d.resolution === '1080p' && /mini|fast/i.test(d.model)) return 'Seedance Mini 和 Fast 仅支持 480p 和 720p。'
  }
  if (!language && [d.submit_path, d.query_path, d.upload_path].some(path => !/^\/(?!\/)[^?#\\\s]+$/.test(path)))
    return '提交、查询和上传路径应以 / 开头，不含域名或查询参数。'
  if (addressChanged.value && !keys.value.length) return '地址已改变，请填写对应的新 Key。旧 Key 不会转给新地址。'
  if (keys.value.some(k => /[^!-~]|[,;'" ]/.test(k) || k.length > 2048)) return '每栏只能填写一个有效的 Key，不含空格、引号或分隔符。'
  if (new Set(keys.value).size !== keys.value.length) return '不能重复填写同一个 Key。'
  return ''
})
let controller
function accept(result) {
  if (!Array.isArray(result?.nodes) || !result.nodes.every(row => row?.id && row.kind === props.kind)) throw Error()
  current.value = result.current || null
  list.value = result.nodes
  loaded.value = true
}

async function refresh() {
  if (draft.value || busy.value) return
  const signal = controller.signal
  busy.value = 'read'
  error.value = message.value = ''
  try {
    const data = await requestJSON(endpoint + '?kind=' + props.kind, { cache: 'no-store', signal })
    if (!signal.aborted) accept(data)
  } catch {
    if (signal.aborted) return
    loaded.value = false
    list.value = []
    current.value = null
    error.value = '未能读取节点，请稍后刷新。原有手动配置仍可使用。'
  } finally { if (!signal.aborted) busy.value = '' }
}
watch(() => [workspace?.session?.auth_mode, workspace?.session?.user?.id].join(':'), () => {
  controller?.abort()
  controller = new AbortController()
  close()
  list.value = []; current.value = null; loaded.value = false; busy.value = message.value = ''
  if (!workspace || workspace.session?.user?.id != null) refresh()
}, { immediate: true })
watch(() => props.current, (_, previous) => { if (previous && !busy.value) refresh() })
onBeforeUnmount(() => controller.abort())

async function change(action, row, body) {
  if (!loaded.value || locked.value) return
  const signal = controller.signal
  const headers = row?.revision ? { 'If-Match': row.revision } : {}
  if (body) headers['Content-Type'] = 'application/json'
  const suffix = action === 'capture' ? '/capture' : action === 'save' ? ''
    : '/' + encodeURIComponent(row.id) + (action === 'activate' ? '/activate' : '')
  busy.value = action
  error.value = message.value = ''
  try {
    const result = await requestJSON(endpoint + suffix, {
      method: action === 'save' ? 'PUT' : action === 'delete' ? 'DELETE' : 'POST',
      headers, signal, body: JSON.stringify(body)
    })
    if (signal.aborted) return
    accept(result)
    close()
    if (action === 'activate') {
      message.value = '已切换到「' + row.name + '」。'
      try { await props.reloadCurrent(signal) }
      catch { if (!signal.aborted) error.value = '节点已切换，但当前接口信息未刷新。请重新打开「接口与服务」。' }
    } else if (action === 'delete') message.value = '已删除保存的节点。当前配置不变。'
    else message.value = '已保存节点，未切换当前配置。'
  } catch (e) {
    if (signal.aborted) return
    // Never display errors containing a raw validation input or service credential.
    error.value = e.status === 409 && e.message.includes('任务正在运行') ? '有任务正在运行，请等任务结束后再切换节点。'
      : e.status === 409 && e.message.includes('最多保存') ? '同类节点最多保存 30 个，请先删除不再使用的节点。'
      : e.status === 409 && e.message.includes('无法安全另存') ? '请先检查原接口的地址、模型和 Key，避免丢失旧配置。'
      : e.status === 409 && e.message.includes('本地工作台模式') ? '另存和切换接口只适用于本地工作台模式。'
      : e.status === 409 || e.status === 412 || e.status === 404 ? '节点配置有冲突。请刷新节点，核对后再试。' + (draft.value ? '刷新前请先取消编辑。' : '')
      : e.status === 400 || e.status === 422 ? '节点信息未通过校验，请核对名称、地址和接口参数。'
      : '未能确认操作结果，请刷新核对。'
  } finally { if (!signal.aborted) busy.value = '' }
}
function save() {
  if (!draft.value || issue.value || locked.value) return
  const name = draft.value.name.trim()
  if (capture.value) return change('capture', null, { kind: props.kind, name })
  if (keys.value.length && !confirm('将' + (hasKeys.value ? '替换此节点全部已保存的 Key' : '保存此节点的 Key') +
      '，请核对服务地址：\n' + draft.value.base_url + '\n只保存到本机，不会立即切换或调用接口。')) return
  const payload = { ...draft.value, kind: props.kind, name, api_keys: keys.value }
  if (!keys.value.length) delete payload.api_keys
  return change('save', editing.value, payload)
}
function activate(row) {
  if (draft.value || locked.value || props.poolMode || !row.configured || row.active) return
  if (!confirm('将当前' + (language ? '语言模型' : '视频接口') + '切换为「' + row.name + '」？\n' +
    row.base_url + '\n' + description(row) + '\n之后的个人接口请求会发往这个地址。尚未另存的旧接口会自动保留。')) return
  return change('activate', row)
}
function remove(row) {
  if (draft.value || locked.value) return
  if (confirm('删除已保存的节点「' + row.name + '」及该节点的密钥副本？\n不会清除当前配置，也不会撤销服务商的密钥。')) return change('delete', row)
}
</script>

<template>
  <section class="svc-section svc-nodes" :aria-label="title">
    <header class="svc-section-head">
      <div><h3>{{ title }}</h3><p>每套地址、模型和 Key 独立保存。切换会复制到当前配置，之后两边的修改互不影响。</p></div>
      <div class="svc-row-actions">
        <button type="button" :disabled="!!busy || !!draft" @click="refresh">刷新节点</button>
        <button type="button" :disabled="locked || !!draft || !current?.configured" @click="edit(null, true)">另存当前</button>
        <button type="button" :disabled="!loaded || locked || !!draft" @click="edit()">＋ 新增节点</button>
      </div>
    </header>
    <p v-if="blocked && !busy" class="svc-note">请先完成或取消当前接口编辑，再操作节点。</p>
    <p v-if="poolMode" class="svc-note">号池接管期间可以整理节点，不能切换。</p>
    <p v-if="busy === 'read'" class="svc-note">读取节点中…</p>
    <p v-else-if="loaded && !list.length && !draft" class="svc-note">还没有保存的节点。AI 预填后点「刷新节点」，核对地址并在此补填 Key，不要把密钥发给 AI。</p>
    <ul v-if="list.length" class="svc-list">
      <li v-for="row in list" :key="row.id" class="svc-row" :class="{ 'is-current': row.active, 'is-editing': row.id === draft?.id }">
        <div class="svc-row-title">
          <b>{{ row.name }}</b>
          <span v-if="row.active" class="svc-badge ok">与当前一致</span>
          <span v-if="!row.configured" class="svc-badge warn">待补 Key</span>
          <span v-else class="svc-badge muted">{{ row.key_count ? row.key_count + ' 个 Key' : '本地免密钥' }}</span>
        </div>
        <div class="svc-row-meta">{{ row.base_url }}</div>
        <div class="svc-row-meta">{{ description(row) }}</div>
        <div class="svc-row-actions">
          <button type="button" :disabled="locked || !!draft || poolMode || !row.configured || row.active" @click="activate(row)">设为当前</button>
          <button type="button" :disabled="locked || !!draft" @click="edit(row)">{{ row.configured ? '编辑' : '补填 Key' }}</button>
          <button type="button" class="svc-danger-text" :disabled="locked || !!draft" @click="remove(row)">删除</button>
        </div>
      </li>
    </ul>
    <form v-if="draft" class="svc-editor" @submit.prevent="save" autocomplete="off">
      <div class="svc-editor-head">
        <h4>{{ capture ? '另存当前配置' : draft.id ? '编辑节点' : '新增节点' }}</h4>
        <span class="svc-dirty" v-if="dirty">草稿 · 未保存</span>
      </div>
      <fieldset class="svc-group" :disabled="!!busy">
        <label class="svc-field svc-wide"><span class="svc-label">节点名称</span>
          <input ref="firstField" v-model="draft.name" required maxlength="100" placeholder="起个方便识别的名字" /></label>
        <p v-if="capture" class="svc-note svc-wide">{{ current.base_url }} · {{ description(current) }}<br>保存现用参数和密钥副本，无需重新输入。删除节点不会删除当前配置。</p>
        <template v-else>
          <label v-if="!language" class="svc-field svc-wide"><span class="svc-label">接入方式</span>
            <select v-model="draft.protocol" :disabled="!!draft.id" @change="chooseProtocol">
              <option v-for="(label, id) in protocols" :key="id" :value="id" :disabled="id === 'runninghub_workflow'">{{ label }}</option>
            </select>
            <small>复杂工作流先在视频接口配置好，再点「另存当前」。</small></label>
          <label class="svc-field svc-wide"><span class="svc-label">API Base URL</span>
            <input v-model.trim="draft.base_url" type="url" placeholder="https://api.example.com" maxlength="2048"
              required autocomplete="off" spellcheck="false" @input="draft.api_keys = ['']" />
            <small>请核对地址，尤其是 AI 预填的节点。换地址时需重新输入 Key。</small></label>
          <label v-if="draft.protocol !== 'runninghub_workflow'" class="svc-field svc-wide">
            <span class="svc-label">{{ draft.protocol === 'async_task' ? '模型 ID（备注）' : '完整模型 ID' }}</span>
            <input v-model.trim="draft.model" required :maxlength="language ? 256 : 120" spellcheck="false" />
            <small v-if="draft.protocol === 'async_task'">此协议由提交路径指定实际模型，修改备注不会切换模型。</small>
          </label>
          <template v-if="!language && draft.protocol !== 'runninghub_workflow'">
            <label class="svc-field svc-wide"><span class="svc-label">视频提交路径</span><input v-model.trim="draft.submit_path" required /></label>
            <label class="svc-field svc-wide"><span class="svc-label">原生分辨率</span>
              <select v-model="draft.resolution"><option>480p</option><option>720p</option><option v-if="draft.protocol === 'ark'">1080p</option></select></label>
          </template>
          <p v-if="draft.protocol === 'runninghub_workflow'" class="svc-note svc-wide">保留已保存的工作流 {{ draft.workflow?.workflow_id }} 及节点映射。</p>
          <details class="svc-advanced svc-wide">
            <summary>{{ language ? '思考模式与等待时间' : '视频并发与接口参数' }}</summary>
            <div v-if="language" class="svc-group">
              <label class="svc-field"><span class="svc-label">思考模式</span>
                <select v-model="draft.thinking"><option value="follow">跟随接口默认</option><option value="enabled">强制开启</option><option value="disabled">强制关闭</option></select></label>
              <label class="svc-field"><span class="svc-label">最长等待（秒）</span>
                <input v-model.number="draft.reply_timeout" type="number" min="10" max="600" required /></label>
              <label class="svc-check svc-wide"><input type="checkbox" v-model="draft.reasoning_compat" />思考模型兼容</label>
            </div>
            <div v-else class="svc-group">
              <template v-if="draft.protocol !== 'runninghub_workflow'">
                <label class="svc-field svc-wide"><span class="svc-label">状态查询路径</span><input v-model.trim="draft.query_path" required /></label>
                <label class="svc-field svc-wide"><span class="svc-label">素材上传路径</span><input v-model.trim="draft.upload_path" required /></label>
              </template>
              <label class="svc-field"><span class="svc-label">并发模式</span>
                <select v-model="draft.concurrency_mode"><option value="auto">自动</option><option value="manual">手动限制</option></select></label>
              <label class="svc-field"><span class="svc-label">单 Key 并发</span>
                <input v-model.number="draft.per_key_concurrency" type="number" min="1" max="8" required /></label>
              <label v-if="draft.concurrency_mode === 'manual'" class="svc-field"><span class="svc-label">总并发上限</span>
                <input v-model.number="draft.total_concurrency" type="number" min="1" max="32" required /></label>
            </div>
          </details>

          <SecretField class="svc-wide" :key="String(addressChanged)" v-model="draft.api_keys[0]" :saved="hasKeys && !addressChanged"
            :input-name="'ocv-node-' + kind" :disabled="!!busy" :required="addressChanged"
            :optional-note="!hasKeys ? '可先留空，保存后再补填' : ''"
            replace-note="新 Key 将替换这个节点的全部旧 Key，不会追加。留空保留原 Key。"
            @update:model-value="value => { if (!value.trim()) draft.api_keys = [''] }" />
          <template v-if="!language && draft.api_keys[0].trim()">
            <SecretField v-for="i in draft.api_keys.length - 1" :key="i" v-model="draft.api_keys[i]" class="svc-wide"
              :disabled="!!busy" :input-name="'ocv-node-video-' + i" :label="'并行 Key ' + (i + 1)" />
            <div class="svc-row-actions svc-wide"><button type="button" @click="draft.api_keys.push('')" :disabled="draft.api_keys.length >= 10">＋ 再添加一个并行 Key</button></div>
          </template>
        </template>
      </fieldset>
      <div class="svc-footer">
        <span v-if="issue" class="svc-missing">{{ issue }}</span>
        <button type="button" :disabled="!!busy" @click="close">取消</button>
        <button type="submit" class="primary" :disabled="locked || !!issue">{{ busy ? '保存中…' : '保存节点' }}</button>
        <small class="svc-footer-note">只保存，不切换。请先保存或取消本次编辑，再修改当前接口。</small>
      </div>
    </form>
    <p v-if="message" role="status" class="svc-status">{{ message }}</p>
    <p v-if="error" role="alert" class="svc-error">{{ error }}</p>
  </section>
</template>

<style scoped>
.svc-nodes{grid-column:1/-1}
.svc-nodes .svc-row-actions{flex-wrap:wrap}
.svc-nodes .svc-row-meta,.svc-nodes .svc-row-title,.svc-nodes .svc-note{overflow-wrap:anywhere}
.svc-nodes .svc-list{max-height:48vh;overflow-y:auto}
</style>
