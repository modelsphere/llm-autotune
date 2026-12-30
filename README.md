# LLM AutoTune

> **0.5.0-rc.1** pairs with [LLMBench v0.5.0-rc.1](https://github.com/modelsphere/llm-bench).
> Start with [Workspaces and agents](docs/guide/workspaces.md) or [Arena](docs/guide/arena.md).
> Before upgrading a Campaign installation, read the [migration guide](docs/upgrading.md).
> Legacy resource and Hub schemas require a maintenance window.

## Tune a model

A [workspace](docs/guide/workspaces.md) gives a tuning agent a target,
a starting configuration and a resource budget. The agent proposes
configurations. AutoTune schedules measurement jobs, asks
[LLMBench](https://github.com/modelsphere/llm-bench) to measure each one
and checks the results against the target revision.

- Choose a [hosted or external agent](docs/guide/workspaces.md#choose-a-hosted-tuningagent).
- Inspect individual [runs](docs/guide/runs.md) and the
  [final check](docs/guide/workspaces.md#read-the-outcome) before
  deploying a configuration.
- On an [Arena](docs/guide/arena.md) site, enter a tournament and
  [export an entry](docs/guide/arena.md#export-an-entry) with its parameters.

## Install

The control plane can run without GPUs. Register the resources that will
run the engines after installation. Install `kubectl`, `helm`, `git` and
`openssl` on your workstation.

```bash
git clone https://github.com/modelsphere/llm-autotune
cd llm-autotune
deploy/quickstart.sh                          # 1. LLM AutoTune + LLMBench on the current context
deploy/gpu-cluster.sh --context <gpu-cluster> # 2. a scoped account on a GPU cluster; writes llm-autotune-runs.kubeconfig
```

3. Sign in with the address and password the install prints. On
   **Resources ▸ Add GPU cluster**, upload the kubeconfig and register the GPU
   nodes.
4. [Check the pool](docs/guide/machines.md#check-a-pool-before-tuning)
   and [prepare an agent and workspace](docs/install.md#4-choose-an-agent).

[Installing](docs/install.md) covers air-gapped clusters, a local setup with
two kind clusters, and troubleshooting. [After installing](docs/after-installing.md)
covers settings, more GPUs and ingress; [Deploying](docs/deploying.md) covers
the Helm chart and every setting.

### Identify a running build

Admins can open **About LLM AutoTune** in the account menu (`/about`).
The page compares the loaded web interface with the API that replied to
`GET /api/settings/about`. Each public Git commit links to GitHub.
**Copy version details** includes the site origin and both builds.

Release and E2E images carry their source revision. For custom Docker builds,
pass `--build-arg GIT_SHA="$(git rev-parse HEAD)"` to both builds from the
AutoTune checkout and `--build-arg IMAGE_TAG="$tag"` to the API build.
The image tag is the one assigned at build time. Retagging the image leaves
this value unchanged. Missing metadata appears as **Not recorded**.

## Demo without GPUs

```bash
deploy/demo.sh --kind
```

Creates a local [kind](https://kind.sigs.k8s.io/) cluster (allow Docker about
8 GB), installs both platforms and starts two measurement jobs on a mock
engine. Check their runs to verify the setup. The timings are synthetic.
`deploy/demo.sh down --kind` removes it.

## Repository layout

```text
backend/     FastAPI API and the orchestrator worker (Python 3.12, uv)
  app/
    control/    resource pools, orchestrator, launch drivers
    workspaces/ setup, agent hosting and workspace lifecycle
    evaluation/ health checks and the benchmark-platform adapter
    agent/      read models for LLM-written performance reports
frontend/    Vue 3 + TypeScript UI
deploy/
  quickstart.sh  installs both platforms; demo.sh installs the no-GPU demo
  gpu-cluster.sh prepares a GPU cluster and writes its kubeconfig
  helm/      the chart
  docker/    images, and a compose file for local development
agents/      manifest examples, validator and reference agent
operator/    the optional Kubernetes operator (Go)
mock-engine/ a fake engine for running the loop without GPUs
docs/        guides, architecture and API contracts
```

## Documentation

- [User guide](docs/guide/README.md) and [API guides](docs/README.md)
- [Installing](docs/install.md), [After installing](docs/after-installing.md),
  [Deploying](docs/deploying.md) and [Upgrading](docs/upgrading.md)
- [Plugins](docs/plugins.md) for optional features
- [Earlier Campaign installations](docs/guide/README.md#older-campaign-installations)

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md): `uv run pytest` in `backend/`,
`npm run typecheck` in `frontend/`, and `helm lint` on the chart.

## License

[Apache License 2.0](LICENSE).
