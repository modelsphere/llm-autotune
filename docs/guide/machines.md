[User guide](README.md) › **Machines and GPU clusters**

# Machines and GPU clusters

Open **Resources** to see the clusters, pools and nodes that run jobs. Each
pool belongs to one cluster and groups nodes of one GPU type. A node can
represent a physical host or a Kubernetes selector. A node must be leased
to accept new work. Administrators manage registration and leases.

### Check a pool before tuning

1. In **Pools**, check the cluster, GPU type and ready node count. Choose
   **Preflight**, enter the model weights path and required cards per node,
   then choose **Run preflight**. Product users can run this check.
2. Read the checks for each node. Changing the path, card count or pool
   membership clears the old result. Run the check again with your new
   requirements. A successful check does not reserve cards.
3. **Refresh inventory** reads the saved inventory and GPU capacity. If a
   service fails, **Try again** reloads the data. Previously loaded rows may be
   out of date.
4. If a Kubernetes workload just finished, check the time beside the GPU
   capacity result. Preflight cannot confirm free cards if the reading has no
   timestamp or is at least five minutes old. Even a recent reading may still
   show the node as busy. Wait for
   the next update or ask an administrator to choose **Re-read GPUs** for that
   node. This clears the previous result. Choose **Run preflight** again to
   check the updated capacity and model path.

A Kubernetes selector can cover several hosts. If a job needs eight GPUs
on one host, two four-GPU hosts cannot run it, even when all eight GPUs
are free. Preflight shows the per-node limit alongside the aggregate reading
when the per-node limit blocks your request.

![A request for eight GPUs with a four-GPU limit per node](images/pool-capacity-snapshot.png)

## Adding a GPU cluster

*Admins only;* other users do not see **Add GPU cluster**. First run
`deploy/gpu-cluster.sh --context <gpu-cluster>` with the cluster's admin
kubeconfig ([Installing, step 2](../install.md#2-prepare-a-gpu-cluster)). It
creates a namespace for runs (`llm-autotune-runs`) and a ServiceAccount that
can manage only the platform's own workloads there and read nodes, and writes
`llm-autotune-runs.kubeconfig` holding only that account's token.

Press **Add GPU cluster** and upload the file. The name and namespace are
filled in from it; the namespace field asks for one only when the kubeconfig
names none. Press **Connect**: the platform tries the cluster first and keeps
it only if it can reach it. If it cannot, nothing is saved and the dialog shows
which check failed.

![Add GPU cluster](images/add-cluster-connect.png)

The kubeconfig is stored encrypted and never shown again. **Advanced** holds
settings most clusters do not need:

| setting | when to change it |
|---|---|
| **Workload kind** | `llmservice` (default) creates each run as an LLMService; `deployment` and `custom` are deprecated. |
| **RuntimeClass** | The runtime class engine pods request, `nvidia` by default. |
| **GPU resource** | The resource name GPUs are counted and requested by, `nvidia.com/gpu` by default. A recipe says how many cards and never which resource, so a catalog variant for another accelerator (`requires.vendor: ascend`) runs here as it is: its cards are requested under this name (the chart's `model.gpuResource`, vllm 0.9.1 / sglang 0.9.29 or newer). Where a device plugin hands its cards out under a different name than the one counted, set **Request cards as** below. |
| **Extra tolerations** | For GPU nodes with taints other than the standard GPU taint, which is tolerated automatically. Comma-separated `key[=value][:effect]`. |
| **Image pull secrets** | For engine images in a registry that requires credentials: names of secrets in the runs' namespace. |
| **Default node selector**, **Policy node selector** | Where engine pods, and the pods of policies the platform runs for you, may go. |
| **Chart repository**, **Image mirror** | LLMService only: where the operator pulls charts and images from. |
| **Request cards as**, **Scheduler** | LLMService only, for a cluster whose device plugin has a scheduler of its own (volcano, HAMi). Such a plugin hands cards out under its own resource name, and only to pods its scheduler placed. **Request cards as** is the name engine pods ask for (`volcano.sh/Ascend910B4-1`), when it is not the **GPU resource** the nodes are counted by; **Scheduler** is the `schedulerName` they carry (`volcano`). Both empty: the GPU resource and the cluster's default scheduler. |
| **Pod labels**, **Pod annotations** | LLMService only: keys every engine pod carries, `key=value` one per line, for a scheduler that places pods by keys on the pod (a HAMi resource pool reads `hami.io/resource-pool`). A run's own labels are kept. Annotations need an engine chart that takes `podAnnotations`; on one that does not, every run fails to render. |

After **Connect**, a row of checks shows what the platform can do there: reach
the API, read nodes, find llm-operator. Then it lists the cluster's GPU nodes
and their GPUs, and offers two ways to register them:

- **One pool per GPU type** (the default): one machine per GPU type, spanning
  every node of that type ([Node pools](#node-pools)).
- **One machine per node:** each machine is pinned to its node, and its runs
  wait for that node's cards even when another node is free.

Select what to register and press **Register**. What can take work now is
selected by default. A pool's nodes show as small squares, lit for each node
that takes pods; only those nodes' cards count, and never more than the
namespace's GPU quota. A node can be in a pool or registered on its own, not
both, so its cards are never counted twice. With **Lease them to the platform
now** selected (the default), the new machines are leased immediately.

Nodes an admin cordoned for the platform show a lock. **Use cordoned nodes**
lets the cluster's pods land on them (it adds the cordon's toleration).

When the credential cannot read nodes, the namespace's GPU quota is offered as
one pool instead: **Register as one pool**.

![Registering a cluster's GPU nodes](images/add-cluster-nodes.png)

### The Clusters tab

The **Clusters** tab, next to **Pools**, lists the added clusters. Each card
shows the cluster's name and how it launches runs (**LLMService**, or a
deprecated kind). The line below starts with the last probe's checks (hover a
warning for why), then its machines, namespace and GPU resource.

- **Nodes** registers nodes added to the cluster since, and lists registered
  machines whose node no longer exists.
- **Probe** checks that the credential still works and refreshes the cluster's
  details.
- **More ▸ Edit** changes its name, namespace, kubeconfig, how runs are
  reached and its notes. Everything else is under **Advanced**, including some
  settings available only here.
  The workload kind and namespace cannot change while the cluster has live
  runs: the platform finds its pods by them. The refusal lists those runs, and
  marks any still tearing down, which may be stuck.
  - **Public host**, the address runs are reached on (by default the node's
    own address);
  - the size of `/dev/shm` in engine pods;
  - a **Default node selector**;
  - CPU and memory requests and limits for engine pods.

  Leave **Kubeconfig** empty to keep the stored one, or paste a new one to
  replace it.
- **More ▸ Remove** deletes the cluster and its stored kubeconfig from the platform.
  Its machines must be removed (or moved to another cluster) first. Nothing on
  the cluster changes; `deploy/gpu-cluster.sh remove` revokes the account
  there.

## Waiting for pool capacity

Before submitting an engine to a selected node pool, the worker checks the cards available
on each eligible node. It checks whether every GPU pod can fit at the same time, including
prefill and decode pods with different GPU requests. If they do not fit, the Run stays
**Pending**. Its waiting reason shows the pool, request and available capacity. The worker
checks again on its next tick.

For LLMService whole-card runs, the worker reads the effective chart values for the pool
(`hami.io/resource-pool` or `compute.rise.io/pool`) and compute mode (`whole`).
It intersects the node selector with the physical devices assigned to that pool in
`gpudevices.resource.hami.io` (`v1alpha1`), counting discovered, healthy devices
without allocations. A pending pod that explicitly names a different pool does not
hold up submission. When the GPUDevice API is absent (404), the worker considers only
nodes labelled `compute.rise.io/pool` with the requested pool name. It estimates free
cards from node allocatable capacity and unfinished pods across all namespaces.
This estimate cannot distinguish per-device reservations or pools sharing a node.
If cluster-wide pod listing is forbidden, the worker still checks pool labels,
node capacity and namespace quota, leaving actual occupancy to the scheduler.
Without a matching labelled node, the Run stays **Pending**.
An empty inventory means zero available cards. For other inventory or node read errors, the Run stays
**Pending** and its waiting reason shows the read error. The `gpuCluster.countFreeCards`
Helm setting and `gpu-cluster.sh --count-free-cards` grant inventory and cluster-wide pod
reads. Ordinary node pools use unfinished pods across all namespaces to estimate
occupancy and fall back to scheduler placement when they cannot read cluster occupancy.
The worker still checks namespace GPU quotas in that case. An unreadable quota or
insufficient quota keeps the run **Pending** until a later tick.
Capacity can change between the check and the scheduler binding the pod. To use
scheduler-only placement, set `AUTOTUNE_K8S_CHECK_POOL_CAPACITY=false` on the worker.

## The machine card

![A leased machine](images/machine-leased.png)

- **Name.** For a cluster node, the node's name.
- **Tags:** how its runs launch (**LLMService**; **Deployment**, **TuningRun**
  and **SSH + Docker** are deprecated), and the lease state: *not leased*, *leased*, *running* (runs in progress) or *handing
  back*. While leased, also the readiness reported to the lease API: *idle*,
  *busy* or *returnable*.
- **The line below** holds the rest, in small type. **Cards in use**, out of
  the machine's total, and the GPU type when known.
  On a cluster, also the cards **free on the cluster**: those no pod holds, on
  nodes that take new pods. It needs the platform to read pods in every
  namespace, which is off by default (`gpuCluster.countFreeCards` in the chart,
  `gpu-cluster.sh --count-free-cards`); without it the count is not shown.
  Then **pool · N nodes** for a node pool, the cluster's name, the host and
  the node group, when they apply.
- **Notes**, on a line of their own.

The track below shows the lease stage: **Leased**, **Running campaigns**,
**Handed back**. The sentence under it describes the current state. Its **?**
explains what ending the lease would do.

## Leases

**Lease to platform** allows new work to start on the node. A workspace
allocation can hold cards between measurement attempts.

![A registered machine that is not leased](images/machine-registered.png)

To end the lease:

- **End lease:** runs in progress finish and nothing new starts (the machine
  shows *handing back*), then the machine is released. The dialog shows the
  expected wait.
- **More ▸ End lease now (stops runs):** stops the platform's runs on the
  machine immediately; their measurements are lost.

In both cases only the platform's own runs stop; nothing else on the machine
is touched.

### Node lease API

Administrators can grant and end leases with their [API key](account.md#api-keys).
First call `GET /api/v1/nodes` and verify the node's cluster, pool and lease
state. Use its ID for `{node_ref}`. A node name also works, with numeric IDs
taking precedence.

| Action | Request | Details |
|---|---|---|
| Inspect | `GET /api/v1/nodes/{node_ref}` | Check `lease_state`, `readiness` and `live_runs`. |
| Lease or renew | `POST /api/v1/nodes/{node_ref}/lease` | Pass `due_at` as a future UTC timestamp. Omitting it preserves the existing deadline. |
| Drain | `POST /api/v1/nodes/{node_ref}/lease/end` | Send `{"mode":"polite"}` to let active runs finish. |

Return is asynchronous. After requesting a drain, poll the node detail until
`readiness` is `returnable`. A node can still be leased while idle. A
`409` on renewal can mean the previous lease is draining. Read the node
again before retrying.

## Smoke test

**Smoke test** checks that the platform can reach the machine and has the
permissions a run needs. On a cluster node it checks the credential, the
permissions, that the node is ready with free GPUs, and that runs on it are
reachable. Select **Probe pod** and press **Run again** to also schedule a
small pod on the node, requesting no GPUs.

The checks appear as a list right away and fill in while they run, each with
the time it took. After the credential is accepted, the remaining checks run
at the same time, so the test takes about as long as its slowest check. On an
ssh machine, one ssh session answers all three checks. A check that an earlier
failure made pointless shows as *not reached*. A probe pod that the cluster
refuses to schedule fails at once rather than after the 40-second wait.

![Smoke test results](images/smoke-test.png)

A *warn* line does not block runs. A *fail* line names what to fix.

## More ▸

Adding, editing and removing machines is for admins.

- **Edit** changes node settings or moves the node to another compatible pool.
- **Remove** deletes it from the platform; its finished runs are kept. On a
  cluster, **Clusters ▸ Nodes** can register the node again.
- **Re-read GPUs** reads the GPU count and type from the machine again.

The node inherits its GPU type and driver from the pool. Check the pool
if the detected GPU type differs from the configured type.

If an edit or removal is refused, review the reported blocker. Wait for
active work and teardown to finish and for allocations to release the node.
Check queued jobs, legacy campaign pins and named groups before removal.

### When the worker cannot verify teardown

If a cluster connection fails during cleanup, the worker keeps the run's
reservation while it retries. Once the teardown timeout expires, a failed
connection leaves the assigned nodes quarantined. The worker records
`run_teardown_quarantined`, stops retrying, and allows the job to finish.
Other nodes can use the scheduler's fixed NodePort slot again.

The remote workload or Service may still exist. Restore the trusted
cluster connection and check the run's workload, pods, and port owner
before returning any quarantined node to service. Check each rank of
a multi-node run.

## Bare-metal machines over ssh

The worker connects over ssh and runs the engine with `docker run`.

1. Give the worker an ssh key at install time (`worker.ssh` in the values; see
   [After installing](../after-installing.md#bare-metal-machines-over-ssh)).
2. Add the key's public half to the ssh user's `~/.ssh/authorized_keys` on the
   machine. The machine needs Docker and the NVIDIA container toolkit.
3. In **Nodes**, choose **Add node → Manual setup** and select the pool
   for the SSH cluster. Enter a **Name**, **Host** and the actual **GPU count**.
   **Advanced** has the SSH user, port and notes. **Lease to platform** is
   checked by default. Clear it to check the node before accepting new work.
4. After saving, use **More → Re-read GPUs** to refresh capacity and
   **Smoke test** to check the machine. Lease it when ready.

**Add node** with a *Kubernetes* pool is for a special case, a slice of
an added cluster, limited by a **Node selector** (`label=value`), for example
for a model whose weights are only on some nodes. **Add GPU cluster** already
registers pools or nodes, so this is rarely needed.

## Node pools

A Kubernetes pool can include a node whose selector names a GPU type
(`nvidia.com/gpu.product=…`) across several physical hosts. The cluster
chooses where a single-node run lands.

- **Each run lands on whichever node of the pool has room.** All of one run's
  cards are on one node. The run's page shows the node it landed on.
- **When no node has room, the run waits.** It shows **waiting for cards**,
  with the cluster's reason in its log, and starts on its own when cards free
  up. Waiting never fails the run; the campaign's window or the machine's lease
  ends it. Its startup time counts from when it got its cards.
- **A run no node could ever hold fails at once**, for example one needing 16
  cards on 8-card nodes.
- **A pool holds one GPU type.** Leasing a selector that matches two types is
  refused, because their results are not comparable.

## Node groups (multi-node)

In **Pools → Edit**, an administrator can define named groups within a pool.
The first selected node is the master. A group describes the intended
placement. It reserves no resources. Check the required number of nodes
and cards per node when setting up a [workspace](workspaces.md).

---

[User guide](README.md) · [Start a workspace](workspaces.md#start-a-workspace) →
