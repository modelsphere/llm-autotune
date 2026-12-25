# Campaign Helm values

[在已有 ModelSphere 集群安装和配置 AutoTune 与 LLMBench](../../../../docs/helm-install.zh-CN.md)

## Install published previews

The linked guide contains both Helm commands. Use these files together in the
`tuning` namespace, in this order.

| Release | Values | Defaults |
| --- | --- | --- |
| `llm-bench` | [llm-bench.values.yaml](llm-bench.values.yaml) | Creates the service account and generates its key |
| `llm-autotune` | [llm-autotune.values.yaml](llm-autotune.values.yaml) | Reads the service key from the Bench Secret |

For in-cluster GPU scheduling, follow the [GPU setup](../../../../docs/helm-install.zh-CN.md#同集群-gpu) before installing.

## Optional Console keys

The commented `consoleApiKey` blocks reference separate Kubernetes Secrets.
See [Console setup](../../../../docs/helm-install.zh-CN.md#console-插件) for the account and Secret names.
