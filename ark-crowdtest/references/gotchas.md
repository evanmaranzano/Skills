# 方舟众测 — 实操坑（第 46 期踩出来的）

> 适用范围：模式 B（coding 匿名模型评测）上传兜底。模式 A 的 Code-to-Video 出题与评测默认走 `jev-ultrafast`，只有碰到同样的系统文件对话框问题时才参考本文。
>
> 第 53 期评测页三处 `+` 的字段归属与归因标签清单见 `evaluation-form-fields.md`；本文件只保留桌面上传兜底与页面重绘坑。

## 1. 不要 `close_session`

`kimi-webbridge` 的 `close_session` 会关掉该 session 组里**所有**众测标签页，不是「只卸调试器」。评测页丢掉要重新 `navigate`。调试条挡键鼠时，让用户点「取消」，不要关 session。

## 2. Kimi 调试条 vs 本机鼠标

顶栏出现「Kimi 已开始调试此浏览器」时：

- `SendInput` 返回 `0`，`GetLastError = 5`（ACCESS_DENIED）
- `SetCursorPos` 失败
- 光标可能动，点击进不了 Chrome / 系统文件对话框

用户点蓝色「取消」后，同一套 `SendInput` 可以滚右侧打分页、点 `+`、点「打开」。

WebBridge `evaluate` / `cdp` 会**重新挂上**调试器，条会再出来。因此：

- 评语、点「提交评测 / 确认提交」→ WebBridge
- 选本地 zip → 调试条关掉之后的本机键鼠
- 不要在键鼠上传中途穿插 `evaluate`，除非已经传完

## 3. 文件上传：哪些路走不通

| 做法 | 结果 |
| --- | --- |
| WebBridge `upload` | 扩展默认没开「允许访问文件网址」 |
| `DOM.setFileInputFiles`（nodeId / backendNodeId） | 扩展调试器 `Not allowed` |
| `Page.setInterceptFileChooserDialog` | 能拦住对话框，仍然 `Not allowed` |
| 文件名框 `WM_SETTEXT` + `BM_CLICK` / `WM_COMMAND(IDOK)` / UIA `Invoke` | 对话框关掉，**文件不会进页面** |
| 调试条还在时 `SendInput` 点「打开」 | ACCESS_DENIED |
| 调试条关掉后，`WM_SETTEXT` 绝对路径 + **真实鼠标**点「打开(&O)」 | 成功。`uploadRoot` 出现 `<model>-产物.zip` |

`opendialog_set_path.py` 只负责填路径，不替你点「打开」。

## 4. 打开文件对话框

- 标题「打开」，class `#32770`
- 文件名 `Edit` 在窗口靠下（`top > 700` 的那只）；上面那只是地址栏
- `WM_SETTEXT` 之后 `GetWindowText` 经常仍是空的，以屏幕上文件名框为准
- 对话框会记住上次目录（例如 `桌面\46`）。路径仍要写绝对路径，避免点到 session zip
- CDP 点页面上的 `+` 必须 `mouseMoved` + `mousePressed` + `mouseReleased`。少 `mouseMoved` 经常不弹窗
- 三个 `+`：最后一颗才是「产出物反馈」。用父节点文本含「产出物」来确认

## 5. `find_tab` 前缀误匹配

`find_tab` 对

`.../myprojects/387/task/9380/agentruntime/30549`

可能命中更短的

`.../myprojects/387`

切模型页用 `list_tabs` 返回的完整 URL，或 `navigate` + `newTab: true`。不要对 runtime URL 做前缀查找。

## 6. 评语被打回

`contenteditable` 用 `innerText =` 经常不触发页面状态。用 `execCommand("selectAll")` + `insertText`，`textarea` 用原生 value setter + `input`/`change`。写完马上点「保存草稿」。未保存时一刷新 / 一切页，维度备注会回到旧的长稿。

## 7. 提交前核对

- `.uploadRoot` 文本含 zip 名，不是只有一个文件图标
- 「提交评测」后还有「确认提交」，点完才算
- 成功信号：toast「已提交评测」、按钮「已提交」、无「草稿」、进度 `N/4`
- 评测进度是整题共享的。交完一个是 `1/4`，不是每个模型自己的 100%

## 8. 产物目录张冠李戴

模型会把报告写到**别的模型**的 Desktop 目录（第 46 期 scarab 写到 `Desktop/urchin/`）。打包前看路径是不是当前模型的 workspace，写错目录要在评语和扣分里体现。

## 9. 键鼠被挡

π / OMP 窗、资源管理器、向日葵浮层会盖住 Chrome。先 `SW_MINIMIZE` 非 Chrome 窗，再截图确认打分页可见。截图用 `PrintWindow` 比 `ImageGrab` 稳（文件对话框弹出时 `ImageGrab` 会 `screen grab failed`）。
