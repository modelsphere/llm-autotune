<script setup lang="ts">
import { apiErrorText } from '../utils/apiError'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, type Cluster, type Machine, type ResourcePool, type MachineLifecycle } from '../api/client'
import InfoHint from '../components/InfoHint.vue'
import CordonCheckbox from '../components/CordonCheckbox.vue'
import { setCordon, toleratesCordon } from '../utils/cordon'
import ClusterEndpointFields from '../components/ClusterEndpointFields.vue'
import ClusterHealth from '../components/ClusterHealth.vue'
import ClusterLocation from '../components/ClusterLocation.vue'
import LiveWorkDialog, { type LiveRun } from '../components/LiveWorkDialog.vue'
import ResourcePoolsTab from '../components/ResourcePoolsTab.vue'
import SmokeTestDialog from '../components/SmokeTestDialog.vue'
import { Lock, Warning } from '@element-plus/icons-vue'
import { readKubeconfig } from '../utils/kubeconfig'
import PageLoading from '../components/PageLoading.vue'
import { useI18n } from '../i18n'
import { useAuthStore } from '../stores/auth'
import { usePoll } from '../utils/poll'
import { nodePayload } from '../utils/nodeForm'
import { absoluteTime, relativeTime } from '../utils/time'

/** Adding, editing and probing clusters is for admins; the API refuses the
 *  rest with a 403, so the buttons are not offered to them at all. */
const { t } = useI18n()
const auth = useAuthStore()
const isAdmin = computed(() => auth.user?.role === 'admin')

/** Machines and the clusters they land in, one tab each; the tab rides in the
 *  URL so a link or a reload keeps it. */
const route = useRoute()
const router = useRouter()
const tab = computed<'nodes' | 'pools' | 'clusters'>({
  get: () => route.query.tab === 'clusters' || route.query.tab === 'pools' ? route.query.tab : 'nodes',
  set(value) {
    void router.replace({ query: { ...route.query, tab: value === 'nodes' ? undefined : value } })
  },
})

/** Reaching `window` from a template needs it bound explicitly under
 *  `<script setup>`; the component instance is not the global object. */
const openDocs = () => window.open('/api/docs', '_blank')
/** Where giving the platform access to a machine is written down. */
const setupDocs = 'https://github.com/modelsphere/llm-autotune/blob/main/docs/after-installing.md#gpus'

const machines = ref<Machine[]>([])
const pools = ref<ResourcePool[]>([])
const clusters = ref<Cluster[]>([])
const steps = ref<string[]>([])
const lifecycle = ref<Record<number, MachineLifecycle>>({})
const showAdd = ref(false)
const addAdvanced = ref<string[]>([])
const busy = ref(false)
const loading = ref(false)
const loaded = ref(false)
const loadError = ref('')
const stale = ref({ nodes: false, pools: false, clusters: false })
const poll = usePoll(() => loading.value ? undefined : load(), 10000)

const emptyForm = () => ({
  name: '',
  host: '',
  ssh_user: 'root',
  ssh_port: 22,
  gpu_count: 8,
  pool_id: null as number | null,
  gpu_type: '',
  driver: '',
  cluster_id: null as number | null,
  node_selector: '',
  data_host: '',
  nccl_ifname: '',
  notes: '',
})
const form = ref(emptyForm())
/** null = the dialog is adding; a number = editing that machine. */
const originalNode = ref<Machine | null>(null)
const editingId = computed(() => originalNode.value?.id ?? null)
let nodeRequest = 0

/** A launch kind as a tag: LLMService is current, the rest are deprecated. */
function launchLook(kind: string): { text: string; type: 'success' | 'warning' } {
  const text = ({
    llmservice: 'LLMService',
    deployment: 'Deployment',
    custom: 'TuningRun',
    ssh_docker: 'SSH + Docker',
  } as Record<string, string>)[kind] ?? kind
  return kind === 'llmservice'
    ? { text, type: 'success' }
    : { text: `${text} ${t('resources.wkDeprecated')}`, type: 'warning' }
}

/** What the machine dialog would launch with, as it is filled in now. null =
 *  the platform-default cluster, whose kind only the API knows. */
const formLaunchKind = computed<string | null>(() => {
  if (form.value.driver !== 'k8s') return 'ssh_docker'
  if (form.value.cluster_id !== null) {
    return clusters.value.find((c) => c.id === form.value.cluster_id)?.workload_kind ?? null
  }
  const editing = machines.value.find((m) => m.id === editingId.value)
  return editing && editing.driver === 'k8s' && editing.cluster_id === null ? editing.launch_kind : null
})

const showClusters = ref(false)
/** An edit refused because of live work: what is still running, to tell busy
 *  from stuck. */
const liveWork = ref<{ open: boolean; message: string; runs: LiveRun[]; sessions: LiveRun[] }>(
  { open: false, message: '', runs: [], sessions: [] })
const editingClusterId = ref<number | null>(null)
const emptyClusterForm = () => ({
  name: '',
  driver: 'k8s',
  api_mode: 'client',
  kubeconfig: '',
  namespace: '',
  workload_kind: 'llmservice',
  chart_repo: '',
  chart_credentials_secret: '',
  endpoint: 'dns',
  image_mirror: '',
  weights_probe_image: '',
  site_values: '',
  scheduler_name: '',
  gpu_request_resource: '',
  pod_labels: '',
  pod_annotations: '',
  node_host: '',
  service_nodeport: 0,
  gpu_resource: 'nvidia.com/gpu',
  gpu_product_label: 'nvidia.com/gpu.product',
  runtime_class: 'nvidia',
  shm_size_mb: 2048,
  node_selector: '',
  policy_node_selector: '',
  tolerations: '',
  image_pull_secrets: '',
  engine_cpu_request: '',
  engine_memory_request: '',
  engine_cpu_limit: '',
  engine_memory_limit: '',
  notes: '',
})
const clusterForm = ref(emptyClusterForm())
const probingCluster = ref<number | null>(null)

/** -- adding a GPU cluster ---------------------------------------------------
 *
 * Upload the kubeconfig deploy/gpu-cluster.sh wrote (it names its namespace),
 * then register its GPUs: one pool per GPU type (a machine spanning every node
 * of that type, runs going wherever the cluster has room), or one machine
 * pinned to each node. Reopen Manage machines on an existing cluster
 * to register nodes added since or see ones that left.
 */
interface GpuNode {
  node: string
  hostname: string
  gpu_count: number
  gpu_type: string
  gpu_product: string
  ready: boolean
  schedulable: boolean
  /** Ready and either not cordoned or cordoned with the cordon tolerated. */
  takes_pods: boolean
  registered_node: { id: number; name: string } | null
  shared_node: { id: number; name: string } | null
}
interface GpuPool {
  product: string
  gpu_type: string
  nodes: string[]
  /** Cards on nodes that take pods: the pool's capacity. */
  gpu_count: number
  gpu_total: number
  nodes_usable: number
  node_gpu_max: number
  pool: { id: number; name: string } | null
  unregistered: number
}
interface NodesView {
  cluster: string
  namespace: string
  nodes_readable: boolean
  nodes: GpuNode[]
  pools: GpuPool[]
  gone: { id: number; name: string; hostname: string }[]
  /** No node access: the namespace's GPU quota, if readable. */
  quota: { gpus: number; used: number } | null
  namespace_pool: { id: number; name: string } | null
}
const showAddCluster = ref(false)
const managing = ref(false)
const scopeId = ref<number | null>(null)
const scopeChoice = ref('')
const scopeBefore = ref('')
const scopeProduct = ref('')
const scopeError = ref('')
const registered = computed(() => machines.value.filter((m) =>
  m.driver === 'k8s' && m.cluster_id === nodesCluster.value?.id))
const scopeMachine = computed(() => registered.value.find((m) => m.id === scopeId.value))
const scopeNodes = computed(() => nodesView.value?.nodes.filter(
  (n) => n.gpu_product === scopeProduct.value) ?? [])
const scopePool = computed(() => nodesView.value?.pools.find(
  (p) => p.product === scopeProduct.value))

function membership(id: number) {
  return nodesView.value?.nodes.find((n) => n.registered_node?.id === id || n.shared_node?.id === id)
}

function beginScope(m: Machine) {
  const node = membership(m.id)
  if (!node?.gpu_product) return
  scopeBefore.value = m.node_selector
  scopeChoice.value = node.shared_node ? '' : node.hostname
  scopeProduct.value = node.gpu_product
  scopeError.value = ''
  scopeId.value = m.id
}

function scopeNodeLabel(n: GpuNode) {
  const reason = taken(n) ? t('resources.alreadyAssigned')
    : !n.ready ? t('resources.notReady') : !n.takes_pods ? t('resources.cordoned') : ''
  return [n.node, t('resources.nCards', { n: n.gpu_count }), reason].filter(Boolean).join(' · ')
}

function taken(n: GpuNode) {
  return !!(n.registered_node && n.registered_node.id !== scopeId.value) || !!(n.shared_node && n.shared_node.id !== scopeId.value)
}

const scopeChanged = computed(() => {
  const m = scopeMachine.value
  if (!m) return false
  const node = membership(m.id)
  return node && (node.shared_node ? '' : node.hostname) !== scopeChoice.value
})

async function applyScope() {
  const m = scopeMachine.value
  if (!m || !scopeChanged.value || busy.value) return
  scopeError.value = ''
  busy.value = true
  try {
    await api.put(`/v1/clusters/${m.cluster_id}/nodes/${m.id}/scope`, {
      current_selector: scopeBefore.value, product: scopeProduct.value,
      hostname: scopeChoice.value || null,
    })
    ElMessage.success(t('resources.scopeSaved', { name: m.name }))
    scopeId.value = null
    await load()
    if (nodesCluster.value) await loadNodes(nodesCluster.value)
  } catch (error: any) {
    scopeError.value = apiErrorText(error, t('resources.err.save'))
  } finally {
    busy.value = false
  }
}
const addStep = ref<'connect' | 'nodes'>('connect')
const clusterAdvanced = ref<string[]>([])
const emptyNewCluster = () => ({
  name: '', kubeconfig: '', namespace: '', workload_kind: 'llmservice', endpoint: 'dns',
  node_host: '', service_nodeport: 0,
  runtime_class: 'nvidia', gpu_resource: 'nvidia.com/gpu',
  gpu_product_label: 'nvidia.com/gpu.product', tolerations: '',
  image_pull_secrets: '', weights_probe_image: '', node_selector: '', policy_node_selector: '',
  chart_repo: '', image_mirror: '',
  scheduler_name: '', gpu_request_resource: '',
  pod_labels: '', pod_annotations: '',
})
const newCluster = ref(emptyNewCluster())
/** A failed Connect: the probe that says why, nothing saved. */
const connectFailure = ref<{ message: string; probe: Record<string, any> } | null>(null)
const nodesCluster = ref<{ id: number; name: string } | null>(null)
const nodesView = ref<NodesView | null>(null)
const nodesError = ref('')
const pickedNodes = ref<string[]>([])
const pickedPools = ref<string[]>([])
/** Pools by default: on a shared cluster, the scheduler is the one who knows
 *  which node has room. One machine per node is for pinning work by hand. */
const registerAs = ref<'pools' | 'nodes'>('pools')
const picked = computed(() =>
  registerAs.value === 'pools' ? pickedPools.value.length : pickedNodes.value.length)
/** Lease the nodes as they are registered: one step instead of a Lease press
 *  per machine. */
const leaseOnRegister = ref(true)
const kubeconfigFile = ref<HTMLInputElement | null>(null)

/** Read from the pasted kubeconfig: the name to suggest until one is typed,
 *  and whether it names a namespace (if not, the field leaves Advanced). */
const kubeFacts = computed(() => readKubeconfig(newCluster.value.kubeconfig))
watch(() => kubeFacts.value.name, (name, before) => {
  if (!newCluster.value.name || newCluster.value.name === (before ?? '')) {
    newCluster.value.name = name
  }
})
const namespaceMissing = computed(() =>
  !!newCluster.value.kubeconfig.trim() && !kubeFacts.value.namespace)

/** Where a cluster is (ClusterLocation), asked of the server from a pasted
 *  kubeconfig's CA a moment after typing stops; with none pasted, what is
 *  stored. An external cluster cannot keep Service names: NodePort is picked. */
function useLocality(
  kubeconfig: () => string, stored: () => boolean | null, form: () => { endpoint: string },
) {
  const same = ref<boolean | null>(null)
  const detecting = ref(false)
  let timer: ReturnType<typeof setTimeout> | undefined
  let asked = 0
  function settle(value: boolean | null) {
    same.value = value
    detecting.value = false
    if (value === false && form().endpoint === 'dns') form().endpoint = 'nodeport'
  }
  function check(text: string) {
    clearTimeout(timer)
    const mine = ++asked
    if (!text.trim()) return settle(stored())
    detecting.value = true
    timer = setTimeout(async () => {
      let value: boolean | null = null
      try {
        value = (await api.post('/v1/clusters/locality', { kubeconfig: text })).data.same_cluster
      } catch { /* unknown */ }
      if (mine === asked) settle(value)
    }, 400)
  }
  watch(kubeconfig, check)
  return { same, detecting, reset: () => check(kubeconfig()) }
}
const addLocality = useLocality(
  () => newCluster.value.kubeconfig, () => null, () => newCluster.value)

function openAddCluster() {
  managing.value = false
  scopeId.value = null
  registerAs.value = 'pools'
  newCluster.value = emptyNewCluster()
  connectFailure.value = null
  clusterAdvanced.value = []
  addLocality.reset()
  addStep.value = 'connect'
  nodesView.value = null
  nodesError.value = ''
  showAddCluster.value = true
}

async function readKubeconfigFile(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0]
  if (file) newCluster.value.kubeconfig = await file.text()
  ;(event.target as HTMLInputElement).value = ''
}

let nodesRequest = 0
async function loadNodes(cluster: { id: number; name: string }) {
  const request = ++nodesRequest
  nodesCluster.value = cluster
  nodesView.value = null
  nodesError.value = ''
  pickedNodes.value = []
  pickedPools.value = []
  try {
    const { data } = await api.get<NodesView>(`/v1/clusters/${cluster.id}/nodes`)
    if (request !== nodesRequest) return
    nodesView.value = data
  } catch (error: any) {
    if (request === nodesRequest) nodesError.value = apiErrorText(error, t('resources.err.nodes'))
  }
}

async function connectCluster() {
  busy.value = true
  connectFailure.value = null
  try {
    // check: probed before it is kept, so an unreachable one is never saved.
    const { data } = await api.post('/v1/clusters?check=true', newCluster.value)
    await load()
    addStep.value = 'nodes'
    await loadNodes(data)
  } catch (error: any) {
    const detail = error?.response?.data?.error?.details ?? error?.response?.data?.detail
    if (detail?.probe) connectFailure.value = { message: detail.message, probe: detail.probe }
    else ElMessage.error(apiErrorText(error, t('resources.err.addCluster')))
  } finally {
    busy.value = false
  }
}

async function openNodes(c: Cluster, machine?: Machine) {
  managing.value = true
  scopeId.value = null
  registerAs.value = 'pools'
  showClusters.value = false
  addStep.value = 'nodes'
  showAddCluster.value = true
  await loadNodes(c)
  if (machine && nodesCluster.value?.id === c.id) beginScope(machine)
}

function addToCluster(id: number | string) {
  const cluster = clusters.value.find((c) => c.id === id)
  if (cluster) void openNodes(cluster)
  else if (id === 'manual') openAdd()
}

function manageMachine(machine: Machine) {
  const cluster = clusters.value.find((c) => c.id === machine.cluster_id)
  if (cluster) void openNodes(cluster, machine)
}

async function registerNodes() {
  if (!nodesCluster.value || !nodesView.value || !picked.value) return
  busy.value = true
  try {
    const { data } = registerAs.value === 'pools'
      ? await api.post(`/v1/clusters/${nodesCluster.value.id}/pools`,
        { products: pickedPools.value })
      : await api.post(`/v1/clusters/${nodesCluster.value.id}/nodes`,
        { nodes: pickedNodes.value })
    await afterRegister(data.registered_nodes ?? data.registered)
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.register')))
  } finally {
    busy.value = false
  }
}

/** Lease what was just registered (the same call as the Lease button, so the
 *  machines end up identical), saying apart what registered and what did not
 *  lease. */
async function afterRegister(names: string[]) {
  const failed: string[] = []
  let reason = ''
  if (leaseOnRegister.value) {
    for (const name of names) {
      try {
        await api.post(`/v1/nodes/${encodeURIComponent(name)}/lease`, { lease_note: 'leased when registered' })
      } catch (error: any) {
        failed.push(name)
        reason = apiErrorText(error, t('resources.err.register'))
      }
    }
  }
  if (failed.length) {
    ElMessage.warning(t('resources.wizard.leaseFailed', { names: failed.join(', '), reason }))
  } else {
    ElMessage.success(names.length
      ? (leaseOnRegister.value ? t('resources.msg.registeredLeased', { names: names.join(', ') }) : t('resources.msg.registered', { names: names.join(', ') }))
      : t('resources.msg.nothingNew'))
  }
  showAddCluster.value = false
  await load()
}

/** No node access: the namespace's quota as one pool. */
async function registerNamespacePool() {
  if (!nodesCluster.value) return
  busy.value = true
  try {
    const { data } = await api.post(`/v1/clusters/${nodesCluster.value.id}/pools`, { namespace: true })
    await afterRegister(data.registered_nodes ?? data.registered)
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.register')))
  } finally {
    busy.value = false
  }
}

/** The cluster row behind the Register step: its probe and tolerations. */
const nodesClusterRow = computed(() =>
  clusters.value.find((c) => c.id === nodesCluster.value?.id) ?? null)
const cordonedNodes = computed(() =>
  (nodesView.value?.nodes ?? []).filter((n) => n.ready && !n.schedulable && !n.takes_pods))

/** Cordoned nodes an admin set aside for us: tolerate the cordon on this
 *  cluster, then read the nodes again so they count. */
async function useCordoned() {
  const row = nodesClusterRow.value
  if (!row) return
  busy.value = true
  try {
    const form = clusterFormOf(row)
    form.tolerations = setCordon(form.tolerations, true)
    await api.put(`/v1/clusters/${row.id}`, form)
    await refreshClusterCapacity(row.id)
    await load()
    await loadNodes(row)
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.save')))
  } finally {
    busy.value = false
  }
}

let loadId = 0
async function load() {
  // A manual refresh or a write can overtake the periodic inventory read.
  const id = ++loadId
  loading.value = true
  const [ns, ps, cs, life] = await Promise.allSettled([
    api.get<{ items: Machine[] }>('/v1/nodes'),
    api.get<{ items: ResourcePool[] }>('/v1/pools'),
    api.get<Cluster[]>('/v1/clusters'),
    api.get<{ steps: string[]; nodes: MachineLifecycle[] }>('/v1/nodes/lifecycle'),
  ])
  if (id !== loadId) return
  if (ns.status === 'fulfilled') machines.value = ns.value.data.items
  if (ps.status === 'fulfilled') pools.value = ps.value.data.items
  if (cs.status === 'fulfilled') clusters.value = cs.value.data
  if (life.status === 'fulfilled') {
    steps.value = life.value.data.steps
    lifecycle.value = Object.fromEntries(life.value.data.nodes.map(m => [m.node_id, m]))
  }
  stale.value = {
    nodes: ns.status === 'rejected' || life.status === 'rejected',
    pools: ps.status === 'rejected',
    clusters: cs.status === 'rejected',
  }
  const errors = [ns, ps, cs, life].flatMap(result =>
    result.status === 'rejected' ? [apiErrorText(result.reason, t('common.loadFailed'))] : [])
  loadError.value = [...new Set(errors)].join(' · ')
  loaded.value = true
  loading.value = false
}

function choosePool(id: number) {
  const pool = pools.value.find((item) => item.pool_id === id)
  if (!pool) return
  Object.assign(form.value, {
    pool_id: id, driver: pool.driver, cluster_id: pool.cluster_id, gpu_type: pool.gpu_type,
  })
}

function stageOf(machine: Machine): MachineLifecycle | undefined {
  return lifecycle.value[machine.id]
}

function openAdd() {
  nodeRequest++
  originalNode.value = null
  form.value = emptyForm()
  if (!pools.value.length) {
    if (!clusters.value.length) openAddCluster()
    else tab.value = 'pools'
    return
  }
  choosePool(pools.value[0].pool_id)
  leaseOnAdd.value = true
  showAdd.value = true
}
/** Lease the machine as it is added, as registering from a cluster does. */
const leaseOnAdd = ref(true)

async function openEdit(machine: Machine) {
  const request = ++nodeRequest
  try {
    const { data } = await api.get<Machine>(`/v1/nodes/${machine.id}`)
    if (request !== nodeRequest) return
    machine = data
  } catch (error) {
    if (request !== nodeRequest) return
    ElMessage.error(apiErrorText(error, t('resources.err.save')))
    return
  }
  originalNode.value = machine
  form.value = {
    name: machine.name,
    pool_id: machine.pool_id,
    host: machine.host,
    ssh_user: machine.ssh_user,
    ssh_port: machine.ssh_port,
    gpu_count: machine.gpu_count,
    gpu_type: machine.gpu_type,
    driver: machine.driver,
    cluster_id: machine.cluster_id ?? null,
    node_selector: machine.node_selector,
    data_host: machine.data_host ?? '',
    nccl_ifname: machine.nccl_ifname ?? '',
    notes: machine.notes,
  }
  showAdd.value = true
}

const editAdvanced = ref<string[]>([])
const editLocality = useLocality(
  () => clusterForm.value.kubeconfig,
  () => clusters.value.find((c) => c.id === editingClusterId.value)?.same_cluster ?? null,
  () => clusterForm.value)

function openEditCluster(c: Cluster) {
  editingClusterId.value = c.id
  clusterForm.value = clusterFormOf(c)
  editAdvanced.value = []
  editLocality.reset()
  showClusters.value = true
}

/** A cluster as the edit form holds it. The kubeconfig stays EMPTY: the API
 *  never returns it, and empty on save means "keep the stored credential". */
function clusterFormOf(c: Cluster) {
  return {
    name: c.name,
    driver: c.driver,
    api_mode: c.api_mode,
    kubeconfig: '',
    namespace: c.namespace,
    workload_kind: c.workload_kind,
    chart_repo: c.chart_repo ?? '',
    chart_credentials_secret: c.chart_credentials_secret ?? '',
    endpoint: c.endpoint ?? 'dns',
    image_mirror: c.image_mirror ?? '',
    weights_probe_image: c.weights_probe_image ?? '',
    site_values: c.site_values ?? '',
    scheduler_name: c.scheduler_name ?? '',
    gpu_request_resource: c.gpu_request_resource ?? '',
    pod_labels: c.pod_labels ?? '',
    pod_annotations: c.pod_annotations ?? '',
    node_host: c.node_host,
    service_nodeport: c.service_nodeport,
    gpu_resource: c.gpu_resource,
    gpu_product_label: c.gpu_product_label,
    runtime_class: c.runtime_class,
    shm_size_mb: c.shm_size_mb,
    node_selector: c.node_selector,
    policy_node_selector: c.policy_node_selector ?? '',
    tolerations: c.tolerations,
    image_pull_secrets: c.image_pull_secrets,
    engine_cpu_request: c.engine_cpu_request,
    engine_memory_request: c.engine_memory_request,
    engine_cpu_limit: c.engine_cpu_limit,
    engine_memory_limit: c.engine_memory_limit,
    notes: c.notes,
  }
}

// A changed toleration can make a previously zero-capacity machine usable
// immediately. Refresh only machines on this cluster, without a burst of reads.
async function refreshClusterCapacity(id: number) {
  const failed: string[] = []
  for (const m of machines.value.filter((m) => m.driver === 'k8s' && m.cluster_id === id)) {
    try {
      await api.post(`/v1/nodes/${m.id}/probe-capacity`)
    } catch {
      failed.push(m.name)
    }
  }
  if (failed.length) ElMessage.warning(t('resources.refreshFailed', { names: failed.join(', ') }))
}

async function saveCluster() {
  busy.value = true
  try {
    const payload = { ...clusterForm.value }
    if (editingClusterId.value === null) await api.post('/v1/clusters', payload)
    else {
      const id = editingClusterId.value
      const before = clusters.value.find((c) => c.id === id)?.tolerations ?? ''
      await api.put(`/v1/clusters/${id}`, payload)
      if (toleratesCordon(before) !== toleratesCordon(payload.tolerations)) {
        await refreshClusterCapacity(id)
      }
    }
    ElMessage.success(t('resources.msg.saved', { name: payload.name }))
    showClusters.value = false
    editingClusterId.value = null
    clusterForm.value = emptyClusterForm()
    await load()
  } catch (error: any) {
    const detail = error?.response?.data?.error?.details ?? error?.response?.data?.detail
    if (detail?.runs || detail?.sessions) {
      liveWork.value = { open: true, message: detail.message,
                         runs: detail.runs ?? [], sessions: detail.sessions ?? [] }
    } else {
      ElMessage.error(apiErrorText(error, t('resources.err.save')))
    }
  } finally {
    busy.value = false
  }
}

async function removeCluster(c: Cluster) {
  try {
    await ElMessageBox.confirm(
      t('resources.removeClusterConfirm', { name: c.name }),
      t('resources.removeClusterTitle'),
      { confirmButtonText: t('resources.remove'), cancelButtonText: t('common.cancel'), type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await api.delete(`/v1/clusters/${c.id}`)
    ElMessage.success(t('resources.msg.removed', { name: c.name }))
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.removeCluster')))
  }
}

/** Read-only capability check: is the namespace reachable, can this credential
 *  read nodes (capacity + endpoint), is the operator's CRD installed. */
async function probeCluster(c: Cluster) {
  probingCluster.value = c.id
  try {
    const { data } = await api.post(`/v1/clusters/${c.id}/probe`)
    const probe = data.probe ?? {}
    const warnings: string[] = probe.warnings ?? []
    const summary = probe.reachable
      ? t('resources.reachable', { n: probe.node_count })
      : t('resources.unreachable')
    if (warnings.length) ElMessage.warning(`${c.name}: ${summary} — ${warnings.join('; ')}`)
    else ElMessage.success(`${c.name}: ${summary}`)
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.probe')))
  } finally {
    probingCluster.value = null
  }
}

async function save() {
  busy.value = true
  try {
    const payload = nodePayload(form.value, originalNode.value, leaseOnAdd.value)
    if (editingId.value === null) await api.post('/v1/nodes', payload)
    else await api.patch(`/v1/nodes/${editingId.value}`, payload)
    showAdd.value = false
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.save')))
  } finally {
    busy.value = false
  }
}

async function removeMachine(machine: Machine) {
  try {
    await ElMessageBox.confirm(
      t('resources.removeMachineConfirm', { name: machine.name }),
      t('resources.removeMachineTitle'),
      { confirmButtonText: t('resources.remove'), cancelButtonText: t('common.cancel'), type: 'warning' },
    )
  } catch {
    return
  }
  try {
    await api.delete(`/v1/nodes/${machine.id}`)
    ElMessage.success(t('resources.msg.removed', { name: machine.name }))
    await load()
  } catch (error: any) {
    // 409 carries the reason (campaigns pinned / live run) — show it verbatim.
    ElMessage.error(apiErrorText(error, t('resources.err.remove')))
  }
}

/** Leasing from the UI goes through the same endpoint an external fleet
 *  manager calls — one code path, so a machine handed over by a person and one
 *  handed over by a service are in identical states afterwards. */
async function lease(machine: Machine) {
  try {
    await api.post(`/v1/nodes/${machine.id}/lease`, {
      lease_note: 'leased from the Resources page',
    })
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.lease')))
  }
}

async function endLease(machine: Machine, mode: 'polite' | 'eager') {
  const stage = stageOf(machine)
  const running = stage?.readiness === 'busy'
  const warning =
    mode === 'eager'
      ? running
        ? '\n\n' + t('resources.end.killed')
        : ''
      : running
        ? '\n\n' + (stage?.returnable_at
            ? t('resources.end.finishUntil', { time: exactClock(stage.returnable_at) })
            : t('resources.end.finish'))
        : ''
  try {
    await ElMessageBox.confirm(
      t('resources.end.confirm', { name: machine.name, warning }),
      mode === 'eager' ? t('resources.endLeaseNow') : t('resources.endLease'),
      {
        confirmButtonText: mode === 'eager' ? t('resources.end.stopAll') : t('resources.end.endIt'),
        cancelButtonText: t('common.cancel'),
        type: mode === 'eager' ? 'error' : 'warning',
      },
    )
  } catch {
    return
  }
  try {
    await api.post(`/v1/nodes/${machine.id}/lease/end`, { mode, reason: 'ended from the UI' })
    ElMessage.success(mode === 'eager' ? t('resources.msg.stopping') : t('resources.msg.noNew'))
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.endLease')))
  }
}

function exactClock(iso: string | null): string {
  if (!iso) return ''
  return new Date(iso).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
}

const busyMachine = ref<number | null>(null)
/** One handler for the overflow menu. */
function menu(machine: Machine, command: string) {
  if (command === 'end-eager') return endLease(machine, 'eager')
  if (command === 'probe') return probeCapacity(machine)
  if (command === 'edit') return openEdit(machine)
  if (command === 'remove') return removeMachine(machine)
}

/** The machine smoke test (SmokeTestDialog runs it and shows its steps). */
const smokeMachine = ref<Machine | null>(null)
const showSmoke = ref(false)
function openSmoke(machine: Machine) {
  smokeMachine.value = machine
  showSmoke.value = true
}

function capacityWarning(m: Machine): string {
  if (m.driver !== 'k8s') return ''
  if (m.capacity_issue) return t(`resources.capacity.${m.capacity_issue}`)
  return m.gpu_count ? '' : t('resources.capacity.unknown')
}

/** Re-read a machine's GPU count and card type from the machine itself
 *  (nvidia-smi, or the k8s nodes its selector matches) — capacity drifts as
 *  nodes are added, drained and re-carded. Surfaces the
 *  probe's own warnings — a selector that matched nothing, an unknown card, a
 *  pool spanning two card types. */
async function probeCapacity(machine: Machine) {
  if (!isAdmin.value || busyMachine.value != null) return
  busyMachine.value = machine.id
  try {
    const { data } = await api.post(`/v1/nodes/${machine.id}/probe-capacity`)
    const p = data.probe ?? {}
    const warnings: string[] = p.warnings ?? []
    const summary = t('resources.probed', { n: p.gpu_count, type: p.gpu_type ? ` · ${p.gpu_type}` : '', nodes: p.node_count })
    const issue = capacityWarning(data.node)
    if (issue) ElMessage.warning(issue)
    else if (warnings.length) ElMessage.warning(`${summary} — ${warnings.join('; ')}`)
    else ElMessage.success(t('resources.msg.probed', { summary }))
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('resources.err.probe')))
  } finally {
    // A failed Kubernetes probe invalidates the saved free count too.
    await load()
    busyMachine.value = null
  }
}

/** What the machine is to us. Driven by the lease rather than by `state`,
 *  because `available` covers both "ours for the night" and "ours but leaving",
 *  and those are the two an operator most needs to tell apart. */
function leaseLook(m: Machine): { type: string; text: string } {
  if (m.lease_state === 'draining') return { type: 'warning', text: t('resources.look.handingBack') }
  if (m.state === 'away' || m.lease_state === 'released' || m.lease_state === 'none') {
    return { type: 'info', text: t('resources.look.notLeased') }
  }
  if (m.state === 'reserved') return { type: 'warning', text: t('resources.look.running') }
  return { type: 'success', text: t('resources.look.leased') }
}

const readinessLook = computed<Record<string, { type: string; text: string }>>(() => ({
  busy: { type: 'warning', text: t('resources.look.busy') },
  idle: { type: 'info', text: t('resources.look.idle') },
  returnable: { type: 'success', text: t('resources.look.returnable') },
}))

/** The lifecycle's step names come from the API in English; known ones are
 *  shown in the page's language. */
const STEP_KEYS: Record<string, string> = { Leased: 'leased', 'Running campaigns': 'running', 'Handed back': 'handedBack' }
const stepLabel = (label: string) => (STEP_KEYS[label] ? t(`resources.steps.${STEP_KEYS[label]}`) : label)

const dotClass: Record<string, string> = {
  waiting: 'dot-wait',
  working: 'dot-work',
  blocked: 'dot-block',
  done: 'dot-done',
}

/** Which of the five steps are behind, at, or ahead of the machine.
 *
 *  The current step is drawn hollow while the platform is only *waiting* for
 *  it. Filling it made a machine still held by production read as already
 *  borrowed — the step it has reached and the step it is stuck before are not
 *  the same claim. */
function stepClass(machine: Machine, index: number): string {
  const stage = stageOf(machine)
  if (!stage) return ''
  if (index < stage.step) return 'past'
  if (index > stage.step) return 'future'
  if (stage.state === 'blocked') return 'now blocked'
  return stage.state === 'waiting' ? 'now pending' : 'now'
}

onMounted(() => {
  void load()
  poll.start()
})
</script>

<template>
  <div class="page">
    <div class="header-row">
      <div>
        <h1 class="page-title">{{ t('resources.title') }}
          <InfoHint :width="400"><span v-html="t('resources.hint')" />
          </InfoHint>
        </h1>
      </div>
      <div>
        <el-button :loading="loading" @click="load">{{ t('resources.refreshInventory') }}</el-button>
        <el-button text @click="openDocs">API</el-button>
        <template v-if="isAdmin && loaded && !loadError && tab === 'nodes'">
          <el-dropdown v-if="clusters.length" trigger="click" @command="addToCluster">
            <el-button type="primary">{{ t('resources.addMachine') }} ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item v-for="c in clusters.filter((c) => c.driver === 'k8s')" :key="c.id" :command="c.id">
                  {{ c.name }} · {{ c.namespace }}
                </el-dropdown-item>
                <el-dropdown-item divided command="manual">{{ t('resources.manualAdd') }}</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
          <el-button v-else type="primary" @click="openAdd">{{ t('resources.addMachine') }}</el-button>
        </template>
        <el-button v-if="isAdmin && loaded && !stale.clusters && tab === 'clusters'"
          type="primary" @click="openAddCluster">{{ t('resources.addCluster') }}</el-button>
      </div>
    </div>

    <el-tabs v-model="tab" class="resource-tabs">
      <el-tab-pane name="nodes" :label="`${t('resources.machinesTab')} (${loaded && !stale.nodes ? machines.length : '—'})`" />
      <el-tab-pane name="pools" :label="t('resources.poolsTab')" />
      <el-tab-pane name="clusters" :label="`${t('resources.clusters')} (${loaded && !stale.clusters ? clusters.length : '—'})`" />
    </el-tabs>

    <el-alert v-if="loadError" :title="t('resources.err.inventory')" :closable="false" type="warning">
      {{ loadError }}
      <el-button size="small" :loading="loading" @click="load">{{ t('common.retry') }}</el-button>
    </el-alert>
    <PageLoading v-if="!loaded" />
    <template v-else-if="tab === 'nodes'">

    <div v-if="!machines.length && !stale.nodes" class="empty muted">
      {{ t('resources.noMachines') }}
      <el-button v-if="isAdmin" link type="primary" @click="openAddCluster">{{ t('resources.addACluster') }}</el-button>
      <span v-else>{{ t('resources.adminAdds') }}</span>
    </div>

    <div v-for="m in machines" :key="m.id" class="card">
      <div class="top">
        <div class="who">
          <span class="name">{{ m.name }}</span>
          <el-tag v-if="m.launch_kind" size="small" effect="plain" :type="launchLook(m.launch_kind).type"
            :title="`${t('resources.launchedAs')}: ${t('resources.launchKindTip')}`">
            {{ launchLook(m.launch_kind).text }}
          </el-tag>
          <el-tag :type="(leaseLook(m).type as any)" size="small">{{ leaseLook(m).text }}</el-tag>
          <el-tag v-if="capacityWarning(m) && stageOf(m)?.readiness === 'idle'"
            type="warning" size="small" effect="plain">{{ t('resources.capacity.check') }}</el-tag>
          <el-tag v-else-if="stageOf(m) && (m.lease_state === 'active' || m.lease_state === 'draining')"
            size="small" effect="plain"
            :type="(readinessLook[stageOf(m)!.readiness]?.type as any) ?? 'info'"
            :title="t('resources.readinessTip')">
            {{ readinessLook[stageOf(m)!.readiness]?.text ?? stageOf(m)!.readiness }}
          </el-tag>
        </div>
        <div v-if="isAdmin && !stale.nodes" class="acts">
          <el-button v-if="m.lease_state !== 'active' && m.lease_state !== 'draining'"
            size="small" type="primary" @click="lease(m)">
            {{ t('resources.leaseToPlatform') }}
          </el-button>
          <el-button v-else-if="m.lease_state === 'active'" size="small"
            @click="endLease(m, 'polite')">
            {{ t('resources.endLease') }}
          </el-button>
          <span v-else class="muted tiny">{{ t('resources.handingBack') }}</span>

          <el-button v-if="isAdmin && m.driver === 'k8s' && m.cluster_id" size="small" text
            @click="manageMachine(m)">{{ t('resources.changeScope') }}</el-button>
          <el-button size="small" text @click="openSmoke(m)">{{ t('resources.smokeTest') }}</el-button>
          <el-dropdown trigger="click" @command="(a: any) => menu(m, a)">
            <el-button size="small" text :loading="busyMachine === m.id">{{ t('resources.more') }} ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <template v-if="isAdmin">
                  <el-dropdown-item command="edit">{{ t('resources.edit') }}</el-dropdown-item>
                  <el-dropdown-item command="remove" class="risky">{{ t('resources.remove') }}</el-dropdown-item>
                </template>
                <el-dropdown-item command="probe" :divided="isAdmin">{{ t('resources.reread') }}</el-dropdown-item>
                <el-dropdown-item command="end-eager"
                  :disabled="m.lease_state === 'none'
                  || m.lease_state === 'released'" class="risky">
                  {{ t('resources.endNowStops') }}
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </div>

      <div class="meta muted tiny">
        <span>
          <template v-if="capacityWarning(m)">{{ t('resources.platformBusy', { busy: m.gpus_busy }) }}</template>
          <template v-else>{{ t('resources.cardsInUse', { busy: m.gpus_busy, n: m.gpu_count }) }}</template><template
          v-if="m.gpu_type"> · {{ m.gpu_type }}</template></span>
        <span v-if="m.node_gpu_total != null && m.node_gpu_total !== m.gpu_count">
          {{ t('resources.nodeCapacity', { total: m.node_gpu_total, n: m.gpu_count }) }}
        </span>
        <span v-if="m.driver === 'k8s' && !capacityWarning(m)" :title="t('resources.freeTip')">
          {{ m.gpu_free == null ? t('workspaces.freeUnknown') : t('resources.freeOnCluster', { n: m.gpu_free }) }}
          <template v-if="m.capacity_checked_at"> · {{ absoluteTime(m.capacity_checked_at) }}</template>
        </span>
        <span v-if="m.driver === 'k8s' && m.node_selector.startsWith('kubernetes.io/hostname=')">
          {{ t('resources.node') }} · {{ m.node_selector.slice('kubernetes.io/hostname='.length) }}
        </span>
        <span v-if="m.driver === 'k8s'" :title="m.cluster_name
          ? t('resources.podsLand', { name: m.cluster_name }) : t('resources.defaultClusterTip')">
          {{ m.cluster_name || t('resources.defaultCluster') }}</span>
        <span v-if="m.host && m.host !== m.name" class="mono">{{ m.host }}</span>
        <span>{{ m.pool_name }}</span>
      </div>
      <div v-if="capacityWarning(m)" class="tiny capacity-warning">{{ capacityWarning(m) }}</div>
      <div v-if="m.notes" class="notes muted tiny">{{ m.notes }}</div>

      <div v-if="m.lease_state === 'active' || m.lease_state === 'draining'" class="lease">
        <span class="muted tiny">
          {{ t('resources.leasedBy') }} <b>{{ m.lease_holder || t('resources.unknown') }}</b>
          <template v-if="m.lease_due_at"> · {{ t('resources.dueBack', { ago: relativeTime(m.lease_due_at) }) }}</template>
          <template v-if="stageOf(m)?.returnable_at">
            · {{ t('resources.freeBy', { time: exactClock(stageOf(m)!.returnable_at) }) }}
          </template>
        </span>
      </div>

      <div class="track">
        <div v-for="(label, i) in steps" :key="label" class="step" :class="stepClass(m, i)">
          <span class="pip" />
          <span class="label">{{ stepLabel(label) }}</span>
        </div>
      </div>

      <div class="say">
        <span class="dot" :class="dotClass[stageOf(m)?.state ?? 'waiting']" />
        <b>{{ stageOf(m)?.headline ?? '…' }}</b>
        <InfoHint v-if="stageOf(m)?.detail || stageOf(m)?.hand_back?.summary" :width="340">
          {{ stageOf(m)?.detail }}
          <template v-if="(m.lease_state === 'active' || m.lease_state === 'draining')
            && stageOf(m)?.hand_back?.summary">
            <br /><br /><b>{{ t('resources.onHandBack') }}</b> {{ stageOf(m)!.hand_back.summary }}
          </template>
        </InfoHint>
      </div>

    </div>

    </template>

    <template v-else-if="tab === 'pools'">
      <ResourcePoolsTab :pools="pools" :clusters="clusters" :is-admin="isAdmin && !stale.clusters && !stale.pools"
        :unavailable="stale.pools" :probing-id="busyMachine" @changed="load" @probe-capacity="probeCapacity" />
    </template>

    <template v-else>
    <div v-for="c in clusters" :key="c.id" class="card">
      <div class="top">
        <div class="who">
          <span class="name">{{ c.name }}</span>
          <el-tag size="small" effect="plain" :type="launchLook(c.driver === 'k8s' ? c.workload_kind : c.driver).type"
            :title="t('resources.workloadKind')">
            {{ launchLook(c.driver === 'k8s' ? c.workload_kind : c.driver).text }}
          </el-tag>
          <ClusterLocation :same="c.same_cluster" />
          <el-tag v-if="c.driver === 'k8s' && !c.has_kubeconfig" size="small" type="danger">
            {{ t('resources.noCredential') }}
          </el-tag>
        </div>
        <div v-if="isAdmin && !stale.clusters" class="acts">
          <el-button v-if="c.driver === 'k8s'" size="small" type="primary" @click="openNodes(c)">{{ t('resources.manageMachines') }}</el-button>
          <el-button v-if="c.driver === 'k8s'" size="small" text :loading="probingCluster === c.id"
            @click="probeCluster(c)">{{ t('resources.probe') }}</el-button>
          <el-dropdown trigger="click" @command="(a: any) => a === 'edit' ? openEditCluster(c) : removeCluster(c)">
            <el-button size="small" text>{{ t('resources.more') }} ▾</el-button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item command="edit">{{ t('resources.edit') }}</el-dropdown-item>
                <el-dropdown-item command="remove" class="risky">{{ t('resources.remove') }}</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </div>

      <div class="meta muted tiny">
        <ClusterHealth :probe="c.last_probe" :workload-kind="c.workload_kind"
          :title="c.last_probe_at ? t('resources.probedAgo', { ago: relativeTime(c.last_probe_at) }) : ''" />
        <span>{{ t('resources.nMachines', { n: c.node_count ?? 0 }) }}</span>
        <span class="mono">{{ c.namespace }}</span>
        <span class="mono">{{ c.gpu_resource }}</span>
        <span>{{ c.api_mode }}</span>
        <span v-if="c.node_host" class="mono">endpoint {{ c.node_host }}</span>
        <span v-if="c.runtime_class" class="mono">runtimeClass {{ c.runtime_class }}</span>
      </div>
      <div v-if="c.notes" class="notes muted tiny">{{ c.notes }}</div>
    </div>
    <div v-if="!clusters.length && !stale.clusters" class="empty muted">
      {{ t('resources.noClusters') }}
      <el-button v-if="isAdmin" link type="primary"
        @click="openAddCluster">{{ t('resources.addACluster') }}</el-button>
    </div>

    </template>

    <el-dialog v-model="showAdd" :title="editingId === null ? t('resources.addMachine') : t('resources.editMachine')"
      width="480px">
      <el-form label-position="top">
        <el-form-item :label="t('common.name')">
          <el-input v-model="form.name" :disabled="editingId !== null" />
        </el-form-item>
        <el-form-item :label="t('resources.poolsTab')" required>
          <el-select v-model="form.pool_id" @change="choosePool">
            <el-option v-for="p in pools" :key="p.id" :value="p.pool_id"
              :disabled="editingId !== null && (p.cluster_id !== form.cluster_id || p.gpu_type !== form.gpu_type)"
              :label="[p.cluster_name, p.name, p.gpu_type].filter(Boolean).join(' · ')" />
          </el-select>
        </el-form-item>
        <el-form-item>
          <template #label>
            {{ t('resources.launchedAs') }}
            <InfoHint><span>{{ t('resources.launchKindTip') }}</span></InfoHint>
          </template>
          <el-tag v-if="formLaunchKind" size="small" effect="plain" :type="launchLook(formLaunchKind).type">
            {{ launchLook(formLaunchKind).text }}
          </el-tag>
          <span v-else class="muted tiny">{{ t('resources.launchDefaultCluster') }}</span>
        </el-form-item>
        <el-form-item v-if="form.driver !== 'k8s'" :label="t('resources.host')" required>
          <el-input v-model="form.host" class="mono" placeholder="10.0.0.24" />
        </el-form-item>
        <el-form-item v-if="form.driver === 'k8s'">
          <template #label>
            {{ t('resources.nodeSelector') }}
            <InfoHint><span v-html="t('resources.nodeSelectorHint')" /></InfoHint>
          </template>
          <el-input v-model="form.node_selector" class="mono" placeholder="label=value" />
        </el-form-item>
        <el-form-item required>
          <template #label>
            {{ t('resources.gpuCount') }}
            <InfoHint>{{ t('resources.gpuCountHint') }}</InfoHint>
          </template>
          <el-input-number v-model="form.gpu_count" :min="originalNode?.gpu_count === 0 ? 0 : 1"
            :max="65535" :precision="0" :value-on-clear="originalNode?.gpu_count ?? 8" />
        </el-form-item>
        <el-checkbox v-if="editingId === null" v-model="leaseOnAdd" class="lease-now">
          {{ t('resources.leaseToPlatform') }}
        </el-checkbox>
        <el-collapse v-model="addAdvanced" class="dialog-advanced">
          <el-collapse-item name="advanced" :title="t('resources.advanced')">
        <div v-if="form.driver !== 'k8s'" class="grid-2">
          <el-form-item :label="t('resources.sshUser')"><el-input v-model="form.ssh_user" /></el-form-item>
          <el-form-item :label="t('resources.sshPort')">
            <el-input-number v-model="form.ssh_port" :min="1" :max="65535" />
          </el-form-item>
        </div>
        <template v-if="form.driver !== 'k8s'">
          <el-form-item>
            <template #label>
              {{ t('resources.interior') }}
              <InfoHint :width="360">{{ t('resources.interiorHint') }}</InfoHint>
            </template>
            <el-input v-model="form.data_host" class="mono" :placeholder="t('resources.sameAsHost')" />
          </el-form-item>
          <el-form-item>
            <template #label>
              {{ t('resources.ncclIf') }}
              <InfoHint><span v-html="t('resources.ncclIfHint')" /></InfoHint>
            </template>
            <el-input v-model="form.nccl_ifname" class="mono" :placeholder="t('resources.engineDefault')" />
          </el-form-item>
        </template>
        <el-form-item :label="t('resources.notes')"><el-input v-model="form.notes" /></el-form-item>
          </el-collapse-item>
        </el-collapse>
      </el-form>
      <template #footer>
        <el-button @click="showAdd = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :disabled="!form.name.trim() || !form.pool_id ||
          (form.driver === 'ssh_docker' && !form.host.trim())" :loading="busy" @click="save">
          {{ editingId === null ? t('resources.add') : t('common.save') }}
        </el-button>
      </template>
    </el-dialog>

    <SmokeTestDialog v-model="showSmoke" :machine="smokeMachine" />

    <el-dialog v-model="showAddCluster" :close-on-click-modal="!busy" :close-on-press-escape="!busy"
      :show-close="!busy" :width="addStep === 'connect' ? '680px' : 'min(800px, 96vw)'"
      :title="addStep === 'connect' ? t('resources.addCluster') : `${t('resources.manageMachines')} · ${nodesCluster?.name ?? ''}`">
      <el-steps v-if="!managing" :active="addStep === 'connect' ? 0 : 1" simple class="wizard-steps">
        <el-step :title="t('resources.wizard.connect')" />
        <el-step :title="t('resources.wizard.register')" />
      </el-steps>

      <el-form v-if="addStep === 'connect'" label-position="top">
        <el-form-item>
          <template #label>
            Kubeconfig
            <InfoHint :width="380">
              <span v-html="t('resources.kubeconfigHint')" />
              <a :href="setupDocs" target="_blank" rel="noopener">{{ t('resources.setupGuide') }}</a>
            </InfoHint>
            <el-button link type="primary" class="label-link"
              @click="kubeconfigFile?.click()">{{ t('resources.upload') }}</el-button>
          </template>
          <input ref="kubeconfigFile" type="file" hidden @change="readKubeconfigFile" />
          <el-input v-model="newCluster.kubeconfig" type="textarea" :rows="6" class="mono"
            :placeholder="t('resources.pasteKubeconfig')" />
        </el-form-item>
        <div class="grid-2">
          <el-form-item :label="t('common.name')">
            <el-input v-model="newCluster.name" placeholder="gpu-cluster-a" />
          </el-form-item>
          <el-form-item :label="t('resources.namespace')"
            :error="namespaceMissing && !newCluster.namespace.trim() ? t('resources.wizard.namespaceNeeded') : ''">
            <el-input v-model="newCluster.namespace" class="mono"
              :placeholder="kubeFacts.namespace || t('resources.fromKubeconfig')" />
          </el-form-item>
        </div>
        <ClusterEndpointFields v-model:host="newCluster.node_host"
          v-model:port="newCluster.service_nodeport" v-model:endpoint="newCluster.endpoint"
          :workload-kind="newCluster.workload_kind"
          :same-cluster="addLocality.same.value" :detecting="addLocality.detecting.value" />
        <CordonCheckbox v-model="newCluster.tolerations" />
        <el-collapse v-model="clusterAdvanced" class="dialog-advanced">
          <el-collapse-item name="advanced" :title="t('resources.advanced')">
            <div class="grid-2">
              <el-form-item :label="t('resources.workloadKind')">
                <el-select v-model="newCluster.workload_kind" style="width: 100%">
                  <el-option :label="t('resources.wkLlmservice')" value="llmservice" />
                  <el-option :label="`${t('resources.wkDeployment')} ${t('resources.wkDeprecated')}`" value="deployment" />
                  <el-option :label="`custom (TuningRun CRD) ${t('resources.wkDeprecated')}`" value="custom" />
                </el-select>
              </el-form-item>
              <el-form-item label="RuntimeClass">
                <el-input v-model="newCluster.runtime_class" class="mono" />
              </el-form-item>
              <el-form-item :label="t('resources.gpuResource')">
                <el-input v-model="newCluster.gpu_resource" class="mono" />
              </el-form-item>
              <el-form-item :label="t('resources.gpuLabel')">
                <el-input v-model="newCluster.gpu_product_label" class="mono"
                  placeholder="node.kubernetes.io/npu.chip.name" />
              </el-form-item>
              <el-form-item :label="t('resources.defaultSelector')">
                <el-input v-model="newCluster.node_selector" class="mono" :placeholder="t('resources.none')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.policySelector') }}
                  <InfoHint :width="360"><span v-html="t('resources.policySelectorHint')" /></InfoHint>
                </template>
                <el-input v-model="newCluster.policy_node_selector" class="mono"
                  :placeholder="t('resources.installSetting')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.tolerations') }}
                  <InfoHint :width="360"><span v-html="t('resources.tolerationsHint')" /></InfoHint>
                </template>
                <el-input v-model="newCluster.tolerations" class="mono"
                  placeholder="node.kubernetes.io/unschedulable" />
              </el-form-item>
              <el-form-item :label="t('resources.pullSecrets')">
                <el-input v-model="newCluster.image_pull_secrets" class="mono" :placeholder="t('resources.none')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.weightsProbeImage') }}
                  <InfoHint>{{ t('resources.weightsProbeImageHint') }}</InfoHint>
                </template>
                <el-input v-model.trim="newCluster.weights_probe_image" class="mono"
                  :placeholder="t('resources.installSetting')" />
              </el-form-item>
              <template v-if="newCluster.workload_kind === 'llmservice'">
                <el-form-item :label="t('resources.chartRepo')">
                  <el-input v-model.trim="newCluster.chart_repo" class="mono"
                    placeholder="https://modelsphere.github.io/helm-charts" />
                </el-form-item>
                <el-form-item :label="t('resources.imageMirror')">
                  <el-input v-model.trim="newCluster.image_mirror" class="mono" :placeholder="t('resources.none')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.gpuRequestResource') }}
                    <InfoHint>{{ t('resources.gpuRequestResourceHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="newCluster.gpu_request_resource" class="mono"
                    :placeholder="newCluster.gpu_resource" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.schedulerName') }}
                    <InfoHint>{{ t('resources.schedulerNameHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="newCluster.scheduler_name" class="mono"
                    :placeholder="t('resources.schedulerDefault')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.podLabels') }}
                    <InfoHint :width="360">{{ t('resources.podLabelsHint') }}</InfoHint>
                  </template>
                  <el-input v-model="newCluster.pod_labels" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }"
                    class="mono" :placeholder="t('resources.podKeysPlaceholder')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.podAnnotations') }}
                    <InfoHint :width="360">{{ t('resources.podAnnotationsHint') }}</InfoHint>
                  </template>
                  <el-input v-model="newCluster.pod_annotations" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }"
                    class="mono" :placeholder="t('resources.podKeysPlaceholder')" />
                </el-form-item>
              </template>
            </div>
          </el-collapse-item>
        </el-collapse>
        <div v-if="connectFailure" class="connect-failure">
          <div class="failure-head">
            <el-icon :size="16"><Warning /></el-icon>
            <b>{{ t('resources.wizard.unreachable') }}</b>
          </div>
          <ClusterHealth :probe="connectFailure.probe" :workload-kind="newCluster.workload_kind" />
          <ul class="muted tiny">
            <li v-for="w in connectFailure.probe.warnings ?? []" :key="w">{{ w }}</li>
          </ul>
        </div>
      </el-form>

      <template v-else>
        <div v-if="nodesError" class="pf-check">
          <el-alert type="error" :closable="false" show-icon :title="nodesError" />
        </div>
        <div v-else-if="!nodesView" class="muted">{{ t('resources.readingNodes') }}</div>
        <template v-else>
          <div class="nodes-head">
            <ClusterHealth :probe="nodesClusterRow?.last_probe" :workload-kind="nodesClusterRow?.workload_kind ?? 'llmservice'" />
            <span class="muted tiny">
              <span class="mono">{{ nodesView.namespace }}</span>
              <template v-if="nodesView.nodes_readable"> · {{ t('resources.nGpuNodes', { n: nodesView.nodes.length }) }}</template>
            </span>
          </div>

          <!-- A namespace-scoped credential: no nodes, the quota is the pool. -->
          <div v-if="!nodesView.nodes_readable" class="quota-panel">
            <el-icon :size="28" class="quota-icon"><Lock /></el-icon>
            <div class="quota-body">
              <b>{{ t('resources.wizard.noNodeAccess') }}</b>
              <div v-if="nodesView.namespace_pool" class="muted tiny">
                {{ t('resources.registeredAs', { name: nodesView.namespace_pool.name }) }}
              </div>
              <div v-else-if="nodesView.quota" class="quota-line">
                <span class="quota-n">{{ nodesView.quota.gpus }}</span>
                <span class="muted">{{ t('resources.wizard.quota', { n: nodesView.quota.gpus }) }}</span>
              </div>
              <div v-else class="muted tiny">{{ t('resources.wizard.noQuota') }}</div>
            </div>
          </div>

          <template v-else>
          <div v-if="registered.length" class="scope-panel">
            <b>{{ t('resources.registeredMachines') }}</b>
            <div v-for="m in registered" :key="m.id" class="scope-line">
              <span class="mono">{{ m.name }}</span>
              <span class="muted tiny">{{ m.gpu_type }} · {{ t('resources.nCards', { n: m.gpu_count }) }}</span>
              <span class="tiny">{{ membership(m.id)?.shared_node ? t('resources.wholePool')
                : membership(m.id)?.node ?? m.node_selector }}</span>
              <el-button v-if="membership(m.id)?.gpu_product" link type="primary"
                :disabled="busy || scopeId === m.id" @click="beginScope(m)">
                {{ t('resources.changeScope') }}
              </el-button>
              <el-button v-else link @click="showAddCluster = false; openEdit(m)">{{ t('resources.edit') }}</el-button>
            </div>
            <template v-if="scopeMachine && scopePool">
              <p class="muted tiny">{{ t('resources.scopeHint', { name: scopeMachine.name }) }}</p>
              <div class="scope-actions">
                <el-select v-model="scopeChoice" filterable :disabled="busy"
                  :empty-values="[null, undefined]" style="flex: 1">
                  <el-option :value="''" :disabled="scopeNodes.some(taken) || !scopePool.gpu_count"
                    :label="`${t('resources.wholePool')} · ${scopePool.product} · ${t('resources.nCards', { n: scopePool.gpu_count })}`" />
                  <el-option v-for="n in scopeNodes" :key="n.hostname" :value="n.hostname"
                    :disabled="taken(n) || !n.takes_pods || !n.gpu_count"
                    :label="scopeNodeLabel(n)" />
                </el-select>
                <el-button :disabled="busy" @click="scopeId = null">{{ t('common.cancel') }}</el-button>
                <el-button type="primary" :disabled="!scopeChanged" :loading="busy" @click="applyScope">
                  {{ t('resources.applyScope') }}
                </el-button>
              </div>
              <p v-if="scopeNodes.some(taken)" class="muted tiny">{{ t('resources.overlap') }}</p>
              <el-alert v-if="scopeError" type="error" :closable="false" :title="scopeError" />
            </template>
          </div>
          <div v-if="!scopeMachine" class="register-as">
            <b>{{ t('resources.addMachine') }}</b>
            <el-radio-group v-model="registerAs" size="small">
              <el-radio-button value="pools">{{ t('resources.asPools') }}</el-radio-button>
              <el-radio-button value="nodes">{{ t('resources.asNodes') }}</el-radio-button>
            </el-radio-group>
            <InfoHint v-if="registerAs === 'pools'">{{ t('resources.poolsHint') }}</InfoHint>
            <InfoHint v-else>{{ t('resources.nodesHint') }}</InfoHint>
            <span class="spacer" />
            <el-tooltip v-if="cordonedNodes.length" :content="t('resources.wizard.useCordonedTip')"
              placement="top">
              <el-button size="small" :loading="busy" @click="useCordoned">
                <el-icon><Lock /></el-icon>&nbsp;{{ t('resources.wizard.useCordoned') }} ({{ cordonedNodes.length }})
              </el-button>
            </el-tooltip>
          </div>
          <el-table v-if="!scopeMachine && registerAs === 'pools'" :data="nodesView.pools" size="small"
            row-key="product" :empty-text="t('resources.noGpuNodes')">
            <el-table-column width="48">
              <template #default="{ row }">
                <el-checkbox v-if="row.unregistered > 0"
                  :model-value="pickedPools.includes(row.product)"
                  @update:model-value="(on: any) => pickedPools = on
                    ? [...pickedPools, row.product]
                    : pickedPools.filter((p) => p !== row.product)" />
              </template>
            </el-table-column>
            <el-table-column label="GPU" min-width="150">
              <template #default="{ row }">
                {{ row.gpu_type || row.product }}
                <div class="muted tiny mono">{{ row.product }}</div>
              </template>
            </el-table-column>
            <el-table-column :label="t('resources.nodes')" min-width="190">
              <template #default="{ row }">
                <div class="usable" :title="row.nodes.join(', ')">
                  <span v-for="i in row.nodes.length" :key="i" class="pip"
                    :class="{ on: i <= row.nodes_usable }" />
                  <span class="tiny">{{ t('resources.nCards', { n: row.gpu_count }) }}</span>
                </div>
                <div class="muted tiny">{{ t('resources.wizard.usable', { n: row.nodes_usable, total: row.nodes.length }) }}</div>
                <div v-if="row.nodes.length <= 4" class="muted tiny mono">{{ row.nodes.join(', ') }}</div>
              </template>
            </el-table-column>
            <el-table-column :label="t('common.status')" min-width="150">
              <template #default="{ row }">
                <el-tag v-if="row.pool" size="small" type="success" effect="plain">
                  {{ t('resources.registeredAs', { name: row.pool.name }) }}
                </el-tag>
                <span v-else class="muted tiny">{{ t('resources.new') }}</span>
              </template>
            </el-table-column>
          </el-table>
          <el-table v-else-if="!scopeMachine" :data="nodesView.nodes" size="small" row-key="hostname"
            :empty-text="t('resources.noGpuNodes')">
            <el-table-column width="48">
              <template #default="{ row }">
                <el-checkbox v-if="!row.registered_node" :disabled="!!row.shared_node"
                  :model-value="pickedNodes.includes(row.hostname)"
                  @update:model-value="(on: any) => pickedNodes = on
                    ? [...pickedNodes, row.hostname]
                    : pickedNodes.filter((h) => h !== row.hostname)" />
              </template>
            </el-table-column>
            <el-table-column :label="t('resources.node')" min-width="160">
              <template #default="{ row }">
                <span class="mono">{{ row.node }}</span>
                <el-icon v-if="row.ready && !row.takes_pods" class="cordon-icon"
                  :title="t('resources.capacity.cordon')"><Lock /></el-icon>
              </template>
            </el-table-column>
            <el-table-column label="GPUs" min-width="130">
              <template #default="{ row }">
                {{ row.gpu_count }}× {{ row.gpu_type || row.gpu_product || 'GPU' }}
              </template>
            </el-table-column>
            <el-table-column :label="t('common.status')" min-width="170">
              <template #default="{ row }">
                <el-tag v-if="row.registered_node" size="small" type="success" effect="plain">
                  {{ t('resources.registeredAs', { name: row.registered_node.name }) }}
                </el-tag>
                <el-tag v-else-if="row.shared_node" size="small" effect="plain">
                  {{ t('resources.wizard.inPool', { name: row.shared_node.name }) }}
                </el-tag>
                <el-tag v-else-if="!row.ready" size="small" type="danger" effect="plain">
                  {{ t('resources.notReady') }}
                </el-tag>
                <el-tag v-else-if="!row.takes_pods" size="small" type="warning" effect="plain">
                  {{ t('resources.cordoned') }}
                </el-tag>
                <span v-else class="muted tiny">{{ t('resources.new') }}</span>
              </template>
            </el-table-column>
          </el-table>
          </template>
          <el-checkbox v-if="!scopeMachine && (nodesView.nodes_readable
              ? (registerAs === 'pools' ? nodesView.pools.some((p) => p.unregistered > 0) : nodesView.nodes.some((n) => !n.registered_node && !n.shared_node))
              : !!nodesView.quota && !nodesView.namespace_pool)"
            v-model="leaseOnRegister"
            class="lease-now">
            {{ t('resources.leaseNow') }}
            <InfoHint>{{ t('resources.leaseNowHint') }}</InfoHint>
          </el-checkbox>
          <el-alert v-if="nodesView.gone.length" type="warning" :closable="false" show-icon
            class="gone"
            :title="t('resources.gone', { names: nodesView.gone.map((g) => g.name).join(', ') })" />
        </template>
      </template>

      <template #footer>
        <el-button :disabled="busy" @click="showAddCluster = false">
          {{ addStep === 'connect' ? t('common.cancel') : t('common.close') }}
        </el-button>
        <el-button v-if="addStep === 'connect'" type="primary" :loading="busy"
          :disabled="!newCluster.kubeconfig.trim() || !newCluster.name.trim()
            || (namespaceMissing && !newCluster.namespace.trim())"
          @click="connectCluster">{{ t('resources.connect') }}</el-button>
        <el-button v-else-if="nodesView && !nodesView.nodes_readable" type="primary" :loading="busy"
          :disabled="!nodesView.quota || !!nodesView.namespace_pool"
          @click="registerNamespacePool">{{ t('resources.wizard.asOnePool') }}</el-button>
        <el-button v-else-if="!scopeMachine && nodesView" type="primary" :loading="busy" :disabled="!picked"
          @click="registerNodes">
          {{ picked ? t(registerAs === 'pools' ? 'resources.registerPools' : 'resources.registerNodes', { n: picked })
            : t('resources.addMachine') }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="showClusters" :title="t('resources.editName', { name: clusterForm.name })" width="680px">
      <template v-if="editingClusterId !== null">
      <el-form label-position="top">
        <div class="grid-2">
          <el-form-item :label="t('common.name')">
            <el-input v-model="clusterForm.name" placeholder="gpu-cluster-a" />
          </el-form-item>
          <el-form-item :label="t('resources.namespace')">
            <el-input v-model="clusterForm.namespace" class="mono" />
          </el-form-item>
        </div>
        <el-form-item>
          <template #label>
            Kubeconfig
            <InfoHint>{{ t('resources.kubeconfigEditHint') }}</InfoHint>
          </template>
          <el-input v-model="clusterForm.kubeconfig" type="textarea" :rows="3" class="mono"
            :placeholder="t('resources.keepCred')" />
        </el-form-item>
        <ClusterEndpointFields v-model:host="clusterForm.node_host"
          v-model:port="clusterForm.service_nodeport" v-model:endpoint="clusterForm.endpoint"
          :workload-kind="clusterForm.workload_kind"
          :same-cluster="editLocality.same.value" :detecting="editLocality.detecting.value" />
        <el-form-item :label="t('resources.notes')">
          <el-input v-model="clusterForm.notes" />
        </el-form-item>
        <CordonCheckbox v-model="clusterForm.tolerations" />
        <el-collapse v-model="editAdvanced" class="dialog-advanced">
          <el-collapse-item name="advanced" :title="t('resources.advanced')">
            <div class="grid-2">
              <el-form-item :label="t('resources.workloadKind')">
                <el-select v-model="clusterForm.workload_kind" style="width: 100%">
                  <el-option :label="t('resources.wkLlmservice')" value="llmservice" />
                  <el-option :label="`${t('resources.wkDeployment')} ${t('resources.wkDeprecated')}`" value="deployment" />
                  <el-option :label="`custom (TuningRun CRD) ${t('resources.wkDeprecated')}`" value="custom" />
                </el-select>
              </el-form-item>
              <el-form-item :label="t('resources.apiMode')">
                <el-select v-model="clusterForm.api_mode" style="width: 100%">
                  <el-option label="client (Python client)" value="client" />
                  <el-option label="kubectl (shell out)" value="kubectl" />
                  <el-option label="unavailable" value="unavailable" />
                </el-select>
              </el-form-item>
              <template v-if="clusterForm.workload_kind === 'llmservice'">
                <el-form-item>
                  <template #label>
                    {{ t('resources.chartRepo') }}
                    <InfoHint>{{ t('resources.chartRepoHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="clusterForm.chart_repo" class="mono"
                    placeholder="https://modelsphere.github.io/helm-charts" />
                </el-form-item>
                <el-form-item :label="t('resources.chartCredentials')">
                  <el-input v-model.trim="clusterForm.chart_credentials_secret" class="mono"
                    :placeholder="t('resources.none')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.imageMirror') }}
                    <InfoHint>{{ t('resources.imageMirrorHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="clusterForm.image_mirror" class="mono"
                    :placeholder="t('resources.none')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.gpuRequestResource') }}
                    <InfoHint>{{ t('resources.gpuRequestResourceHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="clusterForm.gpu_request_resource" class="mono"
                    :placeholder="clusterForm.gpu_resource" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.schedulerName') }}
                    <InfoHint>{{ t('resources.schedulerNameHint') }}</InfoHint>
                  </template>
                  <el-input v-model.trim="clusterForm.scheduler_name" class="mono"
                    :placeholder="t('resources.schedulerDefault')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.podLabels') }}
                    <InfoHint :width="360">{{ t('resources.podLabelsHint') }}</InfoHint>
                  </template>
                  <el-input v-model="clusterForm.pod_labels" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }"
                    class="mono" :placeholder="t('resources.podKeysPlaceholder')" />
                </el-form-item>
                <el-form-item>
                  <template #label>
                    {{ t('resources.podAnnotations') }}
                    <InfoHint :width="360">{{ t('resources.podAnnotationsHint') }}</InfoHint>
                  </template>
                  <el-input v-model="clusterForm.pod_annotations" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }"
                    class="mono" :placeholder="t('resources.podKeysPlaceholder')" />
                </el-form-item>
              </template>
              <el-form-item label="RuntimeClass">
                <el-input v-model="clusterForm.runtime_class" class="mono" />
              </el-form-item>
              <el-form-item :label="t('resources.gpuResource')">
                <el-input v-model="clusterForm.gpu_resource" class="mono" />
              </el-form-item>
              <el-form-item :label="t('resources.gpuLabel')">
                <el-input v-model="clusterForm.gpu_product_label" class="mono"
                  placeholder="node.kubernetes.io/npu.chip.name" />
              </el-form-item>
              <el-form-item :label="t('resources.defaultSelector')">
                <el-input v-model="clusterForm.node_selector" class="mono" :placeholder="t('resources.none')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.policySelector') }}
                  <InfoHint :width="360"><span v-html="t('resources.policySelectorHint')" /></InfoHint>
                </template>
                <el-input v-model="clusterForm.policy_node_selector" class="mono"
                  :placeholder="t('resources.installSetting')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.weightsProbeImage') }}
                  <InfoHint>{{ t('resources.weightsProbeImageHint') }}</InfoHint>
                </template>
                <el-input v-model.trim="clusterForm.weights_probe_image" class="mono"
                  :placeholder="t('resources.installSetting')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  {{ t('resources.tolerations') }}
                  <InfoHint :width="360"><span v-html="t('resources.tolerationsHint')" /></InfoHint>
                </template>
                <el-input v-model="clusterForm.tolerations" class="mono"
                  placeholder="node.kubernetes.io/unschedulable" />
              </el-form-item>
              <el-form-item :label="t('resources.pullSecrets')">
                <el-input v-model="clusterForm.image_pull_secrets" class="mono"
                  :placeholder="t('resources.noneCreds')" />
              </el-form-item>
              <el-form-item label="/dev/shm (MiB)">
                <el-input-number v-model="clusterForm.shm_size_mb" :min="0" :max="1048576" />
              </el-form-item>
              <el-form-item :label="t('resources.cpuReq')">
                <el-input v-model="clusterForm.engine_cpu_request" class="mono" :placeholder="t('resources.omit')" />
              </el-form-item>
              <el-form-item :label="t('resources.memReq')">
                <el-input v-model="clusterForm.engine_memory_request" class="mono" :placeholder="t('resources.omit')" />
              </el-form-item>
              <el-form-item :label="t('resources.cpuLim')">
                <el-input v-model="clusterForm.engine_cpu_limit" class="mono" :placeholder="t('resources.omit')" />
              </el-form-item>
              <el-form-item :label="t('resources.memLim')">
                <el-input v-model="clusterForm.engine_memory_limit" class="mono" :placeholder="t('resources.omit')" />
              </el-form-item>
            </div>
            <el-form-item v-if="clusterForm.workload_kind === 'llmservice'">
              <template #label>
                {{ t('resources.siteValues') }}
                <InfoHint>{{ t('resources.siteValuesHint') }}</InfoHint>
              </template>
              <el-input v-model="clusterForm.site_values" type="textarea" :rows="3" class="mono"
                placeholder='{"securityContext": {"capabilities": {"add": ["IPC_LOCK"]}}}' />
            </el-form-item>
          </el-collapse-item>
        </el-collapse>
      </el-form>
      </template>
      <template #footer>
        <el-button @click="showClusters = false">{{ t('common.close') }}</el-button>
        <el-button v-if="editingClusterId !== null" type="primary" :loading="busy"
          @click="saveCluster">{{ t('common.save') }}</el-button>
      </template>
    </el-dialog>

    <LiveWorkDialog v-model="liveWork.open" :message="liveWork.message"
      :runs="liveWork.runs" :sessions="liveWork.sessions" />
  </div>
</template>

<style scoped>
.capacity-warning { color: var(--el-color-warning-dark-2); overflow-wrap: anywhere; }
.dialog-advanced {
  border-top: none;
}
.scope-panel {
  padding: 14px;
  margin: 12px 0 20px;
  background: var(--el-fill-color-lighter);
  border-radius: 8px;
}
.scope-line {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr auto;
  align-items: center;
  gap: 10px;
  padding-top: 10px;
  overflow-wrap: anywhere;
}
.scope-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.scope-actions .el-button { margin-left: 0; }
.register-as {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}
.nodes-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 10px;
}
.wizard-steps {
  margin-bottom: 14px;
}
.register-as .spacer {
  flex: 1;
}
/* A pool's nodes as pips: lit ones take pods. */
.usable {
  display: flex;
  align-items: center;
  gap: 3px;
}
.usable .pip {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  background: var(--el-border-color);
}
.usable .pip.on {
  background: var(--el-color-success);
}
.usable .tiny {
  margin-left: 6px;
}
.cordon-icon {
  margin-left: 6px;
  color: var(--el-color-warning);
  vertical-align: -2px;
}
.quota-panel {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 14px 16px;
  border: 1px dashed var(--el-border-color);
  border-radius: 8px;
}
.quota-icon {
  color: var(--el-text-color-placeholder);
}
.quota-line {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-top: 4px;
}
.quota-n {
  font-size: 22px;
  font-weight: 600;
}
.connect-failure {
  margin-top: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--el-color-danger-light-9);
}
.failure-head {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
  color: var(--el-color-danger);
}
.connect-failure ul {
  margin: 6px 0 0;
  padding-left: 18px;
}
.lease-now {
  margin-top: 10px;
}
.gone {
  margin-top: 10px;
}
.label-link {
  margin-left: 10px;
  font-size: 12px;
  font-weight: 400;
}
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  margin-bottom: 12px;
  gap: 24px;
}
.card {
  background: #fff;
  border: 1px solid var(--autotune-border);
  border-radius: 8px;
  padding: 14px 16px;
  margin-bottom: 12px;
}
.pf-check {
  display: flex;
  align-items: baseline;
  gap: 8px;
  padding: 2px 0;
}
.top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
}
.who {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  min-width: 0;
}
.name {
  font-weight: 600;
  font-size: 15px;
}
.acts {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.tiny {
  font-size: 11.5px;
}
/* Everything past the name and state, on one quiet line under the top row;
   notes get a line of their own so they never push the buttons down. */
.meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  margin-top: 6px;
}
.notes {
  margin-top: 2px;
}
.resource-tabs {
  margin-bottom: 4px;
}

/* The sequence as a position rather than a paragraph. */
.track {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 14px 0 10px;
}
.step {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1;
  min-width: 0;
}
.step .pip {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  flex: none;
  background: var(--autotune-border);
}
.step .label {
  font-size: 11.5px;
  color: var(--autotune-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.step::after {
  content: '';
  flex: 1;
  height: 1px;
  background: var(--autotune-border);
  min-width: 8px;
}
.step:last-child::after {
  display: none;
}
.step.past .pip {
  background: var(--el-color-primary-light-3);
}
.step.past .label {
  color: var(--autotune-text);
}
.step.now .pip {
  background: var(--el-color-primary);
  box-shadow: 0 0 0 3px var(--el-color-primary-light-8);
}
.step.now .label {
  color: var(--el-color-primary-dark-2);
  font-weight: 600;
}
.step.now.pending .pip {
  background: #fff;
  border: 2px solid var(--el-color-primary);
  box-shadow: none;
}
.step.now.pending .label {
  font-weight: 400;
}
.step.blocked .pip {
  background: var(--el-color-danger);
  box-shadow: 0 0 0 3px #fde2e2;
}
.step.blocked .label {
  color: var(--el-color-danger);
}

.say {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 13px;
  flex-wrap: wrap;
}
.say .muted {
  flex: 1;
  min-width: 240px;
}
.dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex: none;
  align-self: center;
}
.dot-wait {
  background: var(--autotune-muted);
}
.dot-work {
  background: var(--el-color-primary);
}
.dot-block {
  background: var(--el-color-danger);
}
.dot-done {
  background: var(--el-color-success);
}
.for {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
}
.empty {
  padding: 24px;
  text-align: center;
}
.grid-2 {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
:deep(.risky) {
  color: var(--el-color-danger);
}
</style>
