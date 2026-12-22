<script setup>
import { computed } from 'vue'
import { qwenVoice, qwenVoiceGroups, qwenVoiceWarning, qwenCostNote } from '../qwenVoices.js'

defineProps({ compact: Boolean })
const voice = defineModel('voice', { type: String })
const instructions = defineModel('instructions', { type: String })
const supportsDescription = computed(() => qwenVoice(voice.value)?.supportsInstructions === true)
const warning = computed(() => qwenVoiceWarning(voice.value, instructions.value))
</script>

<template>
  <div :class="{ 'qwen-voice-controls': !compact }">
    <label>
      <span>Qwen 系统音色</span>
      <select v-model="voice">
        <optgroup v-for="group in qwenVoiceGroups" :key="group.label" :label="group.label">
          <option v-for="item in group.voices" :key="item.value" :value="item.value">{{ item.label }}</option>
        </optgroup>
      </select>
    </label>
  </div>
  <label :class="{ 'qwen-instruction-field': !compact }">
    <span>配音描述{{ supportsDescription ? '（可选）' : '（当前音色不支持）' }}</span>
    <textarea v-model="instructions" :rows="compact ? 3 : 7" maxlength="1600"
      :disabled="!supportsDescription && !instructions"
      :placeholder="supportsDescription ? '例如：语速偏慢，吐字清晰，带有克制而渐进的悬疑感。' : '需要语气控制？请先选择 Qwen Audio 3.1 Flash 音色。'"></textarea>
  </label>
  <small v-if="warning" role="alert" class="qwen-voice-warning">{{ warning }}</small>
  <small v-else class="muted">{{ qwenCostNote(voice) }}</small>
</template>

<style scoped>
small { grid-column: 1 / -1; }
</style>
