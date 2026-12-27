<script setup>
import { computed, ref } from 'vue'

const props = defineProps({ check: Boolean, web: Boolean, busy: Boolean, feedback: Object })
const emit = defineEmits(['copy', 'clear'])
const checkText = '请只读检查本次对话的 OCV 工具。先调用 ocv_guide(topic="start")，再实际调用 ocv_connection。仅当返回 connected=true 才说连通。简报 entry_points 中配音和视频的 check 操作名、各自能否提交生成及是否设置上传范围。缺项说未查到；无工具或失败就说明卡在哪步并停下，不猜测。不要展示路径或凭据，接口可用不等于模型就绪。只检查连接，不要打开浏览器、引导配置或索取密钥。不要上传、改动、生成或付费。'
const examples = [
  ['首次设置', '请带我完成 OCV 首次设置。先检查连接和已有配置，只问还没定的：用自己的 API、登录号池还是以后再说？整片制作要不要开监督？强烈建议开启，能查漏镜、核对动态镜头是否被换成静图，不代表同意付费。我已关闭就不再问。有没有常用素材目录？我可以跳过，也可以只用工具箱。你可以在我确认后预填接口地址、模型和协议，Key 我自己在 OCV 本机粘贴。不要代登录、授权目录、生成或付费。'],
  ['补一段配音', '请用 OCV 为这句话配一段自然、轻快的旁白：“雨停了，为什么树下还在下雨？”只要音频和每句话的起止时间，不用建项目。请给我推荐两个可用音色。'],
  ['做透明图标', '请用 OCV 做一枚蓝色水滴图标，圆润、无文字，给我透明背景的 PNG。交付前检查背景是否真的透明。我自己剪辑，不用做整片。'],
  ['插入短动画', '我已经剪好视频，只缺一段 6 秒的实验演示动画：一滴蓝墨水在清水中缓慢散开。请用 OCV 补这个片段，右侧留白方便我加数据。缺参考图就先说怎么准备。'],
  ['让人物开口', '请用 OCV 把我提供的人物图和配音做成自然说话的短视频，口型跟随配音，保留原声，不加字幕。如果还缺文件或本机条件不满足，先告诉我。'],
  ['按原稿做口播', '请用 OCV 按我的原稿做口播视频，不改稿。先读 ocv_guide(topic="start")，再实际调用 ocv_connection，没连上就停下告诉我。连上后查可用的配音和视频工具，先确认我想出镜还是只用旁白。出镜优先用实拍，或用我授权的人物图和原声做对口型。先给一小段样片的制作方案，不擅自改成配图轮播。用我提供的音乐，没有就先不配，不用代码编曲。'],
  ['AI 自己剪辑', '我想做一分钟科普视频，讲清楚“为什么下雨后会有彩虹”。我来写解说词，你负责剪辑。雨后街景优先推荐 OCV 动态视频，光的折射原理用 Vibe 图解动画。也说说哪里用实拍或代码动画更好，方案由我定，暂时不用写稿。'],
  ['OCV 做整片', '请按我的原稿，用 OCV 做一条 1 分钟的科普视频，包括配音、字幕、分镜和导出。没收到原稿就先问我要。一般场景优先推荐 OCV 动态视频，原理、数据用 Vibe 图解动画。先给我看开头和分镜方案，由我决定。按我的整片监督设置执行，开启时核对漏镜和静图替换动态的情况，关闭就不再问。'],
  ['继续已有项目', '请帮我继续 OCV 里已有的视频项目。先问我项目名称或编号，确认是哪一个，再只读检查进度、哪些结果能复用、下一步做什么。不要重做已完成的部分。'],
]
const selected = ref(0)
const consent = '先说明需要的素材和预计费用，无法估算就直说。不要索取密钥。等我确认后再上传、修改或生成。'
const prompt = computed(() => props.check ? checkText : examples[selected.value][1] + (selected.value === 0 ? '' : consent))
const feedback = computed(() => props.feedback?.text === prompt.value ? props.feedback : null)
</script>

<template>
  <article class="agent-prompts" :class="check ? 'agent-check' : 'agent-examples'">
    <template v-if="check">
      <h2><span class="step">02</span>检查连接</h2>
      <p>在{{ web ? ' Cindy 等客户端' : '刚接入的 AI 工具' }}里<strong>新开一个对话或任务</strong>，把检查指令发给它。</p>
      <div class="prompt-row">
        <button type="button" class="copy-prompt" :disabled="busy" @click="emit('copy', prompt)">复制检查指令</button>
        <span class="hint">只检查连接和权限，不打开设置或提交生成</span>
      </div>
      <details v-if="!feedback?.failed"><summary>查看检查指令</summary><p class="manual-copy">{{ prompt }}</p></details>
      <p class="result-tip">看这次对话有没有实际调用 <code>ocv_connection</code>，再看返回的配音、视频入口和权限。安装成功或导出视频都不能证明调用过 OCV。不能生成？先看下方「AI 权限」。</p>
      <details class="service-help">
        <summary>接好后还要填 API Key 吗？</summary>
        <p>不必全填。本机配音和本地 Tela 不需要个人 API Key。只有这次要用的个人接口还没配、也没登录云端时，AI 才会帮你在浏览器打开对应设置页。<strong>密钥只填在 OCV，不要发到聊天里。</strong></p>
        <p>用下方「首次设置」示例可以让 AI 预填自定义语言和视频节点。到「接口与服务」的对应页面刷新节点、补填 Key，保存后再选择是否设为当前。</p>
        <p>手动配置时，在「接口与服务」按需选择「语言模型」「图像接口」或「视频接口」。个人 Qwen 配音在创作页的「声音设置」里填写。</p>
        <p>不想逐个配置？点右上角「登录 → 注册新账户」，已有云端账户直接登录。到「接口与服务 → 服务概览」开启「使用号池」，即可托管语言规划和出图。集群配音和项目里的集群视频需分别选择。</p>
        <p>云端会接收相关文案或素材，并按积分计费。稳定版号池按上游成本结算时，OCV 只收 5% 托管费。固定报价不再加收，其他渠道以各自报价为准。</p>
      </details>
    </template>
    <template v-else>
      <h2><span class="step">03</span>接上后，试着这样说</h2>
      <p>建议自己写稿或录下想说的话，让 AI 帮你选镜头、做素材。想让它写稿或润色时，直接告诉它就好。</p>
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
      <p v-else>确认你的 AI 工具已登记或手动添加。WorkBuddy 请在电脑端「插件 → MCP 服务器」查看 ocv 的状态。启用后新开任务，仍找不到就重启 AI 工具再试。</p>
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
