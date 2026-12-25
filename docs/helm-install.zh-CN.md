# Campaign 开发环境的 Helm 安装与验收

适用于 [LLM AutoTune](https://github.com/modelsphere/llm-autotune/tree/poc/campaign) 和 [LLMBench](https://github.com/modelsphere/llm-bench/tree/poc/campaign) 的 `poc/campaign` 分支。在已准备好 GPU 的 Kubernetes 集群上，从空库安装两套服务，预置 Console 凭据，最后跑通单卡推理、独立 Bench 和一次完整 Grid Campaign。初始化由 Helm Job 完成。无需运行 Compose、quickstart、手工迁移或签发 API Key。

**验收分三层**。第 1–4 节完成双站和服务账号验证，第 5 节验证端点、数据集和评测，第 6 节验证调优闭环。只想验证 API 的开发者可用[无 GPU 的双站示例](../deploy/helm/examples/campaign/README.md)。[升级和密钥轮换](#7-升级和密钥轮换)及[排障与卸载](#8-排障与卸载)适用于本页的部署。

## 1. 选定版本和集群

两仓每次推送独立发布 `chart-0.4.1-poc.N` 预发布包。包内 Chart 版本、appVersion 和两张应用镜像标签一致。选择两个已发布的准确版本并记录，两个 N 可以不同。不要把源码 Chart 的默认标签或中央稳定源的版本带入这次安装。详见[预发布流程](../deploy/helm/PREVIEWS.md)。

| 版本 | 适用范围 |
| --- | --- |
| 两端均为 `0.4.1-poc.1` | 已在单张 RTX 3090 上通过双站安装、预置 Key、Grid、随机绑参、混合评测和自动并发。没有本文新增的容量检查、旧 Key 撤销和卸载钩子 |
| 本文示例的 `0.4.1-poc.2` | 增加上述选项。用发布附件核对字段，升级后仍须按本页复验。旧包会忽略未知 values |

首次使用请运行 `git clone --branch poc/campaign --single-branch https://github.com/modelsphere/llm-autotune.git` 并进入 `llm-autotune`。在 AutoTune 仓库根目录使用 Bash，以下命令在同一个终端顺序执行。准备 Helm 3（参考 3.17）、与集群匹配的 kubectl、gh、jq、Python 3 和 sha256sum。macOS 可将 `sha256sum -c` 换为 `shasum -a 256 -c`。使用与所选 AutoTune 包匹配的示例文件。

```bash
set -euo pipefail
umask 077
EX="$PWD/deploy/helm/examples/campaign"
test -f "$EX/grid-3090.json"
WORK=$(mktemp -d)
echo "保留工作目录 $WORK"
cd "$WORK"
BENCH_VERSION=0.4.1-poc.2
AT_VERSION=0.4.1-poc.2
for component in llm-bench llm-autotune; do
  version=$BENCH_VERSION
  if [[ $component == llm-autotune ]]; then version=$AT_VERSION; fi
  archive="$component-$version.tgz"
  gh release download "chart-$version" -R "modelsphere/$component" --pattern "$archive*"
  sha256sum -c "$archive.sha256"
  helm show chart "$archive" | grep -E '^(appVersion|version):'
  helm show values "$archive" | grep -E 'minFreePods:|revokePreviousSecret:|drainWorkers:'
done
BENCH_CHART="llm-bench-$BENCH_VERSION.tgz"
AT_CHART="llm-autotune-$AT_VERSION.tgz"
kubectl config current-context
kubectl get nodes -L kubernetes.io/hostname,nvidia.com/gpu.product
kubectl get storageclass
kubectl get crd llmservices.serving.modelsphere.dev
```

安装前确认以下条件。

- **平台节点**。能拉取两端前后端、PostgreSQL、Redis 和 init 镜像。示例平台常驻约 9 个 Pod，另有迁移、测试、滚动替换和卸载 Job。小规格每套按 15 个空位预留，同时安装两套就按 30 个核算。检查 CPU、内存、污点、PVC 拓扑和 Pending Pod。下文的 Pod 余量检查只取安装瞬间的快照，不能预留资源。共享节点请错峰安装。
- **GPU 节点**。已安装 NVIDIA 驱动、容器运行时、设备插件和支持 LLMService 的 ModelSphere llm-operator。示例要求可分配的整张 RTX 3090，节点上有完整 Qwen3-8B 权重，容器可用 GPU。引擎 Chart、镜像和策略镜像必须能从对应集群拉取。示例假设默认 runtime 已支持 NVIDIA。需要 RuntimeClass 的集群改为 `gpuCluster.runtimeClass: nvidia` 并确认该类存在。
- **存储**。两个 PostgreSQL 分别申请 RWO 卷。Bench 的上传目录和 AutoTune 的完整运行日志分别使用 RWX 卷。无 RWX 时可分别设置 `datasets.enabled=false` 和 `runLogs.enabled=false`，只用内置样本和数据库日志尾部，跳过自定义上传。
- **权限与网络**。每套使用全新的平台和执行 namespace、唯一的 AutoTune release 名。安装者能创建 namespace、ResourceQuota、Secret、应用资源、命名空间内的 Role、RoleBinding，以及 AutoTune 读节点所需的 ClusterRole 和绑定。容量检查还要求安装者能列节点和所有 namespace 的 Pod，不给工作负载增加此权限。受限环境由管理员核实余量，再把下文两个 `minFreePods` 设为 0。启用该检查时，在线预演使用 `--dry-run=server --hide-secret`，离线 lint 和 template 临时覆盖为 0。
- **连通性**。按站点隔离策略只放通所需路径。两空间可解析集群 DNS，Bench Worker 和 AutoTune 能访问引擎，策略 Job 能回调 AutoTune API，AutoTune 和 Bench 的 `app.kubernetes.io/component=drain` Pod 能访问 Kubernetes API。使用限制出站的 NetworkPolicy 时，特别检查最后一项。命名空间和配额本身不隔离网络。

## 2. 新建隔离空间与凭据

按实际情况修改下列变量。节点变量填 `kubernetes.io/hostname` 标签值。示例只在这两个新空间安装。如果当前上下文有误，先切换到目标测试集群。若已有同名空间或集群级对象，换一个后缀，不接管已有对象。

```bash
NS=tuning-dev-01
GPU_NS="$NS-gpu"
AT="$NS"
PLATFORM_HOST=platform-node
GPU_HOST=gpu-node
RWO=block-storage
RWX=shared-filesystem
MODEL_PATH=/data/models/Qwen3-8B
ENGINE_REPO=https://modelsphere.github.io/helm-charts
ENGINE_IMAGE=lmsysorg/sglang
ENGINE_TAG=v0.5.19
kubectl get node -l "kubernetes.io/hostname=$PLATFORM_HOST"
kubectl get node -l "kubernetes.io/hostname=$GPU_HOST"
kubectl get storageclass "$RWO" "$RWX"
helm pull sglang --repo "$ENGINE_REPO" --version 1.0.0
for name in "$NS" "$GPU_NS"; do
  test -z "$(kubectl get ns "$name" --ignore-not-found -o name)"
done
for kind in clusterrole clusterrolebinding; do
  test -z "$(kubectl get "$kind" "$AT-nodes-read" --ignore-not-found -o name)"
done
kubectl create namespace "$NS"
kubectl create namespace "$GPU_NS"
kubectl get ns "$NS" "$GPU_NS" -o custom-columns=NAME:.metadata.name,UID:.metadata.uid
kubectl -n "$NS" create quota platform --hard=requests.nvidia.com/gpu=0
kubectl -n "$GPU_NS" create quota engines --hard=requests.nvidia.com/gpu=1
```

如果官方源没有目标引擎版本，改用站点已验证的 SGLang Chart 仓库。它与两个应用 Chart 分开发版。私有引擎 Chart 凭据放执行空间并配置 `gpuCluster.engineCharts.credentialsSecret`。应用私有镜像通过 Bench 的 `imagePullSecrets` 和 AutoTune 的 `image.pullSecrets` 指定。镜像源需保留所选版本或校验相同摘要。

下表是三种独立用途。省略任一站的 `consoleApiKey` 整段就不会创建对应插件账号。服务凭据是两站对接所需。

| Secret 名 | 字段 | 身份及读取方 |
| --- | --- | --- |
| at-console-v1 | AUTOTUNE_TOKEN | AutoTune 普通用户 pocproxy，供 Console 代理使用 |
| bench-console-v1 | LLMBENCH_READ_API_KEY | Bench 普通用户 pocreader，供插件查询。只读约束由代理实施 |
| bench-service-v1 | SERVICE_API_KEY | Bench 的 autotune 服务账号，供 AutoTune 评测调用 |

推荐由 Secret 管理器下发。以下示例只在新命名空间生成一次，不回显、无尾换行、不把密钥写到文件或 Helm release 历史。关闭 shell 跟踪。插件在另一个空间时通过 Secret 管理器同步前两项。不要把服务 Key 给插件或浏览器。

```bash
set +x
create_keys() {
  local suffix=$1
  python3 -c 'import secrets,sys;sys.stdout.write("atk_"+secrets.token_hex(4)+"_"+secrets.token_urlsafe(32))' |
    kubectl -n "$NS" create secret generic "at-console-$suffix" --from-file=AUTOTUNE_TOKEN=/dev/stdin
  python3 -c 'import secrets,sys;sys.stdout.write("llmb_"+secrets.token_urlsafe(32))' |
    kubectl -n "$NS" create secret generic "bench-console-$suffix" --from-file=LLMBENCH_READ_API_KEY=/dev/stdin
  python3 -c 'import secrets,sys;sys.stdout.write("llmb_"+secrets.token_urlsafe(32))' |
    kubectl -n "$NS" create secret generic "bench-service-$suffix" --from-file=SERVICE_API_KEY=/dev/stdin
}
create_keys v1
```

`createUser: true` 只创建缺失的普通用户，随机密码在初始化后丢弃。已有账号必须是普通用户，原角色和密码保持不变。两站管理员仍然独立。此流程不安装 Console，也不启用统一登录。

## 3. 写入站点 values，先装 Bench 再装 AutoTune

以仓库中的 [Bench](../deploy/helm/examples/campaign/llm-bench.values.yaml) 和 [AutoTune](../deploy/helm/examples/campaign/llm-autotune.values.yaml) 文件为底，现场变量另存为覆盖文件。Helm 的最后一份 `-f` 优先。平台放在同一个 namespace，服务凭据只保存一份。

```bash
cat > bench-site.yaml <<EOF
nodeSelector:
  kubernetes.io/hostname: "$PLATFORM_HOST"
preflight:
  minFreePods: 15
consoleApiKey:
  createUser: true
  username: pocreader
  existingSecret: bench-console-v1
  key: LLMBENCH_READ_API_KEY
secrets:
  serviceUsername: autotune
  serviceApiKeySecret:
    name: bench-service-v1
    key: SERVICE_API_KEY
postgres:
  persistence:
    storageClass: "$RWO"
    size: 2Gi
datasets:
  enabled: true
  storageClass: "$RWX"
  accessMode: ReadWriteMany
  size: 1Gi
uninstall:
  drainWorkers: true
  timeoutSeconds: 240
EOF

cat > at-site.yaml <<EOF
fullnameOverride: "$AT"
nodeSelector:
  kubernetes.io/hostname: "$PLATFORM_HOST"
preflight:
  minFreePods: 7
consoleApiKey:
  createUser: true
  username: pocproxy
  existingSecret: at-console-v1
  key: AUTOTUNE_TOKEN
publicApiUrl: "http://$AT-api.$NS:8000"
publicUiUrl: "http://127.0.0.1:8080"
llmbench:
  url: "http://llm-bench-backend.$NS:8000"
  webUrl: "http://127.0.0.1:8081"
  apiKeySecret: {name: bench-service-v1, key: SERVICE_API_KEY}
  benchmarkSlug: autotune-screen-v1
  victoriaLogsUrl: ""
catalogIndexUrl: ""
postgresql:
  storage: {enabled: true, storageClass: "$RWO", size: 2Gi}
runLogs: {enabled: true, storageClass: "$RWX", size: 1Gi}
gpuCluster:
  inCluster: true
  autoRegister: true
  autoRegisterMachine: true
  namespace: "$GPU_NS"
  workloadKind: llmservice
  endpoint: dns
  engineCharts: {repo: "$ENGINE_REPO"}
  nodeSelector: "kubernetes.io/hostname=$GPU_HOST"
  runtimeClass: ""
  countFreeCards: false
  siteValues:
    hangWatcher: {enabled: false}
    cache: {enabled: false}
    startupProbe: {periodSeconds: 10, failureThreshold: 90}
    resources:
      requests: {cpu: "2", memory: 8Gi}
extraEnv:
  - name: AUTOTUNE_K8S_POLICY_NODE_SELECTOR
    value: "kubernetes.io/hostname=$GPU_HOST"
  - name: AUTOTUNE_K8S_TOLERATIONS
    value: nvidia.com/gpu:NoSchedule
EOF
BENCH_VALUES=(-f "$EX/llm-bench.values.yaml" -f bench-site.yaml)
AT_VALUES=(-f "$EX/llm-autotune.values.yaml" -f at-site.yaml)
WAIT=(-n "$NS" --wait --wait-for-jobs --timeout 15m)
helm lint "$BENCH_CHART" "${BENCH_VALUES[@]}" --set preflight.minFreePods=0
helm lint "$AT_CHART" "${AT_VALUES[@]}" --set preflight.minFreePods=0
helm install llm-bench "$BENCH_CHART" "${BENCH_VALUES[@]}" "${WAIT[@]}"
helm test llm-bench -n "$NS" --timeout 5m
kubectl -n "$NS" logs job/llm-bench-test
helm install "$AT" "$AT_CHART" "${AT_VALUES[@]}" "${WAIT[@]}"
helm test "$AT" -n "$NS" --timeout 5m
kubectl -n "$NS" logs "job/$AT-test"
helm list -n "$NS"
kubectl -n "$NS" get pods,jobs,pvc,svc
```

- `llmbench.url` 是集群内 API 根地址，不附加 `/api`。策略容器通过 `publicApiUrl` 回调。浏览器跳转看 `publicUiUrl` 和 `llmbench.webUrl`。有 Ingress 时替换为实际可达地址。
- 不自管服务 Key 时，从 Bench 覆盖文件删掉整个 `serviceApiKeySecret`，保留底层的 `secrets.serviceAccount: true`。AutoTune 改用 `llmbench.apiKeySecret: {name: llm-bench, key: SERVICE_API_KEY}`。服务 Key 由 Bench 生成并在升级时沿用。不要同时设置明文 `serviceApiKey`。
- AutoTune 的内置 PostgreSQL 可通过 `postgresql.existingSecret` 引用含 `POSTGRES_PASSWORD` 的 Secret。Bench 示例沿用 Chart 自动生成的数据库密码。修改 Secret 不会修改已初始化的数据库密码。

## 4. 验证初始化与插件凭据

两次 `helm test` 都应成功。首装的 release revision 为 1。两个数据库的卷应处于 Bound，两个前端、API、Worker 和 Bench Redis 就绪。初始化 Job 应成功或已由 TTL 回收。

| 位置 | 检查项 |
| --- | --- |
| Bench | 预置 `perf-suite-v1`、`bench-smoke-v1`、`bench-quick-v1`。内置 `quick-replay-v1` 12 条。镜像包含 OpenCompass 评测模块和 IFEval 541 题及快速子集 6 题，无需运行时下载 |
| AutoTune | Library 中有 12 个内置目标、`sglang-smoke-v1` 和 `random-search`。新建 Campaign 可使用筛选模板和 Quick。需要离线运行策略时，在安装前用 `defaultPolicies` 指向可拉取的策略镜像 |
| 两站对接 | 服务账号 autotune 能读取自己的已锁定 `autotune-screen-v1`。两端测试分别检查插件身份。缺少模板时先检查 seed Job 和服务地址，不要先手建同名模板 |

可选用下面的只读核验，输出仅包含状态码。参数依次为版本后缀和预期 HTTP 状态。它使用前端代理访问实际身份接口，适用于第 2 节的三个自管 Secret。不要在启用管道录制或 shell 跟踪的终端运行。

```bash
check_keys() {
  local suffix=$1 expected=$2
  {
    kubectl -n "$NS" get secret "at-console-$suffix" -o jsonpath='{.data.AUTOTUNE_TOKEN}{"\n"}'
    kubectl -n "$NS" get secret "bench-console-$suffix" -o jsonpath='{.data.LLMBENCH_READ_API_KEY}{"\n"}'
    kubectl -n "$NS" get secret "bench-service-$suffix" -o jsonpath='{.data.SERVICE_API_KEY}{"\n"}'
  } | kubectl -n "$NS" exec -i deploy/llm-bench-backend -c backend -- python -c '
import base64, requests, sys
keys = [base64.b64decode(line.strip(), validate=True).decode() for line in sys.stdin]
assert len(keys) == len(set(keys)) == 3 and all(keys)
for i, (user, role) in enumerate([("pocproxy","user"), ("pocreader","user"), ("autotune","service")]):
    host = sys.argv[1] + "-frontend" if i == 0 else "llm-bench-frontend"
    headers = {"X-API-Key": keys[i]} if i == 0 else {"Authorization": "Bearer " + keys[i]}
    response = requests.get("http://" + host + "/api/auth/me", headers=headers, timeout=10, allow_redirects=False)
    print(user, response.status_code)
    assert response.status_code == int(sys.argv[2])
    if response.ok:
        assert (response.json()["username"], response.json()["role"]) == (user, role)
' "$AT" "$expected"
}
check_keys v1 200
```

在两个独立终端各运行一条转发命令，设置相同的 `NS` 和 `AT`。只监听本机。访问 [AutoTune](http://127.0.0.1:8080) 和 [Bench](http://127.0.0.1:8081)。分别使用 admin 登录，初始密码由有权人员私下读取 `$AT-secrets/AUTOTUNE_ADMIN_PASSWORD` 和 `llm-bench/ADMIN_PASSWORD`，不要放入工单或日志。

```bash
kubectl -n "$NS" port-forward "svc/$AT-frontend" 8080:80
# 另一终端
kubectl -n "$NS" port-forward svc/llm-bench-frontend 8081:80
```

## 5. 用一张卡验证 LLMBench

开始前检查节点实时空闲 GPU、其他待调度任务和命名空间配额。配额仅限制本空间用卡上限。独立端点和后面的 Campaign 顺序运行。已有专用 OpenAI 兼容服务时可以跳过引擎部署与卸载。

```bash
kubectl -n "$GPU_NS" get quota,pod,job,svc,llmservice
helm install quick-engine ./sglang-1.0.0.tgz -n "$GPU_NS" \
  -f "$EX/sglang-3090.values.yaml" \
  --set-string "model.localPath=$MODEL_PATH" \
  --set-string "nodeSelector.kubernetes\\.io/hostname=$GPU_HOST" \
  --set-string "image.repository=$ENGINE_IMAGE,image.tag=$ENGINE_TAG" \
  --wait --timeout 20m
kubectl -n "$GPU_NS" get pods,svc -o wide
kubectl -n "$NS" exec deploy/llm-bench-worker -c worker -- python -c \
  'import requests,sys; print([m["id"] for m in requests.get(sys.argv[1],timeout=10).json()["data"]])' \
  "http://quick-engine.$GPU_NS:30000/v1/models"
```

1. 在 Bench 登录普通测试用户，选择 `bench-quick-v1`。填入 `http://quick-engine.<GPU_NS>:30000/v1`，将占位符替换为实际空间名。使用上一步返回的模型 ID，单机单卡，卡型 RTX3090，示例端点无需 Key。并发覆盖留空。核对预检每条警告，错误模型名可能只显示警告。
2. 完成后查看三个模块。Replay 应有 12 条，GuideLLM Sweep 应有并发 1 和 4，OpenCompass 应有 6 条 IFEval 结果。记录请求错误、截断、每项得分和 submission ID。Quick 的 IFEval 上限为 256 tokens，推理模型容易截断。需要更长回答时另建基准并将上限提高到 2048。小样本的分数只用于检查功能。
3. 验证上传功能时，在 Replay Datasets 下载内置样本，用新名称 `quick-copy-v1` 上传，检查条数和 SHA-256。内置名称不可覆盖。使用自定义 Replay 运行一次来验证 Worker 能读同一份卷。更多题库和滚动采集见 [Bench 部署文档](https://github.com/modelsphere/llm-bench/blob/poc/campaign/docs/deploying.md)。
4. 待本次提交结束，卸载本节创建的端点。确认 `requests.nvidia.com/gpu` 已使用量为 0。

```bash
helm uninstall quick-engine -n "$GPU_NS" --wait --timeout 5m
kubectl -n "$GPU_NS" get quota,pods,svc
```

## 6. 完成第一个 Campaign

准备 [Grid 请求示例](../deploy/helm/examples/campaign/grid-3090.json)，写入已验证的模型和镜像。示例不包含密钥。本页提供人工验收步骤，不会自动提交任务。

```bash
jq --arg path "$MODEL_PATH" --arg repo "$ENGINE_IMAGE" --arg tag "$ENGINE_TAG" \
  '.model_path=$path | .recipe.values.image={repository:$repo,tag:$tag}' \
  "$EX/grid-3090.json" > grid.json
kubectl -n "$GPU_NS" get pods,jobs,svc,llmservices,quota
```

1. 在 **Resources → Machines** 找到自动登记的 `local-cluster`，执行 **Probe**。刚登记时卡数可能显示 0。确认单节点、卡型正确、可用 1 卡，另行确认物理卡空闲。若没有机器，检查 inCluster、目标 namespace、节点标签和节点读取权限。已有库升级后还要核对原机器记录。
2. 打开 **New Campaign**。使用 SGLang Chart 1.0.0、Qwen3-8B、单卡和上下文 18432。参照 `grid.json` 设置模型路径和参数。3090 示例使用 Triton、关闭 CUDA Graph 和默认思考，给健康检查的 16384 个输出 token 留出提示词空间。更短上下文需要相应降低 `AUTOTUNE_HEALTH_SANITY_MAX_TOKENS`。
3. 选择这一台机器和 Grid，搜索空间 `sglang-smoke-v1` 固定 `tp=1`，`mem_fraction_static` 取 0.80、0.85。预览应有 2 个候选。目标选 **Throughput per GPU**。筛选用 `bench-smoke-v1`，复验前 1 名用 `bench-quick-v1`。不要留空筛选模板，默认 `autotune-screen-v1` 的负载更大。
4. 申请 75 分钟租约，选择无定时任务，运行 Check。核对引擎、权重、服务地址、镜像与配额，保存一次，记下 Campaign ID。选择 **Force start** 运行 1 小时窗口。也可在已登录的 API 文档中使用下表。UI 和 API 二选一，避免重复提交。
5. 查看 Runs、Leaderboard、Report 和 Bench 关联提交。预期两次 screen 和一次 verify 都为 succeeded，三个 submission 都有结果，榜单能追溯至正确候选。验证各模块没有请求错误，单列 IFEval 得分和截断。参考环境中两次筛选分别有 25 次成功请求，复验 Sweep 有 30 次，Replay 有 12 条，IFEval 有 6 题。实际数量随版本和预热设置变化。
6. 完成后 **End lease**，选择温和归还，等待 released。复查执行空间没有遗留引擎、策略 Job 或 Service，GPU 已用量为 0。中途断线先找回原 ID 和租约，避免重建同一任务。

| 顺序 | AutoTune 前端路径 | 请求体或检查结果 |
| --- | --- | --- |
| 探测 | `GET /api/machines`，`POST /api/machines/{id}/probe-capacity` | 取机器 ID 后提交 `{}` |
| 预览 | `POST /api/search-spaces/preview` | `grid.json` 中的 `search_space`，检查候选、errors 和 invalid |
| 租用 | `POST /api/machines/lease` | `name=local-cluster`、`lease_note` 及将来 75 分钟的 UTC `due_at` |
| 创建 | `POST /api/campaigns` | 完整 `grid.json`，保留返回的 ID |
| 启动 | `POST /api/campaigns/{id}/force-start` | `{"hours":1}` |
| 读回 | `GET /api/campaigns/{id}/runs` | 核对 `llmbench_submission_id`，在 Bench 端查对应 `/api/submissions/{id}` |
| 归还 | `POST /api/machines/local-cluster/lease/end` | `{"mode":"polite","reason":"smoke complete"}` |

**进一步覆盖策略链路**。复制为新 Campaign，改用 `random-search`，将 grid 清空，用 tied 将 `max_running_requests=[4,8]` 和 `mem_fraction_static=[0.80,0.85]` 按位置绑定。选择 1 卡、1 个 contender，关闭生产基线验证，预留 15 分钟复验。核对两个候选和一个验证 Trial，`policy_launch` 是启动记录。策略 Job 的镜像拉取、回调地址和 CPU 调度独立于引擎。更多操作见[首次调优](guide/first-campaign.md)。

## 7. 升级和密钥轮换

升级前暂停新提交，确认在途任务状态，备份两端数据库、Secret、上传数据和实际 values。记录 Chart 版本、镜像摘要、已安装 revision 和集群上下文。按第 1 节下载并验证目标包，再把 `BENCH_CHART` 和 `AT_CHART` 改为新文件名。按 Bench、AutoTune 顺序使用完整 values 升级并分别测试。数据库迁移无法靠 Helm rollback 自动撤回。

**从现有版本开始轮换时，先用原 Secret 升级两端到支持撤销选项的版本。** 以下步骤针对第 2 节的自管 Secret。在同一个 shell 保留第 2–4 节的变量和函数。普通升级可以直接使用下面的 upgrade 和 test 四条命令，跳过创建与替换 Key。

```bash
create_keys v2
check_keys v2 401
sed -e 's/bench-service-v1/bench-service-v2/g' -e 's/bench-console-v1/bench-console-v2/g' \
  bench-site.yaml > bench-v2.yaml
sed -e 's/bench-service-v1/bench-service-v2/g' -e 's/at-console-v1/at-console-v2/g' \
  at-site.yaml > at-v2.yaml
BENCH_VALUES=(-f "$EX/llm-bench.values.yaml" -f bench-v2.yaml)
AT_VALUES=(-f "$EX/llm-autotune.values.yaml" -f at-v2.yaml)
helm upgrade llm-bench "$BENCH_CHART" "${BENCH_VALUES[@]}" "${WAIT[@]}"
helm test llm-bench -n "$NS" --timeout 5m
helm upgrade "$AT" "$AT_CHART" "${AT_VALUES[@]}" "${WAIT[@]}"
helm test "$AT" -n "$NS" --timeout 5m
check_keys v2 200
check_keys v1 200
```

**先切换所有消费者**。同步 Console 的两个 Secret 并按其部署方式刷新。变更 Secret 名会更新 AutoTune Pod 模板。若原地更新值，使用环境变量的旧 Pod 仍持有原值，需要重启 AutoTune API 和 Worker。确认代理和服务都已使用 v2，才执行下面的一次性撤销。新旧 Secret 必须使用相同字段名。

```bash
helm upgrade llm-bench "$BENCH_CHART" "${BENCH_VALUES[@]}" "${WAIT[@]}" \
  --set-string secrets.serviceApiKeySecret.revokePreviousSecret=bench-service-v1 \
  --set-string consoleApiKey.revokePreviousSecret=bench-console-v1
helm test llm-bench -n "$NS" --timeout 5m
helm upgrade "$AT" "$AT_CHART" "${AT_VALUES[@]}" "${WAIT[@]}" \
  --set-string consoleApiKey.revokePreviousSecret=at-console-v1
helm test "$AT" -n "$NS" --timeout 5m
check_keys v2 200
check_keys v1 401
```

默认仅添加新 Key。上述显式选项让 seed Job 校验旧凭据与归属，只撤销指定的初始化 Key。平台不自动删除 Kubernetes Secret。新版本验证后，下一次升级用完整的 v2 values 去掉一次性参数，再按站点策略回收旧 Secret。不要使用 `--reuse-values` 保留过期引用。Bench 撤销会删除 Key 记录，重新应用旧配置可能重新注册它。AutoTune 保留撤销记录，旧 Key 不能重新启用。需要回退时保持新凭据，单独评估数据库兼容性。

## 8. 排障与卸载

```bash
helm list -n "$NS" --all
kubectl -n "$NS" get pods,jobs,pvc -o wide
kubectl -n "$NS" get events --sort-by=.lastTimestamp
kubectl -n "$GPU_NS" get pods,jobs,svc,llmservices,quota
```

| 现象 | 检查与处置 |
| --- | --- |
| 安装前容量不足或 `Too many pods` | 检查平台节点的 allocatable.pods 以及所有已绑定的非终态 Pod，包括 Terminating。减少并行度或更换两端平台选择器。已有 PVC 先核对拓扑和归属。不要直接重复 install |
| Helm 超时，Pod Pending | 先看事件和 PVC，再看 Bench 的 `llm-bench-schema-init`、两端的 `<release>-migrate` 及应用日志。升级前迁移检查 `<release>-schema`。检查 Job 是否已被 TTL 回收 |
| 初始化报错或 401 | 检查字段名、命名空间、账号角色和无尾换行格式。确认 AutoTune 的服务 Key 与 Bench 一致。阅读失败的 Job 日志时脱敏，禁止收集带凭据的完整清单 |
| Bench 成功而 Campaign 失败 | 检查健康检查 token 预算、模型路径、Chart 版本和实际启动参数。跨站时检查集群 DNS、NetworkPolicy、策略回调和租约 |
| 卸载长时间 Terminating | 检查 `llm-bench-drain`、Worker Pod、Redis、数据库和卷占用。检查 Job 能调度并连接 Kubernetes API。不要移除 PVC finalizer 或强杀在途任务 |

**仅在明确回收这套环境时执行**。核对上下文、两个 namespace 的 UID、release 和备份。停止新提交，等 Bench 排队和运行数均为零，结束 Campaign、租约和独立端点。先移除 AutoTune，再移除 Bench。

```bash
helm uninstall "$AT" -n "$NS" --wait --timeout 10m
helm uninstall llm-bench -n "$NS" --wait --timeout 10m
kubectl -n "$NS" get pods,jobs,pvc
kubectl -n "$GPU_NS" get pods,jobs,svc,llmservices,quota
```

本例的 Bench pre-delete Job 先将本 release 的 Worker 缩至 0，等待其 Pod 完全退出后才允许移除 Redis 和 PostgreSQL。独立服务账号只可读取该 Deployment、修改其 scale 并列出本空间的 Pod。240 秒是卸载检查期限，不改变长任务的退出宽限。失败时先排障再重试，取消卸载需检查 Worker 副本数。旧版或无权创建相关 RBAC 时，在 `bench-site.yaml` 中把 `uninstall.drainWorkers` 设为 `false` 后安装，卸载前人工执行 `kubectl -n "$NS" scale deploy/llm-bench-worker --replicas=0` 并确认所有对应 Pod 消失。

保留的数据库卷与配套 Secret 需要一起管理。Bench 上传卷可能随卸载删除。卸载不等于清空数据库，复测首装应使用新后缀。不要对共享 namespace 做批量删除。
