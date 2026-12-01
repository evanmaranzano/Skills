# Output contract

`understand_video.py` 打印日志到 stdout，`--export <dir>` 时把结果写入目录。

## 启动

`python understand_video.py <视频路径>... [--concurrency N] [--export <dir>]`

- 无参数时打印用法并以退出码 1 结束。
- 多个视频路径用空格分隔；`--concurrency` 控制并发（默认 10）。

## 结果文件（--export 目录内）

每个视频一个基准名 `stem`（去掉扩展名）：

- `stem.txt`：人类可读报告。首两行为来源路径与 provider/model，随后为完整转录与总结文本。
- `stem.json`：结构化结果，字段如下：
  - `provider`: "gemini" | "bailian"
  - `model`: 实际命中的模型 id（如 `[福利]gemini-3.7-flash`、`qwen3.7-plus-2026-05-26`）
  - `text`: 合并后的完整转录/画面描述/总结
  - `parts`: 分段列表（拆分时 >1 项），每项含 `segment`、`provider`、`model`、`text`、`usage`、`attempts`
  - `video_path`: 原始视频绝对路径
- `stem.err.txt`：任务失败时的错误详情。

## 日志约定

- `[HH:MM:SS] ...` 前缀为时间戳日志。
- 模型失败按 尝试N/2 输出；重试耗尽输出"轮询下一个"。

## 失败处理

- 75MB 上限：超过自动拆分，不静默压缩或丢弃内容。
- 所有模型不可用：脚本抛出包含原因的 RuntimeError。
- 单段失败不影响其他视频；最终结果在 `results`/`errors` 中对应标注。
