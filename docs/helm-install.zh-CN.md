# 在已有 ModelSphere 集群安装和配置 AutoTune 与 LLMBench

**下载两份示例 values，先装 LLMBench，再装 AutoTune。** 两个服务可以直接装进已有的 ModelSphere 集群，无需重装 Console 或运行初始化脚本。当前 ModelSphere 的 `make helm-apply` 尚未包含这两个 release。

| 要使用的功能 | 需要做什么 |
| --- | --- |
| 双站 UI、API、已有推理端点的评测 | 直接使用随文示例，按[安装](#安装)和[首次登录](#首次登录)操作 |
| 在本集群跑 Campaign | 先配置[同集群 GPU](#同集群-gpu)，首次登录后点「重新读取 GPU」 |
| 从已有 Console 插件访问 | 安装前准备[插件凭据](#console-插件)。直接使用两个平台时跳过 |
| 自定义存储、上传数据、流量采集、私有镜像等 | 只改[对应的配置项](#其他按需配置) |

## 安装

- 准备 Helm 3 和 kubectl，指向目标集群。集群需有 DNS，能拉取镜像。默认存储类需支持 RWO，两个 PostgreSQL 分别申请 10 GiB 和 20 GiB。
- 确保有权在专用命名空间 `tuning` 安装应用。示例会创建该命名空间、Secret、Role 和 RoleBinding。已预建时可去掉 `--create-namespace`。权限或存储不满足时，见[其他按需配置](#其他按需配置)。

从 AutoTune 仓库的 `poc/campaign` 分支进入 [`deploy/helm/examples/campaign/`](../deploy/helm/examples/campaign/)，或把 [llm-bench.values.yaml](../deploy/helm/examples/campaign/llm-bench.values.yaml) 和 [llm-autotune.values.yaml](../deploy/helm/examples/campaign/llm-autotune.values.yaml) 下载到同一目录。**需要 GPU、插件或自定义存储时，先按下文修改配置。** 在两份文件所在目录执行以下命令。

```bash
V=0.4.1-poc.2
helm install llm-bench "https://github.com/modelsphere/llm-bench/releases/download/chart-$V/llm-bench-$V.tgz" \
  -n tuning --create-namespace -f llm-bench.values.yaml --wait --wait-for-jobs --timeout 15m &&
helm install llm-autotune "https://github.com/modelsphere/llm-autotune/releases/download/chart-$V/llm-autotune-$V.tgz" \
  -n tuning -f llm-autotune.values.yaml --wait --wait-for-jobs --timeout 15m
```

命令固定使用 [Bench](https://github.com/modelsphere/llm-bench/releases/tag/chart-0.4.1-poc.2) 和 [AutoTune](https://github.com/modelsphere/llm-autotune/releases/tag/chart-0.4.1-poc.2) 的配套预发布包。离线环境需提前同步镜像，并把两个 URL 换成本地 `.tgz` 路径。

**Helm 自动完成的初始化**

- Bench 安装 PostgreSQL、Redis、API、前端和 Worker，创建管理员、`autotune` 服务账号和服务 Key。AutoTune 直接读取同一空间的 `llm-bench` Secret 中的 `SERVICE_API_KEY`。无需手签或复制服务 Key。
- Bench 自带 `perf-suite-v1`、`bench-smoke-v1`、`bench-quick-v1`、12 条内置回放样本和 OpenCompass 的 IFEval 题库。使用这些内容无需另装评测工具或上传数据。
- AutoTune 安装自己的 PostgreSQL、API、前端和 Worker，创建管理员、内置目标、`sglang-smoke-v1` 搜索空间和 `random-search` 策略，并通过服务账号在 Bench 创建并锁定 `autotune-screen-v1`。基础调优无需手建模板。

## 配置（Setup）

### 首次登录

两个前端默认是 ClusterIP。已有访问入口时直接使用。否则在两个终端分别运行一条转发命令。

```bash
kubectl -n tuning port-forward svc/llm-autotune-frontend 8080:80
kubectl -n tuning port-forward svc/llm-bench-frontend 8081:80
```

两站账号独立。在有权限的 Kubernetes 管理界面中打开 `tuning` 下对应的 Secret，私下读取初始密码。

| 入口 | 登录名 | Secret | 密码字段 |
| --- | --- | --- | --- |
| [AutoTune](http://127.0.0.1:8080) | `admin` | `llm-autotune-secrets` | `AUTOTUNE_ADMIN_PASSWORD` |
| [LLMBench](http://127.0.0.1:8081) | `admin@example.com` | `llm-bench` | `ADMIN_PASSWORD` |

### 同集群 GPU

在本集群运行 Campaign 时，安装前做第 1–3 步，安装后做第 4 步。集群需已有可用的 GPU 设备插件、支持 `LLMService` 的 llm-operator、可拉取的引擎和策略镜像。安装者需有权在执行空间创建 Role 和 RoleBinding，并创建读节点的 ClusterRole 和绑定。

1. **准备执行空间**。若没有专用空间，执行 `kubectl create namespace tuning-runs`。使用已有空间时，将 `gpuCluster.namespace` 改成实际名称。需要限制整套调优最多占用一张 NVIDIA 卡时，在新空间执行 `kubectl -n tuning-runs create quota engines --hard=requests.nvidia.com/gpu=1`。
2. **安装前编辑 `llm-autotune.values.yaml`**。将 `gpuCluster.inCluster` 改成 `true`。共享集群把 `gpuCluster.nodeSelector` 填为持有模型权重的节点或资源池标签，例如 `"kubernetes.io/hostname=gpu-node-01"`。默认运行时已支持 GPU 的集群将 `gpuCluster.runtimeClass` 设为 `""`，否则填已安装的 RuntimeClass。
3. **准备模型和网络**。默认使用所选节点上的模型绝对路径。共享卷方式设置 `gpuCluster.modelPvc` 和 `gpuCluster.modelPvcRoot`，PVC 位于执行空间。允许 AutoTune 访问 Kubernetes API，允许两站访问引擎，允许同集群的策略 Job 通过 AutoTune API 的 Service 回调平台。模型、引擎和镜像在创建调优任务时选择。
4. **安装后读取容量**。首次安装会在空库中自动登记 `local-cluster`。登录 AutoTune，在 **Resources → Machines → local-cluster → More** 选择 **重新读取 GPU（Re-read GPUs）**，平台会自动填入卡型和卡数。准备允许调优任务用卡时，点 **租给平台（Lease to platform）**。

如果 GPU 在其他集群，保留 `gpuCluster.inCluster: false`，把 `publicApiUrl` 改为远端策略能回调的地址。在 [Resources → Clusters](guide/machines.md) 上传该集群的受限 kubeconfig，选择可达的引擎入口并注册节点。

### Console 插件

仅在已有插件需要访问两站时配置。插件访问 AutoTune 和读取 Bench 方案分别使用独立普通账号。以下步骤只配置服务端和凭据，不修改现有 Console。

<details>
<summary>准备插件 Secret 和账号</summary>

1. 在 `tuning` 中预置所需的 Secret。已有密钥管理系统时直接下发。没有可用凭据时，可在装有 Python 3 的受控终端执行下列命令。若命名空间已存在，跳过第一条。

```bash
kubectl create namespace tuning
python3 -c 'import secrets,sys;sys.stdout.write("atk_"+secrets.token_hex(4)+"_"+secrets.token_urlsafe(32))' |
  kubectl -n tuning create secret generic autotune-console-proxy --from-file=AUTOTUNE_TOKEN=/dev/stdin
python3 -c 'import secrets,sys;sys.stdout.write("llmb_"+secrets.token_urlsafe(32))' |
  kubectl -n tuning create secret generic autotune-llmbench-read --from-file=LLMBENCH_READ_API_KEY=/dev/stdin
```

2. 在需要接入的组件 values 文件末尾，取消整个 `consoleApiKey` 配置块的注释。保留 `createUser: true`，首装会创建缺失的普通用户并登记 Key。已有同名账号必须是普通用户。
3. 代理位于其他命名空间时，由插件部署方同步相同的凭据。将代理指向下表的后端。若代理自动添加 `/api`，只填主机和端口。Secret 值不带 `Bearer` 前缀或换行。代理负责限制路由，并应限制对含凭据的代理对象及 Helm 发布记录的读取。不要向插件提供服务 Key 或管理员凭据。

| 方向 | 上游后端 | Secret / 字段 |
| --- | --- | --- |
| Console → AutoTune | `http://llm-autotune-api.tuning:8000/api` | `autotune-console-proxy` / `AUTOTUNE_TOKEN` |
| Console → Bench 方案摘要 | `http://llm-bench-backend.tuning:8000` | `autotune-llmbench-read` / `LLMBENCH_READ_API_KEY` |

</details>

### 其他按需配置

<details>
<summary>存储、采样、调度、域名、凭据和私有仓库</summary>

下表的点号表示 YAML 层级。请在安装前修改相应文件的已有字段，缺少的字段加到同一父节点下。

| 场景 | 配置 |
| --- | --- |
| 没有创建命名空间内 RBAC 的权限 | 将 Bench 的 `uninstall.drainWorkers` 设为 `false`，可省去该功能的独立 Role 和 RoleBinding。同集群 GPU 仍需上文列出的权限 |
| 没有默认 RWO 存储类 | Bench 填 `postgres.persistence.storageClass`，AutoTune 填 `postgresql.storage.storageClass` |
| 上传自己的回放文件 | Bench 设置 `datasets.enabled: true` 和支持 RWX 的 `datasets.storageClass`。登录后在 **Replay Datasets → Frozen** 上传 JSONL |
| 从 VictoriaLogs 采样 | 先启用 Bench 的共享数据卷，再设 `datasetBuilder.enabled: true`。AutoTune 填 `llmbench.victoriaLogsUrl`，使用采集器可达的地址。有认证时通过受保护的 values 设置 Bench 的 `datasetBuilder.auth`。登录后在 **Library → Datasets** 新建采样定义 |
| 保存完整运行日志 | AutoTune 设置 `runLogs.enabled: true`，`runLogs.storageClass` 填 RWX 存储类。默认只保留数据库中的日志尾部 |
| 下载 BFCL 制品 | 在 `tuning` 准备专用 RWX PVC，Bench 设置 `bfclArtifacts.enabled: true` 并把卷名填入 `bfclArtifacts.existingClaim` |
| 指定平台节点 | 两份 values 顶层分别添加 `nodeSelector: {kubernetes.io/hostname: platform-node}`。需要检查 Pod 余量时，在 Bench 添加 `preflight: {minFreePods: 15}`，在 AutoTune 添加 `preflight: {minFreePods: 7}`。此选项要求安装者能列出所有节点和 Pod |
| 多种卡型 | AutoTune 设 `gpuCluster.autoRegisterMachine: false`。登录后从 **Resources → Clusters → Nodes** 按卡型注册资源池，替代上文第 4 步的单台机器 |
| 限制策略 Job 的调度 | 在 AutoTune 的 `extraEnv` 列表添加 `{name: AUTOTUNE_K8S_POLICY_NODE_SELECTOR, value: "kubernetes.io/hostname=policy-node"}`。有额外污点时用 `AUTOTUNE_K8S_TOLERATIONS` 指定容忍，例如 `nvidia.com/gpu:NoSchedule`。该容忍也用于引擎 |
| 使用域名访问 | 在 AutoTune 中设置浏览器地址 `publicUiUrl` 和 `llmbench.webUrl`。如需 Chart 创建 Ingress，两端启用 `ingress.enabled` 并填 `ingress.className` 和 `ingress.tls`。AutoTune 填 `ingress.host`，Bench 改 `ingress.hosts[0].host`，保留指向前端的路径 |
| 另一个命名空间或多套部署 | 替换命令和服务地址中的 `tuning`。同集群多套 GPU 环境需各自独立的执行空间和 AutoTune release 名，避免集群级 RBAC 重名。同步修改 `publicApiUrl` 和 `llmbench.url`、转发命令及 Secret 名。Bench 后端地址不加 `/api` |
| 自管服务 Key | 在安装前创建 `tuning`，在同一空间预置含 `SERVICE_API_KEY` 的 Secret，使用独立随机 `llmb_` 凭据。Bench 取消 `secrets.serviceApiKeySecret` 的注释，AutoTune 的 `llmbench.apiKeySecret` 指向相同的 name 和 key |
| 自管 AutoTune 数据库密码 | 先准备好 `tuning`，创建含 `POSTGRES_PASSWORD` 的 Secret，AutoTune 设置 `postgresql.existingSecret` 为该名称 |
| 私有仓库 | 应用镜像拉取凭据分别填 Bench 的 `imagePullSecrets` 和 AutoTune 的 `image.pullSecrets`，格式为 `[{name: registry-pull}]`。引擎 Chart 地址填 `gpuCluster.engineCharts.repo`，其 `credentialsSecret` 位于执行空间。策略镜像填 AutoTune 的 `defaultPolicies`，保留 `random-search` 名称 |

</details>
