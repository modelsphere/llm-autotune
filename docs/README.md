# Documentation

**Using the platform**

- [Start a workspace](guide/workspaces.md) to choose an agent, measure
  configurations and review the final check.
- [Enter or organize an Arena tournament](guide/arena.md) on an Arena site.
- [User guide](guide/README.md) covers resources, datasets, jobs and reports.

**Operating it**

- [Installing](install.md) covers the platform and GPU clusters.
- [After installing](after-installing.md) covers agent hosting, settings,
  additional GPUs, ingress and datasets.
- [Deploying](deploying.md): the Helm chart and every setting.
- [Upgrading](upgrading.md): how the schema is applied.

**Integrating with it**

- [Workspace agents](guide/workspaces.md#connect-an-external-agent) use
  `/api/v1`. The [manifest guide](../agents/README.zh.md) covers imports,
  exports and defaults.
- [Node leases](guide/machines.md#node-lease-api) use the node ID or name
  returned by `GET /api/v1/nodes`.
- The optional [report API](api/agent-api.md) serves `/api/agent/v1` for
  performance reports. See the [report prompt](perf-report-prompt.md).
- [Plugins](plugins.md) add routes, worker steps, tables and pages.

**Earlier Campaign installations**

The [Campaign guide](guide/README.md#older-campaign-installations),
[architecture](architecture.md), [policy flow](api/platform-architecture.md)
and [Policy API](api/policy-api.md) describe the older workflow.
Read [Upgrading](upgrading.md) before migrating an existing installation.
