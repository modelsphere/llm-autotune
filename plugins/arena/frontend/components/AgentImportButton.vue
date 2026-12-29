<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { onBeforeUnmount, ref } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'
import { arenaApi } from '../api'

defineProps<{ disabled?: boolean }>()
const emit = defineEmits<{
  imported: [result: Awaited<ReturnType<typeof arenaApi.importAgent>>]
}>()
const busy = defineModel<boolean>('busy', { default: false })
const { t } = useI18n()
const picker = ref<HTMLInputElement>()
let active = true
onBeforeUnmount(() => { active = false })

async function importFile() {
  const file = picker.value?.files?.[0]
  if (!file || !picker.value || busy.value) return
  picker.value.value = ''
  if (file.size > 65536) return ElMessage.error(t('arena.agents.fileLimit'))
  busy.value = true
  try {
    const result = await arenaApi.importAgent(file)
    if (active) emit('imported', result)
  } catch (error) {
    if (active) ElMessage.error(apiErrorText(error, t('arena.agents.importFailed')))
  } finally {
    if (active) busy.value = false
  }
}
</script>

<template>
  <input ref="picker" hidden type="file" accept=".yaml,.yml,.json" @change="importFile" />
  <el-button :loading="busy" :disabled="disabled" @click="picker?.click()">
    {{ t('arena.agents.importFile') }}
  </el-button>
</template>
