<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { copyText } from '../utils/clipboard'

const props = defineProps<{ workspaceId: string }>()
const { t } = useI18n()
const apiUrl = new URL('/api/v1', location.origin).href
const open = ref(false)
const issuing = ref(false)
const error = ref('')
// Keep the secret out of rendered markup and reactive state.
let token = ''
const issued = ref(false)

function clear() {
  open.value = issued.value = false
  token = error.value = ''
}
onBeforeUnmount(clear)

async function issue() {
  if (!open.value || issuing.value || issued.value) return
  issuing.value = true
  error.value = ''
  try {
    const { data } = await api.post('/v1/workspaces/' + props.workspaceId + '/agent/token')
    if (!open.value) return
    if (data?.workspace !== props.workspaceId || typeof data.token !== 'string' || !data.token) {
      error.value = t('workspaces.tokenUncertain')
      return
    }
    token = data.token
    issued.value = true
  } catch (err: any) {
    error.value = err?.response?.status < 500
      ? apiErrorText(err, t('workspaces.tokenFailed')) : t('workspaces.tokenUncertain')
  } finally {
    issuing.value = false
  }
}

async function copy() {
  if (token) await copyText(token, t('apiKeys.copied'), t('workspaces.tokenCopyFailed'))
}
</script>

<template>
  <el-button size="small" class="workspace-token" @click="open = true">
    {{ t('workspaces.agentToken') }}
  </el-button>
  <el-dialog v-model="open" :title="t('workspaces.agentToken') + ' · #' + workspaceId"
    width="min(520px, 94vw)" :close-on-click-modal="false" :close-on-press-escape="!issuing"
    :show-close="!issuing" destroy-on-close append-to-body @close="clear">
    <el-alert :title="t(issued ? 'workspaces.tokenOnce' : 'workspaces.tokenRotate')"
      type="warning" :closable="false" show-icon />
    <p><code>AUTOTUNE_API={{ apiUrl }}</code></p>
    <p><code>AUTOTUNE_WORKSPACE={{ workspaceId }}</code></p>
    <p v-if="issued"><code>AUTOTUNE_TOKEN=••••••••</code></p>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <template #footer>
      <el-button :disabled="issuing" @click="clear">{{ t(issued ? 'common.close' : 'common.cancel') }}</el-button>
      <el-button v-if="issued" type="primary" @click="copy">{{ t('workspaces.copyToken') }}</el-button>
      <el-button v-else type="primary" :loading="issuing" @click="issue">{{ t('workspaces.issueToken') }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
code { overflow-wrap: anywhere; }
</style>
