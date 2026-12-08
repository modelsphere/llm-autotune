<script setup lang="ts">
/** The platform's one price list: what a model's tokens sell for per 1M.
 *
 *  A Baseline Hub track fixes a model AND a card type, so prices typed per
 *  track meant the same model was priced again for every card it ran on — and
 *  the copies drifted. Here a model is priced once, and everything that counts
 *  tokens reads that row. Anyone may read the list; only an admin may change
 *  it, because one row moves every consumer at once.
 *
 *  The table is the component, not the page: it is mounted by the Model
 *  Pricing page today, and drops into any page that wants to show or edit the
 *  same rows.
 */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref } from 'vue'
import { api } from '@/plugins/api'
import { type ModelPrice } from '../types'
import { useI18n } from '@/plugins/api'
import { apiErrorText } from '@/plugins/api'
import { CURRENCIES, type Currency } from '../utils/pricing'

const props = defineProps<{ prices: ModelPrice[]; isAdmin: boolean }>()
const emit = defineEmits<{ (e: 'changed'): void }>()

const { t } = useI18n()

const open = ref(false)
const busy = ref(false)
const editing = ref<ModelPrice | null>(null)
const form = ref(blank())

function blank() {
  return {
    model_key: '',
    display_name: '',
    provider: '',
    aliases: [] as string[],
    usd: { on: true, input: 0, cached_input: 0, output: 0 },
    cny: { on: false, input: 0, cached_input: 0, output: 0 },
    cache_hit_percent: 0,
    display: 'usd' as 'usd' | 'cny' | 'both',
    source: '',
    notes: '',
  }
}

/** Which currencies anything on the list is priced in — the columns to show.
 *  A table that always showed both would be half dashes on a USD-only list. */
const columns = computed<Currency[]>(() =>
  (['usd', 'cny'] as Currency[]).filter((c) => props.prices.some((p) => p[c] != null)),
)

function add() {
  editing.value = null
  form.value = blank()
  open.value = true
}

function edit(price: ModelPrice) {
  editing.value = price
  form.value = {
    model_key: price.model_key,
    display_name: price.display_name,
    provider: price.provider,
    aliases: [...price.aliases],
    usd: {
      on: !!price.usd, input: price.usd?.input ?? 0,
      cached_input: price.usd?.cached_input ?? 0, output: price.usd?.output ?? 0,
    },
    cny: {
      on: !!price.cny, input: price.cny?.input ?? 0,
      cached_input: price.cny?.cached_input ?? 0, output: price.cny?.output ?? 0,
    },
    cache_hit_percent: price.cache_hit_percent,
    display: price.display,
    source: price.source,
    notes: price.notes,
  }
  open.value = true
}

async function save() {
  busy.value = true
  const one = (row: { on: boolean; input: number; cached_input: number; output: number }) =>
    row.on ? { input: row.input, cached_input: row.cached_input, output: row.output } : null
  const body = {
    model_key: form.value.model_key.trim().toLowerCase(),
    display_name: form.value.display_name.trim() || form.value.model_key.trim(),
    provider: form.value.provider.trim(),
    aliases: form.value.aliases,
    usd: one(form.value.usd),
    cny: one(form.value.cny),
    cache_hit_percent: form.value.cache_hit_percent,
    display: form.value.display,
    source: form.value.source.trim(),
    notes: form.value.notes,
  }
  try {
    if (editing.value) await api.patch(`/model-prices/${editing.value.id}`, body)
    else await api.post('/model-prices', body)
    ElMessage.success(t('modelPricing.saved'))
    open.value = false
    emit('changed')
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('modelPricing.couldNotSave')))
  } finally {
    busy.value = false
  }
}

async function remove(price: ModelPrice) {
  try {
    await ElMessageBox.confirm(
      t('modelPricing.removeConfirm', { name: price.display_name || price.model_key }),
      t('modelPricing.removeTitle'),
      { type: 'warning', confirmButtonText: t('modelPricing.remove') },
    )
  } catch {
    return
  }
  try {
    await api.delete(`/model-prices/${price.id}`)
    ElMessage.success(t('modelPricing.removed'))
    emit('changed')
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('modelPricing.couldNotRemove')))
  }
}

/** "$0.60" reads wrong for a per-token list price: three quarters of these
 *  numbers are under a dollar, so prices keep their cents (and then some). */
function price(value: number | null | undefined, currency: Currency): string {
  if (value == null) return '—'
  return `${CURRENCIES[currency].symbol}${value.toFixed(value < 0.1 ? 3 : 2)}`
}
</script>

<template>
  <div class="prices">
    <div class="head head-right">
      <el-button v-if="isAdmin" size="small" type="primary" plain @click="add">
        {{ t('modelPricing.add') }}</el-button>
    </div>

    <el-table :data="prices" size="small" :empty-text="t('modelPricing.empty')">
      <el-table-column :label="t('modelPricing.model')" min-width="200">
        <template #default="{ row }">
          <b>{{ row.display_name || row.model_key }}</b>
          <el-tag v-if="row.seeded" size="small" effect="plain" class="seeded">
            {{ t('modelPricing.seeded') }}</el-tag>
          <div class="mono muted tiny">{{ row.model_key }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('modelPricing.provider')" width="120">
        <template #default="{ row }">
          <span class="muted">{{ row.provider || '—' }}</span>
        </template>
      </el-table-column>
      <el-table-column v-for="c in columns" :key="c"
        :label="`${CURRENCIES[c].code} · ${t('modelPricing.per1m')}`" min-width="200">
        <template #default="{ row }">
          <div v-if="row[c]" class="triple mono">
            <span :title="t('modelPricing.input')">{{ price(row[c].input, c) }}</span>
            <span class="muted" :title="t('modelPricing.cachedInput')">
              {{ price(row[c].cached_input, c) }}</span>
            <span :title="t('modelPricing.output')">{{ price(row[c].output, c) }}</span>
          </div>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('modelPricing.usedBy')" min-width="150">
        <template #default="{ row }">
          <span v-if="!row.used_by.length" class="muted tiny">
            {{ t('modelPricing.usedByNone') }}</span>
          <span v-else class="tiny">{{ row.used_by.join(', ') }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('modelPricing.source')" min-width="130">
        <template #default="{ row }">
          <a v-if="row.source" class="link tiny" :href="row.source" target="_blank"
            rel="noreferrer">{{ row.provider || 'source' }}</a>
          <div class="muted tiny">{{ row.notes }}</div>
        </template>
      </el-table-column>
      <el-table-column v-if="isAdmin" label="" width="150">
        <template #default="{ row }">
          <el-button size="small" @click="edit(row)">{{ t('modelPricing.edit') }}</el-button>
          <el-button size="small" type="danger" plain @click="remove(row)">
            {{ t('modelPricing.remove') }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="open" width="620px"
      :title="editing ? t('modelPricing.editTitle',
        { name: editing.display_name || editing.model_key })
        : t('modelPricing.addTitle')">
      <el-form label-width="130px" label-position="left">
        <el-form-item :label="t('modelPricing.key')">
          <el-input v-model="form.model_key" placeholder="glm-4.6" />
          <div class="muted tiny hint">{{ t('modelPricing.keyHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('modelPricing.displayName')">
          <el-input v-model="form.display_name" placeholder="GLM-4.6" />
        </el-form-item>
        <el-form-item :label="t('modelPricing.provider')">
          <el-input v-model="form.provider" placeholder="z.ai" />
        </el-form-item>
        <el-form-item :label="t('modelPricing.aliases')">
          <el-select v-model="form.aliases" multiple filterable allow-create
            default-first-option :reserve-keyword="false" class="wide"
            placeholder="zai-org/GLM-4.6" />
          <div class="muted tiny hint">{{ t('modelPricing.aliasesHint') }}</div>
        </el-form-item>

        <el-form-item v-for="c in (['usd', 'cny'] as const)" :key="c"
          :label="`${CURRENCIES[c].code} · ${t('modelPricing.per1m')}`">
          <div class="currency-row">
            <el-switch v-model="form[c].on" />
            <el-input-number v-model="form[c].input" :min="0" :step="0.1" :precision="4"
              size="small" :disabled="!form[c].on" controls-position="right" />
            <el-input-number v-model="form[c].cached_input" :min="0" :step="0.01" :precision="4"
              size="small" :disabled="!form[c].on" controls-position="right" />
            <el-input-number v-model="form[c].output" :min="0" :step="0.1" :precision="4"
              size="small" :disabled="!form[c].on" controls-position="right" />
          </div>
          <div class="muted tiny hint">
            {{ t('modelPricing.input') }} · {{ t('modelPricing.cachedInput') }} ·
            {{ t('modelPricing.output') }}
          </div>
        </el-form-item>

        <el-form-item :label="t('modelPricing.cacheHit')">
          <el-input-number v-model="form.cache_hit_percent" :min="0" :max="100" :step="5"
            size="small" controls-position="right" />
          <span class="muted tiny pct">%</span>
          <div class="muted tiny hint">{{ t('modelPricing.cacheHitHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('modelPricing.priceIn')">
          <el-radio-group v-model="form.display" size="small">
            <el-radio-button value="usd">USD</el-radio-button>
            <el-radio-button value="cny">CNY</el-radio-button>
            <el-radio-button value="both">Both</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item :label="t('modelPricing.source')">
          <el-input v-model="form.source" placeholder="https://openrouter.ai/z-ai/glm-4.6" />
        </el-form-item>
        <el-form-item :label="t('modelPricing.notes')">
          <el-input v-model="form.notes" type="textarea" :rows="2" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="open = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="busy" :disabled="!form.model_key.trim()"
          @click="save">{{ t('common.save') }}</el-button>
      </template>
    </el-dialog>

    <p v-if="prices.some((p) => p.seeded)" class="muted tiny footnote">
      <el-tag size="small" effect="plain">{{ t('modelPricing.seeded') }}</el-tag>
      {{ t('modelPricing.seededHint') }}
    </p>
  </div>
</template>

<style scoped>
.head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 12px;
}
.head-right {
  justify-content: flex-end;
}
.triple {
  display: flex;
  gap: 12px;
}
.seeded {
  margin-left: 6px;
}
.tiny {
  font-size: 11.5px;
}
.hint {
  line-height: 1.5;
  margin-top: 2px;
}
.currency-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.currency-row :deep(.el-input-number) {
  width: 120px;
}
.wide {
  width: 100%;
}
.pct {
  margin-left: 6px;
}
.link {
  color: var(--el-color-primary);
}
.footnote {
  margin-top: 10px;
}
</style>
