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
| **succeeded** | measured; its score is on the leaderboard |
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
| `bench_preflight` | neither | LLMBench could not reach the engine's endpoint |
| `terminated` | neither | stopped deliberately: a stop request or the window closing |
| queued again | neither | the campaign was stopped or paused while this run was going; its config runs again on the next start |
| `unknown` | neither | no known pattern in the log; read it |

## Diagnosing a failure

Open the run's details:

- **The top line**: its status, the kind of failure, how long it took, its
  GPUs, its endpoint and its LLMBench submission.
- **The error** gives the platform's explanation.
- **The score** it was ranked on, whether it held the redlines, and the
  metrics the objective names. Its swept parameters are below; the full
  config, the engine command, the launch command and every metric are folded
  away underneath.
- **Captured log** has the engine's output, ending where it failed (for an
  active run, the log so far). **Download** saves it. If the engine crashed
  and restarted, the log from before the restart comes first. A run with no
  log says why, such as a run stopped before its engine was launched; the
  campaign's **Logs ▸ Activity** shows what happened to it.

![A run's details](images/campaign-run-drawer.png)

A failure on every candidate is rarely caused by the configs; it is usually
the image, the model path or the machines, and the campaign's
[pre-flight checks](running-campaigns.md#pre-flight-checks)
usually identify it. Fix it, then press **Re-run *N* failed configs** on the
campaign. See also [Troubleshooting](troubleshooting.md).

---

← [Baselines](baselines.md) · [User guide](README.md) · Next: [Account, users and API keys](account.md) →
