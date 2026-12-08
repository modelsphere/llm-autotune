<script setup lang="ts">
/** The Pricing tab on a Hub track: which price the track reads, the
 *  arithmetic behind its revenue, and what each entry on the board is worth.
 *
 *  Display only. A day of running at the reported concurrency, on one
 *  machine of 8 cards, at the model's list price — the arithmetic is visible
 *  here so nobody mistakes it for a forecast. Prices are not typed here: a
 *  token's price belongs to the model, so it lives once in the price list and
 *  this tab only chooses WHICH row the track reads — by name automatically,
 *  or pinned when the names disagree.
 */
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref } from 'vue'

import { api, apiErrorText, InfoHint, LinkButton, useI18n } from '@/plugins/api'

import type { BaselineTrackDetail, TrackBoardRow, TrackScenario } from '../../hub/public'
import { type ModelPrice } from '../types'
import { CURRENCIES, type Currency, money, pricedIn, revenuePerDay } from '../utils/pricing'
import { loadTrackPricing, trackPricing } from '../utils/trackPricing'

const props = defineProps<{ track: BaselineTrackDetail; board: TrackBoardRow[]; isAdmin: boolean }>()
const { t } = useI18n()

const pricingOut = computed(() => trackPricing(props.track.slug))
const pricing = computed(() => pricingOut.value)
const priced = computed<Currency[]>(() => pricedIn(pricingOut.value?.pricing))
const hasPrices = computed(() => priced.value.length > 0)
/** Which currency is on show — the price's own preference until a reader
 *  switches it. Display state, never saved. */
const chosen = ref<'usd' | 'cny' | 'both' | null>(null)
const shown = computed({
  get: () => chosen.value ?? pricingOut.value?.pricing.display ?? 'usd',
  set: (v) => { chosen.value = v },
})
const shownCurrencies = computed<Currency[]>(() =>
  shown.value === 'both' ? priced.value : priced.value.filter((c) => c === shown.value),
)
function revenueText(scenario: TrackScenario | null | undefined): string {
  const parts = shownCurrencies.value
    .map((c) => {
      const value = revenuePerDay(scenario, pricingOut.value?.pricing, c)
      return value == null ? null : money(value, c)
    })
    .filter((text): text is string => text !== null)
  return parts.length ? parts.join(' · ') : '—'
}
const cacheHit = computed(() => pricingOut.value?.pricing.cache_hit_percent ?? 0)
/** Which list the numbers come from: the price list, the track's own legacy
 *  one, a pin that resolves to nothing, or nothing at all. */
const priceSource = computed(() => pricingOut.value?.pricing_source.kind ?? 'none')
/** The price list as rows, so the table works for one currency or both. */
const priceRows = computed(() => {
  const p = pricingOut.value?.pricing
  const row = (what: string, key: 'input' | 'cached_input' | 'output') => ({
    what,
    usd: p?.usd?.[key] ?? null,
    cny: p?.cny?.[key] ?? null,
  })
  return [row('Input', 'input'), row('Cached input', 'cached_input'), row('Output', 'output')]
})
const scenarioLabels = computed(() => {
  const seen: string[] = []
  for (const row of props.board)
    for (const s of row.scenarios) if (!seen.includes(s.label)) seen.push(s.label)
  return seen
})
function scenario(row: TrackBoardRow, label: string) {
  return row.scenarios.find((s) => s.label === label) ?? null
}
function first(row: TrackBoardRow) {
  return row.scenarios[0] ?? null
}
function fmtTpm(v: number | null | undefined): string {
  return v == null ? '—' : Math.round(v).toLocaleString('en-US')
}

const priceOpen = ref(false)
const priceBusy = ref(false)
const prices = ref<ModelPrice[]>([])
const pinned = ref('')
async function openPrices() {
  pinned.value = pricingOut.value?.price_model_key ?? ''
  try {
    prices.value = (await api.get('/model-prices')).data
  } catch {
    prices.value = []
  }
  priceOpen.value = true
}
/** Pin the track to one row of the price list, or "" to go back to matching
 *  by model name. The prices themselves are edited on Model Pricing — one
 *  edit there moves every track serving the model. */
async function savePrices() {
  priceBusy.value = true
  try {
    await api.put(`/pricing/tracks/${props.track.slug}`, { price_model_key: pinned.value })
    priceOpen.value = false
    chosen.value = null
    await loadTrackPricing(props.track.slug, true)
    ElMessage.success(t('pricing.track.pinSaved'))
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('pricing.track.couldNotPin')))
  } finally {
    priceBusy.value = false
  }
}

onMounted(() => loadTrackPricing(props.track.slug))
</script>

<template>
  <el-tab-pane name="pricing">
    <template #label>{{ t('pricing.track.tab') }}</template>
    <div class="tabhead">
      <p class="muted tabnote">{{ t('pricing.track.note') }}</p>
      <div class="tabhead-actions">
        <el-radio-group v-if="priced.length > 1" v-model="shown" size="small">
          <el-radio-button value="usd">USD</el-radio-button>
          <el-radio-button value="cny">CNY</el-radio-button>
          <el-radio-button value="both">Both</el-radio-button>
        </el-radio-group>
        <LinkButton size="small" to="/model-prices">
          {{ t('pricing.track.openTable') }}</LinkButton>
        <el-button v-if="isAdmin" size="small" @click="openPrices">
          {{ t('pricing.track.pin') }}</el-button>
      </div>
    </div>

    <p v-if="priceSource === 'missing'" class="warn empty-note">
      ⚠ {{ t('pricing.track.missingPin', { key: pricing!.price_model_key }) }}
    </p>
    <p v-else-if="!hasPrices" class="muted empty-note">
      {{ t('pricing.track.noPrices') }}{{ isAdmin ? t('pricing.track.noneAdmin')
        : t('pricing.track.none') }}
    </p>
    <template v-else>
      <p class="source-line">
        <template v-if="priceSource === 'model'">
          <b>{{ t('pricing.track.fromModel', {
            name: pricing!.pricing_source.display_name || pricing!.pricing_source.model_key }) }}</b>
          <span v-if="pricing!.pricing_source.provider" class="muted tiny">
            {{ pricing!.pricing_source.provider }}</span>
          <span v-if="pricing!.pricing_source.pinned" class="muted tiny">
            {{ t('pricing.track.pinnedTo', { key: pricing!.pricing_source.model_key }) }}
          </span>
          <InfoHint :width="400">{{ t('pricing.track.fromModelHint') }}</InfoHint>
        </template>
        <template v-else>
          <b>{{ t('pricing.track.fromTrack') }}</b>
          <InfoHint :width="400">{{ t('pricing.track.fromTrackHint') }}</InfoHint>
        </template>
      </p>
      <div class="price-grid">
        <el-table :data="priceRows" size="small" class="price-table">
          <el-table-column prop="what" :label="t('pricing.track.per1m')"
            min-width="150" />
          <el-table-column v-for="c in priced" :key="c" :label="CURRENCIES[c].code"
            width="120" align="right">
            <template #default="{ row }">
              <span class="mono">{{ money(row[c], c) }}</span>
            </template>
          </el-table-column>
        </el-table>
        <dl class="rules assumptions">
          <dt>{{ t('pricing.track.cacheHit') }}</dt>
          <dd>{{ t('pricing.track.cacheHitValue', { n: cacheHit }) }}
            <span class="muted tiny">{{ t('pricing.track.cacheHitNote') }}</span></dd>
          <dt>{{ t('pricing.track.basis') }}</dt>
          <dd>{{ t('pricing.track.basisValue') }}
            <span class="muted tiny">{{ t('pricing.track.basisNote') }}</span></dd>
          <dt>{{ t('pricing.track.tokens') }}</dt>
          <dd>{{ t('pricing.track.tokensValue') }}
            <span class="muted tiny">{{ t('pricing.track.tokensNote') }}</span></dd>
        </dl>
      </div>

      <el-table :data="board" size="small" class="revenue-table"
        :empty-text="t('pricing.track.empty')">
        <el-table-column label="#" width="55">
          <template #default="{ row }">
            <span v-if="row.rank" :class="row.rank === 1 ? 'winner' : ''">{{ row.rank }}</span>
            <span v-else class="muted">—</span>
          </template>
        </el-table-column>
        <el-table-column :label="t('baselineHub.entry')" min-width="180">
          <template #default="{ row }">
            <router-link class="link nav-link" :to="`/baseline-hub/${row.submission_id}`">
              {{ row.name }}</router-link>
            <el-tag v-if="row.version > 1" size="small" effect="plain" class="version">
              v{{ row.version }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column v-for="label in scenarioLabels" :key="label"
          :label="t('pricing.track.revenueFor', { label })" min-width="170"
          align="right">
          <template #default="{ row }">
            <span class="mono">{{ revenueText(scenario(row, label)) }}</span>
          </template>
        </el-table-column>
        <el-table-column :label="t('pricing.track.inputTpm')" width="130"
          align="right">
          <template #default="{ row }">
            <span class="mono">{{ fmtTpm(first(row)?.input_tpm_card_norm) }}</span>
          </template>
        </el-table-column>
        <el-table-column :label="t('pricing.track.outputTpm')" width="130"
          align="right">
          <template #default="{ row }">
            <span class="mono">{{ fmtTpm(first(row)?.output_tpm_card_norm) }}</span>
          </template>
        </el-table-column>
      </el-table>
    </template>
    <el-dialog v-model="priceOpen" :title="t('pricing.track.pinTitle')" width="560px">
      <p class="muted dialog-note">{{ t('pricing.track.pinNote') }}</p>
      <el-select v-model="pinned" filterable clearable style="width: 100%"
        :placeholder="t('pricing.track.pinAuto')">
        <el-option :label="t('pricing.track.pinAuto')" value="" />
        <el-option v-for="p in prices" :key="p.id"
          :label="`${p.display_name || p.model_key} · ${p.provider}`" :value="p.model_key">
          <span>{{ p.display_name || p.model_key }}</span>
          <span class="muted tiny option-key">{{ p.model_key }}</span>
        </el-option>
      </el-select>
      <p class="muted tiny-line">{{ t('pricing.track.fromModelHint') }}</p>
      <template #footer>
        <el-button @click="priceOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="priceBusy" @click="savePrices">
          {{ t('common.save') }}</el-button>
      </template>
    </el-dialog>
  </el-tab-pane>
</template>

<style scoped>
.tabhead {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 10px;
}
.tabhead-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: none;
}
.tabnote {
  margin: 0;
  max-width: 680px;
  font-size: 12px;
}
.price-grid {
  display: grid;
  grid-template-columns: minmax(280px, 420px) 1fr;
  gap: 24px;
  align-items: start;
  margin-bottom: 18px;
}
@media (max-width: 900px) {
  .price-grid {
    grid-template-columns: 1fr;
  }
}
.rules {
  display: grid;
  grid-template-columns: 90px 1fr;
  gap: 6px 14px;
  margin: 0;
  font-size: 13px;
}
.rules dt {
  color: var(--el-text-color-secondary);
}
.rules dd {
  margin: 0;
}
.empty-note {
  margin: 4px 0 8px;
}
.source-line {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin: 0 0 12px;
  font-size: 13.5px;
}
.option-key {
  margin-left: 8px;
  font-family: var(--autotune-mono, monospace);
}
.dialog-note {
  margin-top: 0;
}
.tiny-line {
  font-size: 12px;
  margin: 6px 0 0;
}
.winner {
  font-weight: 600;
}
.version {
  margin-left: 6px;
}
</style>
