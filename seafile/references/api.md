# Seafile API 参考（本 skill 用到的端点）

服务器：`http://<SEAFILE_HOST>`（内网）
认证头：`Authorization: Token <token>`（账户 token 或 repo token 均可）

## 端点速查

| 端点 | 方法 | 用途 |
|---|---|---|
| `/api2/auth/ping/` | GET | 认证检查，返回 `"pong"` |
| `/api2/repos/` | GET | 列出当前账户可见资料库（含 id/name/size/type；type 有 repo/srepo/grepo） |
| `/api2/repos/<id>/dir/?p=<路径>` | GET | 目录列表；加 `&recursive=1` 返回整棵树的扁平列表（每项含 parent_dir） |
| `/api2/repos/<id>/file/?p=<路径>` | GET | 文件元信息（HEAD 式检查） |
| `/api2/repos/<id>/file/?p=<路径>&dl=1` | GET | **直接下载**，响应体即文件字节（可跟随重定向） |
| `/api2/repos/<id>/upload-link/?p=<目录>` | GET | 获取该目录的上传链接（一次性） |
| 上传链接 + `?ret-json=1` | POST | multipart 表单：`parent_dir`、`replace`(0/1)、`file`（相对子目录用 `relative_path`） |

## 目录列表返回项

```json
{"type": "file|dir", "name": "...", "id": "...", "size": 123, "mtime": 1786527900,
 "parent_dir": "/", "permission": "rw"}
```

## 错误码

- **401**：token 缺失或格式错误 → 检查配置
- **403**：token 有效但无权限（如 repo token 只限单个库）→ 换账户 token 或加权限
- **404**：端点/路径不存在 → 检查服务器地址、路径、大小写
- **440**：文件名对服务器无效 → 改文件名（去掉非法字符）
- **442**：文件过大（默认单个上传限制）→ 压缩分卷
- **443**：资料库配额超限 → 清理或换库
- **500/502**：服务器端异常 → 稍后重试；本机 Seafile 客户端异常时也可 `seafile.py ping` 复核

## 备选：repo token（最小权限）

Web 端登录后：资料库 → 右上菜单 → "API Token" → 生成 repo token。
repo token 仅能访问该库，适用于只读下载场景；脚本 `config --token <repo token>` 写入后，
脚本内部自动走 `/api/v2.1/via-repo-token/` 风格的同一组端点（`repo-info/`、`dir/`、`download-link/`、`upload-link/`），
下载链路：`download-link/?path=...` 返回一次性 URL → `curl -L` 跟随下载。

> 注：via-repo-token 的 download-link 返回的是 URL 字符串而非 JSON；上传 parent_dir 必须是绝对路径；`replace=0` 时同名文件由服务器自动改名保留。
