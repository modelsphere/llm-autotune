<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from '../i18n'
import { jobVersions, missingJobRules, type JobDetail } from '../utils/runList'
import { jobStatusKey } from '../utils/workspace'

const props = defineProps<{ job: JobDetail }>()
const { t } = useI18n()
const versions = computed(() => jobVersions(props.job))
const status = computed(() => {
  const key = 'workspaces.jobStatus.' + jobStatusKey(props.job)
  const label = t(key)
  return label === key ? props.job.status : label
})
</script>

<template>
  <section class="job-context">
    <div class="line">
      <strong>{{ t('runs.job', { id: job.id }) }}</strong>
      <template v-if="job.qualification">
        <el-tag type="info">{{ t('runs.measurementComplete') }}</el-tag>
        <el-tag :type="job.qualification.status === 'qualified' ? 'success'
          : job.qualification.status === 'unqualified' ? 'danger' : 'warning'">
          {{ t('runs.qualification.' + job.qualification.status) }}
        </el-tag>
      </template>
      <el-tag v-else :type="job.status === 'failed' ? 'danger' : job.status === 'done' ? 'success' : 'info'">
        {{ status }}
      </el-tag>
      <el-tag v-if="job.final" size="small">{{ t('workspaces.finalCheck') }}</el-tag>
      <span>{{ t('common.config') }} #{{ job.config.id }}</span>
      <span class="mono">{{ job.benchmark }}</span>
      <router-link v-if="job.workspace" :to="`/workspaces/${job.workspace}`">
        Workspace #{{ job.workspace }}
      </router-link>
    </div>
    <div v-if="versions" class="line versions">
      <el-tag v-if="versions.measurementOnly" size="small" effect="plain">{{ t('runs.measurementOnly') }}</el-tag>
      <span v-for="(level, module) in job.qualification?.reported_concurrency" :key="module">
        <code>{{ module }}</code> · {{ t('runs.reportedConcurrency', { level }) }}
      </span>
      <details v-if="versions.targetId || versions.targetRevision || versions.trackRevision || versions.pinned || versions.measured">
        <summary>{{ t('runs.versionDetails') }}</summary>
        <div v-if="versions.targetId || versions.targetRevision">
          Target<template v-if="versions.targetId"> #{{ versions.targetId }}</template>
          <template v-if="versions.targetRevision"> · {{ t('runs.targetRevision', { revision: versions.targetRevision }) }}</template>
        </div>
        <div v-if="versions.trackRevision">{{ t('runs.trackRevision') }} · <code>{{ versions.trackRevision }}</code></div>
        <div v-if="versions.pinned">{{ t('runs.pinnedBenchmark') }} · <code>{{ versions.pinned }}</code></div>
        <div v-if="versions.measured">{{ t('runs.measuredBenchmark') }} · <code>{{ versions.measured }}</code></div>
      </details>
    </div>
    <div class="line tiny">
      <span v-if="job.pool">{{ t('workspaces.pool') }} · {{ job.pool }}</span>
      <span v-if="job.nodes?.length">{{ t('workspaces.candidates') }} · {{ job.nodes.join(', ') }}</span>
      <span>{{ t('workspaces.nodesCount') }} · {{ job.nodes_count }}</span>
      <span v-if="job.cards != null">{{ t('runs.requestedCards') }} · {{ job.cards }}</span>
    </div>
    <div v-if="missingJobRules(job)" class="advice">
      <strong>{{ t('runs.noRules') }}</strong>
      <div>
        {{ t('runs.retryWithTarget') }}
        <a href="/api/docs" target="_blank" rel="noopener noreferrer">/api/docs ↗</a>
      </div>
      <router-link to="/workspaces/new">{{ t('runs.startFromTrack') }}</router-link>
    </div>
    <div v-else-if="job.failure" class="failure">
      <span v-if="job.status === 'failed' && ['config', 'infra'].includes(job.failure.class)">
        {{ t('workspaces.jobFailure.' + job.failure.class) }} ·
      </span>
      <span class="mono">{{ job.failure.reason }}</span>
      <pre v-if="job.failure.message" class="mono">{{ job.failure.message }}</pre>
    </div>
    <details v-for="m in job.measurements" :key="m.id">
      <summary>
        {{ t('runs.metrics') }} · <span class="mono">{{ m.module }}</span>
        <el-tag v-if="m.partial" size="small" type="warning">{{ t('runs.partial') }}</el-tag>
      </summary>
      <dl v-if="Object.keys(m.metrics).length" class="mono">
        <div v-for="(value, key) in m.metrics" :key="key"><dt>{{ key }}</dt><dd>{{ value }}</dd></div>
      </dl>
      <p v-else class="muted tiny">{{ t('runs.noMeasures') }}</p>
    </details>
  </section>
</template>

<style scoped>
.job-context {
  display: grid; gap: 10px; margin: 12px 0; padding: 14px;
  background: var(--el-fill-color-light); border-radius: 6px; overflow-wrap: anywhere;
}
.line { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 16px; }
.versions, .advice { font-size: 14px; line-height: 1.5; }
.versions code { font-size: 13px; }
.advice { display: grid; gap: 4px; }
.advice a { color: var(--el-color-primary); }
.failure { color: var(--el-color-danger); }
.failure pre { margin: 4px 0 0; white-space: pre-wrap; max-height: 10em; overflow: auto; }
summary { cursor: pointer; }
dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(310px, 100%), 1fr)); gap: 4px 16px; }
dl div { display: flex; justify-content: space-between; gap: 12px; background: var(--el-bg-color); padding: 6px 10px; }
dd { margin: 0; font-weight: 600; }
</style>
