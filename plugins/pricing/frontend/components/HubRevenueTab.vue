<script setup lang="ts">
/** The Revenue tab on the Baseline Hub: every track's winner, ranked by what
 *  a day of it is worth. */
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'

import { api, useI18n } from '@/plugins/api'

import { type TrackRevenueBoard } from '../types'
import RevenueBoard from './RevenueBoard.vue'

defineProps<{ isAdmin: boolean }>()
const { t } = useI18n()
const router = useRouter()
const board = ref<TrackRevenueBoard | null>(null)

onMounted(async () => {
  try {
    board.value = (await api.get('/pricing/revenue-board')).data
  } catch {
    board.value = null
  }
})
</script>

<template>
  <el-tab-pane name="revenue">
    <template #label>{{ t('pricing.revenueTab') }}</template>
    <RevenueBoard :board="board" :is-admin="isAdmin" @price="router.push('/model-prices')" />
  </el-tab-pane>
</template>
