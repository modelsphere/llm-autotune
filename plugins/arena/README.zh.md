# Arena 持续榜的运行与权限

Arena 管理多个 Tournament。每个 Tournament 绑定若干 Hub Track，按参赛版本和赛道展开任务。一个 Run 使用一个独立 Workspace，只处理一种模型与卡型。平台按可用资源逐步补齐矩阵。新增赛道仅为活跃报名补跑，替换参赛版本、归档或退赛会取消旧的排队任务并请求停止运行中的 Workspace。

## 报名与评测

```mermaid
sequenceDiagram
    actor Owner as 参赛者
    participant Arena as Arena
    participant Core as AutoTune
    participant Agent as 托管容器
    participant Eval as 评测器
    Owner->>Core: 注册 kind、version 和固定摘要的镜像
    Owner->>Arena: 选择赛事并请求 CPU 契约检查
    Arena->>Core: 创建独立的模拟 Workspace
    Core->>Agent: 启动并注入任务令牌
    Agent->>Core: 心跳、提交任务、声明最终配置并结束
    Core-->>Arena: 检查结果
    Owner->>Arena: 报名已验收的版本和参数
    loop 每个活跃赛道分别调度
        Arena->>Core: 按固定的 Target 修订和起始配置创建 Workspace
        Core->>Agent: 按资源分配启动实例
        Agent->>Core: 提交候选配置并声明最终选择
        Core->>Eval: 独立复测
        Eval-->>Core: 测量、质量指标、基准哈希
        Core-->>Arena: 复测证据与用量
        Arena->>Arena: 核验基准、质量判定和排名
    end
```

注册支持单镜像简写和多容器 `pod.containers`。正式排名要求所有镜像都带 SHA-256 摘要，版本通过 CPU 检查。普通产品的外部 Agent 仍可使用常规 Workspace。参赛镜像主动调用平台 API，开发者可从[最小实现](../../agents/minimal/agent.py)和[可移植清单](../../agents/README.zh.md)开始。

计分只采纳通过复测的最终 Job 和 Result。按赛道目标方向计算相对基线的加速比，再按赛事配置聚合，默认使用加权几何平均。覆盖率不足、无可行结果或无有效分数的行没有正式名次。临时行不影响正式行的对手、积分和赛道最优值。退赛保留已有可比成绩，版本被替换或归档后仅作历史展示。向 Hub 提交的是配置，Agent 实现另行管理。

## LLM 用量

在设置中的 LLM Endpoints 登记模型。单价可选，按每百万 Token 填写美元成本。缓存输入单价留空时沿用普通输入单价。全部留空时只统计 Token。Arena 直接使用各 Endpoint 的单价，无需安装 Hub 收益定价插件。

赛事可以为每次运行设置 Token 和美元费用上限。预算只接受正数，Token 上限须为正整数，留空表示不设该项上限。代理在下一次请求前检查累计用量，单次请求可能使累计费用超出预算。未配置单价时，请使用 Token 上限控制用量。

## 谁能改赛道

Hub 管理公共 Track。每个 Tournament 独立持有赛道快照、版本、Target ID 及修订、基准标识与哈希、基线测量和起始配置。绑定不取得整条 Track 的独占编辑权。两个赛事可以采用同一赛道的不同版本，直接在赛事内编辑 Hub 内容也会影响共享源。仅权重、局部预算、状态、池和节点约束属于本赛事。

| 变化 | 处理 |
| --- | --- |
| 增加赛道 | 对活跃报名补跑，其他赛道保持原成绩 |
| 兼容元数据 | 更新绑定，无需计算新成绩 |
| 质量门槛、兼容基线或被认可的基准哈希更新 | 根据保存的复测指标重新判定，缺失质量项不放行 |
| 模型、硬件类型、目标指标、SLO 或不兼容基准变化 | 停止旧任务，标记旧成绩失效，仅为活跃报名重新排队 |

持续榜统一运行 `auto_rejudge`。兼容更新由调度器自动同步。破坏性变更要先预览，再由管理员确认同步。若 LLMBench 原地改写了当前基准，旧版本无法保证可执行，暂停该赛道的新派发。同步需要可用的同源基线及起始配置。需要长期并行运行两个不兼容版本时，为新版本创建独立的不可变基准与赛道。

## 身份与权限

| 身份 | 可执行操作 | 主要限制 |
| --- | --- | --- |
| 参赛者 `contestant` | 账户信息和密码、自己的托管 Agent 注册与状态、契约检查、报名管理、赛事和结果查询 | 默认拒绝未明确开放的接口，包括直接创建 Workspace、Job、资源池和平台设置。登录令牌和已有账户 API Key 受相同限制 |
| 产品用户 `user` | 使用产品功能及管理自己的参赛记录 | 不分配给公开报名者。不能代替竞赛容器发起写操作 |
| 平台管理员 `admin` | 配置赛事、资源、配额、同步赛道、取消或重试、批准向 Hub 提交配置 | 同样需要通过契约检查，通过赛事管理接口干预调度 |
| Agent 的 Workspace Token | 本次任务的心跳、配置、测量、部署、结果声明、结束及平台允许的只读辅助接口 | 不继承账号权限。隔离任务只能引用本任务的起始配置、基础配置及本任务测过的配置。计量代理只向隔离任务开放推理请求 |
| 调度器 | 创建 Workspace、分配资源、注入短期凭据和回收任务 | 平台内部调用，凭据不写入可移植清单 |

独立竞赛实例应先配置管理员与独立的 JWT 密钥，再启用 `AUTOTUNE_CONTESTANT_SIGNUP=true` 和 `AUTOTUNE_ALLOW_SIGNUP=true`。该模式下没有管理员时拒绝自助开户。开关默认关闭，以保留现有产品注册行为。已有账号需单独审查，不能通过打开开关将旧账号自动降权。当前新角色由平台管理员管理。后续可将赛事运营和生产发布分配给不同人员，按赛事授权运营者，生产发布权限只存在于生产端。

默认每名非管理员可登记 5 个 kind，每个 kind 10 个版本，含归档版本。每人同时最多 1 个待检查或检查中的版本、每场最多 3 个活跃报名、跨场最多 2 个运行任务。注册限额在 `agent_hosting` 设置，报名与并发限额在 `arena` 设置。管理员在 Agent 托管设置中选择默认 LLM 端点。赛事可固定另一个端点，选择托管默认时会随平台设置变化。

### CPU 验收

在 Agent 注册表中选择版本和开放中的赛事，调用 `POST /api/v1/arena/agents/{kind}/{version}/check?tournament={slug}`。管理员还可选择草稿赛事。同一版本的通过记录可以跨场复用。版本所有者和管理员可在检查记录中取消排队或运行中的 CPU 验收，对应接口为 `POST /api/v1/arena/agents/{kind}/{version}/checks/{check_id}/cancel`。取消时会请求停止绑定的验收 Workspace，不会撤销已有的通过资格或停止正式比赛。Workspace 令牌不能取消验收。升级到 `arena_005_check_tournament` 会保留历史验收记录，旧队列中没有指定赛事的检查需要重新提交。

模拟引擎使用赛事资源池及其节点限制。赛事按赛道分配资源时，选取首个有可用资源池的活跃赛道。无绑定时拒绝检查。Agent 本身仍由隔离托管环境启动。模拟引擎只使用 CPU，不挂载模型权重。Kubernetes 环境需要允许在评测命名空间管理 Deployment 和 Service。使用集群内 DNS 时只创建 ClusterIP 服务。

平台使用内置的 `autotune-quickstart-v1` 在模拟引擎上验证心跳、任务执行、最终结果复测和工作区退出。分数不计入榜单。启用 LLMBench 自动创建时，平台会按模板创建并锁定该基准。关闭自动创建时，需要提前在 LLMBench 中准备已锁定的同名基准。

**开放前的部署条件**。使用独立的竞赛集群、数据库、存储和凭据。部署侧验证默认拒绝出站、仅开放专用 HTTPS 入口、阻断生产和云元数据地址、限制镜像来源并执行镜像审查。竞赛平台无生产凭据，也无生产 API 路由。代码中的账号权限和 Pod 安全设置无法单独证明集群隔离。公开开放前还需验证参数中的敏感信息、日志脱敏、并发计费和额度耗尽行为。

## 迁移与后续事项

旧资源表或尚未转换为 Revision 的赛道需要[离线升级](../../docs/upgrading.md)。先停止接收新任务，排空任务并核对资源释放，停掉旧版 AutoTune API 和 worker。在同一停写窗口备份两库与相关存储。保留 LLMBench 只读导出能力，使用新版后端及目标插件组合执行以下步骤。空库和已转换为 Track Revision 的库跳过归档。Helm 的滚动升级检查会在改表前拒绝不兼容的旧结构。

```bash
# TRACK_DATABASE_URL 指向升级前的数据库，使用同步 SQLAlchemy URL。
# 在受限目录用新文件名导出。迁移进程需要能读取此文件。
unset AUTOTUNE_TRACK_ARCHIVE
python -m autotune_hub.migrations.track_conversion --capture "$PWD/track-archive.json"
export AUTOTUNE_TRACK_ARCHIVE="$PWD/track-archive.json"
python -m autotune_hub.migrations.track_conversion
# 核对报告无误后，确认 AUTOTUNE_SYNC_DATABASE_URL 指向目标库，启用 hub 和 arena 插件。
python -m app.db.bootstrap --schema-only
```

逐项核对报告中的缺失基准和未解析的参考测量。开放赛道缺少已核验的基准会阻止 Hub 转换。若旧机器已下线，已结束的任务保留原始名称，仍在执行或排队的任务须先处理。迁移遇到失效的赛道节点绑定会保留原 ID 并告警，管理员需核对后重新绑定。Core 资源迁移无法原地降级，若要回退请恢复整库备份。

升级到 `arena_004_scoring_revision` 后，旧绑定仅在快照匹配时自动补齐 Target。旧成绩若无复测证据，只能在历史记录中查看，管理员需安排重测。旧的外部执行版本需要重新注册为固定摘要的托管版本，再验收、报名。部署时同步更新 Hub 迁移链和平台版本。

- 赛事开放后支持立即派发和手动开关。手动开启期间持续派发，关闭后继续保留队列和运行中的任务。旧窗口使用 `window_open`，手动波次使用 `wave_open`。旧的 cron、窗口时长和自定义镜像开关不生效，原值保留。达标配置只支持关闭回流或管理员审批，旧的 `auto` 仍需审批。
- 赛事可为全场指定统一 LLM 端点，或以 `byo` 允许管理员按报名指定平台端点。未指定报名端点时使用赛事默认端点，最终回退到托管默认端点。
- 后续可补充镜像搬运、离线包签名、生产审批、默认版本选择与回退。见[Agent 清单](../../agents/README.zh.md)和[托管隔离与验收](../../deploy/arena/README.zh.md)。
- 后续体验改进包括注册页面的完整 YAML 编辑、配额剩余量、更多跨赛事实验对比与失败原因展示。
