<script setup>
import { ref, onMounted } from 'vue'
defineProps({ info: { type: Object, required: true } })
const emit = defineEmits(['finish'])
const dialog = ref(null), region = ref(''), agreed = ref(false)
onMounted(() => dialog.value.showModal())
</script>
<template>
  <dialog ref="dialog" aria-labelledby="h3-title" @cancel.prevent="emit('finish', false)">
    <h2 id="h3-title">MiniMax H3 使用条件</h2>
    <p>仅适用于本地 Tela 和集群 H3。首次确认后，本机当前账号无需重复操作。</p>
    <p>社区许可不覆盖<strong>欧盟、英国、韩国和美国</strong>。模型和生成结果都不能在这些地区使用、分发或展示，请同时确认成片投放地区。</p>
    <details><summary>中英文说明、许可全文及使用政策</summary>
      <pre tabindex="0">{{ info.terms }}{{ '\n\n' }}{{ info.license }}</pre>
    </details>
    <p>本地运行还适用 <a href="https://github.com/sfumato-ai/tela/blob/v0.5.20/LICENSE" target="_blank" rel="noopener noreferrer">Tela 许可</a>。违规反馈：QQ 群 1091539845 联系管理员。</p>
    <p v-if="info.accepted">此账号已确认。</p>
    <template v-else-if="!info.blocked">
      <label>使用和投放地区
        <select v-model="region">
          <option value="">请选择</option>
          <option value="allowed">全部在许可允许的地区</option>
          <option value="excluded">涉及上述限制地区或不确定</option>
        </select>
      </label>
      <label v-if="region==='allowed'"><input type="checkbox" v-model="agreed" />我已阅读并同意遵守上述条件、MiniMax H3 许可全文和附录 A。</label>
    </template>
    <p v-if="info.blocked || region==='excluded'" role="alert">请暂不使用 MiniMax H3，可改用其他视频模型。配音、图文等功能不受影响。</p>
    <footer>
      <button type="button" class="ghost-btn" @click="emit('finish', false)">{{ info.accepted ? '关闭' : '暂不使用' }}</button>
      <button v-if="!info.accepted && !info.blocked" type="button" class="primary-btn" :disabled="region!=='allowed' || !agreed" @click="emit('finish', true)">确认并继续</button>
    </footer>
  </dialog>
</template>
<style scoped>
dialog{box-sizing:border-box;width:min(560px,94vw);max-height:90vh;overflow:auto;margin:auto;border:1px solid #52615e;border-radius:16px;padding:22px;background:#19201f;color:#f2f6f5;font-size:14px;line-height:1.65}
dialog::backdrop{background:#0009}h2{font-size:19px;margin:0}summary,a{color:#86e2ce;cursor:pointer}
pre{max-height:24vh;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;background:#111716;padding:10px}
label,select{display:block;margin:10px 0}select{width:100%;background:#111716;color:inherit;padding:8px}input{width:auto}
footer{display:flex;justify-content:flex-end;gap:12px;margin-top:16px}button:disabled{opacity:.45}
</style>
