# AutoTune Agent 清单 v2

一个可运行的 Agent 由**版本化的实现**和**这一轮采用的参数**共同确定。实现定义了要运行哪些程序、以什么方式启动、怎样接入 Workspace，以及可调参数的范围。只带走镜像地址会丢失其他容器、启动方式和参数。单独带走一个 Recipe 只能复用调优产物。

[JSON Schema](../backend/app/workspaces/agent-v2.schema.json) 适用于 YAML 和 JSON。可从[单镜像示例](minimal/agent-v2.yaml)或[双容器示例](multi-container-v2.yaml)开始。示例使用占位镜像和摘要，运行前需替换成实际构建产物。单镜像示例假定镜像入口会启动 [agent.py](minimal/agent.py)。

## 哪些字段跟随 Agent

| 字段 | 含义 | 生效位置 |
| --- | --- | --- |
| `schema_version` | 清单格式版本，导出为字符串 `"2"`，兼容导入 `"1"` | 离线校验和导入 |
| `kind`、`version` | 目标注册表内的实现标识 | AgentKind |
| `contract`、`hosting` | Workspace 调用协议版本和运行方式，当前为 `"1"` 和 `hosted` | AgentKind |
| `pod.containers` | 一个或多个容器，每个容器指定唯一名称和含摘要的镜像，可声明启动参数、工作目录、环境绑定、共享目录和资源 | AgentKind |
| `capabilities` | 声明支持的交互能力，例如 brief、events。权限始终由平台独立判断 | AgentKind |
| `params` | 参数名对应默认值，或带有 `default`、`choices`、`min`、`max`、`max_length` 等约束的声明 | AgentKind |
| `values` | 可选的实际参数。导出参赛实例时保留该次报名的完整有效参数 | Workspace 的 `agent.params` |
| `description`、`extensions` | 说明和带域名命名空间的元数据，仅供展示和追溯 | 清单元数据 |

**版本相同的判断**。在同一注册表中，按平台默认值补齐可选运行字段，按键比较映射、按顺序比较容器和命令，能力按集合比较。镜像摘要、启动命令、环境绑定、资源、挂载、契约、能力或参数定义改变都需要新版本。描述和扩展不参与运行。跨注册表同名同版本也要比对实现，冲突时拒绝覆盖。清单由注册记录的允许字段构造，不能直接序列化数据库对象或实际 Pod。

**参数的语义**。省略 `values` 可分发实现模板。导入实例时，`values` 覆盖默认值，未声明的参数一律拒绝。CPU 验收用模板启动，因此参赛版本的必填参数需要提供默认值。参数通过 `{params.name}` 绑定到指定环境变量。平台不执行脚本模板、动态引用或参数默认值计算。示例中的运行时用 `TA_LLM_THINKING` 读取 `llm_thinking`。同一实现使用不同参数时需要保留这项差异。模型、数据集、卡型、LLM 端点和预算仍会影响结果，复现实验还要单独保存评测条件。

**平台保留项**。账号、权限、凭据、集群、网络、节点、卷、Workspace ID、模型、榜单、Recipe、成绩和默认 Agent 指针都不进入清单。管理员将某个版本选为默认值时，建议另存精确的 `kind + version + params` 引用，保留前一引用用于回退。导入冠军本身不会改变默认值。

## 安全和兼容性

- 单镜像是只有一个元素的 `pod.containers`。注册接口的 `image` 简写在导出时展开，显式保留注入变量。至少一个容器须绑定 `{api}`、`{workspace}` 和 `{token}`。容器按需另绑 `{llm.base_url}`、`{llm.model}`、`{llm.api_key}`。每个绑定必须占据完整变量值。托管竞赛把 LLM 请求送往计量代理。
- 只接受数据卷内的相对子目录。平台生成工作负载，清单没有任意 Kubernetes 字段、宿主挂载、ServiceAccount、网络配置或安装钩子。命令是容器进程的参数数组。校验阶段不会执行命令、访问外部地址或拉镜像。
- 格式上限为 64 KiB、8 个容器、64 个参数。平台可以进一步收紧限制，当前默认最多 4 个容器。目标平台还需要检查镜像来源、内容与签名、配额、契约和能力支持情况，并在隔离环境重新验收。摘要只能固定内容，无法证明代码可信。
- 禁止任何明文凭据。校验器能识别常见敏感变量名，无法识别所有藏在普通字符串、命令或镜像中的秘密。发布前还需要凭据扫描和人工审查。
- 两个版本均拒绝未知字段和未知格式版本。仅 `extensions` 可以携带非执行性扩展，键形如 `example.org/source`。需要新增运行能力时升级契约或清单版本。

## 验证与产品映射

从仓库根目录使用后端环境执行以下命令。

```sh
backend/.venv/bin/python agents/validate_agent.py agents/minimal/agent-v2.yaml
backend/.venv/bin/python agents/validate_agent.py agents/multi-container-v2.yaml
```

[离线校验器](validate_agent.py) 在结构校验后检查重复名称、参数值和变量引用。只接受单个文档，拒绝重复键、锚点、别名和非 JSON 标量。

在 Agent 页面导入文件，或将 YAML / JSON 原文作为 `POST /api/v1/agents/import` 的请求体。旧清单的 `params_schema` 转换为声明，旧的 `params` 用作实例值。注册复用现有身份、所有权、镜像策略和配额检查。同一实现重复导入可直接复用。返回的 `registered` 是注册记录，`agent` 可以放入产品 `POST /api/v1/workspaces` 请求。实例参数不会写入共享模板。

| 获取方式 | 内容 |
| --- | --- |
| Agent 页的导出模板，或 `GET /api/v1/agents/{kind}/{version}/export` | 带默认值的实现定义 |
| 赛事报名页的导出实例，或 `GET /api/v1/arena/tournaments/{slug}/enrollments/{id}/export` | 实现定义和该次报名的有效参数 |

导出仅限所有者或管理员。下载内容是 JSON 清单，镜像通过摘要引用。清单不搬运镜像，不修改默认版本，不提供跨环境凭据。导入后需在目标环境按当地策略授权和验收。

[产品映射测试](../backend/tests/test_hosting.py) 使用在线模型调优草稿验证参数传递。[清单往返测试](../backend/tests/test_arena_core_enablers.py) 覆盖新旧格式和多容器，镜像和外部模型均未实际执行。
