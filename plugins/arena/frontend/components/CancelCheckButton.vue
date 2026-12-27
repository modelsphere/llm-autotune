<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { ref } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'
import { arenaApi } from '../api'
import { checking } from '../checks'
import type { SmokeCheckItem } from '../types'

const props = defineProps<{ item: SmokeCheckItem }>()
const emit = defineEmits<{ refresh: [] }>()
const { t } = useI18n()
const busy = ref(false)

async function cancel() {
  if (busy.value || !checking(props.item.status)) return
  // The check list can refresh while the confirmation dialog is open.
  const { agent_kind: kind, agent_version: version, id } = props.item
  const title = t('arena.agents.cancelCheck')
  busy.value = true
  try {
    await ElMessageBox.confirm(
      t('arena.agents.cancelCheckPrompt', { agent: `${kind}@${version}`, id }), title,
      { type: 'warning', confirmButtonText: title, cancelButtonText: t('arena.agents.keepCheck') },
    )
  } catch {
    busy.value = false
    return
  }
  try {
    await arenaApi.cancelSmokeCheck(kind, version, id)
    ElMessage.success(t('arena.agents.checkCancelled', { id }))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.cancelFailed')))
  } finally {
    busy.value = false
    emit('refresh')
  }
}
</script>

<template>
  <el-button v-if="checking(item.status)" type="danger" size="small" plain :loading="busy"
    @click="cancel">{{ t('arena.agents.cancelCheck') }}</el-button>
</template>
