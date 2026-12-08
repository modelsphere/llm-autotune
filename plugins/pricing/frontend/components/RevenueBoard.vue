<script setup lang="ts">
/** The revenue board: every track's winner, on one table, ranked by money.
 *
 *  A track answers "what is the best known way to serve this model on this
 *  card" — so one row per track is the whole answer, and the runners-up stay
 *  on the track that ranks them. What this page adds is the comparison a
 *  single track cannot make: model against model, card against card.
 *
 *  Two things make that comparison legitimate, and both come from the
 *  backend: throughput normalized to 8 cards, and ONE price per model — the
 *  same rate whatever card it ran on, so the difference between two rows of
 *  the same model is the hardware and nothing else.
 *
 *  The money is display only. Nothing here ranks an entry or gates a run.
 */
import { computed, ref } from 'vue'
import { type RevenueScenario, type TrackRevenueBoard, type TrackRevenueRow } from '../types'
import { InfoHint } from '@/plugins/api'
import { useI18n } from '@/plugins/api'
import { CURRENCIES, type Currency, money } from '../utils/pricing'
import { exactTime, relativeTime } from '@/plugins/api'

const props = defineProps<{ board: TrackRevenueBoard | null; isAdmin: boolean }>()
const emit = defineEmits<{ (e: 'price'): void }>()

const { t } = useI18n()

const models = ref<string[]>([])
const cards = ref<string[]>([])
/** "" = each row's own primary scenario (the one it is ranked by); otherwise
 *  a scenario label, which not every track's benchmark has. */
const scenarioLabel = ref('')
const currency = ref<Currency | ''>('')

const all = computed(() => props.board?.rows ?? [])
const currencies = computed<Currency[]>(() => (props.board?.currencies ?? []) as Currency[])
/** Which currency the table shows. A board can hold rows priced in different
 *  currencies; showing every one it has is the honest default, and the picker
 *  narrows it. */
const shown = computed<Currency[]>(() =>
  currency.value ? [currency.value] : currencies.value,
)

function scenarioOf(row: TrackRevenueRow): RevenueScenario | null {
  if (!scenarioLabel.value) return row.scenarios[0] ?? null
  return row.scenarios.find((s) => s.label === scenarioLabel.value) ?? null
}

/** The number the table sorts by, in whichever shown currency the row has. */
function worth(row: TrackRevenueRow): number | null {
  const scenario = scenarioOf(row)
  for (const c of shown.value) {
    const value = scenario?.revenue?.[c]
    if (value != null) return value
  }
  return null
}

const rows = computed(() => {
  const kept = all.value.filter(
    (r) =>
      (!models.value.length || models.value.includes(r.model_name)) &&
      (!cards.value.length || cards.value.includes(r.gpu_type)),
  )
  // Re-sorted here rather than trusting the server's order: the scenario and
  // the currency are the reader's choice, and the rank must follow the number
  // actually on screen.
  return [...kept].sort((a, b) => (worth(b) ?? -Infinity) - (worth(a) ?? -Infinity))
})

function revenueText(row: TrackRevenueRow): string {
  const scenario = scenarioOf(row)
  const parts = shown.value
    .map((c) => {
      const value = scenario?.revenue?.[c]
      return value == null ? null : money(value, c)
    })
    .filter((text): text is string => text !== null)
  return parts.length ? parts.join(' · ') : '—'
}

function fmtTpm(value: number | null | undefined): string {
  return value == null ? '—' : Math.round(value).toLocaleString('en-US')
}
function fmt1(value: number | null | undefined): string {
  return value == null ? '—' : value.toFixed(1)
}
function sourceText(row: TrackRevenueRow): string {
  const source = row.pricing_source
  if (source.kind === 'model') {
    const name = source.display_name || source.model_key
    const label = t('pricing.revenue.priceFrom', { name })
    return source.pinned ? `${label} · ${t('pricing.revenue.pricePinned')}` : label
  }
  return t('pricing.revenue.priceLegacy')
}
</script>

<template>
  <div class="revenue">
    <div class="head">
      <p class="muted note">
        {{ t('pricing.revenue.note') }}
        <InfoHint :width="440">{{ t('pricing.revenue.about') }}</InfoHint>
      </p>
      <div class="filters">
        <el-select v-model="models" multiple collapse-tags clearable size="small"
          :placeholder="t('pricing.revenue.model')" class="filter">
          <el-option v-for="m in board?.models ?? []" :key="m" :label="m" :value="m" />
        </el-select>
        <el-select v-model="cards" multiple collapse-tags clearable size="small"
          :placeholder="t('pricing.revenue.card')" class="filter card-filter">
          <el-option v-for="c in board?.gpu_types ?? []" :key="c" :label="c" :value="c" />
        </el-select>
        <el-select v-model="scenarioLabel" size="small" class="filter scenario-filter">
          <el-option :label="t('pricing.revenue.primary')" value="" />
          <el-option v-for="label in board?.scenario_labels ?? []" :key="label"
            :label="label" :value="label" />
        </el-select>
        <InfoHint :width="380">{{ t('pricing.revenue.scenarioHint') }}</InfoHint>
        <el-radio-group v-if="currencies.length > 1" v-model="currency" size="small">
          <el-radio-button value="">{{ t('pricing.revenue.currency') }}</el-radio-button>
          <el-radio-button v-for="c in currencies" :key="c" :value="c">
            {{ CURRENCIES[c].code }}</el-radio-button>
        </el-radio-group>
      </div>
    </div>

    <el-table :data="rows" size="small" class="table"
      :empty-text="all.length ? t('pricing.revenue.noMatch') : t('pricing.revenue.empty')">
      <el-table-column label="#" width="52">
        <template #default="{ $index }">
          <span :class="$index === 0 ? 'winner' : ''">{{ $index + 1 }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.model')" min-width="190">
        <template #default="{ row }">
          <b>{{ row.model_name }}</b>
          <div class="muted tiny">{{ sourceText(row) }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.card')" width="100">
        <template #default="{ row }">
          <el-tag size="small" effect="plain">{{ row.gpu_type }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.revenue')" min-width="170" align="right">
        <template #default="{ row }">
          <span class="mono money">{{ revenueText(row) }}</span>
          <div class="muted tiny">{{ t('pricing.revenue.revenuePer') }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.tpm')" width="120" align="right">
        <template #default="{ row }">
          <span class="mono">{{ fmtTpm(scenarioOf(row)?.tpm_card_norm) }}</span>
          <div class="muted tiny">
            {{ t('pricing.revenue.ranOn', { n: row.gpu_count, card: row.gpu_type }) }}
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.outputTpm')" width="115" align="right">
        <template #default="{ row }">
          <span class="mono">{{ fmtTpm(scenarioOf(row)?.output_tpm_card_norm) }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.perRequest')" width="120" align="right">
        <template #default="{ row }">
          <span class="mono">{{ fmt1(scenarioOf(row)?.request_output_tps) }}</span>
          <div v-if="scenarioOf(row)?.concurrency != null" class="muted tiny">
            c{{ scenarioOf(row)?.concurrency }}
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.winner')" min-width="180">
        <template #default="{ row }">
          <router-link class="link nav-link" :to="`/baseline-hub/${row.submission_id}`">
            {{ row.name }}</router-link>
          <el-tag v-if="row.version > 1" size="small" effect="plain" class="version">
            v{{ row.version }}</el-tag>
          <div class="muted tiny">{{ row.engine }} {{ row.engine_version }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('pricing.revenue.track')" min-width="150">
        <template #default="{ row }">
          <router-link class="link nav-link" :to="`/baseline-hub/tracks/${row.track_slug}`">
            {{ row.track_name }}</router-link>
          <div class="muted tiny" :title="exactTime(row.measured_at)">
            {{ relativeTime(row.measured_at) }}
          </div>
        </template>
      </el-table-column>
    </el-table>

    <div v-if="board?.skipped.length" class="skipped muted tiny">
      {{ t('pricing.revenue.skipped', { n: board.skipped.length }) }}:
      <span v-for="(s, i) in board.skipped" :key="s.track_slug">
        <router-link class="link nav-link" :to="`/baseline-hub/tracks/${s.track_slug}`">
          {{ s.track_name }}</router-link>
        ({{ s.reason === 'no_winner' ? t('pricing.revenue.skippedNoWinner')
          : t('pricing.revenue.skippedNoPrices') }})<span
          v-if="i < board.skipped.length - 1">, </span>
      </span>
      <el-button v-if="isAdmin && board.skipped.some((s) => s.reason === 'no_prices')"
        text size="small" @click="emit('price')">
        {{ t('pricing.revenue.fixPrices') }}</el-button>
    </div>
  </div>
</template>

<style scoped>
.head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.note {
  max-width: 620px;
  margin: 0;
  font-size: 13px;
}
.filters {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.filter {
  width: 190px;
}
.card-filter {
  width: 140px;
}
.scenario-filter {
  width: 160px;
}
.money {
  font-size: 14px;
  font-weight: 600;
}
.winner {
  font-weight: 700;
  color: var(--el-color-primary);
}
.link {
  cursor: pointer;
  color: var(--el-color-primary);
}
.tiny {
  font-size: 11.5px;
}
.version {
  margin-left: 6px;
}
.skipped {
  margin-top: 10px;
}
.table {
  width: 100%;
}
</style>
