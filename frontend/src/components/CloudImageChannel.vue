<script setup>
const channel = defineModel({ type: String })
defineProps({ personal: Boolean })
</script>

<template>
  <select v-model="channel">
    <option value="running">稳定版</option>
    <option value="apizn">OCV 号池 · 智纽 · GPT Image 2.5 · 1K</option>
    <option v-if="personal" value="personal">个人 API</option>
    <option v-if="channel === 'ican'" value="ican" disabled>ICAN 已停用，请重新选择</option>
  </select>
</template>
