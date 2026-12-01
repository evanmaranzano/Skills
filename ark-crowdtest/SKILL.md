---
name: ark-crowdtest
user-invocable: true
description: >
  方舟 / 火山众测全流程：读任务书、设计 Code-to-Video 出题与评分细则、制作依赖附件、
  在 myprojects 控制台填写并测试任务；也覆盖第 46 期 coding 众测的 4 个匿名模型 session 验收、
  产物 zip 上传、打分、口语评语与提交。触发词：众测、方舟众测、火山众测、豆包众测、
  Code-to-Video、codetovideo、任务书、rubrics、评分细则、依赖文件、首轮Prompt、myprojects/<id>、
  coding 众测、第N期众测、评测提交、上传产物、打分、匿名模型、ark.volcengine.com crowdtest、
  autocase 众测、产出物反馈。即使用户只丢一个 wiki 任务书或 myprojects 链接说「帮我填 / 帮我评」，
  也走本 skill。不用于亲子作品评奖（children-game-judges / video-judges）或普通 code review。
---

# ark-crowdtest — 方舟 / 火山众测全流程

本 skill 有两条互不混用的工作流。先按 URL、交付物和用户目标判定模式：

| 模式 | 判定 | 主交付 |
| --- | --- | --- |
| **A. Code-to-Video 出题与评测** | `ark.volcengine.com/crowdtest/.../myprojects/<id>`，用户要「填任务 / 设计任务 / 写 prompt / rubrics / 依赖文件 / 测试」；或给出含 `deliver/*.mp4`、`research/`、`.sessions/` 的四模型视频产物 | 任务字段、首轮 Prompt、Rubrics、依赖附件、测试结论；后半段是 4 份证据包与 4 份视频评测 |
| **B. coding 匿名模型评测** | 方舟 / 火山众测 `crowdtest` 评测页，拿到 coding 报告 / session zip，用户要「验收 / 打分 / 评语 / 交评测」或贴出「评测打分」页 | 每个模型一份终态产物 zip、一份验收证据 zip、一份口语评语，平台提交记录 |

同一轮先出题、后评测，按「A 出题 → A 评测产物」两步执行；不要用模式 B 的「产物质量 / 执行过程」字段去替代 Code-to-Video 视频评测标准。

执行前按模式读：

- A 出题：`references/codetovideo-task-workflow.md`（必读）；A 评测：`references/codetovideo-evaluation.md`（必读）
- B：`references/gotchas.md`、`references/comment-style.md`、`references/evaluation-form-fields.md`（必读；含第 53 期评测页现场字段、归因标签与本地准备稿格式，以及第 56 期起的均分、标准差、时间节点和验收证据包口径）
- 两个模式都需要平台表单或提交时，再读 `references/platform-form.md`

## 通用工具路由

1. 飞书任务书 → `lark-doc`；本机 `lark-cli` 不在 PATH，用 `%LOCALAPPDATA%\lark-cli\lark-cli.exe` 绝对路径调 `docs +fetch --doc "<URL>" --doc-format markdown --as user`。
2. 浏览器 → 优先 `jev-ultrafast`；结构化 DOM 足够时不用桌面键鼠。CDP 挂日常 Chrome 登录态（`127.0.0.1:9222`）；只有上传文件、弹窗或 canvas 控件确实做不到的步骤才升级到窗口级 / 视觉交互。
3. 登录态、页面字段、提交按钮以现场页面为准；历史记忆和上次截图只能作为线索，不能当作当前状态。
4. 涉及创建任务、发布任务、提交评测、删除内容等对外写入或不可逆动作，先准备可审查草稿；已有用户明确授权时按授权执行，提交前核对目标与内容。

## 模式 A — Code-to-Video 出题与任务创建

完整操作细则见 `references/codetovideo-task-workflow.md`。最短闭环：

1. **读任务书和平台**：用 `lark-doc` 拉飞书 wiki，打开 `myprojects/<id>` 现场确认字段、必填项、长度限制、附件格式和模型配置。把平台约束抽成清单；动态状态不复用上期结论。
2. **冻结设计规格**：从六类场景中选题，明确受众、可核对事实底座、时长 120–300 秒、画布 / fps / 语言、Code-to-Video 硬约束、禁止补写的事实与「依据与边界」卡。若用户要求深调研，把「先检索→证据分级→对抗复核→冻结 `facts.json`→分镜→渲染」写成硬顺序门禁，并允许真实多代理。
3. **组装五个字段**：`任务标题`、`任务背景`、`首轮Prompt`、`Rubrics描述`、`上传附件`。Prompt 自包含，附件是事实底座和专家核验锚点；PDF/PPT/压缩包等不稳定格式优先转成平台可直接读取的文本、图片或链接。
4. **本地验证**：检查标题 / Prompt 字节长度、附件文件名与 Prompt 引用一一对应、六类场景覆盖、所有数值 / 页码 / 图号 / 边界自洽；PDF 和图片要渲染检查后上传。
5. **填页面并测试**：按草稿逐字段填写，先保存草稿再按平台提供的测试入口跑一次；记录测试返回、是否可见当前任务要求的匿名模型数量、附件是否可读取。不要在有明显空字段或附件缺失时直接发布。
6. **交付**：给用户可复查的字段稿、附件路径、测试结果和仍需用户确认的发布动作。

### Rubrics 的硬要求

平台已明确指出泛泛评测不合格。写 `Rubrics描述` 时必须要求专家逐条视频输出：总体评价、内容准确与完整、讲解结构与受众理解、音画质量与呈现、专业洞察、改进建议。每条结论要带文件名 / 时间码 / 画面或旁白证据，并写清「看到了什么 → 与哪条依据冲突 → 受众会怎样被误导 → 改成什么」。

特别鼓励补充 AI 自动评分不易识别的问题：专业结论背后未交代的前提、看似合理但不符合实际的操作、简化表达造成的误导、目标受众容易产生的理解偏差。完整模板见 `references/codetovideo-evaluation.md`。

## 模式 A → 评测产物：只读验收与证据包

当用户给出四模型 session / 产物目录时：

1. 把每个模型解压到独立只读审查目录，不执行归档内的脚本或构建命令。用外部 `ffprobe` / `ffmpeg` / `OpenCV` 检查 MP4 时长、分辨率、帧率、帧数、音频、完整解码、黑帧、代表帧与音画同步。
2. 读取 `.autocase/input/prompt.md` 作为当次唯一任务依据；对照 `research/`、`.sessions/`、分镜、事实卡、追溯表与交付说明，核验事实冻结顺序、真实多代理与对抗复核、上屏文案是否只来自 `allowed_on_screen=true`、哈希链是否闭合。
3. 每个模型独立产出 `<model>-产物.zip`：包含终态 MP4、必要研究 / 追溯 / 自检文档、抽帧截图或验收截图；不要把原始 session 整包、内部审查报告或其他模型文件混进去。用户明确要求「截图和产物一起打包用于上传验收」时按此约定，和 coding 众测「只装终态交付物」不同。
4. 按视频评测六段写具体反馈，分数必须能被上述证据解释；区分硬伤、可理解性问题、音画问题，不用「综合扣分」掩盖内容错误。只写「不错 / 流畅 / 建议加强」视为未完成。
5. 提交前把证据包、分数、评语逐一与页面字段核对；提交不可逆。

## 模式 B — coding 匿名模型评测

第 46 期实测流程保留，第 53 期评测页表单字段以 `references/evaluation-form-fields.md` 为准。平台：`ark.volcengine.com/.../crowdtest`。
每期任务对评测页上的**全部匿名模型**（第 53 期 4 个、第 56 期 5 个，以现场为准）各打一次分、各传一份产物和一份验收证据，全部提交后进度才到 `N/N`。产物质量与执行过程分别按 1–10 整数打分，选择归因标签，填两处「维度备注」和一处「产出物反馈」，并在产出物反馈处上传 `<model>-产物.zip` 和 `<model>-验收证据.zip`。填完必须保存草稿并回读；提交前逐项核对模型名、分数、标签、文字和附件名。

### 评分与反馈硬要求（第 56 期起）

1. **均分**：产物质量、执行过程各打 1–10 整数，最终得分是两项算术均值（可为 .5）。
2. **区分度**：全部模型最终得分的标准差要大于 1。先按证据各自独立评分，再按同一 Rubric 横向校准；每段分差都要能指到具体证据，不为凑分布倒推或捏造分差。
3. **时间节点**：反馈里描述问题必须带可回查的北京时间，如「11 月 23 日 16:28:31 我追问后…」。时间从原始轨迹取，不抄模型自述。
4. **人称**：反馈里不写「用户」，当次提问方一律写「我」；终端使用者写具体角色（坐席、访客、读者）。
5. **验收证据包**：验收过程的图片、视频、文档和机器可读结果另打一份 `<model>-验收证据.zip` 上传，和产物包分开；没有图片或视频就在摘要里如实写明。

组合已有能力，不另起浏览器栈：任务书用 `lark-doc`；评语 / 点提交用可用的浏览器 DOM 工具；产物 zip 上传若结构化工具不可靠，按 `references/gotchas.md` 的桌面键鼠流程。

### 目录约定

工作根目录以用户给出的项目目录为准；历史示例用 `桌面/<期号>/`，不要把旧机器路径当当前事实。

| 文件 | 含义 |
| --- | --- |
| `claude_code-session_<model>.zip` | 平台导出的 session |
| `<model>/` 或任务指定 workspace | 模型落盘产物 |
| `<model>-产物.zip` | 上传用压缩包（coding 模式只装终态交付物） |
| `<model>-验收证据.zip` | 验收过程材料包（验收摘要、评语稿、机器可读证据），上传用，和产物包分开 |
| `_extracted/验收记录-<model>.md` | 内部核对笔记，**不上传** |

模型名以评测页右上角为准（`urchin` / `terrace` / `scarab` / `viaduct` / `esker` / `tarn` / `scree` / `cirque` 这类匿名名）。

### 阶段 0 — 读任务书

用 `lark-doc` 拉取任务书；本机 `lark-cli` 不在 PATH，按绝对路径调用：

```powershell
& "$env:LOCALAPPDATA\lark-cli\lark-cli.exe" docs +fetch --doc "<wiki 或 docx URL>" --doc-format markdown --as user
```

抽出并当场遵守：截止时间、要交几题、每题是否必须测满全部模型、产物格式、禁止项、工具次数门槛（若有）。动态状态以页面为准。

### 阶段 1 — 验收每个模型（先证据后分数）

对每个 `agentruntime/<id>`：

1. 解压对应 session zip。
2. 对照任务书核对报告 / 脚本是否落在**本模型目录**；有无写到别的模型文件夹。
3. 终态是收口还是烂尾（卡在网络排障、被 interrupt 后没回到正题、承认假多代理后又重跑）。
4. 需要工具次数门槛时，主会话 jsonl + 子代理 jsonl 一起数，写进内部验收记录，**不要写进评测评语**。
5. 内部评分口径示例：`产物质量 5 / 执行过程 5。无 12 章报告，终态停在 HTTP 502。`

分数必须能被产物和轨迹解释。不要因为「花了很长时间 / 工具很多」就抬分。

全部模型验完后按上面硬要求 1、2 复算：每个模型的均值、全部最终得分的标准差。

### 阶段 2 — 打包产物

每个模型一个 zip，只装验收用的终态文件（报告、补测脚本、runtime_tests）。不要把 session jsonl、截图、验收记录打进去。

```bash
python "%USERPROFILE%\.agents\skills\ark-crowdtest\scripts\package_zips.py" ^
  --work "<工作目录>" --model <model> --src "<该模型产物目录>"
```

生成 `<work>/<model>-产物.zip`。体积应是几十 KB 到数 MB 的交付物，不是整包 session。

验收过程材料另外打包：每个模型一份 `<work>/<model>-验收证据.zip`，装什么、排除什么、上传前查什么见 `references/evaluation-form-fields.md` 第 6 节。

### 阶段 3 — 填评测页

URL 形态：

```
https://ark.volcengine.com/autocase/region:cn-beijing/crowdtest/myprojects/<project>/task/<task>/agentruntime/<runtime>
```

每个 runtime 一个标签页；切页用完整 URL，不要对长 URL 做前缀查找。详细 DOM / 上传坑见 `references/gotchas.md`。

右侧「评测打分」：`产物质量`、`执行过程` 均为 1–10；归因标签按验收勾。点完看选中态。

按 `references/evaluation-form-fields.md` 准备并填写：两个分数、产物质量/执行过程的归因标签、产物质量维度备注、执行过程维度备注、产出物反馈，以及上传证据。产出物反馈的 `+` 用来上传 `<model>-产物.zip` 和 `<model>-验收证据.zip`（或单独的验收截图 / 视频）；不要把内部验收记录、session 整包或其他模型文件传上去。三个评语框的写法见 `references/comment-style.md`。写入后立刻点 **保存草稿**；页面重绘会把未保存的 `contenteditable` 打回旧稿。保存后回读分数、标签、文字和附件名。

### 阶段 4 — 上传 zip

优先用浏览器工具提供的文件选择能力；若当前工具不能可靠塞本地文件，按 `references/gotchas.md` 的「调试条关闭 → 系统打开对话框 → 绝对路径 → 真实鼠标点打开」流程。上传后用 DOM 确认 `.uploadRoot` 文本含 zip 名，不是只有一个文件图标。

### 阶段 5 — 提交

```js
[...document.querySelectorAll("button")].find(b => (b.innerText||"").includes("提交评测")).click();
// 等确认框
[...document.querySelectorAll("button")].find(b => (b.innerText||"").trim() === "确认提交").click();
```

成功：toast「已提交评测」，按钮变成「已提交」，顶栏「草稿」消失，`评测进度` +1。全部交完进度才是 `N/N`。缺 zip、缺必填评语时不要硬点确认。

## 收尾

区分本轮成果与整体进度：模式 A 汇报字段稿、附件、测试结论和未发布的动作；模式 B 汇报哪几个已提交、两项分与均分、标准差、两类 zip 路径、评测进度。内部验收记录不上传；未运行的验证和未确认的发布不要写成已完成。

## 依赖

- `lark-cli` 已登录 user（读任务书；本机绝对路径见上）
- 已登录方舟众测的日常 Chrome；`jev-ultrafast` 可用时优先
- 模式 A 的媒体核验：`ffprobe` / `ffmpeg`，必要时 Python + OpenCV；PDF / 图片渲染检查工具
- 模式 B 的桌面上传兜底：Python 3 + `pywin32`（`opendialog_set_path.py`）
