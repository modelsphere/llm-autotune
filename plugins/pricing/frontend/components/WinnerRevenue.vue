<script setup lang="ts">
/** Under a Hub track's winner: what a day of it is worth at list price. */
import { computed, onMounted } from 'vue'

import { InfoHint, useI18n } from '@/plugins/api'

import type { BaselineTrackDetail, TrackBoardRow } from '../../hub/public'
import { money, pricedIn, revenuePerDay } from '../utils/pricing'
import { loadTrackPricing, trackPricing } from '../utils/trackPricing'

const props = defineProps<{ track: BaselineTrackDetail; row: TrackBoardRow }>()
const { t } = useI18n()

const pricing = computed(() => trackPricing(props.track.slug)?.pricing)
const text = computed(() => {
  const shown = pricing.value?.display ?? 'usd'
  const currencies = pricedIn(pricing.value).filter((c) => shown === 'both' || c === shown)
  const parts = currencies
    .map((c) => {
      const value = revenuePerDay(props.row.scenarios[0], pricing.value, c)
      return value == null ? null : money(value, c)
    })
    .filter((part): part is string => part !== null)
  return parts.join(' · ')
})

onMounted(() => loadTrackPricing(props.track.slug))
</script>

<template>
  <div v-if="text" class="revenue-line">
    ≈ <b>{{ text }}</b> {{ t('pricing.winner.perDay') }}
    <span class="muted">{{ t('pricing.winner.atList') }}</span>
    <InfoHint :width="380">
      {{ t('pricing.winner.perDayHint', { n: pricing?.cache_hit_percent ?? 0 }) }}</InfoHint>
  </div>
</template>

<style scoped>
.revenue-line {
  margin-top: 8px;
  font-size: 13.5px;
}
</style>
