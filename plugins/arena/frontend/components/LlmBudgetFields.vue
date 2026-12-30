<script setup lang="ts">
import { computed } from 'vue'
import { SettingsRow, useI18n, type LlmEndpoint } from '@/plugins/api'

const props = defineProps<{
  endpoint?: LlmEndpoint
  perEntry: boolean
  readonly: boolean
}>()
const tokens = defineModel<number | null>('tokens', { required: true })
const cost = defineModel<number | null>('cost', { required: true })
const { t, locale } = useI18n()

const warning = computed(() => {
  if (cost.value == null || cost.value === 0) return ''
  if (props.readonly) return ''
  if (props.perEntry) return t('arena.tournament.llmPerEntry')
  const ep = props.endpoint
  if (ep?.input_price_per_1m == null || ep.output_price_per_1m == null) {
    return t('arena.tournament.llmUnpriced')
  }
  if (ep.currency && ep.currency !== 'USD') {
    return t('arena.tournament.llmCurrency', { currency: ep.currency })
  }
  return ''
})
</script>

<template>
  <SettingsRow :label="t('arena.tournament.llmTokens')" :hint="t('arena.settings.tokensHint')">
    <el-input-number v-if="!readonly" v-model="tokens" :min="1" :step="100000" :precision="0"
      :placeholder="t('arena.tournament.llmUnlimited')" />
    <span v-else>{{ tokens?.toLocaleString(locale) ?? t('arena.tournament.llmUnlimited') }}</span>
  </SettingsRow>
  <SettingsRow :label="t('arena.tournament.llmCostUsd')" :hint="t('arena.settings.costHint')">
    <el-input-number v-if="!readonly" v-model="cost" :min="0.01" :step="1"
      :placeholder="t('arena.tournament.llmUnlimited')" />
    <span v-else>{{ cost ?? t('arena.tournament.llmUnlimited') }}</span>
    <span v-if="warning" role="status" class="budget-warning">
      {{ warning }}
      <el-button link type="primary" @click="cost = null">{{ t('arena.tournament.clearUsd') }}</el-button>
    </span>
  </SettingsRow>
</template>

<style scoped>
.budget-warning {
  color: var(--el-color-warning-dark-2);
  font-size: 13px;
}
</style>
