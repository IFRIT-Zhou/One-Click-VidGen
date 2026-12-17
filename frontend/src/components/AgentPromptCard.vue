<script setup>
import { computed, ref } from 'vue'

const props = defineProps({ check: Boolean, web: Boolean, busy: Boolean, feedback: Object })
const emit = defineEmits(['copy', 'clear'])
const checkText = '请只读检查当前对话能否使用 OCV。先调用 ocv_guide(topic="start")，再实际调用 ocv_connection。用中文简短告诉我是否连通、能做什么、能否提交生成、是否设置了素材上传范围。不要展示路径或凭据，也不要把接口可用当成模型已就绪。只检查连接，不要打开浏览器、引导配置或索取密钥。如果没有工具或调用失败，请直说卡在哪一步，不要猜。不要上传、改动、生成或付费。'
const examples = [
  ['补一段配音', '请用 OCV 为这句话配一段自然、轻快的旁白：“雨停了，为什么树下还在下雨？”只要音频和每句话的起止时间，不用建项目。请给我推荐两个可用音色。'],
  ['做透明图标', '请用 OCV 做一枚蓝色水滴图标，圆润、无文字，给我透明背景的 PNG。交付前检查背景是否真的透明。我自己剪辑，不用做整片。'],
  ['插入短动画', '我已经剪好视频，只缺一段 6 秒的实验演示动画：一滴蓝墨水在清水中缓慢散开。请用 OCV 补这个片段，右侧留白方便我加数据。缺参考图就先说怎么准备。'],
  ['让人物开口', '请用 OCV 把我提供的人物图和配音做成自然说话的短视频，口型跟随配音，保留原声，不加字幕。如果还缺文件或本机条件不满足，先告诉我。'],
  ['AI 自己剪辑', '帮我做一分钟科普视频，讲清楚“为什么下雨后会有彩虹”。你负责剪辑，按需要用 OCV 生成旁白、插画或演示片段。不要做成 PPT，先给我看你的制作思路。'],
  ['OCV 做整片', '请用 OCV 从文案、配音、字幕、分镜到导出做一条 1 分钟的科普视频，主题是“为什么天空是蓝色的”。先给我看开头和分镜思路，等我确认再逐步制作。'],
  ['继续已有项目', '请帮我继续 OCV 里已有的视频项目。先问我项目名称或编号，确认是哪一个，再只读检查进度、哪些结果能复用、下一步做什么。不要重做已完成的部分。'],
]
const selected = ref(0)
const consent = '先说明需要的素材和预计费用，无法估算就直说。不要索取密钥。等我确认后再上传、修改或生成。'
const prompt = computed(() => props.check ? checkText : examples[selected.value][1] + consent)
const feedback = computed(() => props.feedback?.text === prompt.value ? props.feedback : null)
</script>

<template>
  <article class="agent-prompts" :class="check ? 'agent-check' : 'agent-examples'">
    <template v-if="check">
      <h2><span class="step">02</span>检查连接</h2>
      <p>在{{ web ? ' Cindy 等客户端' : '刚接入的 AI 工具' }}里<strong>新开一个对话</strong>，把检查指令发给它。</p>
      <div class="prompt-row">
        <button type="button" class="copy-prompt" :disabled="busy" @click="emit('copy', prompt)">复制检查指令</button>
        <span class="hint">只检查连接和权限，不打开设置或提交生成</span>
      </div>
      <details v-if="!feedback?.failed"><summary>查看检查指令</summary><p class="manual-copy">{{ prompt }}</p></details>
      <p class="result-tip">AI 回复已连通并说出当前权限，就接好了。不能生成？先看下方「AI 权限」。</p>
      <details class="service-help">
        <summary>接好后还要填 API Key 吗？</summary>
        <p>不必全填。本机配音和本地 Tela 不需要个人 API Key。只有这次要用的个人接口还没配、也没登录云端时，AI 才会帮你在浏览器打开对应设置页。<strong>密钥只填在 OCV，不要发到聊天里。</strong></p>
        <p>手动配置时，在「接口与服务」按需选择「语言模型」「图像接口」或「视频接口」。个人 Qwen 配音在创作页的「声音设置」里填写。</p>
        <p>不想逐个配置？点右上角「登录 → 注册新账户」，已有云端账户直接登录。到「接口与服务 → 服务概览」开启「使用号池」，即可托管语言规划和出图。集群配音和项目里的集群视频需分别选择。</p>
        <p>云端会接收相关文案或素材，并按积分计费。稳定版号池按上游成本结算时，OCV 只收 5% 托管费。固定报价不再加收，其他渠道以各自报价为准。</p>
      </details>
    </template>
    <template v-else>
      <h2><span class="step">03</span>接上后，试着这样说</h2>
      <div class="example-list" role="group" aria-label="选择一个任务示例">
        <button v-for="([title], index) in examples" :key="title" type="button" :aria-pressed="index === selected"
                @click="selected = index; emit('clear')">{{ title }}</button>
      </div>
      <div class="example-text">
        <p>{{ prompt }}</p>
        <button type="button" class="copy-prompt" :disabled="busy" @click="emit('copy', prompt)">复制示例</button>
      </div>
    </template>
    <template v-if="feedback?.failed">
      <p role="alert">复制失败，请勿直接粘贴。手动选中{{ check ? '下方指令' : '上方示例' }}复制。</p>
      <p v-if="check" class="manual-copy">{{ prompt }}</p>
    </template>
    <p v-else-if="feedback" class="prompt-success" role="status">{{ check ? '已复制检查指令，去 AI 的新对话里粘贴并发送。' : '已复制示例，粘贴到 AI 对话后可改成自己的需求。' }}</p>
    <details v-if="check">
      <summary>AI 说找不到 OCV，怎么办？</summary>
      <p v-if="web">保持 OCV 开着，确认网址入口正在运行。核对客户端设置里的地址、端口及请求头，再重新连接。</p>
      <p v-else>先确认你的 AI 工具在登记结果中。完全退出并重新打开它，在工具设置中启用 ocv，再开一个新对话。</p>
      <p>有工具但连接失败？确认已打开 OCV，并在「插件与设置」中启用了 AI 制作桥。普通网页聊天如果不支持本机工具，仅粘贴指令无法接入。</p>
    </details>
    <p v-else class="hint">复制后在 AI 对话里换成你的需求。只缺素材就不用建项目；涉及费用时，先看方案和用量再决定。</p>
  </article>
</template>

<style scoped>
.agent-prompts .prompt-row,.example-list,.example-text{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.agent-prompts .example-text{background:var(--bg);border-radius:10px;padding:16px;gap:16px}
.agent-prompts .example-text p{flex:1 1 390px;min-width:0;color:var(--text);font-size:14px}
.agent-prompts .example-list button[aria-pressed=true]{border-color:var(--accent);background:color-mix(in srgb,var(--accent) 10%,transparent);color:var(--accent)}
.agent-prompts .hint{font-size:12px;color:var(--muted)}
.agent-prompts .result-tip{border-top:1px solid var(--line);padding-top:12px}
.agent-prompts .copy-prompt{color:var(--accent);border-color:color-mix(in srgb,var(--accent) 55%,transparent)}
.agent-prompts .prompt-success{color:var(--accent)}
.agent-prompts p[role=alert]{color:var(--warning)}
.agent-prompts .manual-copy,.agent-prompts .example-text p{user-select:text}
</style>
