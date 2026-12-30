# Installing

Use LLMBench with migration `011_submission_keys` and its matching API.
For older servers, review the [legacy worker setting and upgrade order](upgrading.md#benchmark-submissions).

LLM AutoTune uses two kinds of cluster:

- **The platform cluster** runs LLM AutoTune and LLMBench: the APIs, the
  worker, the UIs and their databases. It needs no GPUs.
- **GPU clusters** run the engines. Add them from **Resources** after
  installation. Configure hosted agents separately under **Agent Hosting**.

One cluster can be both; the steps are the same. Bare-metal GPU machines
reached over ssh are also supported ([below](#bare-metal-machines-over-ssh)).

## Requirements

- **Workstation** with `kubectl`, Helm 3, `git` and `openssl`.
- **Platform cluster:** a default StorageClass (both platforms keep a Postgres
  volume), nodes that can pull from Docker Hub or a mirror of it
  ([below](#clusters-without-docker-hub-access)), and a kubectl context that
  can create namespaces.
- **Each GPU cluster:**
  - the NVIDIA device plugin, so nodes report `nvidia.com/gpu`;
  - an admin kubeconfig, used once to create the platform's account;
  - the model weights on the GPU nodes, at the same path on each (runs mount
    them from the node);
  - an engine image (sglang or vLLM) the nodes can pull.
- **Network:**
  - AutoTune must reach the GPU cluster API and LLMBench must reach each
    engine endpoint.
  - Agents must reach the AutoTune workspace API at `/api/v1`.

## 1. Install the platforms

```bash
git clone https://github.com/modelsphere/llm-autotune
cd llm-autotune
deploy/quickstart.sh            # --context NAME to target another context
```

The script installs LLMBench (namespace `llm-bench`) and LLM AutoTune
(namespace `llm-autotune`) into the current kubectl context and connects them
with a generated service key. It asks for confirmation before installing into
a cluster that does not look local (`--yes` skips this). While it waits, it
reports stuck pods with the reason: an image pull failure, a crash with its
log, or a pod that cannot be scheduled.

At the end it prints both UI addresses and logins. Each UI is exposed on a
NodePort of every node, `http://<node address>:<port>`; `NODE_HOST=<address>`
selects the address printed, and `--port-forward` uses kubectl port-forwarding
instead. On a local cluster (kind, Docker Desktop) it port-forwards to
<http://localhost:8080> and <http://localhost:8081>.

| | sign in as |
|---|---|
| LLM AutoTune | `admin` and the printed password |
| LLMBench | `admin@example.com` and the printed password |

Passwords and keys are stored in `.quickstart/secrets.env`; keep this file.
`deploy/quickstart.sh ui` prints the addresses again.

## 2. Prepare a GPU cluster

With the GPU cluster's admin kubeconfig:

```bash
deploy/gpu-cluster.sh --context <gpu-cluster-context>
```

The script creates:

- a namespace for runs (`llm-autotune-runs`; `--namespace` to change it);
- a ServiceAccount that can manage only the platform's own workloads in that
  namespace and read nodes;
- `llm-autotune-runs.kubeconfig`, holding only that account's token. The script
  verifies that the token works and cannot reach outside its namespace.

If the API server's hostname resolves only through the workstation's
`/etc/hosts`, the kubeconfig uses its IP address instead, because the
platform's pods cannot resolve that name. `--api-server https://<address>:6443`
sets the address explicitly. `deploy/gpu-cluster.sh remove` revokes the
account.

## 3. Register the GPU nodes

In LLM AutoTune, open **Resources ▸ Add GPU cluster**:

1. Upload the kubeconfig and press **Connect**. The platform lists the
   cluster's GPU nodes and their cards.
2. Choose a GPU pool or select individual nodes. Press **Register** and
   check that the intended nodes were registered and leased. Clear **Lease
   them to the platform now** to delay the lease.
3. In **Pools**, [run preflight](guide/machines.md#check-a-pool-before-tuning)
   with the intended model path and card count.

Image pull secrets and extra tolerations are under **Advanced**; the standard
GPU taint is tolerated automatically. **Clusters ▸ Nodes** registers nodes
added to the cluster later.

## 4. Choose an agent

Follow the [hosted TuningAgent guide](guide/workspaces.md#choose-a-hosted-tuningagent)
to configure hosting and import a version, or choose an
[external agent](guide/workspaces.md#connect-an-external-agent) that you run yourself.

## 5. Start a workspace

Open **Workspaces → New workspace** and load a published Hub track or choose
a target revision and starting configuration. On an empty standalone site,
prepare these records using the API under `/api/docs`.

1. Import the serving command and image with `POST /api/v1/configs/import`.
   Save the returned `config.id`.
2. Create and lock a benchmark with `POST /api/v1/benchmarks`. Save its `id`.
3. Call `POST /api/v1/targets` with `model.hf_id`, `model_path`, `card_type`,
   the locked ID in `benchmark` and an `objective` the benchmark measures.
   In the workspace form, use the returned target ID and the starting
   config ID from step 1.

[Review the grant and agent settings](guide/workspaces.md#start-a-workspace).
Choose **Confirm & Start** when ready. Track the measurement jobs and
[check the final result](guide/workspaces.md#read-the-outcome).

## Local setup with kind

The same steps work with two [kind](https://kind.sigs.k8s.io/) clusters on one
machine: one for the platforms, and one that simulates a GPU cluster with the
mock engine. Measurements from the mock engine are not meaningful; the setup
exercises the install and the full tuning loop. Allow Docker about 8 GB.

```bash
kind create cluster --name autotune                    # the platform cluster
deploy/quickstart.sh --context kind-autotune
deploy/dev/mock-gpu-cluster.sh                         # kind-autotune-gpu: 4 mock GPUs, the mock engine
deploy/gpu-cluster.sh --context kind-autotune-gpu      # writes llm-autotune-runs.kubeconfig
```

Then follow steps 3 to 5 at <http://localhost:8080>:

- **Add GPU cluster:** upload `llm-autotune-runs.kubeconfig`. `gpu-cluster.sh`
  writes the cluster's address on the Docker network, which the platform's
  pods can reach, instead of its localhost port.
- Use the mock engine image and model path printed by the script. For a
  simpler smoke test, `deploy/demo.sh --kind` installs a separate demo with
  two measurement jobs and no agent setup.
- **Datasets** (optional): `deploy/dev/demo-traffic.sh --context kind-autotune`
  loads a day of made-up gateway traffic into a VictoriaLogs store on the
  platform cluster. Run the install again with
  `VICTORIALOGS_URL=http://victorialogs.victorialogs:9428` to turn on
  LLMBench's collector, then use **Datasets** (top menu) and a
  Replay workload.

If the workstation uses a local proxy (`HTTPS_PROXY=http://127.0.0.1:…`),
create the platform cluster without it:
`env -u HTTPS_PROXY -u https_proxy kind create cluster --name autotune`. kind
passes the proxy to its nodes, where 127.0.0.1 is the node itself, so every
image pull fails. `mock-gpu-cluster.sh` and `deploy/demo.sh --kind` drop such
a proxy automatically.

`deploy/quickstart.sh down`, `deploy/dev/mock-gpu-cluster.sh down` and
`kind delete cluster --name autotune` remove everything.

## Upgrading and uninstalling

- Run `deploy/quickstart.sh` again to apply changes or upgrade to a newer
  release. Both releases are upgraded in place and keep their data.
- Custom values go in `.quickstart/llm-autotune.custom.yaml` and
  `.quickstart/llm-bench.custom.yaml`, applied last.
- `deploy/quickstart.sh down` removes both releases and their data.

## Clusters without Docker Hub access

Mirror the images into a registry the cluster can pull from, and point the
charts at it:

```yaml
# .quickstart/llm-autotune.custom.yaml
image:
  registry: registry.example.com/mirror
postgresql:
  image: registry.example.com/mirror/postgres:16-alpine
```

```yaml
# .quickstart/llm-bench.custom.yaml
image:
  backend:
    repository: registry.example.com/mirror/llm-bench-backend
  frontend:
    repository: registry.example.com/mirror/llm-bench-frontend
postgres:
  image:
    registry: registry.example.com
    repository: mirror/postgres
redis:
  image:
    registry: registry.example.com
    repository: mirror/redis
```

Mirrored images keep their tags (`4pdosc/llm-autotune-backend:<version>` and
so on). Mirror the versions referenced by the charts. Ensure each agent
image is reachable from its hosting cluster. Preserve its manifest digest if
you change registries. If
GitHub is also unreachable, check out llm-bench at the matching tag and pass
`LLMBENCH_CHART=<clone>/deploy/helm/llm-bench`.

## Bare-metal machines over ssh

The worker connects over ssh and starts the engine with `docker run`; see
[After installing](after-installing.md#bare-metal-machines-over-ssh).

## Troubleshooting

- **A pod is stuck during the install:** the script prints the reason.
  `ImagePullBackOff` means the nodes cannot reach the registry (see above) or,
  on kind, a proxy on 127.0.0.1 ([above](#local-setup-with-kind)). `Pending`
  usually means there is no default StorageClass.
- **Connect fails when adding a GPU cluster:** the error states whether the
  API server's name did not resolve or the server did not respond from the
  platform's pods. Run `gpu-cluster.sh` again with `--api-server`.
- **A run never becomes ready:** the run's details and log give the reason
  (image pull, missing model path, no free GPUs). Check the selected node and
  [run pool preflight](guide/machines.md#check-a-pool-before-tuning).
- **A workspace is waiting**. Read the latest event and
  [check the job status](guide/workspaces.md#check-progress).

More symptoms and causes: [Troubleshooting](guide/troubleshooting.md).
