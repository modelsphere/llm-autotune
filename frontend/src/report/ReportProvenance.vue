<script setup lang="ts">
import { computed, ref } from 'vue'
import { api, type AgentReportDetail } from '../api/client'
import { locale } from '../i18n'

type Evidence = {
  tuning_revision?: string
  measurement_revision?: string
  scoring_revision?: string
  workspace_id?: number
  start_config_id?: number
  measurement_id?: number
  config_id?: number
  reference_measurement_id?: number
  reference_config_id?: number
  evaluation_version?: number
  points?: Record<string, number | string>
}
type SavedRun = { run_id: number; launch?: { origin?: { extensions?: { track_evaluation?: Evidence } } } }
type Check = {
  matches: boolean
  missing_run_id?: number | null
  current_revision: string | null
  current_reference: number | null
}

const props = defineProps<{ report: AgentReportDetail }>()
const tr = (zh: string, en: string) => locale.value === 'zh' ? zh : en
const unknown = computed(() => tr('未知', 'Unknown'))
const runs = computed(() => {
  const doc = props.report.comparison as { baseline?: SavedRun; attempts?: SavedRun[] }
  return [doc.baseline, ...(doc.attempts ?? [])].filter((r): r is SavedRun => !!r).map(r => {
    const evidence = r.launch?.origin?.extensions?.track_evaluation
    return { id: r.run_id, evidence, points: Object.entries(evidence?.points ?? {})
      .map(([key, id]) => `${key} #${id}`).join(' · ') }
  })
})
const baseline = computed(() => runs.value[0]?.evidence)
const check = ref<Check>()
const loading = ref(false)
const failed = ref(false)

async function compare() {
  loading.value = true
  failed.value = false
  check.value = undefined
  try {
    check.value = (await api.get<Check>(`/agent/v1/reports/${props.report.id}/compatibility`)).data
  } catch {
    failed.value = true
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <section class="snapshot">
    <div class="headline">
      <strong>{{ tr('报告快照', 'Report snapshot') }}</strong>
      <span>{{ tr('判定版本', 'Evaluation version') }} {{ baseline?.evaluation_version ?? unknown }}</span>
      <span>{{ tr('赛道修订', 'Track revision') }} {{ baseline?.scoring_revision ?? unknown }}</span>
      <span>{{ tr('参考测量', 'Reference measurement') }} {{ baseline?.reference_measurement_id ?? unknown }}</span>
      <el-button size="small" :loading="loading" @click="compare">
        {{ tr('核对当前规则', 'Check current rules') }}
      </el-button>
    </div>
    <p role="status" v-if="failed">{{ tr('当前规则暂不可用，仍可查看原报告。', 'Current rules are unavailable. The saved report remains readable.') }}</p>
    <p role="status" v-else-if="check?.matches">{{ tr('报告与当前判定一致。', 'The report matches the current evaluation.') }}</p>
    <p role="status" v-else-if="check?.missing_run_id" class="changed">
      {{ tr(`原始 Run #${check.missing_run_id} 已不存在，无法重新判定。可查看或导出存档，重新发布时请选择现有的运行记录。`,
        `Source run #${check.missing_run_id} is missing. You can view or export the archive. Choose existing runs for a new publication.`) }}
    </p>
    <p role="status" v-else-if="check" class="changed">
      {{ tr('当前判定与快照不同，发布前请重新生成报告。', 'The current evaluation differs. Regenerate the report before publication.') }}
      {{ tr('当前赛道修订', 'Current track revision') }} {{ check.current_revision ?? unknown }} ·
      {{ tr('当前参考测量', 'Current reference measurement') }} {{ check.current_reference ?? unknown }}
    </p>
    <details>
      <summary>{{ tr('查看调优与测量来源', 'Show tuning and measurement sources') }}</summary>
      <div class="scroll">
        <table>
          <thead><tr>
            <th>Run</th><th>Workspace</th><th>{{ tr('调优修订', 'Tuning revision') }}</th>
            <th>{{ tr('起始配置', 'Start config') }}</th><th>{{ tr('测量修订', 'Measurement revision') }}</th>
            <th>{{ tr('测量 / 配置', 'Measurement / config') }}</th>
            <th>{{ tr('参考测量 / 配置', 'Reference measurement / config') }}</th>
            <th>{{ tr('所选测量点', 'Selected points') }}</th>
          </tr></thead>
          <tbody><tr v-for="r in runs" :key="r.id">
            <td>{{ r.id }}</td><td>{{ r.evidence?.workspace_id ?? unknown }}</td>
            <td>{{ r.evidence?.tuning_revision ?? unknown }}</td>
            <td>{{ r.evidence?.start_config_id ?? unknown }}</td>
            <td>{{ r.evidence?.measurement_revision ?? unknown }}</td>
            <td>{{ r.evidence?.measurement_id ?? unknown }} / {{ r.evidence?.config_id ?? unknown }}</td>
            <td>{{ r.evidence?.reference_measurement_id ?? unknown }} / {{ r.evidence?.reference_config_id ?? unknown }}</td>
            <td>{{ r.points || unknown }}</td>
          </tr></tbody>
        </table>
      </div>
    </details>
  </section>
</template>

<style scoped>
.snapshot { margin: 12px 0; padding: 12px 16px; border: 1px solid var(--el-border-color); border-radius: 8px; font-size: 13px; }
.headline { display: flex; gap: 8px 18px; align-items: center; flex-wrap: wrap; overflow-wrap: anywhere; }
.changed { color: var(--el-color-warning-dark-2); }
summary { cursor: pointer; margin-top: 8px; color: var(--el-color-primary); }
.scroll { overflow-x: auto; }
table { width: 100%; white-space: nowrap; border-collapse: collapse; }
td, th { text-align: start; padding: 10px 12px 8px 0; border-bottom: 1px solid var(--el-border-color-light); }
</style>
