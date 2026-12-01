# understand-video-cloud

云端视频理解 Skill（重构自 `understand-local-video`）

## 核心改动

| 维度 | 原 skill（understand-local-video） | 新 skill（understand-video-cloud） |
|---|---|---|
| 视觉通道 | 本地 exe + qwen3.8-max 云端 | **Gemini 优先**（v1beta 内联 base64），失败自动切百炼 qwen 系列 |
| 语音 ASR | 本地 whisper.cpp | **删除**，模型自带语音转写（已实测 6 个模型均可） |
| 模型轮询 | 固定单个模型 | Gemini → 百炼 6 模型按序轮询（免费额度用完自动跳下一个） |
| 重试 | 无 | 每模型最多 2 次（429 退避） |
| 大视频 | 无限制（本地） | **75MB 上限**，超限自动拆分、分批上传、结果合并标注 |
| 并发 | 单视频 | **默认 10 并发**（--concurrency 可调） |
| 故障提示 | 无 | 全部失败时报错并列出失败原因 |

## 文件结构

```
understand-video-cloud/
├── SKILL.md                  # skill 定义与工作流
├── agents/openai.yaml        # 界面配置
├── references/output-schema.md  # 输出契约
└── scripts/
    └── understand_video.py   # 核心执行器（纯 Python，无第三方依赖）
```

## 使用方法

```bash
# 单视频（默认并发 10）
python scripts/understand_video.py "视频路径.mp4"

# 多视频并发 + 导出结果
python scripts/understand_video.py "v1.mp4" "v2.mp4" "v3.mp4" --concurrency 3 --export ./out

# Key 均通过环境变量提供（GEMINI_API_KEY / DASHSCOPE_API_KEY / AGNES_API_KEY）
# 百炼 base URL 可选：%LOCALAPPDATA%\UnderstandLocalVideo\config\config.local.json（compatible_base）
GEMINI_API_KEY=your-gemini-key python scripts/understand_video.py "视频.mp4"
```

## 模型轮询顺序

1. Gemini：`[福利]gemini-3.7-flash`
2. 百炼：`qwen3.7-plus-2026-05-26` → `qwen3.7-max-2026-06-08` → `kimi-k2.7-code` → `qwen3.7-flash` → `qwen3.7-flash-2026-07-15` → `qwen3.8-max`

## 并发测试结果（项目 3 个视频）

| 路径 | 并发 | 总耗时 | 结果 |
|---|---|---|---|
| Gemini 优先 | 3 | 19.3s | 3/3 成功，转录完整 |
| 百炼轮询 | 3 | 59.9s | 3/3 成功（qwen3.7-plus 命中） |
| 78.9MB 大视频拆分 | 1 | 157.3s | 自动拆 3 段，段2网络中断自动重试成功 |

> 注意：Gemini 路径约 6–8s/视频（并发下）；百炼路径约 20s/视频。75MB 以上自动拆分已验证不漏内容（分段边界标注）。


## agnes-2.5-pro（第四顺位）

- 接入于统一轮询队列第 4 位：Gemini → 百炼 qwen3.7-plus → 百炼 qwen3.7-max → **agnes-2.5-pro** → 百炼剩余 4 个模型。
- API：https://apihub.agnes-ai.com/v1/chat/completions（OpenAI 兼容，video_url data URL 传视频）。
- 特性：带思考模式，max_tokens 需 ≥3000（脚本用 8192 并设置 reasoning_effort=none 直出正文）；单次 30-40s 视频耗时 160-400s；2 并发会断连，脚本内部全局串行化。
- Key 来源：环境变量 AGNES_API_KEY（nokey 版），或本机 `%LOCALAPPDATA%\UnderstandLocalVideo\config\agnes.json`（完整版自动读取）。
