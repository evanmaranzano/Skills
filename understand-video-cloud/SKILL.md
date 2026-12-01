---
name: understand-video-cloud
description: 云端视频理解与分析（Gemini 优先、阿里云百炼 qwen 轮询兜底）。对本地 MP4/MOV/MKV 等视频做完整字幕转录、语音转写、画面描述与内容总结；支持 75MB 以上大视频自动拆分合并、多视频并发、模型故障时自动切换。当用户要求"用 gemini/百炼/云端识别视频"、视频体积超过 75MB、或需要并发分析多个视频时使用本 skill。
---

# Understand Video Cloud

云端视频理解执行器：优先 Gemini（内联 base64 上传），Gemini 不可用时自动轮询阿里云百炼 qwen 系列模型。模型本身具备语音识别能力，**不再使用本地 ASR**。

## 前置条件

- Python 3.9+，系统 PATH 中有 `python`、`ffmpeg`、`ffprobe`。
- Gemini API Key 通过环境变量 `GEMINI_API_KEY` 提供（代理 api2.gemai.cc）。
- 百炼 Key 只从环境变量 `DASHSCOPE_API_KEY` 读取；base URL 可用 `BAILIAN_BASE_URL` 或本地 `%LOCALAPPDATA%\UnderstandLocalVideo\config\config.local.json` 的 `compatible_base`。

## 工作流

1. 将用户视频解析为绝对 Windows 路径（可多个）。
2. 运行：`python <skill_dir>/scripts/understand_video.py <视频路径> [更多视频...] [--concurrency 10] [--export <目录>] [--models 模型1,模型2]`
   - 默认并发 10；`--export` 会把每份结果的 `.txt` 与 `.json` 写入指定目录。
   - `--models` 把轮询队列收窄到指定模型（逗号分隔，需与脚本内 ROTATION 中的模型名完全一致）；过滤后为空则直接报错退出，适合"只用 Gemini、失败就走别的兜底"的场景。
3. 读取输出的完成/失败日志，向用户汇报：
   - 每个视频用的 provider、模型、识别文本要点；
   - 拆分情况（>75MB 时拆为几段）与失败原因（若有）。
4. 若所有模型都不可用：脚本报错并列出失败原因，向用户说明需要检查额度。

## 模型轮询与重试

- 内部顺序（统一轮询队列）：**Gemini 优先**，失败后按序轮询，`agnes-2.5-pro` 为**第四顺位**：
  `[福利]gemini-3.7-flash` → `qwen3.7-plus-2026-05-26` → `qwen3.7-max-2026-06-08` → `agnes-2.5-pro` → `kimi-k2.7-code` → `qwen3.7-flash` → `qwen3.7-flash-2026-07-15` → `qwen3.8-max`
- 每个模型允许**重试 2 次**；遇到 429 限流会退避后重试。
- 这些视频模型只有有限免费额度，token 用尽会报错，脚本自动轮询到下一个模型。
- 每个 provider 模型全部失败后轮询下一个；全部失败时报错并保留错误细节。
- agnes-2.5-pro 特性：带思考模式，脚本以 `reasoning_effort=none` 直出正文并把 max_tokens 提到 8192；单次 30-40s 视频耗时 160-400s，2 并发会断连，脚本内部全局串行化。Key 只从环境变量 `AGNES_API_KEY` 读取；base URL 可用 `AGNES_BASE_URL` 或本地 `%LOCALAPPDATA%\UnderstandLocalVideo\config\agnes.json` 的 `base_url`。

## 大视频处理

- 原始视频体积上限 **75MB**。超过上限自动拆分（按字节估算分段时长，ffmpeg 无损 `-c copy` 分段），分批上传，最后**合并结果并标注分段来源**，保证不漏内容。
- 拆分段超过 75MB 时会按目标大小计算多段，每段小于上限。

## 并发

- 默认 **10 个视频并发**（`--concurrency N` 可调），每个视频内部按顺序处理其分段。

## 输出

- 每个视频输出结构化结果：`provider`、`model`、完整转录/画面描述/主题总结（`text`）、分段信息（`parts`）、用量统计。
- 详细字段见 [references/output-schema.md](references/output-schema.md)。

## 规则

- 不要替换、修改或下载 `video-understanding.exe` 及本地 ASR 组件——本 skill 完全走云端，两者互不依赖。
- 不要使用 OpenAI 兼容端点的 `video_url` 直传 gemini（该端点会静默丢弃视频并产生幻觉）——必须走 v1beta `inline_data`。
- 保留说话风格，仅在证据充分时修正同音字；不编造说话人身份。
- 拆分合并时保留分段边界标注，不得声称"完整转录"时遗漏分段。
- 所有模型失败时报错并保留错误细节，不掩盖。
