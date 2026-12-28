[User guide](README.md) › **Runs and failures**

# Runs and failures

A **run** is one execution attempt. A job can have multiple runs after
an infrastructure retry. **Runs** lists recent attempts, newest first.
Select a row to inspect its status, configuration, results and logs.
For a job, the displayed actor can be an agent or a service key.

Open a **Job #** link to filter by job. Older campaign links open the
matching attempts here, including the run drawer when a run is specified.
Remove the scope tag or choose **Runs** in the menu to return to all recent
attempts. **Refresh** updates the current list and its available actions.
For job attempts, **Config** shows the stored recipe when there is no
separate set of engine arguments.

## Check one job

To measure a single configuration outside a workspace, open `/api/docs`
and find `POST /api/v1/jobs`. Supply a saved config ID, a locked benchmark
and a pool or candidate nodes. Replace the sample values with those on
your installation.

```json
{
  "config": "27",
  "benchmark": "native-smoke",
  "model_path": "/models/qwen",
  "pool": "gpu-lab",
  "nodes": ["box-1", "box-2"],
  "nodes_count": 1
}
```

The example uses a benchmark with its own verdict. Omit `target` for that
case. For a **measurement-only** benchmark, use its slug and add a saved
target to the same request so AutoTune can evaluate the measurements.
For example, a Track may publish these values.

```json
{
  "config": "27",
  "benchmark": "track-bench",
  "target": {"id": 6, "revision": 2, "track_revision": "07d3178e05514154"},
  "model_path": "/models/qwen",
  "pool": "gpu-lab"
}
```

From `GET /api/v1/hub/tracks/{slug}`, copy `target.id`, `target.revision`
and `current_revision_id` into the request's `target.id`, `target.revision`
and `target.track_revision`. The last field guards against a stale page.
Copy `target.benchmark.id` and `target.model_path` to `benchmark` and
`model_path`. A standalone target only needs its positive integer ID and
revision from `GET /api/v1/targets/{id}`. Use its exact locked benchmark
and the model path saved when creating it. Keep a copy of that path because
the public target response omits it. Respect its GPU type and any Track pool or node restrictions.
Use a [workspace](workspaces.md) when search and final checks use
different benchmarks.

If submission fails, check `error.problems[].path`. HTTP 422 indicates
missing or incompatible arguments. HTTP 404 can indicate an unknown target
or revision. On HTTP 409 refresh the publication and check the benchmark
and idempotency key. A retry of the original request returns its original
rules. To correct the target on a previous submission, use a new key.
A legacy job with `evaluation_rules_missing` needs a new submission.

For a standalone BFCL benchmark, optionally supply
`"bfcl_sweep": {"min": 1, "max": 8, "points": 5}`. This freezes the
concurrencies `[1, 3, 5, 6, 8]` for this submission. Omit the field or
pass `null` to keep the benchmark defaults. Inspect
`benchmark_pin.bfcl_concurrency_grid` for an override. Use a new key
when changing it. The job API rejects raw grid fields and `extra_params`.

The queued job's `benchmark_pin` records the accepted benchmark hash and,
for managed measurements, the target revision and rules. The top-level
`benchmark_hash` comes from the result and may be empty while queued.

A job with status `done` finished measuring. For standalone measurement-only
jobs, check `qualification.status` for the recorded decision under the pinned
target rules. `qualified` means the configuration met the requirements,
`unqualified` means it fell short, and `undetermined` means there was no
conclusive decision. Missing readings can leave a result undetermined.
`qualification.reported_concurrency` lists the selected concurrency for each
module that recorded one. A concurrency can occur at more than one point.
If `qualification` is absent, for example on older jobs without a matching
receipt, do not infer a pass from completion.

| Workload | How the module's concurrency is selected |
| --- | --- |
| GuideLLM grid with `slo_best` (default), BFCL grid | Among valid points meeting the module's limits, take the highest total TPM. Lower concurrency wins a tie. |
| GuideLLM grid with `fixed` | Use only `fixed_level`. |
| GuideLLM grid with `peak` | Take the highest total TPM before checking the limits. |
| GuideLLM `auto` | Use only the final confirmation point. Search probes cannot substitute for it. |
| Fixed BFCL | Measure at the configured number of simultaneous cases. |

Ranking reads the configured metric **at the selected point**. For example,
if two eligible points have total TPM of 9,600 and 7,200 and output TPM of
3,000 and 6,000, the grid selects the first point. A target of output TPM
then reads 3,000. The other point's higher output TPM does not change the
selection. Check the recorded qualification for the entire job separately.

The saved configuration sets the total GPU request. For example, a four-GPU
configuration on one node needs one candidate with at least four GPUs. Two
two-GPU candidates cannot satisfy that request. When using a supported
two-node gang, set `nodes_count` to 2 and check that each node can provide
two GPUs.

If specified, `max_gpus` caps the total across all nodes. The optional
`cards` and `cards_per_node` fields assert the expected total and per-node
counts. The older `cards_per_run` and `min_cards` fields are aliases of
`cards_per_node`. A conflicting request or an incompatible registered
node group returns HTTP 422. Check `error.problems[].path`, correct the
configuration or placement and submit again. A compatible node that is
currently busy can still accept queued work.

Provide an `Idempotency-Key` when submitting. If the response is lost, retry
the same request with the same key. A change to the saved config, benchmark,
model path, time limit, sharing setting, target revision or BFCL grid can
return HTTP 409. Check the field in `error.problems` and inspect the original
job. Use a new key for any new measurement, including a change of pool or
nodes. Retrying a key never edits the original job.
For a returned job ID of 42, open `/runs?job=42` or select **Job #42** on
a run. The summary above the attempts uses `GET /api/v1/jobs/42`.

- **Queued** can appear before any run exists. **Queued for retry** means
  the platform is already arranging another attempt. Check the job status
  before submitting again, even if the newest run says **failed**.
- **Failed** shows the job's reason and message when available. A job can
  fail before launch, in which case there is no run log. For an engine
  failure, open the latest attempt and inspect its captured log.
- **Candidate nodes** restrict where the job can run. Two candidates for
  a one-node job are alternatives. **GPUs requested in total** is the
  configuration's total request across all nodes, when recorded. Open a
  run to check the node and GPU indices recorded for that attempt.
- Expand **Metrics** for the operating point reported by each module.
  `output_tpm` is the total output tokens per minute. When present,
  `output_tpm_per_gpu` already accounts for GPU count. **Partial results**
  can change before the job finishes. For qualification and final checks
  on workspace jobs, open the linked [workspace](workspaces.md).

Run status filters narrow the attempts in the table. The summary continues
to show the job's own status. Use **Refresh** to update both.

### Stopping work

Check the job or campaign and the run ID in the confirmation dialog.
Stopping a job's run cancels the **whole job**. The worker tears down the
engine on its next tick. A Workspace may retain its allocation for further
jobs. For a legacy campaign, stopping a run ends that attempt. Stopping the
campaign can queue interrupted configurations again.

The owner or an administrator can stop an active attempt. A pending stop,
a completed attempt or a managed evaluation disables **Stop**. Use the
originating plugin for plugin jobs. Administrators can handle older jobs
without a recorded owner. If your permissions change while this page is
open, refresh the list before retrying.

## A run's life

| status | what is happening |
|---|---|
| **pending** | placed, and waiting to start: for free GPUs, the cluster's node port or its image ([Waiting in line](running-campaigns.md#waiting-in-line)) |
| **launching** | starting the engine: on Kubernetes, creating the pod and pulling the image |
| **waiting ready** | the engine is loading the model; the platform waits until it answers |
| **health check** | the service answers a probe, warms up and runs any configured sanity questions. Reasoning models can spend several minutes here |
| **benching** | LLMBench is sending the workload |
| **serving** | (policy campaigns) the engine is up and held for the policy to use |
| **succeeded** | the attempt finished successfully. Check the job or workspace for the measurement outcome |
| **failed** | something went wrong; **Failure** says what kind |
| **stopped** | stopped by a user, a lease ending or the window closing |

Model loading usually takes longest. A run that does not become ready within
the campaign's model load limit (2 hours unless the campaign sets another)
fails as `ready_timeout`.

## Kinds of failure

Some failures are caused by the config and repeat on every attempt; others
are caused by the machine, the network or the registry. The platform handles
them differently:

- **Config failures** are recorded as the config's result and not retried. A
  policy receives them and can avoid that region.
- **Infrastructure failures** are not held against the config. The candidate
  is retried on a new placement, up to three attempts.

| failure | cause | usually means |
|---|---|---|
| `oom` | config | out of GPU memory: lower `mem_fraction_static` or `max_running_requests`, or use more GPUs |
| `bad_config` | config | the engine refused a flag or value (`unrecognized arguments`, `invalid argument`) |
| `model_load` | config | the weights could not be loaded: wrong path, or not a model the engine supports |
| `ready_timeout` | config | the engine never became ready in time |
| `nccl` | config | GPUs could not talk to each other (multi-GPU or multi-node) |
| `segfault` | config | the engine crashed |
| `benchmark_not_passed` | config | the benchmark ran but the engine failed it |
| `image_missing`, `image_pull` | infrastructure | the image name or tag is wrong, or the nodes cannot reach the registry |
| `mount_failed` | infrastructure | the model path does not exist on that node |
| `unschedulable` | infrastructure | no node has free GPUs right now; the run waits |
| `unplaceable` | infrastructure | no node can ever take it, such as more GPUs than any node has |
| `port_conflict`, `gpu_busy` | infrastructure | something else held the port or a GPU at launch |
| `ssh_timeout` | infrastructure | an ssh machine did not answer |
| `killed_externally`, `gone`, `orphaned` | infrastructure | the container was removed outside the platform |
| `crash_loop` | neither | the engine keeps crashing at start with no recognized cause in the log; read the log |
| `health_check` | neither | it came up but answered wrongly |
| `bench_preflight` | neither | LLMBench refused the endpoint, benchmark, submission identity or protocol |
| `submission_unknown` | neither | Acceptance could not be confirmed. [Check LLMBench before retrying](troubleshooting.md#runs-fail) |
| `terminated` | neither | stopped deliberately: a stop request or the window closing |
| queued again | neither | the campaign was stopped or paused while this run was going; its config runs again on the next start |
| `unknown` | neither | no known pattern in the log; read it |

## Diagnosing a failure

Open the run's details:

- **The top line**: its status, the kind of failure, how long it took, its
  GPUs, its endpoint and its LLMBench submission.
- **The error** gives the platform's explanation.
- **Results** lists the checks and metrics recorded on this attempt.
  Expand a metric count to inspect the recorded values.
- **Captured log** has the engine's output, ending where it failed (for an
  active run, the log so far). **Download** saves it. If the engine crashed
  and restarted, the log from before the restart comes first.

![A run's details](images/campaign-run-drawer.png)

If multiple configurations fail, check the image, model path and
[resource pool](machines.md#check-a-pool-before-tuning) before submitting
another job. See also [Troubleshooting](troubleshooting.md).

---

← [Baselines](baselines.md) · [User guide](README.md) · Next: [Account, users and API keys](account.md) →
