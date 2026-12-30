[User guide](README.md) › **Workspaces**

# Tune a model in a workspace

A workspace gives one agent a target, a starting configuration and a resource
budget. The agent chooses configurations to try. Each measurement is a **job**.
A job can have several **runs** if the system retries an interrupted attempt.

## Choose a hosted TuningAgent

If the desired version is already active, [start a workspace](#start-a-workspace)
and verify the agent name, version, owner and parameter values. A site default
preselects a specific release with its saved parameters for new workspaces.
You can change the selection before creating the workspace.

1. Check the installation with your administrator. The agent pod needs a
   Kubernetes cluster, storage for any declared mounts and an AutoTune URL
   ending in `/api/v1` in the hosting configuration. Check **Agent Hosting →
   Default LLM endpoint** for a streaming, tool-capable model that reports
   usage. The GPU pool selected below runs your measurements separately.
2. Copy the [two-container manifest](../../agents/multi-container-v2.yaml).
   Set a name you own and a version. Replace both example images with the
   approved runtime and sandbox digests from the same build. Leave the
   credential bindings intact. The [offline validator](../../agents/validate_agent.py)
   checks the file without pulling either image.
3. On an Arena site, use **Manage agents** to import the YAML or JSON if
   you have permission. On a standalone site, administrators can import it
   under **Settings → Agent Hosting**. Importing registers the version.
4. Refresh the workspace form and check the request preview. The two-container
   example sets `llm_max_tokens` to 8,192 for the instance. Its template
   default is 4,096. Selecting a template alone uses its declared defaults.

### Use an Arena entry as the site default

As the entrant or an administrator, export the **instance** from the tournament
enrollment list to include the parameters used in the competition. The Agents
page exports the template. Both downloads support YAML and JSON.

1. Verify each image and make it available to the destination cluster. Preserve
   the registry manifest digest for every container. If the registry changes,
   update the repository paths in a copy and keep the original for audit.
2. In the destination site's **Settings → Agent Hosting**, import the instance.
   Check all image references and parameters. Test the exact version in an
   isolated ordinary workspace first. Some entry points only support Arena.
   Supply local hosting credentials and LLM settings separately.
3. Record the previous selection. Choose **Set as workspace default**. Sign in
   as a regular user and verify the version and parameters in a new workspace.
   The API also uses this selection when `POST /api/v1/workspaces` omits `agent`.
   Existing workspaces keep their original settings.
4. Reapply the previous selection to roll back. **Restore automatic selection**
   picks the latest eligible active `tuning-agent`. New imports and self-service
   registrations are excluded from automatic selection. If no eligible version
   exists, select one explicitly.

In this example the administrator reviews two images and the entry values
before applying the default. The workspace starts with the same values,
including zero and false.

![Reviewing the imported version and both images](images/agent-import.png)

![The new workspace preselects the same entry](images/agent-default.png)

If an import fails, the current default stays in effect. The form clears the
previous draft so it cannot be applied by mistake. If the same version refers
to different images, verify the original manifest and the registry mapping.
Use a distinct version for a different build. Before saving, check the selected
version, images and parameters.

![A version conflict leaves the default unchanged](images/agent-import-conflict.png)

See the [manifest and API guide](../../agents/README.zh.md) for validation,
offline image transfer, overrides and archiving.

For new hosted workspaces, including Arena checks and runs, inspect
`GET /api/v1/workspaces/{id}`. The `agent.images` object maps container names to
the image references declared at creation. The `agent.digest_map` object includes
only explicit pins in `sha256:<64 hex digits>` form. The legacy `agent.image`
field describes the first container. Older workspaces may lack both maps.
Use the registered kind and version to inspect their pod definition. To verify
what actually ran for a mutable tag, consult the cluster's runtime records.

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
   This also applies when importing a start command or creating a target.
   Setup checks the node size, pool quota and topology. On Kubernetes the
   free card count is a snapshot. The scheduler refreshes it before allocation.
   If Setup reports missing capacity or a failed probe, ask an operator to
   refresh the node and retry the failed step.
   **Max active deployments** limits concurrent deployments. **LLM tokens (M)**
   sets the workspace budget in millions of tokens, so `0.1` means 100,000 tokens.
   To try at most two new configurations over the whole workspace, enter `2`
   in **New config limit**. A note to the agent alone does not enforce this limit.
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

### Limit new configurations

Leave **New config limit** blank to omit the cap, or enter `0` to use only
the starting configuration. In the JSON request, omit `grant.max_candidates`
or supply a non-negative integer. Check any prefilled value before submitting.

Each distinct new configuration counts once when accepted, even if a job
later fails or is cancelled. The starting configuration, repeated uses and
independent final checks do not consume slots. The count spans the entire
workspace, including pauses and restarts. For capped workspaces, **New configs
used** shows the count and limit. For example, `1 / 2` leaves room for one
more distinct configuration.

### Planning and usage

For a metered hosted agent, only the owner can request a plan. The request
starts a 15-minute window for model calls while the plan is being drafted.
Calls count against the same token and cost limits as tuning. The platform
also checks a 128,000-token ceiling for planning. These checks run before
each request, so the last response can take the total above a limit.

The window includes hosted agent startup. **Pending** means the platform
is waiting for a ready pod. Even a ready pod can still be waiting for its
first agent heartbeat. Neither status tells you whether a model call has
started. Check the displayed token usage and deadline. If Pending persists,
ask your administrator to check cluster capacity and pod quotas. For image
or container startup errors, share the workspace ID and the displayed
category with your administrator. **Confirm & Start** requests GPUs even if
the agent is still waiting to start. Resolve hosting errors first.

Requesting the same plan again keeps the original window and usage. The
agent waits once it submits the plan. If the planning window or its extra
token limit runs out first, choose **Confirm & Start** to skip review
while the workspace has budget left, or **Stop** to cancel. If the whole
workspace budget is exhausted, stop and create a new workspace with a
sufficient budget. Refresh the page to check the current state.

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

Open questions from the agent appear first in **Messages**. Use **Reply** to
keep your answer attached to it. If someone already answered, the draft
stays in the composer. To send a separate message, close the reply tag and
choose the intended message type.

For a new message, check the type before you send. The composer initially
selects `query` if available and remembers your choice while the page stays
open. In an interactive TuningAgent workspace, all three types can use model
tokens.

| Type | When to use it | Where to look |
|---|---|---|
| `query` | Ask a read-only question about the run. | Look in **Messages** for an `answer` referencing your question number, such as `answer ↪ #12`. |
| `steer` | Give instructions for the next trials. This can restart tuning after a final check and use GPU time. | Check **Measurement jobs** and **Artifacts & Transcript** for changes. |
| `review` | Ask a reviewer for feedback on the search. The agent receives the suggestions too. | Select **View reviews** to filter **Events** to `agent.review`. Check the focus and time in the event data. |

Use **Shift+Enter** for a new line and **Enter** to send. Keep each message
within 4,000 characters, the amount delivered in a workspace message event.
A saved message confirms receipt by the platform. Use **Refresh** to check
for a reply. If a question remains unanswered, check the agent heartbeat,
model budget and logs. A hosted agent may be offline before it starts or
while the workspace is paused.

When the connection drops during delivery, retry the unchanged draft in the
same tab. The server can recognize the earlier request and return the original
message. Check the thread before rewriting a message or reloading the page.

**Pause** cancels measurements in progress, including a final check, and
releases resources. **Resume** queues a new allocation for the remaining
time. The agent must request any interrupted final check again. If an action
times out, refresh and check the latest status before retrying. In a managed
Arena workspace, the tournament controls the lifecycle and disables human
steering.

### Resume messages and events over the API

Poll `GET /api/v1/workspaces/{id}/messages` and `GET /api/v1/workspaces/{id}/events`
separately. Save the last processed ID for each feed. While `next_cursor` is
present, pass it as `after` to get the next page. After the last page, keep
the last processed ID for your next poll. An empty page does not reset it.
Both routes accept `cursor` as an alias for older clients. Conflicting
positions return HTTP 422. Keep filters constant while resuming a feed.

Job events use `GET /api/v1/jobs/{id}/events?cursor=...`. Each endpoint
returns JSON. The workspace results endpoint accepts a `dataset` filter.
Sort the returned results and apply any minimum run count in your client.

## Retry a measurement request

When writing an agent, send a distinct `Idempotency-Key` of up to 128 characters
for each new measurement or deployment. If the response is lost, repeat the same
request with the same key and credentials to retrieve the original job. Use a
fresh key for an intentional repeat, even with an identical configuration.

HTTP 409 with `state_conflict` and a problem at `/config`, `/dataset` or
`/cards` means the key already refers to a different launch, search dataset
or deployment size. Check the original job before submitting again. A rejected
edit uses no candidate slot. An ID and an inline edit that resolve to the same
saved configuration count as the same launch. Each kept deployment has its
own benchmark keys. A retry never updates annotations on the original job.

## Verify a specific configuration

Open **Results** to inspect the search results. The guide link appears for
the owner or an administrator when a regular workspace is running, results
are available and no final check is underway.

![Two qualified search results and the link to the verification guide](images/workspace-final-guide.png)

In an ordinary running workspace, the owner or an administrator can request
verification through the API using their own credentials. The agent can use
its workspace token. A `steer` message leaves the choice to the agent. If you
need an exact choice, coordinate with the agent first. A direct API request
does not pause the agent or prevent later choices. In a managed Arena
evaluation, only the assigned agent can make a declaration.

1. Read `GET /api/v1/workspaces/{id}/results`. Find the row with the search
   job in `jobs`, then confirm its `config.id`, `dataset` and `decisions`.
   Several jobs can share one row. For example, if jobs 1 and 2 both belong
   to row 1, use row 1 for either job. Row 2 could be a different config.
2. Send `{"as":"final"}` to
   `POST /api/v1/workspaces/{id}/results/{row_id}/declare`. Use the row's
   top-level `id` from step 1. The job ID and `decisions[].result_id` identify
   different records. A `best` declaration only marks a preference.
3. Read `GET /api/v1/workspaces/{id}/results/{row_id}`. Check `final_check.job`
   and `final_check.status`. While one check runs, a new request for another
   configuration returns HTTP 409 (`state_conflict`). Wait for it to finish
   before choosing again. Only a passing check can replace the current final.

If the response to a final declaration was lost, read the result first. A repeat
for the same running check or the current verified final returns that check.
Declaring a failed result as `final` again starts a fresh check and consumes
budget. When the platform reserves time to verify your `best`, it can retry
infrastructure interruptions within the same job. A terminal failure remains
visible until you explicitly request another check. If there is no running or
verified final, the platform can check a new `best` during the reserve.

## Read the outcome

**Results** separates search statistics from the final check. The platform
can also schedule verification of a declared best near the deadline. Look
for **Final check passed** and click the final **Job #** to check the independent
measurement. A successful run alone does not establish qualification.

If verification is running, open the linked **Job #** to check progress. On
held-out data, a second job can measure the start configuration for comparison.
If a new check fails, inspect its reason and job. An earlier verified result
can remain the official final.

When interactive TuningAgent calls `finish(final=true)`, it waits for
instructions after the check passes or fails. Check **Artifacts & Transcript**
for `report.md`. The workspace can still hold its GPUs.
Use `query` to ask about the result or `steer` to request another trial
within the remaining limits.

Wait for any check you want to keep to finish. **Stop** permanently ends the
workspace and can interrupt unfinished checks. Wait for `stopped` and check
for **Resources released**. The owner can still inspect results and send an
eligible configuration to Hub after stopping.

To retire an agent version from new workspaces, its owner or an administrator
can send `{"status":"archived"}` to `PATCH /api/v1/agents/{kind}/{version}`.
Existing workspaces retain their version. Stop each active workspace
separately if you need to release its resources.

In an ordinary workspace, choose **Config #** in the header for the starting
recipe or in **Results** for a measured recipe. Check the configuration hash
and copy or download the Recipe YAML. Mounted files appear as paths, sizes and
hashes. To retain their contents, reuse the config ID on this installation or
send the verified result directly to Hub. Review environment variables and
inputs before sharing a recipe.

When preparing a workspace from a track, check for a warning about recipe
hand-off. You can tune on an SSH node, but the receiving track needs a compatible
Kubernetes node in its allowed pool and node list. A Deployment accepts only
commands that the platform can reproduce losslessly without mounted files.
Other recipes require LLMService. The draft checks the starting recipe if
available. Hub checks the final recipe and current placement again on transfer.

For an independent workspace created from a Hub track, choose **Send to Hub**
after verification. Hub remeasures the configuration on the currently
published revision. Compare **Tuning revision** and **Track revision at
hand-off** if the track has changed. The Hub entry records the new
measurement and score. If the response is lost, the page checks the
receipts once. Choose **Refresh** if the status remains unclear. After an
explicit rejection, fix the reported issue and choose **Retry hand-off**.
For tournament evaluations, follow the
[Arena handoff](arena.md#review-a-result) instead.
