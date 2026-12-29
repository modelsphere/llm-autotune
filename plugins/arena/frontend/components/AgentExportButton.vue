<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { ref } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'
import { arenaApi } from '../api'

const props = defineProps<{
  kind: string
  version: string
  enrollment?: { slug: string; id: number }
}>()
const { t } = useI18n()
const busy = ref(false)

async function download(format: 'json' | 'yaml') {
  if (busy.value) return
  busy.value = true
  try {
    const saved = await arenaApi.exportAgent(props.kind, props.version, props.enrollment, format)
    if (!saved) ElMessage.error(t('arena.agents.fileLimit'))
    else if (saved !== format) ElMessage.info(t('arena.agents.compactExport'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.exportFailed')))
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <el-dropdown split-button size="small" trigger="click" :disabled="busy"
    @click="download('yaml')" @command="download">
    {{ t(enrollment ? 'arena.agents.exportInstance' : 'arena.agents.exportTemplate') }}
    <template #dropdown>
      <el-dropdown-menu>
        <el-dropdown-item command="yaml">YAML</el-dropdown-item>
        <el-dropdown-item command="json">JSON</el-dropdown-item>
      </el-dropdown-menu>
    </template>
  </el-dropdown>
</template>

<style scoped>
.el-dropdown { vertical-align: middle; margin-right: 8px; }
</style>
