---
name: jszx15-temp-share
user-invocable: true
description: >
  在 15 号机（jszx15）上线和下线基于 Caddy + 轻量 Python 后端的临时文件传取通道：
  公网 HTTPS 上传需密码、公网 HTTPS 下载免密、内网固定 IP（<SERVER_IP>:8888）免密只读下载。
  触发词：临时文件分享、临时上传下载通道、15号机临时传文件、临时传文件、
  上线 temp-share、下线 temp-share、关闭临时分享、清理临时文件通道。
---

# jszx15-temp-share — 15 号机临时文件传取通道（上线 / 下线）

用于快速在 `jszx15`（内网 `<SERVER_IP>`）临时搭建或安全下线一个双向文件通道：
- **公网上传与管理（需 Basic Auth，用户 `upload`）**：`https://api.edward2025.site/share/upload/`（支持浏览器拖拽多选流式上传、文件列表、软删除下架、`curl -T` / `POST multipart`；仅此入口有删除权限，删除时将文件移至服务端归档目录，不物理删除磁盘文件）
- **公网免密下载**：`https://api.edward2025.site/share/`（定制汉化模板，左上角为鼓楼区人工智能产业服务中心 Logo、底部为摩力创境 Logo 与技术支持页脚，无 Caddy 标记，纯只读无删除权限）
- **内网固定 IP 免密只读下载**：`http://<SERVER_IP>:8888/`（与 `/share/` 指向同一宿主机目录与下载页模板，纯只读无删除权限）

## 架构与关键路径

| 组件 | 路径 / 地址 | 说明 |
|---|---|---|
| 目标主机 | `ssh jszx15`（`<SERVER_IP>`） | 需先连通内网 / SSL VPN |
| 上传后端脚本 | `/opt/data/temp-share-service/app.py` | 本 skill 同目录 `scripts/app.py`，纯 Python 3 标准库，含加速中心顶栏 + 摩力创境页脚品牌页 |
| 后端临时/日志 | `/opt/data/temp-share-service/tmp`、`service.log` | 临时流式分片落在 `/opt/data` 大磁盘，避免挤爆根盘 |
| 软删除归档目录 | `/opt/data/temp-share-service/trash` | `/share/upload/` 删档仅原子移入此目录（带时间戳前缀防重名），不物理删除文件 |
| 下载页定制模板 | `/opt/data/caddy/data/temp-share-assets/browse.html` | 本 skill 同目录 `assets/browse.html`，Caddy 容器内对应 `/data/temp-share-assets/browse.html` |
| 共享文件目录 | `/opt/data/caddy/data/temp-share` | Caddy 容器内对应 `/data/temp-share`（挂载 `/opt/data/caddy/data:/data`） |
| 后端监听端口 | `127.0.0.1:18120` | 仅本机回环，由 Caddy 反向代理并加 `basic_auth` |
| Systemd 服务 | `/etc/systemd/system/temp-share-upload.service` | 托管 `app.py` |
| Caddy 容器 | `caddy`（`docker.m.daocloud.io/library/caddy:2`，`network_mode: host`） | 站点 `api.edward2025.site:8443`（公网 443 由防火墙 DNAT 转发） |
| Caddy 配置 | `/opt/data/caddy/Caddyfile` | 单文件 bind mount，更新有 inode 约束（见下） |

## 铁律（操作前必读）

1. **Single-file bind mount inode 陷阱**：`/opt/data/caddy/docker-compose.yml` 将 `/opt/data/caddy/Caddyfile` 作为单文件挂载进容器（`/opt/data/caddy/Caddyfile:/etc/caddy/Caddyfile:ro`）。**更新 `Caddyfile` 必须就地覆写文件内容**（例如 `cat /tmp/Caddyfile.new > /opt/data/caddy/Caddyfile`），**严禁使用 `mv` 替换或 `sed -i`**——这会改变宿主机文件 inode，导致容器内仍绑定旧 inode，`caddy reload` 看不到任何改动。
2. **严禁把明文密码或 bcrypt hash 写入 skill / git / 长期记忆**：每次上线现场生成新的随机密码，仅在当次对话中交付给用户。
3. **下线严禁直接整文件覆盖恢复备份**：服务在线期间 `Caddyfile` 可能新增了其他业务路由。下线时必须基于标记块（或 `diff` 比对后精准剥离）移除本通道片段，禁止盲目 `cat Caddyfile.bak > Caddyfile`。
4. **先验证再修改，改动后必端到端验证**：每次改 `Caddyfile` 必须先 `caddy validate` 再 `caddy reload`。

---

## 一、上线流程（Launch）

### 1. 前置检查（Pre-flight）

在 `jszx15` 执行只读检查，确认环境干净、无端口和路由冲突：

```bash
ssh jszx15 "
  df -h /opt/data &&
  docker ps --filter name=caddy --format '{{.Names}} {{.Image}} {{.Status}}' &&
  ss -tlnp | grep -E ':(18120|8888)\b' || echo 'PORTS_FREE' &&
  grep -nE '/share|:8888|temp-share' /opt/data/caddy/Caddyfile || echo 'NO_CADDY_CONFLICT' &&
  systemctl is-active temp-share-upload.service 2>/dev/null || echo 'SERVICE_NOT_RUNNING'
"
```

确认：
- `/opt/data` 有充足可用空间；
- `caddy` 容器为 `Up` 状态；
- `18120` 与 `8888` 端口空闲；
- `Caddyfile` 中无残留 `/share` 或 `:8888` 配置（若有冲突或已在线，先核实现状再决定续用还是先下线）。

### 2. 部署上传后端、下载页模板与共享目录

将本 skill 自带的 `scripts/app.py` 与 `assets/browse.html` 拷贝到服务器，并创建工作目录：

```bash
ssh jszx15 "mkdir -p /opt/data/temp-share-service/tmp /opt/data/caddy/data/temp-share /opt/data/caddy/data/temp-share-assets && chmod 755 /opt/data/temp-share-service /opt/data/temp-share-service/tmp /opt/data/caddy/data/temp-share /opt/data/caddy/data/temp-share-assets"
scp ~/.agents/skills/jszx15-temp-share/scripts/app.py jszx15:/opt/data/temp-share-service/app.py
scp ~/.agents/skills/jszx15-temp-share/assets/browse.html jszx15:/opt/data/caddy/data/temp-share-assets/browse.html
ssh jszx15 "chmod 755 /opt/data/temp-share-service/app.py && chmod 644 /opt/data/caddy/data/temp-share-assets/browse.html"
```

### 3. 安装并启动 systemd 服务

写入 `/etc/systemd/system/temp-share-upload.service` 并启动：

```bash
ssh jszx15 "cat > /etc/systemd/system/temp-share-upload.service << 'EOF'
[Unit]
Description=Temporary File Share Upload Backend (public/LAN temp share)
After=network.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/data/temp-share-service/app.py
Restart=always
RestartSec=3
StandardOutput=append:/opt/data/temp-share-service/service.log
StandardError=append:/opt/data/temp-share-service/service.log

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload && systemctl enable --now temp-share-upload.service && systemctl is-active temp-share-upload.service && curl -sf http://127.0.0.1:18120/health"
```

预期：`active` 且返回 `{"ok": true}`。

### 4. 生成本次随机密码并计算 bcrypt hash

生成 16 位纯字母数字随机密码（避免特殊字符导致命令行或浏览器 URL 编码问题），用 Caddy 容器生成 bcrypt hash：

```bash
PASS=$(python3 -c "import secrets, string; alphabet = string.ascii_letters + string.digits; print(''.join(secrets.choice(alphabet) for _ in range(16)))")
HASH=$(ssh jszx15 "docker exec caddy caddy hash-password --plaintext '$PASS'")
echo "PASS=$PASS"
echo "HASH=$HASH"
```

> 安全提示：记录好本次 `PASS` 以便汇报给用户并用于第 6 步验证，不要把 `PASS` 或 `HASH` 写入任何持久文件或仓库。

### 5. 备份并就地更新 `/opt/data/caddy/Caddyfile`

1. 先备份现有 `Caddyfile`：

```bash
ssh jszx15 "cp /opt/data/caddy/Caddyfile /opt/data/caddy/Caddyfile.bak-$(date +%Y%m%d-%H%M%S)-tempshare"
```

2. 拉取或读取 `/opt/data/caddy/Caddyfile`，在以下两个位置插入带 `# BEGIN temp-share-*` / `# END temp-share-*` 标记的片段（**不覆盖任何已有路由**）：

- **片段 A（公网入口）**：插在 `api.edward2025.site:8443 { ... }` 站点块内、末尾兜底 `reverse_proxy http://127.0.0.1:26566` **之前**：

```caddyfile
	# BEGIN temp-share-public
	# 临时文件传取通道：上传需密码，下载免密
	redir /share /share/ 308
	handle /share/* {
		route {
			@share_upload path /share/upload /share/upload/*
			handle @share_upload {
				basic_auth {
					upload <替换为本次生成的 HASH>
				}
				uri strip_prefix /share/upload
				reverse_proxy http://127.0.0.1:18120 {
					transport http {
						dial_timeout 5s
						read_timeout 3600s
						write_timeout 3600s
					}
				}
			}
			handle {
				uri strip_prefix /share
				root * /data/temp-share
				header -Server
				file_server {
					browse /data/temp-share-assets/browse.html
				}
			}
		}
	}
	# END temp-share-public
```

- **片段 B（内网固定 IP 只读下载入口）**：追加在 `/opt/data/caddy/Caddyfile` 文件末尾：

```caddyfile
# BEGIN temp-share-lan
# 内网固定 IP 只读下载入口（与 /share/ 同目录）
http://<SERVER_IP>:8888 {
	root * /data/temp-share
	header -Server
	file_server {
		browse /data/temp-share-assets/browse.html
	}
}
# END temp-share-lan
```

3. 先写入 `/tmp/Caddyfile.tempshare`，用 `diff -u` 确认只新增了上述两段，再**就地覆写**并校验重载：

```bash
ssh jszx15 "
  diff -u /opt/data/caddy/Caddyfile /tmp/Caddyfile.tempshare || true
  cat /tmp/Caddyfile.tempshare > /opt/data/caddy/Caddyfile
  rm -f /tmp/Caddyfile.tempshare
  docker exec caddy caddy validate --config /etc/caddy/Caddyfile
  docker exec caddy caddy reload --config /etc/caddy/Caddyfile
  ss -tlnp | grep -E ':(18120|8888)\b'
"
```

> 若提示端口 `8888` 或格式校验失败，立即用备份内容**就地写回**（`cat /opt/data/caddy/Caddyfile.bak-... > /opt/data/caddy/Caddyfile`）并重载排查。

### 6. 端到端验证（上线必测）

执行完整闭环测试并清理测试文件：

```bash
TEST_FILE="smoke-$(date +%s).txt"
TEST_BODY="temp-share-ok-$(date +%s)"

# 1) 未鉴权访问上传入口必须返回 401
curl -s -o /dev/null -w "unauth_upload=%{http_code}\n" "https://api.edward2025.site/share/upload/"

# 2) 带密码 PUT 流式上传必须返回 201
printf "%s" "$TEST_BODY" | curl -s -o /dev/null -w "auth_put=%{http_code}\n" -u "upload:$PASS" -T - "https://api.edward2025.site/share/upload/$TEST_FILE"

# 3) 公网免密列表页与文件下载必须返回 200 且内容一致
curl -s -o /dev/null -w "public_list=%{http_code}\n" "https://api.edward2025.site/share/"
curl -s -w "\npublic_get=%{http_code}\n" "https://api.edward2025.site/share/$TEST_FILE"

# 4) 内网固定 IP 免密下载必须返回 200 且内容一致（需在 VPN 内或 jszx15 上测）
ssh jszx15 "curl -s -o /dev/null -w 'lan_list=%{http_code}\n' http://<SERVER_IP>:8888/ && curl -s -w '\nlan_get=%{http_code}\n' http://<SERVER_IP>:8888/$TEST_FILE"

# 5) 带密码删除测试文件必须返回 200，且再次 GET 返回 404
curl -s -o /dev/null -w "auth_delete=%{http_code}\n" -u "upload:$PASS" -X DELETE "https://api.edward2025.site/share/upload/$TEST_FILE"
curl -s -o /dev/null -w "after_delete=%{http_code}\n" "https://api.edward2025.site/share/$TEST_FILE"
```

全部符合预期（`401` / `201` / `200` / `200` / `200` / `404`）后，向用户交付：
- 上传网页：`https://api.edward2025.site/share/upload/`（用户名 `upload`，密码为本次生成的随机密码）
- 公网免密下载：`https://api.edward2025.site/share/`
- 内网免密下载：`http://<SERVER_IP>:8888/`
- 命令行示例：`curl -u upload:<PASS> -T <本地文件> https://api.edward2025.site/share/upload/<文件名>` 与 `curl -O https://api.edward2025.site/share/<文件名>`
- 提醒临时通道计划下线时间。

---

## 二、下线流程（Teardown）

### 1. 先检查并向用户确认文件去留（不可跳过）

先只读查看共享目录与软删除归档目录内的文件清单与总大小：

```bash
ssh jszx15 "ls -lh /opt/data/caddy/data/temp-share /opt/data/temp-share-service/trash 2>/dev/null; du -sh /opt/data/caddy/data/temp-share /opt/data/temp-share-service/trash 2>/dev/null"
```

- 如果任一目录非空，**必须先向用户汇报文件列表并确认**：直接删除文件，还是保留/归档到其他路径。未得到明确答复前**不得删除用户文件**（注意 `/opt/data/temp-share-service/trash` 在第 3 步清理服务目录前需先按用户确认结果处理或移出）。

### 2. 安全剥离 `Caddyfile` 中的 temp-share 配置

1. 先对当前线上的 `Caddyfile` 做下线前备份：

```bash
ssh jszx15 "cp /opt/data/caddy/Caddyfile /opt/data/caddy/Caddyfile.bak-$(date +%Y%m%d-%H%M%S)-before-tempshare-teardown"
```

2. 剥离配置（**禁止用上线前的旧备份整文件覆盖**，避免回滚掉期间新增的其他业务路由）：
   - **有标记块时**：用脚本精准删除 `# BEGIN temp-share-public` 到 `# END temp-share-public` 以及 `# BEGIN temp-share-lan` 到 `# END temp-share-lan` 之间的行。
   - **历史配置无标记块时**：先用 `diff -u` 对比最近一次 `*-tempshare` 备份和当前 `Caddyfile`，手工或脚本精确移除 `redir /share /share/ 308` + `handle /share/* { ... }` 块，以及 `http://<SERVER_IP>:8888 { ... }` 块。

3. 输出 `diff -u` 复核仅删除了上述两段配置、其他所有站点和路由完整保留后，**就地覆写**并校验重载 Caddy：

```bash
ssh jszx15 "
  diff -u /opt/data/caddy/Caddyfile /tmp/Caddyfile.clean || true
  cat /tmp/Caddyfile.clean > /opt/data/caddy/Caddyfile
  rm -f /tmp/Caddyfile.clean
  docker exec caddy caddy validate --config /etc/caddy/Caddyfile
  docker exec caddy caddy reload --config /etc/caddy/Caddyfile
"
```

### 3. 停用并清理上传后端服务与下载页模板

```bash
ssh jszx15 "
  systemctl disable --now temp-share-upload.service 2>/dev/null || true
  rm -f /etc/systemd/system/temp-share-upload.service
  systemctl daemon-reload
  systemctl reset-failed temp-share-upload.service 2>/dev/null || true
  rm -rf /opt/data/temp-share-service /opt/data/caddy/data/temp-share-assets
"
```

### 4. 按用户确认结果处理共享目录

- 用户确认删除文件：`ssh jszx15 "rm -rf /opt/data/caddy/data/temp-share"`
- 用户要求保留文件：保留 `/opt/data/caddy/data/temp-share` 或移动至用户指定的归档目录，并在收尾报告中写明最终路径。

### 5. 下线后验证

```bash
# 1) 端口 18120 与 8888 已关闭
ssh jszx15 "ss -tlnp | grep -E ':(18120|8888)\b' || echo 'PORTS_CLOSED'"

# 2) 内网 :8888 已不可连接
ssh jszx15 "curl -s -m 3 http://<SERVER_IP>:8888/ >/dev/null && echo 'FAIL_8888_STILL_UP' || echo 'OK_8888_CLOSED'"

# 3) 公网 /share/ 与 /share/upload/ 不再提供文件分享或 Basic Auth 弹窗
curl -s -I -m 10 "https://api.edward2025.site/share/" | head -n 5
curl -s -I -m 10 "https://api.edward2025.site/share/upload/" | head -n 5

# 4) 确认 Caddy 与原有路由仍正常
ssh jszx15 "docker ps --filter name=caddy --format '{{.Names}} {{.Status}}'"
```

确认无 401 `Basic realm`（属于 `temp-share` 的鉴权已消失）、8888 与 18120 端口已释放、且 `api.edward2025.site` 原有主路由工作正常后，向用户汇报下线完成与文件最终去向。

---

## 三、常见故障排查

- **改完 `Caddyfile` 后 `caddy reload` 不生效**：九成是用 `mv` 或 `sed -i` 改了 `/opt/data/caddy/Caddyfile` 导致容器挂载了旧 inode。检查 `docker exec caddy cat /etc/caddy/Caddyfile` 与宿主机是否一致；如已脱节，重启容器 `docker compose -f /opt/data/caddy/docker-compose.yml up -d --force-recreate caddy`，以后严格使用 `cat tmp > /opt/data/caddy/Caddyfile` 就地写入。
- **上传大文件失败或中断**：查看 `ssh jszx15 "tail -n 50 /opt/data/temp-share-service/service.log"` 与 `docker logs --tail 50 caddy`；确认 Caddy `reverse_proxy` 块保留了 `read_timeout 3600s` 和 `write_timeout 3600s`，且 `/opt/data` 空间充足。
- **内网打不开 `http://<SERVER_IP>:8888/`**：先在 `jszx15` 本机测 `curl -I http://<SERVER_IP>:8888/`，再检查宿主防火墙规则（如 `iptables -L -n` / `ufw status`）是否放行同网段访问 8888 端口。
