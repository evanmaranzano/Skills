# 容量压测（stress_v2）与 18 轮长对话缓存（cache18）

本文档固化 2026-12-01 三家供应商实际跑完的 v2 评测流程：并发阶梯压测、18 轮长对话 Prompt Cache、逐请求/逐轮样本留存与三张汇总表。所有数值口径与已归档数据一致；示例只使用占位符，不写死本机路径、供应商名称或模型名。

## 适用场景

- 新模型/供应商准入时评估**容量与限流表现**：在 1–100 并发下测可见首字延迟、端到端时延、成功率与 Goodput，判定「可稳用并发」。
- 验证**长对话 Prompt Cache**：2 段独立会话 × 18 轮，观察冷启动、逐轮增长、命中率、上下文上限与 429/额度行为。
- 为领导汇报、供应商整改和后续复测保留**可重算的原始样本**，而不是只留一张汇总表。

## 与 v1 的关系

| 能力 | v1 `run --with-stress` | v2 `perf` |
| :--- | :--- | :--- |
| 定位 | 快速探针，报告附录 | 容量验收与长期存档 |
| 并发阶梯 | `execution.stress_concurrency_levels` | `perf.concurrency_levels`，可 CLI 覆盖 |
| 逐请求样本 | 不落盘 | 每档完整落盘 |
| Goodput | 修正后同样要求可见 TTFT 存在 | 同口径 |
| 止损 | 仅成功率 <50% | 成功率 / 429+5xx / 慢模型 / 致命码 |
| 长对话缓存 | 无 | cache18 |
| 门禁结论 | 参与报告 | **不参与** `run` 的四态门禁与退出码 |

v2 是独立子命令，复用现有协议 adapter、遥测与错误分类；`run` / `render` / `diff` / `notify` / `dashboard` / `mock-server` 的既有行为与退出码不变。

## 产物与目录结构

每次运行（一次 CLI 调用）落一个运行目录：

```
<out-dir>/<run_id>/
  manifest.json              # 运行参数、模型清单、开始/结束时间（不含密钥）
  stress_v2/<slug>.json      # 每档聚合 + 逐请求样本
  cache18/<slug>.json        # 每轮聚合 + 逐轮样本
  summary_v2.md              # 总表 / 并发表 / 缓存表 + 异常与校验
```

- `<slug>` 由 `target_model` 派生，只保留字母、数字、`.`、`_`、`-`；重名自动追加序号。
- `--stage stress` 只生成 `stress_v2/`；`--stage cache` 只生成 `cache18/`；`--stage both` 生成两者。**同一 run_id 不要分两次调用**，否则第二次会追加随机后缀；需要完整档案时用 `--stage both`。
- 运行中每完成一档、每完成一轮都会重写对应 JSON，进程中断也保留已产生的样本。

### 保留要求

1. 原始样本（`stress_v2/*.json`、`cache18/*.json`）必须与汇总一起归档，**不得只保留 `summary_v2.md`**；汇总中的每个比例都应能由样本重算。
2. 归档按日期与供应商分层，保留 `manifest.json`、配置副本（仅 `api_key_env`，不含明文 Key）与运行日志。
3. 建议对归档目录生成 `SHA256SUMS.txt`，并在复测时与上一版逐文件比对。
4. 原始样本默认长期保留；如受存储限制需要清理，先确认汇总与证据已另行备份，并记录清理范围。

## 完整流程

### 1. 准备供应商配置

复制 `<SKILL_DIR>/configs/provider.example.yaml` 到工作区，填写 `target_model`、`provider_name`、`primary_protocol`、各协议 `base_url` / `model`，以及可选的 `perf` 块：

```yaml
target_model: <MODEL_ID>
provider_name: <VENDOR>
primary_protocol: openai_chat
protocols:
  openai_chat:
    enabled: true
    label: OpenAI 兼容
    base_url: https://<VENDOR_HOST>/v1
    api_key_env: VENDOR_API_KEY
    model: <MODEL_ID>
    timeout_s: 180.0
perf:
  concurrency_levels: [1, 4, 8, 16, 32, 64, 100]
  stress_max_tokens: 2048
  request_timeout_s: 180.0
  ttft_slo_ms: 10000
  e2e_slo_ms: 60000
  level_cooldown_s: 15
  fatal_error_codes: [5006]
  cache_turns: 18
  cache_sessions: 2
  cache_first_prompt_tokens: 2800
  cache_turn_growth_tokens: 3150
  cache_prompt_cap_tokens: 60000
  cache_max_tokens: 1024
  cache_turn_wait_s: 15
```

- 密钥只通过 `api_key_env` 指向环境变量；配置、日志、样本、汇总都不得出现明文 Key。
- 一次 `perf` 运行使用**首个 `--config` 的 `perf` 块**作为统一参数，CLI 可覆盖；多模型时各 `--config` 的接口地址、模型名仍各自读取。需要不同参数时分开运行。

### 2. 压测

```bash
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_<vendor>.yaml \
  --stage stress \
  --out-dir ./perf_runs
```

常用覆盖项：`--levels 1,4,8,16,32,64,100`、`--max-tokens 2048`、`--timeout-s 180`、`--ttft-slo-ms 10000`、`--e2e-slo-ms 60000`、`--cooldown-s 15`、`--slow-ttft-p50-ms 60000`、`--fatal-codes "5006"`（空字符串表示不启用致命码）。

### 3. 18 轮缓存

```bash
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_<vendor>.yaml \
  --stage cache \
  --out-dir ./perf_runs
```

常用覆盖项：`--turns 18`、`--sessions 2`、`--cache-max-tokens 1024`、`--turn-wait-s 15`、`--first-prompt-tokens 2800`、`--turn-growth-tokens 3150`、`--prompt-cap-tokens 60000`、`--gate-first/--no-gate-first`。

### 4. 汇总

```bash
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_<vendor>.yaml \
  --stage both \
  --out-dir ./perf_runs
```

运行结束自动生成 `summary_v2.md`；其中「异常清单与校验」会用逐请求/逐轮样本重算成功率、Goodput、命中率、分位数与计数，发现聚合值不一致会逐条列出。

### 5. 归档

把整个 `<out-dir>/<run_id>/` 按日期与供应商归档；配置副本、日志、`SHA256SUMS.txt` 一并保留。复测时先对上一版做文件级校验，再比较 `summary_v2.md`。

## 压测 stress_v2

### 参数与固定口径

| 项 | 默认 | 说明 |
| :--- | :--- | :--- |
| 并发阶梯 | `1,4,8,16,32,64,100` | 可配置；建议保持递增 |
| 每档请求数 | `max(2 × 并发, 4)` | 固定 |
| `max_tokens` | `2048` | 固定短提示词，避免长输出干扰容量结论 |
| 单请求总超时 | `180s` | 整个请求的硬截止，不只是读超时 |
| 重试 | 不重试 | 压测如实反映供应商 SLA |
| 档间冷却 | `15s` | 避免上一档余波污染下一档 |
| 提示词 | `请简要列出网关高可用的 3 个关键指标，每条不超过 10 字。` | 与 v1 一致 |

### 成功、Goodput 与延迟口径

- **流完整性（v2 统一判定）**：HTTP 200 之外，还要求流正常结束（OpenAI Chat 收到 `[DONE]`、Anthropic 收到 `message_stop`、Responses 收到 `response.completed`）。2xx 但缺结束标记的请求判**失败**：保留逐请求样本（`done_seen=false`），不计入成功率、Goodput 分子、成功延迟分位数与 TPS；stress_v2 与 cache18 共用同一判定（`perf_common.is_usable_sample`）。
- **成功率**：HTTP 200、无传输/解析错误且流完整。仅返回 reasoning、纯空白或只有 tool call 而无可见正文的 200 响应**计入成功率**（流正常结束时），但**不计入 Goodput**（与归档口径一致）。
- **Goodput**：该档**全部已发请求**中，**存在非空白可见正文**且 `可见首字 TTFT ≤ 10s`、`E2E ≤ 60s` 的占比；分母含失败请求，不含因致命码中止而**未发出**的请求。纯空白流、仅 reasoning、以及只有 tool call 而没有可见正文的响应均不计入 Goodput，也不进入可见首字分位数；带可见正文的工具调用响应照常计入。
- **TTFT-visible**：第一个可见内容 token（含 tool call）的时间，仅对带可见正文的样本计入 P50/P95；**TTFT-any**：第一个任意 token（含 reasoning）的时间。两者都记录 P50/P95；推理模型的可见首响延迟用 TTFT-any 解释。
- **E2E**：P50/P90/P95；**TPS**：成功请求的输出 token 总数 ÷ 成功请求 E2E 秒数之和。
- **分位数**：线性插值，只在成功且该指标存在的样本上计算（与 v1 的 `_percentile` 一致）。归档的旧驱动使用最近秩法，逐位比较时可能差一个样本位，比较趋势而非单个小数。
- **状态与错误分布**：`status_counts`（无状态码时用错误类型占位）与 `error_types`；另记 429、5xx、超时、网络错误、仅 reasoning/空可见、缺流结束标记（`count_stream_incomplete`）计数。

### 止损规则（满足任一即停止升档，未跑档标「未测」）

1. 单档成功率 `< 50%`。
2. 单档 `429 + 5xx ≥ max(2, 该档请求数 × 10%)`。
3. 从 `c=4` 起，可见 TTFT P50 `> 60s`（慢模型）；`c=1` 只有 4 个请求，仅作参考。
4. 命中配置的**致命错误码**（例如额度/套餐类的 `5006`）立即停止，并记录该档实际发出的请求数。

- 致命码触发后，排队中尚未发出的请求不再发送；该档同时记录 `planned_requests` 与 `total_requests`，`aborted=true`，Goodput 分母用**实际已发**请求。
- 429 退避 15s/30s 是**缓存阶段**的行为（见下）；压测阶段不重试。若要在压测阶段对 429 做退避重试，属于口径变更，需先与需求方确认。
- 停止后 `stopped_reason` 与 `levels_not_run` 写入 JSON；汇总表把未跑档标「未测（止损后不再升档）」。

### 可稳用并发

从 `c=4` 起，按阶梯顺序连续满足「成功率 ≥95% 且 Goodput ≥80%」的最大档位。任一级不满足即停止累计；`c=1` 不参与判定。结果写入 `stable_concurrency`，未达到任何档时为 `null`（汇总显示「无」）。

### 多模型与额度预算

- **逐模型串行**：同一账号/额度下，多个模型必须一个跑完再跑下一个；CLI 本身串行执行，不要用多个进程并发跑同一账号。
- 按供应商 RPM 预算决定档位与节奏。例如预算 260 次/分钟时，单档 `n` 个请求的理论最短时间约为 `n / 260 × 60s`；阶梯越高、单档请求越多，越容易把限流误判为容量上限。
- 冷却 15s 是下限，不是额度恢复保证；出现 429 时应按预算重新评估，而不是靠延长冷却掩盖。

## 缓存 cache18

### 参数与固定口径

| 项 | 默认 | 说明 |
| :--- | :--- | :--- |
| 会话数 | `2` | 每模型 2 段独立会话 |
| 轮数 | `18` | 每段会话 18 轮 |
| 首轮 prompt | 约 `2800` tokens | 由本地估算 + 服务端校准 |
| 逐轮增长 | 约 `+3150` tokens | 按服务端 `prompt_tokens` 校准 |
| 末轮上限 | `≤ 60000` tokens | 同时给回复预留 `max_tokens` 空间 |
| `max_tokens` | `1024` | 固定 |
| `temperature` | `0` | 固定 |
| 流式 | 是 | 记录 TTFT |
| 轮间等待 | `15s` | 可配置 |
| 单请求总超时 | `180s` | 可配置 |

### 校准与唯一前缀

- 先发一条**独立校准请求**（`max_tokens=16`），用服务端返回的 `prompt_tokens` 与本地估算的比值校正后续块大小；本地估算为 `len(text)/1.5`，不依赖第三方 tokenizer。
- 每段会话的第 1 轮以 `[run:<run_nonce>-s<session>] ` 开头，`run_nonce` 每次运行随机生成。该前缀保证**跨运行、跨会话唯一**，第 1 轮是冷启动，命中率应≈0。
- 同一会话后续轮次保留完整历史，前缀稳定，才能观察到缓存命中；**不要**在会话中途改写或删除首条消息（上下文 400 的截断除外，见下）。

### 命中率与缺失字段

- **命中率 = Σcached_tokens / Σprompt_tokens**，只统计**有效样本**：同时返回 `prompt_tokens` 与缓存字段，且 `prompt_tokens > 0`、`0 ≤ cached_tokens ≤ prompt_tokens`。
- 缓存字段按以下顺序探测：`prompt_tokens_details.cached_tokens`、`prompt_cache_hit_tokens`、`cached_tokens`、`input_tokens_details.cached_tokens`、`cache_read_input_tokens`。
- 字段缺失记「未返回」，**不按 0% 计**；`usage_cache_field` 记录实际命中的字段名，`usage_cache_returned / usage_prompt_returned` 记录覆盖情况。
- **异常用量与有效样本**：保留样本原始值（`prompt_tokens`、`cached_tokens`、`completion_tokens`），逐轮样本标记 `usage_valid`（字段缺失时为 `null`；`completion_tokens<0`、输入非正、cached 越界均为无效）与 `usage_anomaly_reasons`。有效样本 = 流完整、双字段均返回且 `prompt_tokens > 0`、`0 ≤ cached_tokens ≤ prompt_tokens`、`completion_tokens ≥ 0`（输出 token 字段可缺省：缺省不算异常、按有效样本计，仅已返回的负值判为异常）。文档级记录 `usage_valid_samples`（有效样本数）、`usage_invalid_samples`（双字段返回但用量非法，含负输出）、`usage_anomaly_samples`（负输出/负输入/cached 越界的样本数）、`usage_anomaly_counts`（按负输出、非正输入、cached>prompt、cached<0、缺输入字段、缺缓存字段分别计数）、`usage_missing_field_samples` 与 `usage_valid_coverage`（有效样本 ÷ 实跑样本）。逐轮 `turns[]` 同样给出 `valid_n`、`invalid_n`、`anomaly_n`、`anomaly_counts`、`valid_coverage`。异常样本**不进入命中率，也不进入 `max_context_tokens`**，且必须出现在汇总「异常清单与校验」里；有效样本为 0 时整体命中率显示「无有效样本」。
- **流完整性**：2xx 但缺结束标记的轮次判失败（`done_seen=false`），保留样本并计入 `stream_incomplete_samples`，不计入 `ok_requests`、有效缓存样本与命中率；若校准请求本身缺结束标记，按校准失败处理，整模型不再发后续请求。
- Anthropic 协议：`input_tokens` 不含缓存读写，因此分母取 `input_tokens + cache_read_input_tokens + cache_creation_input_tokens`（存在时），分子取 `cache_read_input_tokens`。
- 逐轮明细输出：每轮样本数、状态码集合、平均输入、平均命中、加权命中率、命中覆盖数（`hit_coverage`）、有效样本数（`valid_n`）、无效样本数（`invalid_n`）、异常样本数（`anomaly_n`）与分类计数（`anomaly_counts`）、有效覆盖率（`valid_coverage`）、缺结束标记数（`stream_incomplete_n`）、TTFT P50。
- 汇总输出：整体命中率、末轮命中率、`max_prompt_tokens`、`max_context_tokens`（prompt + completion 的最大值）、上下文截断事件数。

### 429、致命码与首模型门控

- 缓存阶段对 429 做**有界退避**：默认 15s、30s，最多 2 次；退避次数与累计等待写入该轮样本，最终仍失败则如实记录并停止该模型。退避不会掩盖失败。
- **任何 HTTP 错误都先识别并留存配置的致命错误码**（例如额度/套餐类的 `5006`），再决定退避或上下文裁剪：致命码**不消耗退避次数、不进入 400 上下文裁剪**，出现后立即停止整个模型，不再发任何后续请求（含第二段会话）。逐轮样本保留 `status`、`error_code` 与 `error`（脱敏），`stopped_reason` 记录 `fatal error code …`。
- **首模型校准门控**：一次运行里先跑第一个模型的首轮校准请求；若校准失败（非 200、错误类型不可用或流未完整），其余模型直接跳过，不再发任何请求，全部记「未测」，`calibration.skipped_by_gate=true`。用 `--no-gate-first` 可关闭。
- 校准成功但后续某轮请求失败（含 2xx 缺结束标记、HTTP 错误等）时，停止**当前会话**，并停止**该模型剩余的会话**（稳定前缀已被破坏，不再开第二段）；已产生的逐轮样本保留，汇总标「部分」；其他模型照常继续。

### 缓存标记与自动前缀缓存

- 缓存阶段的请求**不带 `cache_control` 标记**，只依赖端点自身的自动前缀缓存（同一会话前缀稳定即可命中）。
- 对需要显式缓存标记的端点（如 Anthropic 原生 API 的 `cache_control`），当前结果只能证明**缓存字段解析与统计口径**，不代表该端点开启显式缓存后的命中效果；需要显式标记的场景应另行补请求契约测试。
- 内置 Mock 会对长前缀自动计缓存，用于验证字段解析、统计与门控逻辑，不代表真实供应商的缓存实现。

### 上下文不足时的处理

若某轮返回 HTTP 400（通常为上下文/长度上限）：

1. 先缩小当前轮的背景块并重试一次；
2. 仍 400 则从最旧的 `(user, assistant)` 对开始丢弃，直到成功或无法再丢；
3. 在 `context_limit_events` 记录轮次、新的 prompt 上限、丢弃对数与最终状态，并在 `truncated_for_context` 标记。

截断会破坏缓存前缀，命中率下降是预期结果，应在汇总备注中说明。

## 样本 JSON 结构

### stress_v2/<slug>.json

顶层：

| 字段 | 说明 |
| :--- | :--- |
| `stage` | 固定 `stress_v2` |
| `run_id` / `slug` / `model` / `protocol` / `base_url` | 运行标识（不含密钥） |
| `prompt` | 固定短提示词 |
| `max_tokens` / `timeout_s` / `goodput_definition` | 实际参数与口径 |
| `stop_loss` | 成功率下限、错误预算、慢模型阈值、致命码 |
| `levels_requested` | 请求的完整阶梯 |
| `levels` | 已跑档位数组 |
| `stopped_reason` | 止损原因；未止损为 `null` |
| `levels_not_run` | 止损后未跑的档位 |
| `stable_concurrency` | 可稳用并发；无则 `null` |
| `started_at` / `finished_at` | ISO 时间 |

每档 `levels[]`：

| 字段 | 说明 |
| :--- | :--- |
| `concurrency` | 该档并发 |
| `planned_requests` / `total_requests` | 计划请求数 / 实际发出数 |
| `aborted` | 是否因致命码中止 |
| `success_requests` / `success_rate` | 成功数与成功率 |
| `goodput_requests` / `goodput_rate` | Goodput 数与占比 |
| `ttft_p50_ms` / `ttft_p95_ms` | 可见 TTFT 分位数 |
| `ttft_any_p50_ms` / `ttft_any_p95_ms` | 任意 token TTFT 分位数 |
| `e2e_p50_ms` / `e2e_p90_ms` / `e2e_p95_ms` | E2E 分位数 |
| `tps` | 输出 token / 成功请求 E2E 秒 |
| `status_counts` / `error_types` | 状态码与错误类型分布 |
| `count_429` / `count_5xx` / `count_timeout` / `count_network_error` / `count_empty_visible` / `count_stream_incomplete` | 关键计数；`count_stream_incomplete` 为 2xx 但缺流结束标记的样本数 |
| `samples` | 逐请求样本 |

逐请求 `samples[]`：`idx`（并发序号）、`status`、`error_type`、`error`（已脱敏、截断）、`error_code`、`ttft_visible_ms`、`ttft_any_ms`、`e2e_ms`、`in_tokens`、`out_tokens`、`cached_tokens`、`done_seen`、`finish_reason`、`text_len`。`done_seen=false` 即缺结束标记的失败样本，保留在档位 JSON 中。

### cache18/<slug>.json

顶层：`stage`、`run_id`、`slug`、`model`、`protocol`、`base_url`、`params`、`calibration`、`sessions`、`turns`、`requests`、`ok_requests`、`usage_prompt_returned`、`usage_cache_returned`、`usage_valid_samples`、`usage_invalid_samples`、`usage_anomaly_samples`、`usage_anomaly_counts`、`usage_missing_field_samples`、`usage_valid_coverage`、`stream_incomplete_samples`、`usage_cache_field`、`usage_cache_field_returned`、`total_input_tokens`、`total_cached_tokens`、`overall_hit_pct`、`last_turn_hit_pct`、`max_prompt_tokens`、`max_context_tokens`、`context_limit_events`、`truncated_for_context`、`stopped_reason`、`partial`、`started_at`、`finished_at`。

`sessions[]`：`session`、`run_prefix`、`turns`、`context_limit_events`（含 `fatal_error_code`）、`truncated_for_context`。

逐轮 `sessions[].turns[]`：`turn`、`status`、`error_type`、`error_code`、`error`（脱敏）、`retries_429`、`backoff_waited_s`、`prompt_tokens`、`cached_tokens`、`cache_field`、`hit_pct`、`usage_valid`、`usage_anomaly_reasons`（原因列表）、`completion_tokens`、`ttft_visible_ms`、`ttft_any_ms`、`e2e_ms`、`finish_reason`、`done_seen`、`reply_chars`、`context_trimmed`。

`turns[]`（按轮聚合）：`turn`、`n`、`statuses`、`avg_prompt_tokens`、`avg_cached_tokens`、`hit_pct`、`hit_coverage`、`valid_n`、`invalid_n`、`anomaly_n`、`anomaly_counts`、`valid_coverage`、`stream_incomplete_n`、`ttft_p50_ms`。

`calibration`：`status`、`error_type`、`error_code`、`error`、`done_seen`、`prompt_tokens`、`estimated_tokens`、`ratio`、`retries_429`、`backoff_waited_s`；被门控跳过时 `skipped_by_gate=true`。

## 汇总三张表

`summary_v2.md` 固定三张表。**渲染与重算校验的关系**：三张表直接渲染存档 JSON 的聚合字段（如 `success_rate`、`goodput_rate`、分位数、计数、`overall_hit_pct`、`hit_pct`、`usage_*` 覆盖），不会被静默改写；「异常清单与校验」再用逐请求/逐轮样本重算同一批字段并逐条列出差异。要改结论先改样本或口径，不要手改汇总。

### 总表

列：模型、压测最高档、该档 Goodput、全阶梯峰值 Goodput、稳定并发、全阶梯 429/5xx/超时/网络、缓存整体命中率、末轮命中率、max prompt、max context、备注。

- 最高档 = 已跑档位数组的最后一项；峰值 = 已跑档位中 Goodput 最大值（括号内为该档并发）。
- 稳定并发取 `stable_concurrency`；无则「无」。
- 缓存整体命中率 = `overall_hit_pct`；完成请求数少于 `turns × sessions` 时加「(部分)」。
- 末轮命中率取第 18 轮的加权命中率；该轮失败显示「失败(状态码)」，字段缺失显示「未返回」。
- 备注列出止损原因、门控跳过、上下文截断、缓存字段缺失等。

### 并发表

列：模型、并发、请求（实发/计划）、成功（率）、Goodput、TTFT-vis P50/P95、TTFT-any P50、E2E P50/P90/P95、TPS、429、5xx、超时、网络、备注。

- 请求列正常只显示实发数；`aborted=true` 时显示「实发/计划（中止）」。
- 成功率为成功数 ÷ 实发数；Goodput 为 Goodput 数 ÷ 实发数。
- 未跑档位显示「未测（止损后不再升档）」；最后一档的止损原因写入备注。
- 仅 reasoning/空可见的 200 响应在备注中单独计数。

### 缓存表

列：模型、请求（成功）、usage 覆盖、缓存字段、T1–T18、整体命中率、末轮命中率、max prompt、max context、备注。

- 每轮单元：无样本「未测」；全部非 200「失败(状态码)」；无缓存字段「未返回」；有双字段但无有效样本「用量异常」；否则加权命中率。
- usage 覆盖 = `usage_cache_returned / usage_prompt_returned`。
- 整体命中率 = `overall_hit_pct`；部分完成加「(部分)」。
- 备注列出门控跳过、校准失败、429 止损、上下文截断、字段缺失。

### 校验规则

- 并发表的成功率、Goodput、分位数、计数与逐请求样本重算值比对；差异逐条写入「异常清单与校验」。
- 缓存表的整体命中率、各轮命中率、总输入/总命中、`ok_requests`、有效/异常样本数与缺结束标记数与逐轮样本重算值比对；`null` 与重算值不一致同样逐条列出。
- 用量异常、缺流结束标记与压测止损都会出现在「异常清单与校验」中，不会因为聚合值自洽而被隐藏。
- 只保留汇总、不留样本的运行视为不合规；`summary_v2.md` 必须与两个样本目录同时归档。

## 常见坑

1. **多模型共享额度**：并发跑多个模型会把限流误判为容量上限。逐模型串行，并按 RPM 预算安排阶梯。
2. **慢模型**：推理模型的 TTFT-any 可能很小、TTFT-visible 很大；Goodput 只看可见首字，别用 TTFT-any 解释 Goodput。
3. **缓存字段缺失**：不同供应商字段名不同；缺字段记「未返回」，不能当 0% 命中率，也不能据此判定「不支持缓存」。
4. **唯一前缀**：会话首条消息必须带运行级唯一前缀；复用旧前缀会得到虚假的高命中率。
5. **200 但无可见正文**：流完整时计入成功率、不计入 Goodput，也不进入可见首字分位数；纯空白、仅 reasoning、只有 tool call 而无正文都属此类，汇总备注单独列出。带可见正文的工具调用响应照常计入。流不完整的另按失败处理。
6. **总超时与读超时**：adapter 的 `httpx` 超时是分操作超时；v2 用 `asyncio.wait_for` 包住整个请求，才是 180s 硬截止。
7. **429 退避**：压测不重试；缓存阶段 15s/30s 有界退避且计数。不要把退避成功后的请求算成「无 429」。
8. **致命码**：额度/套餐类错误码（例如 `5006`）不是瞬时限流，任何 HTTP 错误（含 400/503）出现配置的致命码都应立即停止并记录，不能当上下文不足继续试发；不同供应商码值不同，必须可配置。
9. **上下文上限**：末轮 `≤60K` 是目标，不是所有供应商的实际窗口；触发 400 时按截断流程处理并记录。
10. **分位数方法**：本 skill 用线性插值；与历史驱动的最近秩法比较时，允许一个样本位的差异。
11. **汇总可重算**：任何手改汇总都会在下次生成时被覆盖；要改结论先改样本或口径。
12. **缺结束标记**：2xx 但没有 `[DONE]` / `message_stop` / `response.completed` 的流是失败请求，不能按成功计；否则会给出虚高的 Goodput 与缓存成功率。v2 两个阶段共用同一判定。
13. **异常用量**：`prompt_tokens <= 0`、`cached_tokens > prompt_tokens`、负 completion 属于异常样本；保留原始值、从命中率剔除，并在汇总异常清单中可见。

## 自测（mock-server 与故障桩）

零成本自测用内置三协议 Mock 服务端：

```bash
# 终端 A：启动 Mock
uv run --project <SKILL_DIR> eval-gate mock-server --port 18080 --scenario perfect

# 终端 B：压测（缩短阶梯与冷却）
uv run --project <SKILL_DIR> eval-gate perf \
  --config <SKILL_DIR>/configs/provider.mock.yaml \
  --stage stress --levels 1,4,8 --max-tokens 64 --cooldown-s 0 \
  --out-dir ./perf_runs

# 终端 B：18 轮缓存（关闭轮间等待以便快速自测）
uv run --project <SKILL_DIR> eval-gate perf \
  --config <SKILL_DIR>/configs/provider.mock.yaml \
  --stage cache --turns 18 --sessions 2 --turn-wait-s 0 --cache-max-tokens 64 \
  --out-dir ./perf_runs
```

Mock 的预期结果：压测各档成功率与 Goodput 均为 100%，`stable_concurrency` 等于最高已跑档；缓存 36 个请求全部成功，T1 命中率 0%，T2 起约 85%，`max_prompt_tokens` 约 56K（低于 60K）。三种协议口径一致：Anthropic 的 `input_tokens` 按未缓存输入填写，分母不重复计入缓存读取。

内置故障场景还可直接验证流完整性与用量异常：

| 场景 | 期望 |
| :--- | :--- |
| `--scenario protocol-broken`（压测） | 全部请求 `done_seen=false`，成功率与 Goodput 0%，`count_stream_incomplete` 等于实发数，稳定并发「无」，止损在 c=1 |
| `--scenario protocol-broken`（缓存） | 校准请求缺结束标记 → 校准失败（`stream_incomplete`），不再发后续请求，汇总标「校准失败·流未完整」 |
| `--scenario bad-billing`（缓存） | HTTP 4/4 成功但用量异常；命中率为空并显示「无有效样本」，异常清单列出 `usage_invalid_samples` |

止损/门控验证用一个本地故障桩（返回固定 429、`code=5006`、延迟首 token 或不返回缓存字段），分别验证：

| 场景 | 期望 |
| :--- | :--- |
| 全量 429 | c=1 成功率 0%，止损，`levels_not_run` 含后续档 |
| 25% 429 | c=1 成功率 75% 继续；c=4 成功率 75% 但 429 达预算，止损 |
| 全量 `code=5006` | 首个请求后立即停止，`aborted=true`，实发数 < 计划数 |
| 首 token 延迟 1.5s + `--slow-ttft-p50-ms 1000` | c=1 参考通过，c=4 触发慢模型止损 |
| 两模型 + 首模型校准 429 | 仅 1 次校准请求；第二个模型 `skipped_by_gate=true`、0 请求 |
| 200 但无缓存字段 | `usage_cache_returned=0`，整体命中率为 `null`，汇总显示「未返回」 |

## 归档清单

每次正式评测至少归档：

- `stress_v2/<slug>.json`、`cache18/<slug>.json`（逐请求/逐轮样本）
- `summary_v2.md`、`manifest.json`
- 供应商配置副本（只含 `api_key_env`）
- 运行日志（含 429/致命码/止损记录）
- `SHA256SUMS.txt`（归档后生成，复测前校验）

配置、样本与汇总中不得出现明文 Key；如日志可能包含请求头，归档前先做凭据扫描。
