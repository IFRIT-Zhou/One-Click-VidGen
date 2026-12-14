<!-- Filename retained for existing Launcher fingerprints. No ComfyUI service controls. -->
<script setup>
import ModelInstallGuide from './ModelInstallGuide.vue'
defineProps({profileId:String})
</script>
<template>
 <ModelInstallGuide :profile-id="profileId" />
</template>
