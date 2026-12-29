<script setup lang="ts">
import InfoHint from './InfoHint.vue'

defineProps<{ label: string; hint?: string }>()
</script>

<template>
  <el-form-item class="settings-row" :label="label">
    <template #label>
      <span>{{ label }}<InfoHint v-if="hint" @click.prevent>{{ hint }}</InfoHint></span>
    </template>
    <slot />
  </el-form-item>
</template>

<style scoped>
.settings-row {
  display: grid;
  grid-template-columns: var(--settings-label-width, clamp(240px, 28vw, 314px)) minmax(0, 1fr);
  align-items: center;
  gap: 8px 20px;
  margin: 0;
  padding: 13px 0;
  border-top: 1px solid var(--el-border-color-lighter);
}
.settings-row :deep(.el-form-item__label) {
  justify-content: flex-start;
  height: auto;
  padding: 0;
  margin: 0;
  color: var(--autotune-text);
  line-height: 1.5;
}
.settings-row :deep(.el-form-item__content) {
  min-width: 0;
  gap: 8px 12px;
  line-height: 1.5;
}
.settings-row :deep(.el-form-item__content > :is(.el-input, .el-select, .el-textarea)) {
  flex: 1 1 min(220px, 100%);
  max-width: 480px;
  min-width: 0;
}
.settings-row :deep(.el-input-number) {
  width: min(180px, 100%);
}
@media (max-width: 720px) {
  .settings-row { grid-template-columns: minmax(0, 1fr); }
}
</style>
