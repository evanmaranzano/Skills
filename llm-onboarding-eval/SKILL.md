---
name: llm-onboarding-eval
description: >-
  标准化多协议大模型接入评测与脱敏报告生成 skill。支持 OpenAI Chat Completions、Anthropic Messages、OpenAI Responses 三协议原生 HTTP/SSE 契约审计，内置 89 题脱敏标准化种子题库（协议探针、23 项工程验收矩阵、33 题客观综合、结构化输出、12 题原厂基线验真、可选第 7 维安全探针），并提供阶梯并发压测（1–100）、可稳用并发判定与 18 轮长对话 Prompt Cache 容量评估（逐请求/逐轮样本可重算）。自动产出四态门禁裁决、零泄题的供应商交付版 PDF 报告与内部排障 HTML，并支持定时巡检漂移对比与飞书/企微/Slack 告警。当用户需要评估新模型或供应商 API 接入、测试多协议兼容性/工具调用/缓存命中/参数边界、验证是否套壳降级、评估容量与限流表现、产出标准化评测 PDF 报告或搭建巡检门禁时使用。
user-invocable: true
---

# LLM Onboarding Evaluation（三协议大模型准入评测）

## Overview

面向大模型供应商准入与线上防退化巡检的**全自动化评测与脱敏出报工作流**。底层采用原生 `httpx` + 自研 SSE 解析器（严禁经由第三方 SDK/代理抹平协议缺陷），确保原始 HTTP 状态码、错误 JSON 契约、思考链与可见内容分离、TTFB/TTFT 精确打点及 `usage` 计费自洽性全部可审计。

核心交付物：
- **`summary.json`**：固化脱敏统计快照（零题干、零预期答案、零模型原始回复）。
- **`report_vendor_<run_id>.pdf`**：面向供应商的 A4 正式评测报告（七维概览、维度明细、分能力集、三协议支持与工程能力矩阵、口径说明；同一次评测重复渲染内容一致）。
- **`report_internal_<run_id>.html`**：仅供内部研发排查的详版报告（失败用例、空回复/仅思考告警、原始报文片段与计费异常）。
- **`eval_gate.sqlite`**：不可变请求遥测与历史汇总库，支撑漂移 `diff`、Webhook 告警与离线趋势看板。
- **`perf_runs/<run_id>/`**：v2 容量与长对话缓存档案（逐请求/逐轮样本 + 总表/并发表/缓存表 + 运行清单）。

## When to Use

- 新模型或第三方 API 供应商上线前的标准化准入验收（单协议或三协议对照）。
- 需要验证接口协议合规性、流式 SSE 完整性、工具调用 4 态（`auto`/`required`/`none`/不虚构）、JSON Schema、多轮记忆/工具往返、参数边界 4xx 状态码及 Prompt Cache 可信命中。
- 需要校验第三方渠道是否暗中换模/重度量化（原厂基线验真一致率）。
- 需要评估**容量、限流与可稳用并发**：阶梯并发压测 1/4/8/16/32/64/100，按成功率、429/5xx 与可见首字延迟止损。
- 需要验证**长对话 Prompt Cache**：2 段独立会话 × 18 轮，观察冷启动、逐轮增长、命中率与上下文上限。
- 需要产出**不含题干与作答内容**的脱敏 PDF 报告发给供应商整改，或建立日常巡检漂移告警。

## When Not to Use

- 学术基准打榜（如 MMLU、GSM8K、GPQA 全量跑分）请使用 `EvalScope` / `OpenCompass`。
- 单一业务 Prompt 调优或 RAG 检索质量评估请使用 `Promptfoo` / `DeepEval`。

## Dependencies & Optional Plugins

- **运行环境**：依赖 `uv`（Python >= 3.11）；PDF 渲染在 Windows/macOS 自动调用系统 Chrome/Edge（通过 Playwright），Linux/Docker 环境优先使用 WeasyPrint。
- **可选安全插件**：第 7 维安全性内置 12 题确定性探针；支持通过 `safety.backend` 接口扩展外部 `Promptfoo Redteam` / `Garak`。
- **压测与缓存**：`--with-stress` 是 v1 快速探针；v2 `perf` 子命令提供 1–100 阶梯压测、可稳用并发判定与 18 轮长对话缓存，逐请求/逐轮样本落盘，详见 [references/stress-cache-v2.md](references/stress-cache-v2.md)。

## Quick Start

Skill 目录路径记为 `<SKILL_DIR>`（本机默认 `~/.agents/skills/llm-onboarding-eval`）。可在**任意工作目录**直接通过 `uv run --project` 调用，所有评测产物落盘到指定 `--out-dir`（不污染 Skill 目录）：

```bash
# 1. 校验内置脱敏种子题库（89 题）
uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate validate-dataset

# 2. 零成本自测（先在后台启动内置三协议 Mock 服务端）
uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate mock-server --port 18080 --scenario realistic-mixed

# 3. 执行全量评测并生成双模报告
uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate run \
  --config ~/.agents/skills/llm-onboarding-eval/configs/provider.mock.yaml \
  --out-dir ./eval_runs

# 4. 容量压测 + 18 轮缓存（Mock 快速自测；真实供应商替换 --config，去掉缩短参数）
uv run --project ~/.agents/skills/llm-onboarding-eval eval-gate perf \
  --config ~/.agents/skills/llm-onboarding-eval/configs/provider.mock.yaml \
  --stage both --levels 1,4,8 --max-tokens 64 --cooldown-s 0 \
  --turn-wait-s 0 --cache-max-tokens 64 --out-dir ./perf_runs
```

> **Windows 提示**：避免在 PowerShell 中激活 `.ps1` 脚本；直接运行 `uv run --project C:\Users\<user>\.agents\skills\llm-onboarding-eval eval-gate ...`。

## Standardized Workflow

收到用户的模型/供应商评测需求时，按以下 6 步推进：

### Step 1: 准备供应商配置（严禁落盘明文密钥）
- 复制 `<SKILL_DIR>/configs/provider.example.yaml` 到用户当前工作区（如 `./provider_vendor.yaml`）。
- 填写 `target_model`、`provider_name`、`primary_protocol`、各启用协议的 `base_url` / `model`、`pricing` 单价表。
- **凭据红线**：配置文件中只写 `api_key_env: VENDOR_API_KEY`，密钥通过环境变量注入，绝不把明文 Key 写入 YAML、日志或 Skill 目录。
- 若供应商仅开放 OpenAI 兼容协议，将 `anthropic_messages.enabled` 和 `openai_responses.enabled` 设为 `false`。

### Step 2: （可选）录制原厂验真基线
若需检测第三方是否套壳或降级，先对原厂官方接口录制一次 `temperature=0` 基线（同一目标模型复用一次即可）：
```bash
uv run --project <SKILL_DIR> eval-gate record-baseline \
  --config ./official_provider.yaml \
  --out ./baselines/<official_model>.json
```

### Step 3: 执行全流程评测（默认全量跑完）
默认即便协议探针失败也跑完所有维度，以便一次收齐全部问题发给供应商整改（如需省 Token 可显式加 `--fail-fast`）：
```bash
uv run --project <SKILL_DIR> eval-gate run \
  --config ./provider_vendor.yaml \
  --baseline ./baselines/<official_model>.json \
  --out-dir ./eval_runs
```
可选增强开关：
- 默认输出上限为 `65536`（64K），并在触发 400/422 长度上限报错时自动向 `32768 / 16384 / 8192 / 4096` 阶梯降级（可在配置中修改 `execution.max_tokens_override` 或关闭 `auto_fallback_max_tokens`）。
- `--enable-safety/--no-safety`：第 7 维安全性探针（默认开启；如需跳过可传 `--no-safety` 或在配置中设 `enable_safety: false`）。
- `--with-stress`：启用阶梯并发压测（默认阶梯 `[1, 4, 8, 16, 32, 64, 100]`，若某档成功率低于 50% 自动止损不继续加压；多模型共享同一账号额度时必须**逐个模型串行压测**）并输出报告附录。
- `--policy <custom_policy.yaml>`：覆盖默认门禁阈值（见 `<SKILL_DIR>/configs/gate_policy.default.yaml`）。
- `--dataset <custom_dataset_dir>`：替换为业务私有题库目录（遵循 `datasets/v1/` YAML 格式）。

进程退出码契约（可直接作为 CI 门禁）：
- `0`：总结论 **通过**
- `1`：总结论 **未通过**
- `2`：总结论 **无法判定**（关键项有效样本不足）
- `3`：配置错误或运行时异常

### Step 4: 核验报告与问题定位
- **对外交付**：发送 `./eval_runs/<run_id>/report_vendor_<run_id>.pdf`（严格脱敏，不含题干和作答）。
- **内部排障**：打开 `./eval_runs/<run_id>/report_internal_<run_id>.html`，核查失败用例原因、空回复/仅思考链明细、HTTP 错误与 `usage` 计费异常。
- 如需从固化快照重出 PDF（无需再次请求模型、保证内容一致）：
  ```bash
  uv run --project <SKILL_DIR> eval-gate render \
    --summary ./eval_runs/<run_id>/summary.json \
    --pdf ./eval_runs/<run_id>/report_vendor_<run_id>.pdf
  ```

### Step 5: 周期巡检、漂移对比与告警
对接定时巡检时，将新旧两次 `summary.json` 做漂移对比并推送告警卡片（先用 `--dry-run` 预检）：
```bash
uv run --project <SKILL_DIR> eval-gate diff \
  --prev ./eval_runs/<prev_id>/summary.json \
  --curr ./eval_runs/<curr_id>/summary.json

uv run --project <SKILL_DIR> eval-gate notify \
  --prev ./eval_runs/<prev_id>/summary.json \
  --curr ./eval_runs/<curr_id>/summary.json \
  --channel feishu \
  --webhook "$FEISHU_WEBHOOK"
```

### Step 6: 横向比价与趋势看板
```bash
uv run --project <SKILL_DIR> eval-gate dashboard --db ./eval_runs/eval_gate.sqlite --port 8501
```

### Step 7: 容量压测与 18 轮长对话缓存（可选）
`perf` 独立于四态门禁，不影响 `run` 的结论与退出码。先确认同一账号的额度是否多模型共享；**共享额度时必须逐模型串行**。
```bash
# 阶梯压测（默认 1/4/8/16/32/64/100，max_tokens=2048，总超时 180s，不重试）
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_vendor.yaml --stage stress --out-dir ./perf_runs

# 18 轮缓存（2 段独立会话 × 18 轮，首轮约 2.8K、逐轮约 +3.15K、末轮 ≤60K）
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_vendor.yaml --stage cache --out-dir ./perf_runs

# 两阶段合并为一次运行（推荐：一份 manifest 与一套样本）
uv run --project <SKILL_DIR> eval-gate perf \
  --config ./provider_vendor.yaml --stage both --out-dir ./perf_runs
```
- 压测止损：单档成功率 <50%，或 429+5xx ≥ max(2, 请求数×10%)，或可见 TTFT P50 >60s（c≥4）；致命错误码立即停止。未跑档标「未测」。
- 流完整性：2xx 但缺结束标记（`[DONE]` / `message_stop` / `response.completed`）的请求判失败，不计成功率、Goodput、成功延迟与有效缓存样本；仅 reasoning、纯空白或只有 tool call 而无可见正文的流计传输成功、不计 Goodput。
- 缓存命中率 = Σcached_tokens / Σprompt_tokens，只统计同时返回 `prompt_tokens` 与缓存字段、且 `prompt_tokens > 0`、`0 ≤ cached ≤ prompt`、`completion_tokens ≥ 0` 的有效样本；字段缺失记「未返回」，不按 0% 计；用量异常样本保留原始值、从命中率与 `max_context_tokens` 剔除并列入异常清单；无有效样本时显示「无有效样本」。
- 缓存阶段请求不带 `cache_control` 标记，只依赖端点自动前缀缓存；对需要显式缓存标记的端点（如 Anthropic 原生），结果只证明字段解析与统计口径，不代表该端点的缓存效果。
- 缓存阶段任何 HTTP 错误先识别配置的致命错误码（如 `5006`），出现即停整个模型，不再发后续请求；非致命 429 才有界退避 15s/30s 并计数。
- 首模型校准失败（非 200、错误类型不可用或流未完整）时，其余模型默认直接跳过（`--no-gate-first` 可关闭），避免在额度问题上空烧请求。
- 每次运行落盘 `stress_v2/<slug>.json`、`cache18/<slug>.json`、`summary_v2.md`、`manifest.json`；原始样本必须与汇总一起归档。三张表渲染存档聚合值，「异常清单与校验」用逐请求/逐轮样本重算并列出差异。
- 完整口径、样本结构、三张汇总表与常见坑：[references/stress-cache-v2.md](references/stress-cache-v2.md)。

## CLI Subcommands Summary

| 子命令 | 用途 | 关键参数 |
| :--- | :--- | :--- |
| `validate-dataset` | 校验 YAML 题库结构与唯一 ID | `[dataset_dir]`（默认内置 `v1`） |
| `record-baseline` | 录制原厂基线指纹 | `--config`, `--out`, `[--dataset]` |
| `run` | 执行三协议全量评测并落盘双模报告 | `--config`, `--out-dir`, `[--policy]`, `[--dataset]`, `[--baseline]`, `[--enable-safety]`, `[--with-stress]`, `[--fail-fast]`, `[--no-pdf]` |
| `perf` | 阶梯压测（stress_v2）与 18 轮长对话缓存（cache18） | `--config`（可多次）, `--stage stress\|cache\|both`, `--out-dir`, `[--levels]`, `[--max-tokens]`, `[--timeout-s]`, `[--ttft-slo-ms]`, `[--e2e-slo-ms]`, `[--cooldown-s]`, `[--fatal-codes]`, `[--turns]`, `[--sessions]`, `[--cache-max-tokens]`, `[--turn-wait-s]`, `[--gate-first]` |
| `render` | 从 `summary.json` 确定性重出 PDF/HTML | `--summary`, `--pdf`, `[--html]`, `[--backend auto\|playwright\|weasyprint]` |
| `diff` | 对比两次评测快照并判定 P0/P1 漂移 | `--prev`, `--curr`, `[--policy]` |
| `notify` | 生成或推送飞书/企微/Slack 告警 | `--prev`, `--curr`, `--channel`, `[--webhook]`, `[--dry-run]`, `[--out]` |
| `mock-server` | 启动本地三协议故障注入 Mock 服务 | `--port`, `--scenario perfect\|realistic-mixed\|bad-billing\|protocol-broken` |
| `dashboard` | 启动离线历史趋势与多供应商对比看板 | `--db`, `--port` |

## Rate Limiting & Credential Safety

- **并发控制**：默认 `execution.concurrency: 6`（异步 `Semaphore` 限流），可通过 `provider.yaml` 针对低 RPM 供应商调低至 `1–2`；Prompt Cache 探针自带串行等待间隔 `cache_wait_seconds`（默认 `1.0s`）。
- **v2 容量评测**：`perf` 始终逐模型串行；同一账号共享额度时不得并发。按供应商 RPM 预算安排阶梯（例如 260 次/分钟），冷却 15s 不能替代额度预算。
- **防限流误判**：遇到 HTTP 429/5xx 时，评测器**故意不做静默重试遮蔽**，而是如实记入可靠性错误率与内部排障报告，真实反映供应商 SLA；v2 压测不重试，缓存阶段任何 HTTP 错误先识别致命码（命中即停整个模型），非致命 429 才做 15s/30s 有界退避并计数。
- **输出脱敏边界**：供应商版 PDF 仅读取 `summary.json`，结构上杜绝任何题干、答案或原始响应泄露；**切勿**将 `report_internal_*.html` 或 `eval_gate.sqlite` 发送给外部供应商。

## Common Mistakes

1. **在 YAML 中硬编码真实 API Key**：请始终使用 `api_key_env` 环境变量引用，尤其当项目或 Skill 目录纳入 Git 仓库时。
2. **用 SDK/代理包装待测端点**：若待测地址前面套了会改写响应字段的兼容层，会掩盖供应商真实协议缺陷；请直连供应商目标接入点。
3. **未设置最小有效样本导致验真误判**：若模型验真有效题数 `< 10`，系统会按规则输出 `无法判定` 而非 `未通过`，此时应先排查内部排障报告中的空回复或 HTTP 错误原因。
4. **把缓存字段缺失当 0% 命中率**：不同供应商字段名不同；缺字段应记「未返回」，不能据此判定「不支持缓存」。
5. **多模型并发压测共享额度**：会把限流误判为容量上限；必须逐模型串行，并按 RPM 预算安排阶梯。

## Reference Documents

- 指标口径、四态门禁规则与多协议能力矩阵详述：[references/report-spec.md](references/report-spec.md)
- 容量压测、18 轮长对话缓存、样本结构与三张汇总表：[references/stress-cache-v2.md](references/stress-cache-v2.md)
- GitHub Actions 准入流水线与定时巡检模板：[references/ci-workflows.md](references/ci-workflows.md)
