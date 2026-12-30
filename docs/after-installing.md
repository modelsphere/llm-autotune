# After installing

[Installing](install.md) leaves LLM AutoTune and LLMBench running on one
cluster, connected to each other, with GPU clusters added on **Resources**.
This page covers the next steps; each one is a value to set or a command to
run against the same install.

Everything here also applies to the no-GPU demo: use `deploy/demo.sh` instead
of `deploy/quickstart.sh`, and `.demo/` instead of `.quickstart/`.

## Changing a setting

The install script applies two values files last, after its own settings:

| file | release | all values |
|---|---|---|
| `.quickstart/llm-autotune.custom.yaml` | LLM AutoTune | [`deploy/helm/llm-autotune/values.yaml`](../deploy/helm/llm-autotune/values.yaml) |
| `.quickstart/llm-bench.custom.yaml` | LLMBench | LLMBench's [`values.yaml`](https://github.com/modelsphere/llm-bench/blob/main/deploy/helm/llm-bench/values.yaml) |

Edit a file, then run `deploy/quickstart.sh` again. Both releases are upgraded
in place and keep their data. The script never overwrites these files, and
`deploy/quickstart.sh down` keeps them.

Settings without a chart value (timeouts, the default nightly window, pull
secrets) are environment variables, set through `extraEnv`;
[Deploying](deploying.md#other-settings) lists the common ones.

Generated passwords and keys are in `.quickstart/secrets.env`. Keep this file:
`jwtSecret` also encrypts the GPU cluster kubeconfigs stored in AutoTune, and
LLMBench's `platformSecretKey` encrypts the endpoint keys it stores.

## Users

The install creates one admin. By default anyone who can reach the UI can
create an ordinary account on the sign-in page. To have admins add accounts
instead (**Account ▸ Users ▸ Add user**), turn sign-up off:

```yaml
# .quickstart/llm-autotune.custom.yaml
allowSignup: false
```

## Settings

An admin sets the platform's links to other systems on the **Settings** page
(user menu ▸ Settings). A value set there wins over the install's, which still
applies while a field is empty. The checks run from the platform, not the
browser, because the platform's API is what calls these systems.

- **VictoriaLogs:** the store replay datasets are sampled from. It overrides
  `llmbench.victoriaLogsUrl` ([Replay datasets](#replay-datasets)).
- **Model catalog server:** a model-catalog `catalog-server`. The catalog
  export reads which models it has at `<address>/index-v2.json`, instead of
  `catalogIndexUrl`. With the server's write key set too, the export can
  publish to it directly ([Publishing it to the model catalog](guide/results.md#publishing-it-to-the-model-catalog)).
  The key is a token from the server's tokens file. It is stored encrypted and
  never shown again.
- **Catalog link rules:** the catalog export links each variant to the page
  it came from (`origins[].url`), at this platform's own address. When the
  catalog is read where that address does not resolve, add a rule: a link
  starting with its first address is published with the second in its place,
  for example `http://10.0.0.5:8080/baseline-hub/` →
  `https://hub.example.com/baseline-hub/`. The first matching rule wins, and a
  link no rule matches is published as it is. The export's details list each
  link it rewrote.
- **LLM endpoints:** OpenAI-compatible endpoints (requests go to
  `<base URL>/chat/completions`), each registered once with its model and key.
  **Test** makes one short call from the platform. Report writing uses the
  endpoint chosen under **What uses which**. For hosted agents, check
  **Agent Hosting → Default LLM endpoint**.

## Workspace agents

[Configure agent hosting](guide/workspaces.md#choose-a-hosted-tuningagent)
and import a version with approved image digests, or
[connect an external agent](guide/workspaces.md#connect-an-external-agent).
The [Arena transfer guide](guide/workspaces.md#use-an-arena-entry-as-the-site-default)
explains how to test a tournament entry before setting it as the default
for new workspaces.

## GPUs

The platforms run no engines themselves; GPUs come from the clusters and
machines added on **Resources**.

### GPU clusters

On the GPU cluster, with its admin kubeconfig:

```bash
deploy/gpu-cluster.sh                 # --namespace NS to choose the namespace
```

The script creates the namespace engine pods run in (`llm-autotune-runs`), a
ServiceAccount limited to what the platform needs there plus read-only access
to nodes, and `llm-autotune-runs.kubeconfig` holding only that account's
token. All names derive from the namespace, so two platforms can share a GPU
cluster with two namespaces. `deploy/gpu-cluster.sh remove` revokes the
account.

On **Resources ▸ Add GPU cluster**, upload the file, press **Connect**, and
choose which pools or individual nodes to register.
[Check the lease and run preflight](guide/machines.md#check-a-pool-before-tuning)
before using them. **Clusters ▸ Nodes** shows later changes in the cluster.

Runs are launched as **llmservice** by default: each run is an LLMService that
[llm-operator](https://github.com/modelsphere/llm-operator) installs, the
engine chart with the run's recipe, exactly as a production deploy is. The
cluster needs llm-operator (the modelsphere stack installs it; **Connect** says
when it is missing). **Reach runs by** says how AutoTune and LLMBench reach a
run: by its **Service name**, which works only when they run in the same
cluster, or by **NodePort** on a **Public host**, a node address both can
reach. A tag next to it shows where the cluster is, told apart by its
certificate authority (the one in the kubeconfig against the one mounted into
AutoTune's own pod):

- **AutoTune's cluster**: either option works.
- **External cluster**: **Service name** is locked, and NodePort is picked
  for you. A run on that cluster needs an address both platforms can reach.
- **Location unknown**: the kubeconfig has no CA to compare.

The tag appears as soon as a kubeconfig is pasted, before anything is saved.
The
**deployment** (a Deployment and a NodePort Service, no operator) and
**custom** (TuningRun) kinds still work and are deprecated: they take engine
flags and env only, not pd or chart values, and are no longer extended.

For engines reached over the public network (**llmservice** with **NodePort**
selected, or the deprecated **deployment** kind), in **Add GPU cluster** or
**Clusters ▸ More ▸ Edit**, set **Public host** to a node address reachable by both the AutoTune worker
and LLMBench. Enter only the host, without `http://`, a port or a path; the API
server address in the kubeconfig is not necessarily a service entry point.
Set **NodePort** to the exposed port, for example `31080`, to produce
`http://<public-host>:31080`. The platform creates the NodePort Service for
each run: on **llmservice**, a Service of its own named `<run>-np` beside the
chart's (the engine charts take no fixed node port), selecting the same pods
and removed with the run. A public NAT entry must forward that port to the
same node port.

Use `0` for automatic port allocation when running concurrently. A fixed
NodePort is shared cluster-wide and can belong to only one Service, so on a
cluster with a fixed port one run at a time is reachable. The port is handed
out like GPUs. Each run holds it from the moment
it is placed until its Service is confirmed gone, and the next waits in line.
That holds across clusters registered here that are one cluster underneath
(the same API server, or the same public host). A port held by something
outside the platform holds the run too, until it is free; the run names the
Service holding it when it is in the run namespace. A port Service the
platform made for a run that has ended (left behind by a crash) is deleted
when the next run needs the port; it is recognised by the platform's labels
for that run, and nothing else is touched. Fixed ports
must be in the cluster's configured range (normally `30000–32767`). Public host
and fixed port settings here do not override an Operator's endpoint in
**custom** mode. Worker processes adopt edits within the settings cache TTL
(15 seconds) on their next driver lookup; an existing Service keeps its actual
allocated port.

Network paths:

- AutoTune's pods reach the cluster's API server.
- LLMBench reaches the engines: by the Service's in-cluster name (llmservice,
  endpoint dns), or as a NodePort Service on a node's address.
- The agent must reach the configured AutoTune URL ending in `/api/v1`.

Check that the model weights are available at the configured path on each
eligible node.
Engine images that need credentials use the cluster's **Image pull secrets**;
nodes with additional taints need **Extra tolerations** (both under
**Advanced** when adding the cluster, or **Clusters ▸ More ▸ Edit**).

Open a run to see the live engine log. AutoTune stores the tail in the
database after it ends. The worker also saves it every two minutes while it
runs, so a pod that disappears early still leaves its last lines. To
keep complete logs as files, give the platform a ReadWriteMany volume, which
the install script leaves off:

```yaml
# .quickstart/llm-autotune.custom.yaml
runLogs:
  enabled: true
  storageClass: nfs-client
```

### Bare-metal machines over ssh

The worker connects over ssh and starts the engine with `docker run`. Give it
a key:

```bash
kubectl -n llm-autotune create secret generic autotune-worker-ssh \
  --from-file=id_ed25519=$HOME/.ssh/id_ed25519
```

```yaml
# .quickstart/llm-autotune.custom.yaml
worker:
  ssh:
    enabled: true
    existingSecret: autotune-worker-ssh
```

Run the script again. Add the public key to the ssh user's
`~/.ssh/authorized_keys` on the machine (which needs Docker and the NVIDIA
container toolkit), then **Add machine** on **Resources** with its address.
The platform reads the GPU count over ssh; enter it under **Advanced** if it
cannot. Lease the machine with nothing else running on its GPUs; ending the
lease stops only the platform's own containers
([Deploying](deploying.md#bare-metal-machines-over-ssh)).

## Production models

In **Workspaces**, select a target or a Hub track and supply a starting
configuration if needed. When a tournament uses a track, Arena reads the
reference measurement from the track revision.

## Ingress

On a remote cluster the install exposes both UIs on a NodePort of every node
and prints one node's address (`NODE_HOST=<address>` selects another). With
`--port-forward` it forwards them to localhost instead. For a hostname and
TLS, use an ingress; once `publicUiUrl` is set, the script stops managing UI
access.

```yaml
# .quickstart/llm-autotune.custom.yaml
ingress:
  enabled: true
  className: nginx
  host: autotune.example.com
publicUiUrl: https://autotune.example.com       # links other systems send people to
llmbench:
  webUrl: https://llmbench.example.com          # links to LLMBench from AutoTune's pages
```

```yaml
# .quickstart/llm-bench.custom.yaml
ingress:
  enabled: true
  className: nginx
  hosts:
    - host: llmbench.example.com
      paths: [{path: /, pathType: Prefix, service: frontend}]
```

## Replay datasets

A Replay workload sends recorded production requests, which LLMBench collects
from a VictoriaLogs store of the gateway's request logs
([Datasets](guide/datasets.md)). Run the install again with the store's
address, as LLMBench's pods reach it:

```bash
VICTORIALOGS_URL=http://victorialogs.logging:9428 deploy/quickstart.sh
```

This turns on LLMBench's dataset collector and its datasets volume, and sets
the address the dataset form starts from (`llmbench.victoriaLogsUrl`; without
it, the form starts from `http://victorialogs.logging:9428`). The script
remembers the address for later runs. An admin can also change the address
later on the [Settings](#settings) page, without running the install again.

The datasets volume is shared by LLMBench's backend, workers and collector.
On a cluster with one node the node's disk is enough; with more, set a
ReadWriteMany storage class as `datasets.storageClass` in
`.quickstart/llm-bench.custom.yaml`. Credentials for the store, if it needs
them, go in `datasetBuilder.auth` there.

## Other datasets

The default benchmark needs no dataset: LLMBench's throughput sweep generates
its prompts. Academic suites and replays of captured traffic files need a
datasets volume on LLMBench (`datasets.enabled` in
`.quickstart/llm-bench.custom.yaml`); see LLMBench's
[deploying guide](https://github.com/modelsphere/llm-bench/blob/main/docs/deploying.md#storage)
and [replay datasets](https://github.com/modelsphere/llm-bench/blob/main/docs/replay-datasets.md).
Academic suites are downloaded from Hugging Face; nothing else LLMBench runs
needs internet access.

## Deploying a winner

In **Workspaces → Results**, [check the final measurement](guide/workspaces.md#read-the-outcome).
Use the linked job to verify the exact configuration, image and weights path
before applying the result to your serving deployment.

## The operator

To have runs reconciled by the TuningRun operator instead of created as
Deployments, install it ([operator/INSTALL.md](../operator/INSTALL.md)) and set
`operator.enabled: true`.

## Uninstalling

`deploy/quickstart.sh down` removes both releases and their data. The next
`deploy/quickstart.sh` installs from scratch with new passwords and still
applies the `*.custom.yaml` files. `deploy/demo.sh down --kind` also deletes
the demo's kind cluster.
