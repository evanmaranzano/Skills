---
name: seafile
description: 访问公司 Seafile 云盘（http://<SEAFILE_HOST>，<LIBRARY_NAME>），浏览、搜索、下载、上传文件。当用户提到"去 seafile 云盘下载软件""从云盘拿安装包""下载 Slink / seafile 安装包 / qwen 安装包""云盘里有没有 xxx""把 xxx 传到云盘""资料库""seafile 库"等需求时使用——即使没明说 seafile，只要是要从公司云盘取文件或放文件就触发。支持本机 Seafile 客户端已同步的库直接本地读取。
---

# Seafile 云盘操作

公司 Seafile 云盘服务器：`http://<SEAFILE_HOST>`（内网，本机 Seafile 客户端已配置并同步）。本 skill 通过 Seafile Web API 操作云盘，脚本零依赖（Python 标准库），无需 jq。

## 已知资料库与常用软件位置

先跑 `repos` 查看本机可见的资料库与 ID。示例：

| 资料库 | ID | 说明 |
|---|---|---|
| `<LIBRARY_NAME>` | `<REPO_ID>` | 项目资料/宣传素材/软件安装包 |
| `<LIBRARY_NAME>` | `<REPO_ID>` | 个人文件，含 VPN 客户端、服务器信息文档 |

常用软件按库内实际路径为准，例如 `Slink.exe`（VPN 客户端）、`seafile-*-en.msi` 与 `qwenworkcn-setup-x64.exe`（通常在 `<LIBRARY_NAME>` 的 `安装包/` 子目录）。**下载前不确定路径时先 `search` 或 `list`，不要凭记忆猜路径。**

## 脚本入口

```text
python "~/.agents/skills/seafile/scripts/seafile.py" <子命令> [参数]
```

命令速查（全部输出中文）：

| 子命令 | 作用 |
|---|---|
| `config` | 查看/生成配置。首次运行自动从本机 Seafile 客户端 accounts.db 提取服务器与 token，无需手动配置 |
| `ping` | 连通性与认证检查（token 失效时先跑这个） |
| `repos` | 列出所有资料库（标注哪些已本地同步） |
| `local` | 显示本地已同步的库目录 |
| `list <库> [路径] [-r]` | 列目录（`-r` 递归） |
| `search <关键词> [库]` | 按文件名模糊搜索（大小写不敏感，全库或限定库） |
| `download <库> <远程路径> [-o 本地路径]` | 下载文件 |
| `upload <本地文件> <库> [目标目录] [--replace]` | 上传文件 |

## 标准流程

1. **首次使用**：先跑 `config`（自动提取配置）→ `ping` 确认连通。
2. **定位文件**：知道路径直接 `list` 确认；不确定就 `search`。库名可用中文名或英文名，支持模糊匹配；若库名不唯一，脚本会提示改用 ID。
3. **下载**：`download <库> <远程路径> -o <本地目录>`。脚本**优先复制本地已同步副本**（秒级、可离线），本地没有才走 API。路径里的 `\` 会自动转 `/`。
4. **上传**：`upload <本地文件> <库> [目标目录]`。默认不覆盖同名文件（Seafile 会自动重命名）；要覆盖加 `--replace`。**目标目录不存在会自动创建**（上传时用 relative_path 实现）；中文文件名原生支持。

## 下载软件的典型对话

用户："帮我从 seafile 云盘下载 Slink.exe 到桌面"
→ 执行：`python "...\seafile.py" download <LIBRARY_NAME> /Slink.exe -o ~/Desktop`

用户："云盘上有没有 seafile 安装包"
→ 执行：`python "...\seafile.py" search seafile`

## 错误排查（按序检查）

| 现象 | 原因与处理 |
|---|---|
| HTTP 401 / 403 | token 失效或无权限 → `config` 重新提取；或在 Web 端（http://<SEAFILE_HOST>）重新生成 API token 后用 `config --token <新token>` 写入 |
| HTTP 404 | 服务器地址错误，或（下载时）远程路径/大小写/扩展名不对 → `search` 先确认路径 |
| HTTP 440 | 文件名对服务器无效（含非法字符）→ 上传前改文件名 |
| HTTP 442 / 443 | 文件过大或资料库配额超限 → 压缩或换库 |
| 脚本报"找不到资料库" | 库名拼写或所属关系不对 → 跑 `repos` 看真实库名 |
| 上传报 "Parent dir doesn't exist." | 手动在终端跑 curl 时遇到：Git Bash (MSYS) 会把 `-F "parent_dir=/"` 里的 `/` 改写成 `C:/Program Files/Git/`。**不要手写 curl 上传**，一律走脚本（脚本内 subprocess 不经过 MSYS 转换） |

## 安全注意

- token 存在 `~/.seafile-skill/config.json`，**不要把 token 内容打印到对话或写进文档**。
- 云盘（如 `<LIBRARY_NAME>`）里有含 VPN/SSH/数据库凭据的文档（如 `服务器信息整理0718.md`）。**除非用户明确要求，不要把这些文件的内容读出来给用户看**；只做文件级操作（列名、下载、上传）。
- 下载的文件如果是为了**发给其他人/其他机器**，先跟用户确认目标位置，不要把内部软件包外发。
