<script setup lang="ts">
/** The TuningAgent tab: it hands the browser over to the agent console this
 *  install points at (AUTOTUNE_HUB_TUNING_AGENT_URL, served by
 *  GET /api/v1/hub/tuning-agent).
 *
 *  The console is a site of its own, on its own address, so this page only
 *  learns where it is and goes there. The address is the install's, not the
 *  app's: a build cannot know it, and two installs on one host (staging and a
 *  demo, say) point at two different consoles. When nothing is configured the
 *  page says so and names the setting, rather than leaving a tab that does
 *  nothing.
 */
import { onMounted, ref } from 'vue'

import { api, apiErrorText, useI18n } from '@/plugins/api'

const { t } = useI18n()

const url = ref('')
const problem = ref('')
const loading = ref(true)

/** The console on this very page would send the browser back here for ever. */
function elsewhere(target: string): boolean {
  try {
    const resolved = new URL(target, window.location.href)
    return resolved.origin !== window.location.origin ||
      resolved.pathname !== window.location.pathname
  } catch {
    return false
  }
}

onMounted(async () => {
  try {
    const { data } = await api.get('/v1/hub/tuning-agent')
    url.value = String(data?.url ?? '')
    if (url.value && elsewhere(url.value)) window.location.replace(url.value)
  } catch (error) {
    problem.value = apiErrorText(error, t('tuningAgent.failed'))
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <el-card class="tuning-agent">
    <h2>{{ t('tuningAgent.title') }}</h2>
    <p v-if="loading" class="muted">{{ t('tuningAgent.looking') }}</p>
    <template v-else-if="problem">
      <el-alert type="error" :closable="false" :title="problem" />
    </template>
    <template v-else-if="url">
      <p class="muted">{{ t('tuningAgent.opening') }}</p>
      <!-- The redirect may not have happened (a browser that blocks it, a
           back-navigation to this page): the link always works. -->
      <p><a :href="url" rel="noopener">{{ url }}</a></p>
    </template>
    <template v-else>
      <el-alert type="info" :closable="false" :title="t('tuningAgent.none')" />
      <p class="muted tiny">{{ t('tuningAgent.howTo') }}</p>
    </template>
  </el-card>
</template>

<style scoped>
.tuning-agent {
  max-width: 720px;
}

.tuning-agent h2 {
  margin: 0 0 12px;
}

.tuning-agent p {
  margin: 8px 0 0;
}
</style>
