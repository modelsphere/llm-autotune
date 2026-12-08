<script setup lang="ts">
/** What a benchmark template runs, one line per test: what it measures, what
 *  an entry must meet to pass, and which test the board ranks by. A sweep's
 *  limits are the track's gate (written in when the track is created), so the
 *  gate shown is the one being typed, not the file's — or, with no gate given
 *  (the Templates tab), "the track's gate". A sweep also lists its timeouts,
 *  how many requests sample a level, and what the auto search steers by. */
import { useI18n } from '@/plugins/api'
import { InfoHint } from '@/plugins/api'
import type { TrackTemplateModule } from '../types'

const props = defineProps<{
  modules: TrackTemplateModule[]
  gate?: { ttft_ms: number; ttft_percentile: string; min_request_output_tps: number } | null
  rankingMetric?: string
}>()
const { t } = useI18n()
const m = 'baselineHub.admin.newTrack.modules.'

function tokens(n: number | null | undefined): string {
  if (n == null) return '–'
  if (n >= 1000) {
    const k = n / 1000
    return `${Number.isInteger(k) ? k.toFixed(0) : k.toFixed(1)}k`
  }
  return String(n)
}
function ms(n: number): string {
  return n >= 1000 && n % 100 === 0 ? `${n / 1000} s` : `${n} ms`
}
function bound(l: { min: number | null; max: number | null }): string {
  return l.max != null ? `≤ ${l.max}` : `≥ ${l.min}`
}
const BENCHMARKS: Record<string, string> = {
  gpqa_diamond: 'GPQA-diamond', mmlu_pro: 'MMLU-Pro', livecodebench_v6: 'LiveCodeBench v6',
  longbench_v2: 'LongBench v2', aime2025: 'AIME 2025', hle: 'HLE', ifeval: 'IFEval',
  simpleqa: 'SimpleQA',
}
const benchName = (b: string) => BENCHMARKS[b] ?? b
const ranks = (mod: TrackTemplateModule) =>
  !!props.rankingMetric && props.rankingMetric.startsWith(`${mod.key}.`)

/** A duration in the unit it reads best in; unset = LLMBench's default. */
function secs(v: unknown): string {
  if (v == null || v === '') return t(m + 'knob.default')
  const n = Number(v)
  if (!Number.isFinite(n)) return String(v)
  if (n >= 3600 && n % 900 === 0) return `${n / 3600} h`
  if (n >= 120 && n % 60 === 0) return `${n / 60} min`
  return `${n} s`
}
function count(v: unknown): string {
  return v == null || v === '' ? t(m + 'knob.default') : String(v)
}
const knob = (mod: TrackTemplateModule, k: string) => mod.knobs?.[k]
/** The bisection flag: LLMBench turns it on when a template leaves it out. */
function bisect(mod: TrackTemplateModule): string {
  const v = knob(mod, 'bisect_by_total_tps')
  if (v == null) return t(m + 'knob.onDefault')
  return v ? t(m + 'knob.on') : t(m + 'knob.off')
}
const uptime = (mod: TrackTemplateModule) => mod.limits.find((l) => l.metric === 'uptime')?.min
const accuracyFloor = (mod: TrackTemplateModule) =>
  mod.kind === 'bfcl' ? mod.limits.find((l) => l.metric === 'accuracy')?.min : null
</script>

<template>
  <ol class="modules">
    <li v-for="mod in modules" :key="mod.key">
      <div class="what">
        <el-tag size="small" effect="plain" :type="mod.kind === 'quality' ? 'success' : 'primary'"
          class="kind">{{ t(m + 'kind.' + mod.kind) }}</el-tag>
        <template v-if="mod.kind === 'sweep'">
          <b>{{ tokens(mod.input_tokens) }} in / {{ tokens(mod.output_tokens) }} out</b>
          <span class="muted">
            · {{ mod.search_mode === 'grid'
              ? t(m + 'atConcurrency', { c: mod.concurrencies })
              : t(m + 'searchUpTo', { c: mod.max_concurrency ?? '?' }) }}</span>
        </template>
        <template v-else-if="mod.kind === 'replay'">
          <b class="mono">{{ mod.dataset || '–' }}</b>
          <span class="muted"> · {{ t(m + 'atConcurrency', { c: mod.concurrency ?? '?' }) }}
            <template v-if="mod.max_samples"> · {{ t(m + 'upToRequests', { n: mod.max_samples }) }}</template>
          </span>
        </template>
        <template v-else-if="mod.kind === 'bfcl'">
          <b>{{ mod.task_set }}</b>
          <span class="muted"> · {{ t('baselineHub.bfcl.sample', {
            n: mod.cases_per_category, c: mod.concurrency }) }}</span>
        </template>
        <template v-else-if="mod.kind === 'quality'">
          <b>{{ mod.benchmarks.map((b) => benchName(b.name)).join(', ') }}</b>
          <span v-if="mod.benchmarks.every((b) => b.sample_cap === 0)" class="muted">
            · {{ t(m + 'wholeSet') }}</span>
        </template>
        <b v-else class="mono">{{ mod.module_name }}</b>
        <el-tag v-if="ranks(mod)" size="small" type="warning" effect="light" class="ranks">
          {{ t(m + 'ranks') }}</el-tag>
      </div>
      <div class="pass muted">
        <template v-if="mod.takes_gate && !gate">
          {{ t(m + 'passTrackGate') }}<template
            v-if="uptime(mod) != null">, {{ t(m + 'uptime', { pct: Math.round((uptime(mod) ?? 0) * 100) }) }}</template>
        </template>
        <template v-else-if="mod.takes_gate && gate">
          {{ t(m + 'passGate', {
            pct: gate.ttft_percentile, ttft: ms(gate.ttft_ms), tps: gate.min_request_output_tps }) }}<template
            v-if="uptime(mod) != null">, {{ t(m + 'uptime', { pct: Math.round((uptime(mod) ?? 0) * 100) }) }}</template>
          <template v-if="accuracyFloor(mod) != null">,
            {{ t('baselineHub.bfcl.accuracy') }} ≥ {{ accuracyFloor(mod) }}</template>
        </template>
        <template v-else-if="mod.kind === 'quality' && mod.limits.length">
          {{ t(m + 'passScore', {
            limits: mod.limits.map((l) => `${benchName(l.metric)} ${bound(l)}`).join(', ') }) }}
          <InfoHint :width="320">{{ t(m + 'placeholderFloor') }}</InfoHint>
        </template>
        <template v-else-if="mod.limits.length">
          {{ t(m + 'passOwn', { n: mod.limits.length }) }}
          <InfoHint :width="340">
            <div v-for="l in mod.limits" :key="l.metric" class="mono">{{ l.metric }} {{ bound(l) }}</div>
          </InfoHint>
        </template>
        <template v-else>{{ t(m + 'noLimits') }}</template>
      </div>
      <dl v-if="mod.kind === 'sweep' && mod.knobs" class="knobs muted">
        <template v-if="mod.search_mode === 'auto'">
          <div>
            <dt>{{ t(m + 'knob.requests') }}</dt>
            <dd>{{ t(m + 'knob.probeReq', { n: count(knob(mod, 'probe_requests_per_concurrency')) }) }}
              · {{ t(m + 'knob.confirmReq', { n: count(knob(mod, 'requests_per_concurrency')) }) }}</dd>
          </div>
          <div>
            <dt>{{ t(m + 'knob.timeouts') }}</dt>
            <dd>{{ t(m + 'knob.request', { v: secs(knob(mod, 'request_timeout')) }) }}
              · {{ t(m + 'knob.probe', { v: secs(knob(mod, 'probe_seconds')) }) }}
              · {{ t(m + 'knob.confirm', { v: secs(knob(mod, 'max_seconds')) }) }}
              · {{ t(m + 'knob.search', { v: secs(knob(mod, 'max_total_seconds')) }) }}</dd>
          </div>
          <div>
            <dt>{{ t(m + 'knob.bisect') }}
              <InfoHint :width="340">{{ t(m + 'knob.bisectHint') }}</InfoHint></dt>
            <dd :class="{ off: knob(mod, 'bisect_by_total_tps') === false }">{{ bisect(mod) }}</dd>
          </div>
        </template>
        <template v-else>
          <div>
            <dt>{{ t(m + 'knob.requests') }}</dt>
            <dd>{{ t(m + 'knob.levelReq', { n: count(knob(mod, 'requests_per_concurrency')) }) }}</dd>
          </div>
          <div>
            <dt>{{ t(m + 'knob.timeouts') }}</dt>
            <dd>{{ t(m + 'knob.request', { v: secs(knob(mod, 'request_timeout')) }) }}
              · {{ t(m + 'knob.level', { v: secs(knob(mod, 'max_seconds')) }) }}</dd>
          </div>
        </template>
      </dl>
    </li>
  </ol>
</template>

<style scoped>
.modules {
  margin: 0;
  padding: 0;
  list-style: none;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
}
.modules li {
  padding: 7px 10px;
  line-height: 1.5;
}
.modules li + li {
  border-top: 1px solid var(--el-border-color-lighter);
}
.what {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 13px;
}
.kind {
  min-width: 64px;
  justify-content: center;
}
.ranks {
  margin-left: auto;
}
.pass {
  font-size: 12px;
  padding-left: 70px;
}
.knobs {
  margin: 2px 0 0;
  padding-left: 70px;
  font-size: 12px;
  display: grid;
  gap: 1px;
}
.knobs div {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.knobs dt {
  min-width: 110px;
  color: var(--el-text-color-secondary);
  display: inline-flex;
  align-items: center;
  gap: 2px;
}
.knobs dd {
  margin: 0;
  color: var(--el-text-color-regular);
}
.knobs dd.off {
  color: var(--el-color-warning);
}
@media (max-width: 600px) {
  .pass, .knobs {
    padding-left: 0;
  }
}
</style>
