# BFCL V4 工具调用调优

用 **Hub 赛道**提交成绩，或用 [AutoTune Job](runs.md) 单独测量一份已保存的配置。
两种提交都可以为独立的 `bfcl_v4` 基准指定多档并发。需要 Agent 持续搜索时，
请使用 [Workspace](workspaces.md)。已有 Campaign 记录可从 Runs 查看。

请先确认 LLMBench 的 API 和 worker 都支持 BFCL、仅测量和多档扫描。
推理端点需支持原生流式工具调用，并配置与模型匹配的工具调用解析器。
基准决定题集、每类题数、重试、时间预算和采集要求。Smoke 题集每类仅一题，
适合检查流程。比较性能时请固定题集、样本数、超时和重试策略。

可在 AutoTune 的 `/api/docs` 查看接口，脚本可使用[账号的 API 密钥](account.md#api-keys)。
以下示例中的配置 ID、版本、模型、基准和资源池都需要换成实际值。
每次提交新的 Job 或 Hub 条目时请设置唯一的 `Idempotency-Key`。
如果响应丢失，用同一键和原请求重试。修改档位或配置后请使用新键。

## 提交到 Hub 赛道

1. 读取 `GET /api/v1/hub/tracks/{slug}`，确认赛道已开放，基准仅含一个 BFCL 模块。
   将 `current_revision_id` 填入下方的 `expected_track_revision`。
2. 向 `POST /api/v1/hub/tracks/{slug}/entries` 提交已保存的配置和扫描范围。

```json
{
  "config": "27",
  "expected_track_revision": "07d3178e05514154",
  "bfcl_sweep": {"min": 1, "max": 8, "points": 5}
}
```

返回 `202` 后检查 `bfcl_sweep.resolved_concurrencies`，本例为 `[1, 3, 5, 6, 8]`。
通过 `GET /api/v1/hub/tracks/{slug}/entries/{id}` 跟踪状态。若新提交因赛道版本变化
返回 `409`，刷新赛道并复核规则后再提交。基于旧条目创建新版本时，省略 `bfcl_sweep`
会继承旧条目的扫描计划，显式传 `null` 才会清除覆盖。
回执中的 `bfcl_sweep: {}` 表示没有提交级覆盖。如果已发布的基准包含
`concurrency_grid`，仍会按该网格扫描。只有没有预设网格时才使用固定
`concurrency`。比较两次成绩前，先核对执行参数和实际测量点。

## 单独测量一个配置

使用已封存、已启用的仅测量基准时，LLMBench 负责执行和官方判题，AutoTune 按指定
Target 的规则选档和判定。已持有匹配的 Target 时可直接提交 Job。使用 LLMBench
原生计分基准时则省略 `target`。独立 Job 不会自动提交到 Hub 榜单。

调用 `POST /api/v1/targets` 创建独立目标。以下示例按每卡总 TPM 排名，要求整体准确率
至少为 0.8。请根据同一题集和生成配置的参考测量校准这个绝对下限。例如参考准确率为
0.85，允许下降 5 个百分点时，填入 `0.8`。创建或修改 Target 时使用旧 Campaign 的
`relative_to` 或 `factor` 指定相对阈值会返回 `422`，请改用绝对值。

```json
{
  "model": {"hf_id": "Qwen/Qwen3-8B"},
  "model_path": "/models/qwen",
  "card_type": "H100",
  "benchmark": "bfcl-tool-use-v1",
  "objective": {"metric": "bfcl_v4/total_tpm_per_gpu", "direction": "maximize"},
  "redlines": [{"metric": "bfcl_v4/accuracy[overall]", "op": ">=", "value": 0.8}]
}
```

将返回的 `id` 和 `revision` 填入下面的 `target`，保留相同的基准 slug 和模型路径。
向 `POST /api/v1/jobs` 提交测量请求。

```json
{
  "config": "27",
  "benchmark": "bfcl-tool-use-v1",
  "target": {"id": "6", "revision": 1},
  "model_path": "/models/qwen",
  "pool": "lab",
  "bfcl_sweep": {"min": 1, "max": 8, "points": 5}
}
```

返回 `202` 后核对 `benchmark_pin.bfcl_concurrency_grid`，通过 `GET /api/v1/jobs/{id}`
查看本次测量。省略 `bfcl_sweep` 或传 `null` 时使用基准默认配置。详情中的 `done`
表示完成测量。对于仅测量 Job，请查看 `qualification.status` 和
`qualification.reported_concurrency.bfcl_v4`。缺少合格判定时不要推断为通过。

## 扫描和选档

- `bfcl_sweep` 在 1 至 128 的整数范围内线性选取 2 至 16 个不同档位。范围内需有足够的
  整数，且档位受服务端上限约束。Job 和 Hub 的提交接口都不接受原始 grid 或 `extra_params`。
  与其他模块组合的基准不能在提交时覆盖 BFCL 扫描计划。
- 同一部署按升序逐档执行，档位间共用端点缓存。`case_concurrency` 是同时运行的用例数。
  一道多轮题可能顺序发起多次 HTTP 请求，重试还会增加请求次数。固定并发只记录一个点。
  自动对比报告要求双方都采用固定并发或都采用扫描，即使扫描覆盖了同一个固定并发值。
- `max_seconds` 是每档预算。总预算默认是档位数乘以每档预算，基准可设置
  `max_total_seconds`，总预算上限为 47 小时。请区分执行超时和未开始的档位。
- AutoTune 从通过采集要求和评测约束的点中选择总 TPM 最高的点，同值时选择并发较低的点。
  排名读取选定点上的目标值。例如并发 2 和 8 均达标，总 TPM 分别为 9,600 和 7,200，
  输出 TPM 分别为 3,000 和 6,000。系统选择并发 2，若以输出 TPM 排名就使用 3,000。
- 部分点失败或超时后，仍有可用点且整次提交满足赛道要求时可以入榜。主动取消的提交不能入榜。
  已完成判题的档位也可能缺少必需指标或采集覆盖率不足。AutoTune 会跳过带有
  `point_diagnostics[point_id].collection_issues` 的点。可选读数缺失时查看对应原因，不要填零。

## 核对指标和单位

对仅测量基准，使用 `GET /api/v1/benchmarks/{slug}/metrics?instance=bfcl_v4`
查看封存的指标、统计量、维度和单位。以下示例使用独立 BFCL 的实例名。

| 指标 | 含义 |
| --- | --- |
| `bfcl_v4/accuracy[overall]` | 整体官方判题准确率，范围 0 至 1 |
| `bfcl_v4/total_token_rate` | 生成阶段的输入加输出 token 数除以生成耗时，单位为 token/s，要求输入和输出 usage 覆盖完整 |
| `bfcl_v4/total_tpm_per_gpu` | 每分钟输入加输出 token 数除以实际 GPU 数 |
| `bfcl_v4/ttft@p90` | 到首个生成 token 的延迟 P90，包含推理 token，单位为毫秒 |
| `bfcl_v4/bfcl.answer_ttft@p90` | 到首个回答文本或工具调用的延迟 P90，单位为毫秒。旧别名为 `bfcl_v4/ttft_ms@p90` |
| `bfcl_v4/e2e_latency@p90` | 单次 HTTP 请求端到端延迟 P90，单位为毫秒 |

原生报告中的 `passed_cases_per_hour`、`ttft_coverage` 和各项 usage 覆盖率
不一定出现在仅测量指标目录中。配置目标和红线前应先核对该版本的实际能力。
跨版本比较时还应核对归档里的 BFCL revision 和 `protocol_hash`。
