# User guide

After [installing AutoTune](../install.md), choose the path that fits your role.

- **Tune a model.** [Start a workspace](workspaces.md), choose an agent and
  check what it measured. Follow a job to its logs or send a verified result
  to Baseline Hub.
- **Enter or organize a tournament.** [Use Arena](arena.md) to register an
  agent version, run a CPU check and understand the leaderboard. Arena is
  available when the plugin is installed.
- **Investigate a failure.** Start with the workspace's **Measurement jobs**
  tab. If you already have a run ID, open [Runs](runs.md).

## Pages

| Page | Where to look |
|---|---|
| [Workspaces](workspaces.md) | **Workspaces** for targets, resource grants, results, messages and events |
| [Arena](arena.md) | **Arena → Agent Registry** and **Arena → Tournaments** |
| [Runs and failures](runs.md) | **Runs** for individual attempts, logs and launch configuration |
| [Saved reports](../api/agent-api.md#reading-and-downloading-saved-reports) | **Reports** for comparisons and downloads, when enabled |
| [Machines and GPU clusters](machines.md) | **Resources** for cluster and node setup |
| [Datasets](datasets.md) | **Datasets** for replay samples |
| [Account and API keys](account.md) | The user menu |
| [Troubleshooting](troubleshooting.md) | Installation, sign-in and resource issues |

For setup and further reading see [After installing](../after-installing.md)
and [BFCL V4 工具调用调优](bfcl.md).

## Older Campaign installations

Old campaign URLs now open the corresponding records in **Runs**. The pages
below describe the retired Campaign interface. The screenshots use a local
test engine and synthetic numbers.

- [Concepts](concepts.md), [First campaign](first-campaign.md) and
  [How it works](../workflow.md)
- [Search spaces](search-spaces.md), [Objectives](objectives.md),
  [Search policies](policies.md) and [Baselines](baselines.md)
- [Creating a campaign](campaigns.md), [Running a campaign](running-campaigns.md)
  and [Reading results](results.md)
- [Policy contract](../api/policy-contract.md) and
  [Machine lease API](../api/machine-lease.md)
