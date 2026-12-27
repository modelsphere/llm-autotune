[User guide](README.md) › **Workspaces**

# Tune a model in a workspace

A workspace gives one agent a target, a starting configuration and a resource
budget. The agent chooses configurations to try. Each measurement is a **job**.
A job can have several **runs** if the system retries an interrupted attempt.

## Start a workspace

1. Open **Workspaces → New workspace**. Enter a published Baseline Hub track
   slug and choose **Load track**. Verify the tuning revision and starting
   config. For an independent target, choose **Find IDs by model**. Select a
   model and target, review the revision, GPU type and benchmark, then choose
   a start config. **Use these IDs** pins the displayed target revision.
   The picker lists up to 50 recent configs under each of the model's names.
   You can also enter both IDs directly. A manually entered target ID uses
   the latest revision when you create the workspace.
2. In **Grant**, choose the node count, GPUs per node and time limit. Selecting
   candidate nodes restricts where the scheduler can place the job. All
   requested nodes must fit in one eligible GPU pool. Multi-node jobs require
   an SSH Docker pool. For a pool with explicit groups, include every node of
   a matching group in your selection or leave the node list empty.
   If all suitable nodes are busy, you can still queue the workspace.
3. Select an active agent version and check its parameters. For an external
   agent, arrange to run it yourself and connect it with a workspace token.
4. Review the request. If you edit the JSON directly, the form locks and only
   the JSON is submitted. Rebuilding from the form discards manual edits.
5. Create the workspace. **Confirm & Start** queues the GPU request. To
   review a plan first, choose **Request a plan** if the agent offers it.
   Planning can spend model tokens. It does not reserve GPUs. For an external
   agent, connect it as described below.
6. If you requested a plan, answer any blocking questions in **Messages**.
   Review the search datasets and tuning controls. You can edit the plan
   before **Confirm & Start**. Auto-refresh keeps your local edits. They are
   sent only when you confirm, so copy them before leaving or reloading the page.
   If the agent submits a different plan, review the latest one before starting.

A job in **Health check** is still validating the inference service. It may
be answering sanity questions after the engine starts. The time next to this
step is time spent in the current gate. The run drawer shows the duration of
the whole attempt. The benchmark starts after the checks pass.

If the track changed during setup, reload it and review the new revision,
start config and eligible nodes before creating the workspace. Use **Refresh**
to retry loading agents or pools without leaving the form.

If the connection drops during creation, retry the unchanged request in the
same tab. This reuses the original request key. A lost confirmation response
triggers a status check. If that check fails too, use **Refresh** before
retrying **Confirm & Start**. A workspace in `waiting` has already queued its
allocation.

## Connect an external agent

The workspace owner can choose **External agent token** in the workspace
header, then **Generate token**. Each new token immediately revokes its
predecessor. Keep the dialog open until you have copied the token into the
external agent's secret store. Use it as `AUTOTUNE_TOKEN` with the displayed
`AUTOTUNE_API` and `AUTOTUNE_WORKSPACE`. The agent needs network access to
that API. Keep tokens out of configuration files, shell history and logs.

The dialog cannot recover an earlier token. If the connection drops during
generation, you can generate a replacement and update the external agent.
Stopping the workspace revokes its token. Hosted agents connect automatically.

### Run the external reference agent

Use a dedicated workspace configured for an **external** agent with no
briefing step. The [minimal script](../../agents/minimal/agent.py) uses
Python 3.9+ and the standard library. Its [example
manifest](../../agents/minimal/agent-v2.yaml) is for hosted containers.
For a local run, export the three variables from the token dialog in the
agent's environment and run this command from the repository root.

```sh
python3 agents/minimal/agent.py
```

Use a single process for this workspace. The script waits until the owner
confirms and the allocation is running. It measures the starting config
and any extra IDs in `agent.params.configs`, then asks for a fresh final
check of the best qualified mean. If verification fails it can check the
runner-up. It asks the workspace to stop even if neither passes. The script
uses real measurement time on the assigned GPUs and makes no LLM calls.

If disconnected, restart the same command with the same workspace and
unchanged parameters. It replays the measurement keys and inspects existing
verification results. After a pause, it replaces interrupted jobs once the
allocation resumes. If the workspace has stopped, check **Results** as the
owner. A verified log line names the final job and value. The search mean
can differ.

## Check progress

| What you see | What to check |
|---|---|
| **Waiting for resources** | Look for a queue position or a reason next to each blocked node. A busy node can become available. A missing model or incompatible label needs attention. |
| **Allocated** | Check the assigned nodes, GPU counts and deadline. Search and final checks share this allocation. |
| Heartbeat warning | The first heartbeat may still be missing, or an agent that was connected may have stopped responding. Check **Agent Logs** for hosted agents. External agents keep their own logs. |
| **Queued for retry** | A previous attempt ended. The scheduler has queued another attempt for the same job. |
| Failed job | Open **Measurement jobs** and inspect its failure reason. Select a **Run #** to see its logs, launch configuration and checks. |
| **Resources released** | The workspace no longer holds those GPUs. Its historical runs remain available. |

Open **Events** for the latest decisions and lifecycle changes. A job number
opens its measurement history. Close the job filter to see all measurements.
The list excludes deployment jobs. If a read fails, refresh after the service
recovers. A log read error can occur even when the engine produced output.

## Talk to the agent

Open questions appear first in **Messages**. Use **Reply** on a question to
keep your answer attached to it. If someone already answered, the draft
stays in the composer. To send a separate message, close the reply tag and
choose the intended message type.

When the connection drops during delivery, retry the unchanged draft in the
same tab. The server can recognize the earlier request and return the original
message. Check the thread before rewriting a message or reloading the page.

**Pause** cancels measurements in progress, including a final check, and
releases resources. **Resume** queues a new allocation for the remaining
time. The agent must request any interrupted final check again. In a managed
Arena workspace, the tournament controls the lifecycle and disables human
steering.

## Retry a measurement request

When writing an agent, send a distinct `Idempotency-Key` of up to 128 characters
for each new measurement or deployment. If the response is lost, repeat the same
request with the same key and credentials to retrieve the original job. Use a
fresh key for an intentional repeat, even with an identical configuration.

If the response to a final declaration was lost, read the result first. A repeat
for the same running check or the current verified final returns that check.
Declaring a failed result as `final` again starts a fresh check and consumes
budget. When the platform reserves time to verify your `best`, it can retry
infrastructure interruptions within the same job. A terminal failure remains
visible until you explicitly request another check. During the reserve, a
different, unchecked `best` gets its own verification.

## Read the outcome

**Results** separates search statistics from the final check. An agent must
declare a final configuration and pass its verification before the workspace
has an official result. Click the **Job #** on the final check for the
underlying attempts. A successful run alone does not establish qualification.

In an ordinary workspace, choose **Config #** in the header for the starting
recipe or in **Results** for a measured recipe. Check the configuration hash
and copy or download the Recipe YAML. Mounted files appear as paths, sizes and
hashes. To retain their contents, reuse the config ID on this installation or
send the verified result directly to Hub. Review environment variables and
inputs before sharing a recipe.

For an independent workspace created from a Hub track, choose **Send to Hub**
after verification. Hub remeasures the configuration on the currently
published revision. Compare **Tuning revision** and **Track revision at
hand-off** if the track has changed. The Hub entry records the new
measurement and score. If the response is lost, the page checks the
receipts once. Choose **Refresh** if the status remains unclear. After an
explicit rejection, fix the reported issue and choose **Retry hand-off**.
For tournament evaluations, follow the
[Arena handoff](arena.md#review-a-result) instead.
