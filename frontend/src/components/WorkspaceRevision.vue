<script setup lang="ts">
import { useI18n } from '../i18n'

defineProps<{
  target: {
    id?: string | number
    revision?: number
    track?: string | { slug?: string } | null
    track_revision?: string | null
    benchmark_hash?: string
  }
  entryRevision?: string
}>()
const { t } = useI18n()
</script>

<template>
  <!-- The Target counter can be shared by multiple Track revisions. -->
  <details v-if="target.track || target.track_revision || target.revision" class="revision" @click.stop>
    <summary>{{ t(target.track || target.track_revision ? 'workspaces.tuningRevision' : 'runs.versionDetails') }}</summary>
    <div v-if="target.track || target.track_revision">
      {{ t('runs.trackRevision') }} · <code>{{ target.track_revision || t('workspaces.unknownRevision') }}</code>
    </div>
    <div v-if="entryRevision && entryRevision !== target.track_revision">
      {{ t('workspaces.entryRevision') }} · <code>{{ entryRevision }}</code>
    </div>
    <div v-if="target.id || target.revision">
      Target<template v-if="target.id"> #{{ target.id }}</template>
      <template v-if="target.revision"> · {{ t('runs.targetRevision', { revision: target.revision }) }}</template>
    </div>
    <div v-if="target.benchmark_hash">
      {{ t('runs.pinnedBenchmark') }} · <code>{{ target.benchmark_hash }}</code>
    </div>
  </details>
</template>

<style scoped>
.revision { font-size: 13px; overflow-wrap: anywhere; }
summary { cursor: pointer; color: var(--el-color-primary); }
</style>
