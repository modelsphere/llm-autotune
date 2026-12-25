# Accelerators in Campaigns

## Use one Kubernetes connection for several resources

A Cluster ID identifies a scheduling configuration. Several Cluster IDs can
share one encrypted kubeconfig. Keep separate configurations for devices with
different resource names, product label keys, runtime classes or placement
rules. An NVIDIA cluster can already contain many GeForce and datacenter models.

1. In **Resources → Clusters**, connect the first resource with a scoped kubeconfig.
2. Choose **Add GPU cluster → Reuse a saved connection**. Review detected resource
   names, product label keys, node names and allocatable counts. Use Advanced for a
   custom device plugin, scheduler, runtime class, selector or tolerations.
3. Give the new configuration its own name and connect. Register nodes or product
   pools separately, then decide which machines to lease. A product pool still
   selects the exact original Kubernetes label.

Discovery suggests common NVIDIA, Ascend and AMD label keys and the saved
configuration's own key. Counts come from the selected extended resource in
`status.allocatable`. A device plugin may expose multiple allocation modes for
one physical device. Choose the intended resource and avoid double registration.
The preview shows allocatable counts. Readiness, free capacity and leases are
checked separately. A supported name alone creates no machine or capacity.

### API and Console integration

An administrator can read `connection_id` on the existing `GET /api/clusters`
response. Ambient and in-cluster credentials have no reusable ID. For a preview,
call `GET /api/clusters/{cluster_id}/accelerators` on the original configuration.
The endpoints for preview and reuse require administrator privileges.

For example, an authorized client can submit this body to `POST /api/clusters`
using the connection ID returned by the server.

```json
{
  "name": "site-ascend",
  "connection_id": 41,
  "namespace": "tuning",
  "gpu_resource": "huawei.com/Ascend910",
  "gpu_product_label": "accelerator/huawei-ascend910",
  "runtime_class": ""
}
```

Omit the kubeconfig when reusing a connection. AutoTune rechecks that it can
see nodes with both a positive resource count and a product label. A failed
check rolls back the new configuration. The response includes its own new
Cluster ID. Console can keep mapping each Swiss site and resource name to
that ID and continue using the existing nodes, pools and lease endpoints.

Updating the kubeconfig through `PUT /api/clusters/{cluster_id}` rotates it
for all configurations on that connection. Shared rotations check access to
nodes and each configured namespace before committing. The API invalidates
affected clients and the worker picks up changes on its settings cache refresh
(up to 15 seconds). Deleting one configuration retains the credential until
the last reference is removed. Configure a separate connection to use another
context or independent permissions.

Migration `038_cluster_connections` reserves one ID per existing upload and
preserves the original columns during rolling upgrades. Wait for all API and
worker pods to finish upgrading before sharing or rotating credentials. First
reuse or rotation moves the old ciphertext into the connection row. Existing
uploads remain independent even if their contents happen to match. A downgrade
copies the current encrypted credential to each referencing configuration.

## Hardware identity and optional product aliases

The API, workers, Kubernetes node probe and SSH probe share the same resolver.
Examples include the following mappings.

| Product or device name | Baseline card type |
| --- | --- |
| NVIDIA-GeForce-RTX-3060 or RTX 3060 12GB | RTX3060 |
| NVIDIA GeForce RTX 3060 Ti | RTX3060TI |
| NVIDIA-GeForce-RTX-3090 | RTX3090 |
| NVIDIA GeForce RTX 3090 Ti | RTX3090TI |
| NVIDIA-L40S | L40S |
| NVIDIA RTX A6000 | RTX-A6000 |
| NVIDIA RTX 6000 Ada Generation | RTX-6000-ADA |
| Ascend-910B3 | ASCEND-910B3 |
| 910B4-1 | ASCEND-910B4-1 |
| AMD Instinct MI300X | MI300X |

The built-in list covers compute, workstation, desktop and mobile products.
A new device with a usable product label receives a stable `RAW:` identity.
Its registered machine can have an exact baseline even when the platform
lacks architecture metadata. Only hardware-independent tuning recommendations
apply in that case. Product identity does not establish memory capacity,
topology, driver or engine compatibility. Check those requirements separately.

`GET /api/machines/gpu-types` lists built-ins and identities seen on machines
or saved baselines. Recipe clients can supply one `product` query parameter
per `requires.gpuProduct` entry, for example
`GET /api/machines/gpu-types?product=NVIDIA-L40S&product=Ascend-910B3`.
The additional `products` array preserves input order. Each item has
`product` and `gpu_type`. An unresolved product returns JSON null. Surface it
to the operator and require a choice when multiple distinct types match.
Never convert an unresolved recipe product into an empty baseline type.

An empty baseline card type explicitly applies to any card. Exact matches
take precedence. The leaderboard reports a gain only for matching, nonempty
run and reference identities. Refresh machine capacity after a label change.
Existing baselines and historical snapshots retain their saved identities.

### Site-specific spellings

Most sites can leave `gpuAliases` empty. For an unusual label, add a values
overlay such as `gpu-aliases.yaml` and include it in the site's Helm upgrade
with `-f gpu-aliases.yaml`.

```yaml
gpuAliases:
  lab-gaming-12g: RTX3060
  lab-gaming-24g: RTX3090
  Huawei-910-B3: ASCEND-910B3
```

Keys match the entire product label after folding case, spaces, hyphens and
underscores. The target is a built-in type or an explicit discovered `RAW:`
identity. Canonical names cannot be redirected. Conflicting normalized keys
and unknown targets fail startup. Rules apply to every cluster using this
installation. The Helm ConfigMap change restarts the API and worker.

Outside Helm, set `AUTOTUNE_GPU_ALIASES` to a JSON object or point
`AUTOTUNE_GPU_ALIASES_FILE` at a YAML file containing the mapping directly
(without the `gpuAliases` wrapper). Give both processes the same settings
and restart them. Refresh the affected machines and review any baselines
recorded under older identities.
