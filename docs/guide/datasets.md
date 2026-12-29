[User guide](README.md) › **Datasets**

# Datasets

A **Replay** workload sends each candidate recorded production requests
instead of random prompts, so the measurement reflects real prompt lengths
and prefix-cache reuse. The requests come from a **dataset**: a sample of one
model's traffic that LLMBench collects from the gateway's request logs in
VictoriaLogs. **Datasets** (top menu) sets datasets up and shows what
each sample holds.

![The Datasets page: totals, how collection works, and one card per dataset](images/datasets-list.png)

## Requirements

- A **VictoriaLogs** store of the gateway's request logs, reachable from
  LLMBench's pods.
- **LLMBench's dataset collector**, which is off by default.

Installing with `VICTORIALOGS_URL` set turns on the collector and gives the
form its default address
([After installing](../after-installing.md#replay-datasets)). Without a
collector, the page shows a warning and no sample can be collected.

## New dataset

Press **New dataset**.

![New dataset: a model, one node, and the requests that match](images/dataset-new.png)

- **Model**: the model name clients send. The list shows the models in the
  last day of traffic with their request counts; another name can be typed.
- **Nodes** (optional): only requests these backends served, as an IP (any
  port on it) or `IP:port`. The list shows the backends serving the chosen
  model. Changing the model or log store clears the node selection. Review
  the new choices before saving. Empty takes traffic from every node.
- **Kind**:
  - **Fixed sample size**: single requests spread over the most recent
    hours, for a replay at a fixed concurrency. The window is split into
    hourly sub-windows and each gets an equal share of the sample.
  - **Timed slice**: every request of one continuous slice of traffic at
    typical load, in time order with sessions and send times, for a replay
    as production sent them (1× load).
- **Sample size** (fixed sample size) or **Requests in the slice** (timed
  slice): how many requests, taken from the most recent hours.
- **Session field** (timed slice, optional): where the logs keep a session
  id, as a dotted field such as a request header. Empty: sessions are rebuilt
  from message prefixes.
- **Include rejected requests (429)** (timed slice, on by default): also put
  back the requests the gateway's concurrency limit rejected during the
  slice, at the time they arrived, so the replay sees the traffic that
  arrived and not only what was admitted. A client's retries count once. A
  request that never ran gets its output length from its session's next
  turn, or from the slice's served requests.
- **Sample frequency**: how often a fresh sample replaces the current one:
  every 6, 12 or 24 hours, every 7 days, or manual / auto-triggered only (on
  **Collect now**, or when a campaign set to take a fresh sample at its start
  asks for one).
- **Name** (optional): the name shown in lists. Defaults to the model.

Below the fields, the form shows how many requests in the last 24 hours match.
*No request matches* usually means a misspelled model or node.

**Create and collect** saves the dataset and starts collecting its first
sample, which takes seconds to minutes.

**Advanced** holds settings most datasets do not need:

| setting | default | when to change it |
|---|---|---|
| **VictoriaLogs address** | the install's | a dataset from another store |
| **Status codes** | `200` | to include other outcomes |
| **Paths** | `/v1/chat/completions` | another API path |
| **Extra LogsQL filter** | none | a filter the fields cannot express, such as `req_headers.x-app:="chat"` |
| **Longest prompt, tokens** | 262144 | the context length of the engines that will replay it |
| **Fewest requests** | 100 | a sample with fewer is not published; the previous one stays |
| **Longest idle gap (s)** (timed slice) | 5 | idle stretches of the slice (nothing in flight) are shortened to this, so a quiet hour replays in minutes |
| **Sub-window, minutes** and **Busy sub-window cap** (fixed sample size) | 60 and 4 | traffic in bursts: a quiet sub-window's unused share carries forward up to the cap, so raise it or widen the sub-windows |
| **Samples kept** | 7 | older samples are deleted from LLMBench's volume |
| **Timezone** | UTC | the clock that sub-windows longer than an hour align to |
| **ID** | from the name | the dataset's name on LLMBench, which cannot be changed later |

## The page

Use **Refresh** to check the latest collection status. If a request fails,
use **Try again** in the affected section. A failed refresh keeps the last
available data on screen with a warning. Wait for the dataset list to load
successfully before editing, deleting or collecting a sample.

At the top, four totals: the datasets, the requests in their samples, what is
being collected (or held steady for campaigns), and the campaigns that replay
them. Below, **How collection works** draws the path from the gateway's logs
to a replay in five steps; **Hide** folds it away.

Each dataset is a card:

- **The header**: its name and state (*Ready*, *Collecting*, *Collection
  failed*, *Not collected yet*), then the model, the nodes, the sample size
  and window, and its ID. While a sample is being collected, its progress
  shows under the header; a failed attempt shows its error.
- **Sample in use**: the request count, when it was taken, the traffic window
  it covers, and how much of the prompt tokens the serving engine had cached.
- **Prompt lengths**: the share of requests in each prompt-length band, with
  the median and p90 prompt and output lengths.
- **Load over time** (timed slice): what the replay will send, on
  production's clock. The top panel shows the requests in flight as
  production served them and, with rejected requests included, the load with
  them put back; the shaded gap is the load the gateway's limit kept off the
  backend. The middle panel shows arrivals, admitted and put back. Hatched
  areas are idle stretches the replay shortens. The bottom panel shows the
  whole window the slice was taken from, with the slice marked: it is the
  stretch whose load is closest to typical. Hover for the numbers.
- **Next sample**: the interval and when the next sample is due, or the lock
  that holds it back while a campaign measures on the current one.
  **Recent collections** draws the last few attempts, green for a sample and
  red for a failure; hover one for its time, size and error.
- **Replayed by**: the campaigns that replay the dataset, as chips. A lock
  marks one measuring on the current sample; the dot is the campaign's
  status. The first few show, and **+N more** lists the rest.

- **Collect now** starts a new sample immediately.
- **Edit** changes the settings. They apply from the next sample.
- **⋯ ▸ Delete** removes the dataset. This is refused while an unfinished
  campaign replays it.

Only the user who created a dataset, or an admin, can edit or delete it.
Datasets an admin set up directly on LLMBench carry an *on LLMBench*
tag. They can be replayed and collected here, but are edited on LLMBench.

## New samples and running campaigns

A campaign measures every candidate on the same sample, so their results
compare. It uses the dataset's current sample, or with **Resample at start**
(on the **Benchmark** step) collects a fresh one first.

A scheduled new sample does not replace the current one while an unfinished
campaign (paused campaigns included) is measuring on it. The card says it
*waits for* that campaign, and the new sample is collected once it finishes.
**Collect now** asks before replacing a sample a campaign is using: that
campaign's later replay runs would use the new sample and be marked not
comparable.

## Inspecting previous runs

A campaign link opens its filtered run history. Select a run to inspect
the configuration and results. For new tuning, [start a workspace](workspaces.md)
and verify the benchmark on the target revision. Creating a dataset here
does not change the benchmark used by an existing workspace.

## Frozen datasets

A frozen dataset is a file on LLMBench that never changes: a sample frozen
there, or a dataset imported from another installation (an import is always
frozen). Every campaign that replays one sees exactly the same requests, on
every night, so their results compare with each other; there is nothing to
pin and nothing to resample.

- **Frozen datasets**, below the cards, shows them: how many requests, the size,
  where each came from (the profile and sample it was taken from), when it was
  frozen, and the campaigns here that replay it. *imported* marks an import.
- **Import or download on LLMBench** opens LLMBench's datasets page, where an
  admin freezes a sample, downloads a frozen dataset or a sample's file, and
  **Import…** brings a downloaded file into another installation.

To replay another installation's traffic here, download the sample or frozen
dataset from its LLMBench datasets page. Use **Import…** on this installation
and check **Frozen datasets**. The LLMBench service account needs permission
to read frozen datasets.

---

← [Objectives](objectives.md) · [User guide](README.md) · Next: [Search policies](policies.md) →
