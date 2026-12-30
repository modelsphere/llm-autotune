<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import WorkspaceResults from '../components/WorkspaceResults.vue'
import WorkspaceJobs from '../components/WorkspaceJobs.vue'
import WorkspaceConfigDrawer from '../components/WorkspaceConfigDrawer.vue'
import WorkspaceExternalToken from '../components/WorkspaceExternalToken.vue'
import { useAuthStore } from '../stores/auth'
import { api } from '../api/client'
import WorkspaceRevision from '../components/WorkspaceRevision.vue'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import {
  briefRevision, planIssue, planLimit, supportsBrief, updatePlan,
  type PlanEdit, type WorkspaceBrief,
} from '../utils/workspaceBrief'
import { usePoll } from '../utils/poll'
import { absoluteTime, exactTime } from '../utils/time'
import {
  canIssueWorkspaceToken, hostedAgentNotice, messageDraft, messageKinds, messageThread, messageTooLong,
  validWorkspaceId, workspaceEvents, workspacePlacement, workspaceUsage, workspaceWaitReason,
  type WorkspaceEvent, type WorkspaceJob,
} from '../utils/workspace'

interface ArtifactMeta {
  name: string
  content_type: string
  size: number
  sha256: string
  updated_at: string | null
}

interface MessageItem {
  id: string
  at?: string
  from?: string
  kind?: string
  text?: string
  body?: Record<string, unknown>
  notice?: { type: string; status?: string }
  status?: string
  blocking?: boolean
  default?: string
  in_reply_to?: string
}

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const { t } = useI18n()

// App keys router-view by path, so late actions stay bound to this workspace.
const workspaceId = String(route.params.id ?? '')
const tab = ref<'results' | 'jobs' | 'artifacts' | 'messages' | 'logs' | 'events'>('results')

const loading = ref(false)
const acting = ref(false)
const confirmError = ref('')
const checkingStart = ref(false)
const workspace = ref<Record<string, any> | null>(null)
const error = ref('')
const usage = computed(() => workspaceUsage(workspace.value))
const placement = computed(() => workspacePlacement(workspace.value?.allocation))
const jobs = shallowRef<WorkspaceJob[]>([])
const jobFocus = ref('')
const configId = ref('')
const startId = computed(() => {
  const start = workspace.value?.search?.start
  const id = String(start?.config ?? start ?? '')
  return validWorkspaceId(id) ? id : ''
})

function showJob(id: string) {
  jobFocus.value = id
  tab.value = 'jobs'
}

async function loadJobs(signal: AbortSignal) {
  const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}/jobs`, { signal })
  if (!signal.aborted) jobs.value = data.items
}

// Artifacts
const artifacts = ref<ArtifactMeta[]>([])
const selectedName = ref('')
const artifactText = ref('')
const artifactBody = ref<Blob | null>(null)
let artifactRequest = 0
const artifactLoading = ref(false)
const lastSha = ref('')

// Messages
const messages = ref<MessageItem[]>([])
const messageCount = ref(100)
const visibleMessages = computed(() => messageThread(messages.value).slice(0, messageCount.value))
const managed = computed(() => !!(workspace.value?.isolated && workspace.value?.hands_off))
const canSend = computed(() => workspace.value && !workspace.value.hands_off &&
  !['stopping', 'stopped'].includes(workspace.value.status))
const msgKinds = computed(() => messageKinds(workspace.value?.agent?.capabilities))
const msgKind = ref('')
const replyTo = ref('')
const msgText = ref('')
const sending = ref(false)
const sendError = ref('')
const rejectedReply = ref('')
const replyClosed = computed(() => !!replyTo.value && (rejectedReply.value === replyTo.value ||
  !messages.value.some(m => m.id === replyTo.value && m.kind === 'ask' && m.status === 'open')))
const tooLong = computed(() => messageTooLong(msgText.value))
const draft = computed(() => replyClosed.value || tooLong.value ? undefined
  : messageDraft(msgKind.value, msgText.value, replyTo.value, messages.value))
let pendingMessage: { signature: string; key: string } | undefined
watch([msgText, replyTo, msgKind], () => { sendError.value = '' })
watch(msgKinds, kinds => {
  if (!kinds.includes(msgKind.value)) msgKind.value = msgText.value.trim() ? '' : kinds[0] || ''
})

function closeReply() {
  if (sending.value) return
  replyTo.value = ''
  if (msgText.value.trim()) msgKind.value = ''
}

// Logs & Events
const logsText = ref('')
const logsError = ref('')
const events = shallowRef<WorkspaceEvent[]>([])
const eventCount = ref(200)
const reviewsOnly = ref(false)
const filteredEvents = computed(() => reviewsOnly.value
  ? events.value.filter(e => e.kind === 'agent.review') : events.value)
const visibleEvents = computed(() => filteredEvents.value.slice(0, eventCount.value))

function showReviews() {
  reviewsOnly.value = true
  tab.value = 'events'
}

const autoRefresh = ref(true)
let currentRead: AbortController | undefined

const selectedMeta = computed(() => artifacts.value.find((a) => a.name === selectedName.value) ?? null)
const isHtml = computed(() => (selectedMeta.value?.content_type ?? '').toLowerCase().startsWith('text/html'))
const isHosted = computed(() => workspace.value?.agent?.hosting === 'hosted')
const isActive = computed(() => ['draft', 'ready', 'waiting', 'running', 'stopping'].includes(workspace.value?.status ?? ''))

function encodeArtifactPath(name: string): string {
  return name.split('/').map(encodeURIComponent).join('/')
}

async function loadArtifacts(signal: AbortSignal) {
  const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}/artifacts`, { signal })
  const list: ArtifactMeta[] = Array.isArray(data?.items) ? data.items : []
  artifacts.value = list
  const meta = selectedMeta.value
  if (!meta) {
    // The selection watcher loads the initial body.
    const preferred = list.find((a) => a.name === 'transcript.html') ?? list[0]
    selectedName.value = preferred?.name ?? ''
  } else if (meta.sha256 !== lastSha.value) {
    await loadArtifactBody(meta.name, meta.sha256)
  }
}

async function loadArtifactBody(name: string, sha = '') {
  const request = ++artifactRequest
  artifactLoading.value = true
  try {
    const { data } = await api.get<Blob>(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}/artifacts/${encodeArtifactPath(name)}`,
      { responseType: 'blob' },
    )
    const text = /^(text\/|application\/json|image\/svg)/i.test(data.type) ? await data.text() : ''
    if (request !== artifactRequest || selectedName.value !== name) return
    artifactBody.value = data
    artifactText.value = text
    lastSha.value = sha
  } finally {
    if (request === artifactRequest) artifactLoading.value = false
  }
}

async function loadMessages(signal: AbortSignal) {
  const all: MessageItem[] = []
  let after: string | undefined
  do {
    const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}/messages`,
      { params: { after, limit: 500 }, signal })
    all.push(...data.items)
    after = data.next_cursor
  } while (after)
  if (!signal.aborted) messages.value = all
}

async function sendMessage() {
  const body = draft.value
  if (!body || !canSend.value || sending.value || (replyTo.value && (loading.value || error.value))) return
  const signature = JSON.stringify(body)
  if (pendingMessage?.signature !== signature) {
    pendingMessage = { signature, key: crypto.getRandomValues(new Uint32Array(4)).join('-') }
  }
  sending.value = true
  sendError.value = ''
  try {
    await api.post(`/v1/workspaces/${encodeURIComponent(workspaceId)}/messages`, body, {
      headers: { 'Idempotency-Key': pendingMessage.key },
    })
    pendingMessage = undefined
    msgText.value = ''
    replyTo.value = ''
    ElMessage.success(t('workspaces.messageSaved'))
    await refreshCurrentTab()
  } catch (err: any) {
    if (body.kind === 'answer' && err?.response?.status === 409 &&
      err.response.data?.error?.problems?.some((p: { path: string }) => p.path === '/in_reply_to')) {
      // Another window may have replied after our last read. Keep the draft
      // bound to that question even if refreshing the thread also fails.
      rejectedReply.value = replyTo.value
      await refreshCurrentTab()
    } else {
      sendError.value = apiErrorText(err, t('workspaces.messageUnconfirmed'))
    }
  } finally {
    sending.value = false
  }
}

function onMessageEnter(event: KeyboardEvent) {
  // Enter also accepts a candidate in a Chinese input method.
  if (event.isComposing || event.keyCode === 229 || event.repeat) return
  event.preventDefault()
  void sendMessage()
}

async function loadLogs(signal: AbortSignal) {
  logsError.value = ''
  if (!isHosted.value) {
    logsText.value = ''
    logsError.value = t('workspaces.externalNoLogs')
    return
  }
  try {
    const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}/agent/logs`, {
      params: { tail: 500 },
      responseType: 'text',
      signal,
    })
    logsText.value = typeof data === 'string' ? data : ''
  } catch (err: any) {
    if (!signal.aborted) logsError.value = apiErrorText(err, err?.message || t('common.loadFailed'))
  }
}

async function loadEvents(signal: AbortSignal) {
  const batch = await workspaceEvents(async after => {
    const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}/events`, {
      params: { after, limit: 1000 }, signal,
    })
    return data
  }, events.value[0]?.id)
  if (batch.length && !signal.aborted) events.value = batch.concat(events.value)
}

const offersPlan = computed(() => supportsBrief(workspace.value))
const planPath = `/v1/workspaces/${encodeURIComponent(workspaceId)}/brief`
const brief = shallowRef<WorkspaceBrief | null>(null)
const planEdit = ref<PlanEdit>()
const planError = ref('')
const planLimitKey = computed(() => planLimit(brief.value))
const planIssueKey = computed(() => planIssue(brief.value, planEdit.value))
const planRequested = computed(() => offersPlan.value &&
  ['drafting', 'waiting_for_user'].includes(workspace.value?.brief?.status))
const drafting = computed(() => planRequested.value &&
  (brief.value?.status ?? workspace.value?.brief?.status) === 'drafting')
const hostingNotice = computed(() => hostedAgentNotice(workspace.value))
const planNotice = computed(() => {
  if (planError.value) return
  // Never suggest starting while questions, budget or hosting need attention.
  if (planIssueKey.value) return { key: planIssueKey.value, type: 'warning' } as const
  if (planLimitKey.value) return {
    key: planLimitKey.value, type: 'warning',
    detail: hostingNotice.value?.key ?? 'planSkip',
  } as const
  if (drafting.value) return hostingNotice.value
})
const cannotConfirm = computed(() => checkingStart.value || (offersPlan.value &&
  (!!planIssueKey.value || (planRequested.value && (!brief.value || !!planError.value)))))

async function loadPlan(signal: AbortSignal) {
  if (!planRequested.value) {
    brief.value = null
    planError.value = ''
    return
  }
  try {
    const { data } = await api.get<WorkspaceBrief>(planPath, { signal })
    if (signal.aborted) return
    brief.value = data
    planError.value = ''
  } catch (err) {
    // A failed plan read must not block opening Messages to answer a question.
    if (!signal.aborted) planError.value = apiErrorText(err, t('common.loadFailed'))
  }
}

async function startPlan() {
  if (!offersPlan.value || planRequested.value || acting.value || loading.value) return
  acting.value = true
  planError.value = ''
  try {
    const { data } = await api.post<WorkspaceBrief>(planPath)
    brief.value = data
    workspace.value = { ...workspace.value, brief: { status: data.status } }
  } catch (err) {
    // The start is idempotent. Reconcile a lost reply before offering a retry.
    const reason = apiErrorText(err, t('workspaces.planRequestFailed'))
    await refreshCurrentTab()
    if (!planRequested.value && offersPlan.value) planError.value = reason
  } finally {
    acting.value = false
  }
}

async function lifecycleAction(action: 'confirm' | 'pause' | 'resume' | 'stop') {
  if (acting.value || (action === 'confirm' && cannotConfirm.value)) return
  const reviewed = brief.value && briefRevision(brief.value)
  const confirmPrompt = planLimitKey.value ? 'confirmWithoutPlan'
    : brief.value?.status === 'drafting' ? 'confirmWhileDrafting'
    : brief.value?.status === 'waiting_for_user' ? 'confirmWithPlan' : 'confirmPrompt'
  if (action === 'confirm' || action === 'pause' || action === 'stop') {
    const promptKey =
      action === 'confirm'
        ? t('workspaces.' + confirmPrompt)
        : action === 'stop'
          ? t('workspaces.stopPrompt')
          : t('workspaces.pausePrompt')
    const titleKey =
      action === 'confirm'
        ? t('workspaces.confirm')
        : action === 'stop'
          ? t('workspaces.stop')
          : t('workspaces.pause')
    try {
      await ElMessageBox.confirm(promptKey, titleKey, {
        type: 'warning', confirmButtonText: titleKey, cancelButtonText: t('common.cancel'),
      })
    } catch {
      return
    }
  }
  acting.value = true
  if (action === 'confirm') confirmError.value = ''
  try {
    if (action === 'confirm' && offersPlan.value) {
      // The agent may have submitted its plan while the confirmation dialog was open.
      await refreshCurrentTab()
      if (error.value || cannotConfirm.value || workspace.value?.status !== 'ready') return
      if (reviewed !== (brief.value && briefRevision(brief.value))) {
        confirmError.value = t('workspaces.planRefresh')
        return
      }
    }
    const body = action === 'confirm' && planEdit.value ? { plan: planEdit.value.plan } : undefined
    await api.post(`/v1/workspaces/${encodeURIComponent(workspaceId)}/${action}`, body)
    ElMessage.success(t(action === 'stop' ? 'workspaces.stopRequested' : 'workspaces.actionDone'))
    await refreshCurrentTab()
  } catch (err: any) {
    const status = err?.response?.status
    const uncertain = !status || status === 408 || status >= 500
    if (action !== 'confirm') {
      // The allocation may already have changed despite a lost response.
      if (uncertain || status === 409) await refreshCurrentTab()
      ElMessage.error(uncertain ? t('workspaces.actionUnconfirmed')
        : apiErrorText(err, err?.message || t('common.loadFailed')))
      return
    }
    const problems = err?.response?.data?.error?.problems
    confirmError.value = apiErrorText(err,
      t(uncertain ? 'workspaces.startUnconfirmed' : 'workspaces.startRefused'))
    if (Array.isArray(problems) && problems.some(p => p?.path?.startsWith('/messages/'))) {
      tab.value = 'messages'
    } else if (uncertain || status === 409) {
      // A lost response can follow a successful allocation request. Read
      // the workspace before offering the same action a second time.
      checkingStart.value = true
      await refreshCurrentTab()
    }
  } finally {
    acting.value = false
  }
}

async function refreshCurrentTab() {
  currentRead?.abort()
  currentRead = new AbortController()
  const { signal } = currentRead
  loading.value = true
  try {
    const { data } = await api.get(`/v1/workspaces/${encodeURIComponent(workspaceId)}`, { signal })
    if (signal.aborted) return
    workspace.value = data
    checkingStart.value = false
    if (data.status !== 'ready') confirmError.value = ''
    error.value = ''
    if (planRequested.value || brief.value || planError.value) await loadPlan(signal)
    if (signal.aborted) return
    if (tab.value === 'artifacts') await loadArtifacts(signal)
    else if (tab.value === 'jobs') await loadJobs(signal)
    else if (tab.value === 'messages') await loadMessages(signal)
    else if (tab.value === 'logs') await loadLogs(signal)
    else if (tab.value === 'events') await loadEvents(signal)
  } catch (err) {
    if (!signal.aborted) error.value = apiErrorText(err, t('common.loadFailed'))
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

function downloadArtifact() {
  if (!selectedMeta.value || !artifactBody.value) return
  const url = URL.createObjectURL(artifactBody.value)
  const a = document.createElement('a')
  a.href = url
  a.download = selectedMeta.value.name.split('/').pop() || 'artifact'
  a.click()
  URL.revokeObjectURL(url)
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${(n / (1024 * 1024)).toFixed(2)} MB`
}

watch(selectedName, async (name) => {
  ++artifactRequest
  artifactBody.value = null
  artifactText.value = ''
  lastSha.value = ''
  artifactLoading.value = false
  if (!name) return
  const meta = artifacts.value.find((a) => a.name === name)
  try {
    await loadArtifactBody(name, meta?.sha256 ?? '')
  } catch (err: any) {
    if (name === selectedName.value) ElMessage.error(err.message)
  }
})

watch(tab, value => {
  if (value !== 'events') reviewsOnly.value = false
  if (value !== 'jobs') {
    jobFocus.value = ''
    jobs.value = []
  }
  refreshCurrentTab()
})

const poll = usePoll(() => {
  if (autoRefresh.value && (isActive.value || error.value) && !loading.value && !acting.value && !sending.value) {
    return refreshCurrentTab()
  }
}, 15_000)

onMounted(() => {
  void refreshCurrentTab()
  poll.start()
})
onBeforeUnmount(() => currentRead?.abort())
</script>

<template>
  <div class="page">
    <div class="topbar">
      <div class="left">
        <el-button link @click="router.push('/workspaces')">← {{ t('workspaces.title') }}</el-button>
        <h2 class="title">
          #{{ workspaceId }} {{ workspace?.name || '' }}
        </h2>
        <el-tag v-if="workspace?.status" size="small">
          {{ [workspace.status, workspace.outcome].filter(Boolean).join(' · ') }}
        </el-tag>
        <span v-if="workspace?.target?.objective" class="muted">
          {{ workspace.target.track || 'Target #' + workspace.target.id }}
          · {{ workspace.target.objective.name || workspace.target.objective.metric }}
          {{ workspace.target.objective.unit }}
          <code v-if="workspace.target.objective.ref">{{ workspace.target.objective.metric }}</code>
          <template v-if="startId"> ·
            <span v-if="managed">Config #{{ startId }}</span>
            <el-button v-else type="primary" link @click="configId = startId">Config #{{ startId }}</el-button>
          </template>
        </span>
        <WorkspaceRevision v-if="workspace?.target" :target="workspace.target" />
        <el-tag v-if="workspace?.agent?.kind" size="small" type="info">
          {{ [workspace.agent.kind, workspace.agent.version].filter(Boolean).join('@') }} · {{ workspace.agent.hosting }}
        </el-tag>
        <WorkspaceExternalToken v-if="workspace && canIssueWorkspaceToken(workspace, auth.user?.username)"
          :workspace-id="workspaceId" />
        <el-tag v-if="workspace?.isolated" size="small" type="warning">
          {{ t('workspaces.isolated') }}
        </el-tag>
        <el-tag v-if="workspace?.hands_off" size="small" type="danger" effect="plain">
          {{ t('workspaces.handsOff') }}
        </el-tag>
        <el-tag v-if="workspace?.grant?.used?.gpu_hours" size="small" effect="plain">
          {{ Number(workspace.grant.used.gpu_hours).toFixed(2) }} GPU-h
        </el-tag>
      </div>
      <div class="right">
        <el-button
          v-if="!managed && workspace?.status === 'ready'"
          type="primary"
          size="small"
          :loading="acting"
          :disabled="cannotConfirm"
          @click="lifecycleAction('confirm')"
        >
          {{ t('workspaces.confirm') }}
        </el-button>
        <el-button
          v-if="!managed && workspace?.status === 'running'"
          size="small"
          :loading="acting"
          @click="lifecycleAction('pause')"
        >
          {{ t('workspaces.pause') }}
        </el-button>
        <el-button
          v-if="!managed && workspace?.status === 'paused'"
          type="primary"
          size="small"
          :loading="acting"
          @click="lifecycleAction('resume')"
        >
          {{ t('workspaces.resume') }}
        </el-button>
        <el-button
          v-if="!managed && ['ready', 'waiting', 'running', 'paused', 'draft'].includes(workspace?.status ?? '')"
          type="danger"
          plain
          size="small"
          :loading="acting"
          @click="lifecycleAction('stop')"
        >
          {{ t('workspaces.stop') }}
        </el-button>
        <el-checkbox v-model="autoRefresh" :label="t('workspaces.autoRefresh')" />
        <el-button :loading="loading" @click="refreshCurrentTab">{{ t('workspaces.refresh') }}</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="mb" />
    <el-alert v-if="confirmError" :title="confirmError" type="error" show-icon class="mb"
      :closable="!checkingStart" @close="confirmError = ''" />
    <el-alert
      v-if="hostingNotice && !drafting"
      :title="t('workspaces.' + hostingNotice.key)"
      :type="hostingNotice.type"
      :closable="false"
      show-icon
      class="mb"
    />
    <el-alert
      v-else-if="workspace?.agent?.stalled && isActive"
      :title="workspace.agent.last_heartbeat
        ? t('workspaces.agentHeartbeatLost', { time: exactTime(workspace.agent.last_heartbeat) })
        : t('workspaces.agentStalled')"
      type="warning"
      show-icon
      class="mb"
    />

    <el-alert
      v-if="usage.notice"
      :title="t('workspaces.' + usage.notice)"
      :type="usage.notice === 'missingUsage' ? 'error' : 'warning'"
      :closable="false"
      show-icon
      class="mb"
    />
    <section v-if="offersPlan" class="brief mb" :aria-label="t('workspaces.planTitle')">
      <div class="brief-heading">
        <strong>{{ t('workspaces.planTitle') }}</strong>
        <template v-if="!planRequested">
          <span class="muted">{{ t('workspaces.planOptional') }}</span>
          <el-button size="small" :disabled="acting || loading || checkingStart" @click="startPlan">
            {{ t('workspaces.requestPlan') }}
          </el-button>
        </template>
        <span v-else-if="drafting && !planNotice && !planError"
          class="muted" role="status">
          {{ t('workspaces.planDrafting') }}
        </span>
      </div>
      <el-alert v-if="planNotice" :type="planNotice.type" :title="t('workspaces.' + planNotice.key)"
        :description="'detail' in planNotice ? t('workspaces.' + planNotice.detail) : undefined"
        show-icon :closable="false" />
      <div v-if="drafting && !planError && brief?.inference?.tokens_used != null && brief.inference.token_limit != null"
        class="muted">
        {{ t('workspaces.planUsage', { used: brief.inference.tokens_used, limit: brief.inference.token_limit }) }}
        <span v-if="brief.inference.status === 'available' && brief.inference.expires_at"
          :title="exactTime(brief.inference.expires_at)">
          {{ t('workspaces.planUntil', { time: absoluteTime(brief.inference.expires_at) }) }}
        </span>
      </div>
      <el-alert v-if="planError" type="error" :title="planError" show-icon :closable="false">
        <el-button link :disabled="loading || acting" @click="refreshCurrentTab">
          {{ t('workspaces.refresh') }}
        </el-button>
      </el-alert>
      <template v-if="brief?.status === 'waiting_for_user'">
        <span>{{ t('workspaces.planReview') }}</span>
        <el-input type="textarea" :autosize="{ minRows: 3, maxRows: 10 }"
          :aria-label="t('workspaces.planTitle')" :disabled="acting || checkingStart"
          :model-value="planEdit?.plan ?? brief.plan" :readonly="planIssueKey === 'planChanged'"
          @update:model-value="(value: string) => { if (brief) planEdit = updatePlan(brief, value) }" />
        <div>{{ t('workspaces.planDatasets') }} · {{ brief.search_datasets.join(', ') }}</div>
        <details v-if="Object.keys(brief.levers).length">
          <summary>{{ t('workspaces.planLevers') }}</summary>
          <pre>{{ JSON.stringify(brief.levers, null, 2) }}</pre>
        </details>
      </template>
      <div v-if="planEdit || brief?.questions.length" class="brief-heading">
        <el-button v-if="brief?.questions.length" link type="primary" @click="tab = 'messages'">
          {{ t('workspaces.planOpenMessages', { count: brief.questions.length }) }}
        </el-button>
        <el-button v-if="planEdit" link :disabled="acting" @click="planEdit = undefined">
          {{ t('workspaces.resetPlan') }}
        </el-button>
      </div>
    </section>
    <div v-if="workspace" class="run-info">
      <span v-if="workspace.status === 'running' && workspace.agent?.doing && !workspace.agent.stalled && !hostingNotice">
        {{ workspace.agent.doing }}
      </span>
      <span v-if="workspace.grant?.nodes_count">
        {{ t('workspaces.sectionGrant') }} ·
        <template v-if="workspace.grant.cards_per_node === 0">CPU</template>
        <template v-else>{{ workspace.grant.nodes_count }} × {{ workspace.grant.cards_per_node }} GPU</template>
        · {{ workspace.grant.hours }} h
      </span>
      <span v-if="workspace.grant?.pool">{{ t('workspaces.pool') }} · {{ workspace.grant.pool }}</span>
      <span v-else-if="workspace.grant?.candidate_pool_ids?.length && placement.status !== 'held'">
        {{ t('workspaces.candidatePools') }} · #{{ workspace.grant.candidate_pool_ids.join(', #') }}
      </span>
      <span v-if="workspace.grant?.nodes?.length">
        {{ t('workspaces.candidates') }} · {{ workspace.grant.nodes.join(', ') }}
      </span>
      <span v-if="!managed && workspace.grant?.max_candidates != null"
        data-testid="workspace-candidate-usage" :title="t('workspaces.maxCandidatesHint')">
        {{ t('workspaces.candidateUsage') }} · {{ workspace.grant.used?.candidates ?? '—' }} / {{ workspace.grant.max_candidates }}
        <template v-if="workspace.grant.max_candidates === 0"> · {{ t('workspaces.startOnly') }}</template>
      </span>
      <el-tag v-if="usage.tokens" effect="plain">{{ t('workspaces.llmTokens') }} · {{ usage.tokens }}</el-tag>
      <el-tag v-if="usage.cost" effect="plain">{{ t('workspaces.llmCost') }} · {{ usage.cost }}</el-tag>
      <details v-if="Object.keys(workspace.agent?.params || {}).length">
        <summary>{{ t('workspaces.agentParams') }}</summary>
        <pre class="inline-pre">{{ JSON.stringify(workspace.agent.params, null, 2) }}</pre>
      </details>
    </div>
    <div v-if="placement.status === 'waiting'" class="allocation waiting">
      <strong>{{ t('workspaces.allocating') }}</strong>
      <span v-if="workspace?.queue?.position">{{ t('workspaces.queue') }} {{ workspace.queue.position }}</span>
      <ul v-if="placement.blockers.length">
        <li v-for="[node, reason] in placement.blockers" :key="node">
          <b>{{ node }}</b> · {{ workspaceWaitReason(reason, t) }}
        </li>
      </ul>
      <span v-else-if="workspace?.queue?.reason">{{ workspaceWaitReason(workspace.queue.reason, t) }}</span>
    </div>
    <div v-else-if="placement.status === 'held'" class="allocation">
      <strong>{{ t('workspaces.allocated') }}</strong>
      <span v-if="placement.pool && !workspace?.grant?.pool">{{ t('workspaces.pool') }} #{{ placement.pool }}</span>
      <span v-for="item in placement.assigned" :key="item.node">
        {{ item.node }} · {{ item.count ? item.count + ' GPU' : 'CPU' }}
      </span>
      <span v-if="workspace?.grant?.deadline" :title="exactTime(workspace.grant.deadline)">
        {{ t('workspaces.deadline') }} · {{ absoluteTime(workspace.grant.deadline) }}
      </span>
    </div>
    <el-tag v-else-if="placement.status === 'released'" type="info">
      {{ t('workspaces.released') }}
    </el-tag>
    <p v-if="!managed && workspace?.status === 'paused'" class="state-note">
      {{ t('workspaces.pausedNote') }}
      <span v-if="isHosted">{{ t('workspaces.pausedHosted') }}</span>
    </p>
    <p v-if="!managed && workspace?.status === 'stopping'" class="state-note" role="status">
      {{ t('workspaces.stoppingNote') }}
    </p>
    <WorkspaceConfigDrawer v-model="configId" />
    <el-tabs v-model="tab">
      <el-tab-pane :label="t('workspaces.results')" name="results">
        <WorkspaceResults v-if="workspace && workspace.target && tab === 'results' && !error"
          :workspace="workspace" :managed="managed" @show-job="showJob" @show-config="configId = $event"
          @show-messages="tab = 'messages'" />
      </el-tab-pane>
      <el-tab-pane :label="t('workspaces.jobs')" name="jobs">
        <WorkspaceJobs v-if="tab === 'jobs'" v-model:focus="jobFocus"
          :jobs="jobs" :loading="loading" :error="error" />
      </el-tab-pane>
      <el-tab-pane :label="t('workspaces.artifacts')" name="artifacts">
        <div v-if="!artifacts.length" class="empty">
          {{ t('workspaces.noArtifacts') }}
        </div>
        <div v-else class="artifact-layout">
          <div class="artifact-toolbar">
            <el-radio-group v-model="selectedName" size="small">
              <el-radio-button v-for="a in artifacts" :key="a.name" :value="a.name">
                {{ a.name }} ({{ formatBytes(a.size) }})
              </el-radio-button>
            </el-radio-group>
            <el-button v-if="selectedMeta" :disabled="!artifactBody || artifactLoading" size="small" @click="downloadArtifact">
              {{ t('workspaces.download') }}
            </el-button>
          </div>

          <div v-loading="artifactLoading" class="artifact-viewer">
            <iframe
              v-if="isHtml"
              :srcdoc="artifactText"
              sandbox="allow-scripts"
              class="artifact-frame"
              :title="selectedName"
            />
            <pre v-else class="artifact-pre">{{ artifactText || selectedMeta?.content_type }}</pre>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane :label="t('workspaces.messages')" name="messages">
        <el-alert
          v-if="workspace?.hands_off"
          type="info"
          :closable="false"
          show-icon
          class="mb"
          :title="t('workspaces.handsOffNotice')"
        />
        <div v-else-if="canSend && (msgKinds.length || replyTo)" class="msg-form">
          <el-tag v-if="replyTo" :closable="!sending && (!!msgKinds.length || !msgText.trim())"
            @close="closeReply">{{ t('workspaces.answer') }} #{{ replyTo }}</el-tag>
          <el-select v-else v-model="msgKind" :disabled="sending" :placeholder="t('workspaces.kind')" style="width: 130px">
            <el-option v-for="kind in msgKinds" :key="kind" :value="kind" :label="kind" />
          </el-select>
          <el-input
            v-model="msgText" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }"
            :disabled="sending" :aria-label="t('workspaces.messagePlaceholder')"
            :placeholder="t('workspaces.messagePlaceholder')"
            @keydown.enter.exact="onMessageEnter"
          />
          <el-button type="primary" :disabled="!draft || (!!replyTo && (loading || !!error))"
            :loading="sending" @click="sendMessage">
            {{ t('workspaces.send') }}
          </el-button>
        </div>

        <p v-else-if="canSend">{{ t('workspaces.noMessages') }}</p>
        <p v-if="canSend && !replyTo && msgKind" class="state-note">
          {{ t('workspaces.messageHelp.' + msgKind) }}
        </p>
        <p v-if="canSend && isHosted && workspace?.status !== 'paused' && workspace?.status !== 'running'
          && !workspace?.agent?.pod?.applied" class="state-note">
          {{ t('workspaces.hostedOffline') }}
        </p>
        <el-alert v-if="canSend && tooLong" :title="t('workspaces.messageTooLong')"
          type="warning" :closable="false" class="mb" />
        <el-alert v-if="canSend && replyClosed" :title="t('workspaces.replyClosed')"
          :description="msgKinds.length ? t('workspaces.sendSeparately') : ''"
          type="warning" :closable="false" class="mb" />
        <el-alert v-else-if="sendError" :title="sendError" type="error" :closable="false" class="mb" />
        <ol class="thread" v-loading="loading && !messages.length">
          <li v-for="row in visibleMessages" :key="row.id">
            <div class="thread-heading">
              <span>#{{ row.id }} · {{ row.from }}</span>
              <strong>{{ row.kind }}<template v-if="row.in_reply_to"> ↪ #{{ row.in_reply_to }}</template></strong>
              <span v-if="row.status === 'answered'">{{ t('workspaces.answered') }}</span>
              <span v-if="row.status === 'open' && row.kind === 'query'">{{ t('workspaces.unanswered') }}</span>
              <el-button v-if="row.kind === 'review'" link type="primary" @click="showReviews">
                {{ t('workspaces.viewReviews') }}
              </el-button>
              <el-button v-if="canSend && row.kind === 'ask' && row.status === 'open'"
                link type="primary" :disabled="sending" @click="replyTo = row.id">
                {{ t(row.blocking ? 'workspaces.answerRequired' : 'workspaces.answer') }}
              </el-button>
              <span :title="exactTime(row.at)" class="thread-time">{{ absoluteTime(row.at) }}</span>
            </div>
            <details v-if="row.kind === 'notice' && row.notice?.type">
              <summary>{{ row.notice.type }} {{ row.notice.status || '' }}</summary>
              <pre class="inline-pre">{{ row.body }}</pre>
            </details>
            <pre v-else class="inline-pre">{{ row.text || row.body || '' }}</pre>
            <span v-if="row.default" class="muted">{{ t('workspaces.defaultReply') }} · {{ row.default }}</span>
          </li>
        </ol>
        <p v-if="!messages.length && !loading && !error" class="state-note">{{ t('workspaces.emptyThread') }}</p>
        <el-button v-if="messageCount < messages.length" @click="messageCount += 100">
          {{ t('workspaces.olderMessages') }}
        </el-button>
      </el-tab-pane>

      <el-tab-pane :label="t('workspaces.logs')" name="logs">
        <el-alert v-if="logsError" :title="logsError" type="info" show-icon class="mb" />
        <pre v-else class="artifact-pre">{{ logsText || t('workspaces.noLogs') }}</pre>
      </el-tab-pane>

      <el-tab-pane :label="t('workspaces.events')" name="events">
        <el-checkbox v-if="reviewsOnly || msgKinds.includes('review') || events.some(e => e.kind === 'agent.review')"
          v-model="reviewsOnly">{{ t('workspaces.onlyReviews') }}</el-checkbox>
        <ol class="thread" v-loading="loading && !events.length">
          <li v-for="row in visibleEvents" :key="row.id">
            <div class="thread-heading">
              <span>#{{ row.id }} · {{ row.actor }}</span>
              <strong>{{ row.kind }}</strong>
              <el-button v-if="row.subject?.type === 'job'" link type="primary" @click="showJob(row.subject.id)">
                Job #{{ row.subject.id }}
              </el-button>
              <span :title="exactTime(row.at)" class="thread-time">{{ absoluteTime(row.at) }}</span>
            </div>
            <template v-if="row.kind === 'agent.review' && row.data?.text">
              <pre class="inline-pre">{{ row.data.text }}</pre>
              <details>
                <summary>{{ t('workspaces.eventDetails') }}</summary>
                <pre class="inline-pre">{{ JSON.stringify(row.data, null, 2) }}</pre>
              </details>
            </template>
            <pre v-else class="inline-pre">{{ JSON.stringify(row.data ?? {}, null, 2) }}</pre>
          </li>
        </ol>
        <p v-if="!visibleEvents.length && !loading && !error" class="state-note">
          {{ t(reviewsOnly ? 'workspaces.noReviews' : 'workspaces.noEvents') }}
        </p>
        <el-button v-if="eventCount < filteredEvents.length" @click="eventCount += 200">
          {{ t('workspaces.olderEvents') }}
        </el-button>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<style scoped>
.brief {
  display: grid;
  gap: 8px;
  grid-template-columns: minmax(0, 1fr);
  padding: 12px 16px;
  border: 1px solid var(--el-border-color-light);
  border-radius: 6px;
  font-size: 14px;
  overflow-wrap: anywhere;
}
.brief-heading { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.brief-heading .el-button { margin-left: 0; }
.brief pre { white-space: pre-wrap; margin: 4px 0; }
.page {
  padding: 16px 24px;
}
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.run-info { margin: 12px 0; font-size: 14px; }
.allocation {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px 16px;
  padding: 10px 14px;
  background: var(--el-fill-color-light);
  border-radius: 6px;
  overflow-wrap: anywhere;
}
.allocation.waiting { background: var(--el-color-warning-light-9); }
.allocation ul { flex-basis: 100%; margin: 0; padding-left: 18px; line-height: 1.6; }
summary { cursor: pointer; }
.left,
.right,
.run-info {
  display: flex;
  flex-wrap: wrap;
  overflow-wrap: anywhere;
  align-items: center;
  gap: 10px;
}
.title {
  margin: 0;
  font-size: 18px;
}
.mb {
  margin-bottom: 12px;
}
.empty {
  padding: 32px;
  text-align: center;
  color: var(--el-text-color-secondary);
}
.artifact-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.artifact-frame {
  width: 100%;
  height: 75vh;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  background: #fff;
}
.artifact-pre {
  margin: 0;
  padding: 14px;
  max-height: 75vh;
  overflow: auto;
  white-space: pre-wrap;
  word-break: break-word;
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  background: var(--el-fill-color-lighter);
  font-size: 13px;
  line-height: 1.5;
}
.inline-pre {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
}
.state-note {
  color: var(--el-text-color-regular);
  font-size: 14px;
  line-height: 1.5;
  margin: 8px 0 12px;
}
.thread { padding: 0; margin: 0; list-style: none; font-size: 14px; line-height: 1.5; }
.thread li { padding: 12px 0; border-top: 1px solid var(--el-border-color-light); overflow-wrap: anywhere; }
.thread-heading {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 12px;
  margin-bottom: 4px;
  color: var(--el-text-color-regular);
}
.thread-time { margin-left: auto; font-size: 12px; }
.msg-form {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}
@media (max-width: 600px) {
  .page { padding: 8px 0; }
  .msg-form { flex-wrap: wrap; align-items: center; }
  .msg-form .el-textarea { min-width: 100%; order: 1; }
  .msg-form .el-button { margin-left: auto; }
  .right .el-button { margin-left: 0; }
  .brief .el-button { white-space: normal; height: auto; text-align: left; }
}
</style>
