<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { version } from '../../package.json'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { buildsDiffer, commitId, type ApiBuildInfo } from '../utils/buildInfo'
import { copyText } from '../utils/clipboard'

const { t } = useI18n()
const repository = 'https://github.com/modelsphere/llm-autotune'
const origin = window.location.origin
const web = { version, git_sha: commitId(import.meta.env.VITE_GIT_SHA) }
const backend = ref<ApiBuildInfo | null>(null)
const loading = ref(true)

async function load() {
  loading.value = true
  try {
    const { data } = await api.get<ApiBuildInfo>('/settings/about', { timeout: 10000 })
    // Older reverse proxies may return the SPA's HTML for an unknown route.
    backend.value = typeof data?.version === 'string' && data.version
      ? { ...data, git_sha: commitId(data.git_sha), dist_sha: commitId(data.dist_sha) }
      : null
  } catch {
    backend.value = null
  } finally {
    loading.value = false
  }
}
onMounted(load)

const builds = computed(() => [
  { name: t('about.frontend'), build: web },
  { name: t('about.backend'), build: backend.value },
])

function copyDetails() {
  const lines = [`LLM AutoTune · ${origin}`]
  for (const { name, build } of builds.value) {
    lines.push(build ? `${name}  ${build.version}  ${build.git_sha ?? t('about.missing')}`
      : `${name}  ${t('about.unavailable')}`)
  }
  if (backend.value?.image_tag) lines.push(`${t('about.image')}  ${backend.value.image_tag}`)
  if (backend.value?.dist_sha) lines.push(`${t('about.distribution')}  ${backend.value.dist_sha}`)
  lines.push(repository)
  copyText(lines.join('\n'), t('about.copied'), t('about.copyFailed'))
}
</script>

<template>
  <div class="page about">
    <header>
      <div>
        <h1 class="page-title">{{ t('about.title') }}</h1>
        <span class="muted">{{ origin }}</span>
      </div>
      <el-button :disabled="loading" @click="copyDetails">{{ t('about.copy') }}</el-button>
    </header>
    <el-alert v-if="backend && buildsDiffer(web, backend)" type="warning" show-icon
      :closable="false" :title="t('about.mismatch')" />
    <div class="panel">
      <section v-for="{ name, build } in builds" :key="name">
        <h2>{{ name }}</h2>
        <dl v-if="build">
          <dt>{{ t('about.version') }}</dt>
          <dd class="version">{{ build.version }}</dd>
          <dt>{{ t('about.commit') }}</dt>
          <dd>
            <a v-if="build.git_sha" :href="`${repository}/commit/${build.git_sha}`" class="mono"
              target="_blank" rel="noopener noreferrer">{{ build.git_sha }}</a>
            <span v-else class="muted">{{ t('about.missing') }}</span>
          </dd>
          <template v-if="'image_tag' in build">
            <dt>{{ t('about.image') }}</dt>
            <dd>
              <span v-if="build.image_tag" class="mono">{{ build.image_tag }}</span>
              <span v-else class="muted">{{ t('about.missing') }}</span>
            </dd>
            <template v-if="build.dist_sha">
              <dt>{{ t('about.distribution') }}</dt>
              <dd class="mono">{{ build.dist_sha }}</dd>
            </template>
          </template>
        </dl>
        <span v-else-if="loading" class="muted" role="status">{{ t('common.loading') }}</span>
        <div v-else role="alert">
          {{ t('about.unavailable') }}
          <el-button link type="primary" @click="load">{{ t('common.retry') }}</el-button>
        </div>
      </section>
    </div>
    <footer>
      <a :href="repository" target="_blank" rel="noopener noreferrer">GitHub ↗</a>
      <a href="/api/docs" target="_blank" rel="noopener noreferrer">{{ t('about.docs') }} ↗</a>
    </footer>
  </div>
</template>

<style scoped>
.about { max-width: 760px; overflow-wrap: anywhere; }
header, footer { display: flex; flex-wrap: wrap; align-items: center; gap: 16px; }
header { justify-content: space-between; margin-bottom: 20px; }
.page-title { margin-bottom: 6px; }
.panel {
  margin: 16px 0;
  border: 1px solid var(--autotune-border);
  border-radius: 8px;
  background: var(--autotune-surface);
}
section { padding: 22px 24px; }
section + section { border-top: 1px solid var(--autotune-border); }
h2 { margin: 0 0 16px; font-size: 16px; }
dl { display: grid; grid-template-columns: 205px 1fr; gap: 12px; margin: 0; line-height: 1.5; }
dt { color: var(--autotune-muted); }
dd { margin: 0; min-width: 0; }
.version { font-weight: 600; }
.mono { font-size: 13px; }
a { color: var(--el-color-primary); text-underline-offset: 3px; }
@media (max-width: 660px) {
  section { padding: 18px; }
  .mono { font-size: 12px; }
  dl { grid-template-columns: 1fr; gap: 4px; }
  dt:not(:first-child) { margin-top: 8px; }
}
</style>
