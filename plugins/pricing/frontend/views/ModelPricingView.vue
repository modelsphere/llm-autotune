<script setup lang="ts">
/** Model pricing: the platform's one list price per model, per 1M tokens.
 *
 *  It sits in the main nav rather than inside the Baseline Hub because a
 *  token's price belongs to the model, not to whatever measured it. The
 *  Baseline Hub's revenue board reads this list today; a tuning campaign
 *  weighing what its candidates would earn reads the same rows tomorrow, and
 *  gets the same number — which is the whole point of there being one list.
 */
import { computed, onMounted, ref } from 'vue'
import { api } from '@/plugins/api'
import { type ModelPrice } from '../types'
import { InfoHint } from '@/plugins/api'
import { PageLoading, useFirstLoad } from '@/plugins/api'
import ModelPriceTable from '../components/ModelPriceTable.vue'
import { useI18n } from '@/plugins/api'
import { useAuthStore } from '@/plugins/api'

const auth = useAuthStore()
const { t } = useI18n()
const prices = ref<ModelPrice[]>([])
const isAdmin = computed(() => auth.user?.role === 'admin')

async function load() {
  prices.value = (await api.get('/model-prices')).data
}

const first = useFirstLoad(load)
onMounted(() => {
  if (!auth.user) void auth.fetchMe().catch(() => undefined)
  void first.run()
})
</script>

<template>
  <div class="page">
    <div class="header-row">
      <div>
        <h1 class="page-title">{{ t('modelPricing.title') }}</h1>
        <span class="muted">
          {{ t('modelPricing.subtitle') }}
          <InfoHint :width="440">{{ t('modelPricing.about') }}</InfoHint>
        </span>
      </div>
    </div>
    <PageLoading v-if="first.loading || first.error" :error="first.error" @retry="first.run" />
    <ModelPriceTable v-else :prices="prices" :is-admin="isAdmin" @changed="load" />
  </div>
</template>

<style scoped>
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 18px;
}
</style>
