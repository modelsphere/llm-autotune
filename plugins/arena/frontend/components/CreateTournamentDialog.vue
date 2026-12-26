<script setup lang="ts">
import { useI18n, type LlmEndpoint } from '@/plugins/api'
import type { ArenaPool, ArenaTournament } from '../types'
import TournamentSettingsTab from './TournamentSettingsTab.vue'

defineProps<{ modelValue: boolean; pools: ArenaPool[]; endpoints: LlmEndpoint[] }>()
const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  created: [tournament: ArenaTournament]
}>()
const { t } = useI18n()

function created(row: ArenaTournament) {
  emit('update:modelValue', false)
  emit('created', row)
}
</script>

<template>
  <el-dialog :model-value="modelValue" :title="t('arena.tournament.createTitle')"
    width="min(900px, 94vw)" top="6vh" destroy-on-close
    @update:model-value="emit('update:modelValue', $event)">
    <TournamentSettingsTab :pools="pools" :endpoints="endpoints" is-admin
      @cancel="emit('update:modelValue', false)" @saved="created" />
  </el-dialog>
</template>
