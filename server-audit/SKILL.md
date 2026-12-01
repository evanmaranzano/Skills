---
name: server-audit
description: >
  jszx/moli 集群全服务器只读安全巡检。通过 SSH 把 audit_remote.sh 推到每台服务器执行
  （不落盘、不改任何文件），检查挖矿木马特征（xmrig/kinsing/异常路径 exe/矿池外连，
  国内外公网一视同仁）、账号与系统完整性（UID 0 后门账号/空口令/新增账号/隐藏进程/
  僵尸进程/内存压力/SSH 爆破来源/防火墙/待装安全更新）、持久化（cron/systemd/
  ld.so.preload/authorized_keys）、SSH 密码登录暴露面、Docker 容器安全
  （/etc/fail2ban 藏匿点、22 公网映射、privileged、2375）、负载/磁盘/GPU。
  输出 ALERT/REVIEW/OK 三级报告。当用户说"服务器巡检""全服务器排查""安全检查"
  "挖矿排查""查一遍所有服务器""server audit""跑一遍巡检"，或 XMRig 事件后例行复查、
  新增服务器入网检查时使用。权威服务器清单在桌面「服务器信息整理」最新日期版。
---

# Server Audit — 全服务器只读安全巡检

起因：2026-07-17，16 服务器（<SERVER_IP>）两个容器被植入 XMRig（伪装 `/etc/fail2ban/fail2ban`），
入口为容器公网 SSH + root 密码。本 skill 是事件后的例行巡检工具，覆盖清单内全部服务器。

## 铁律

- **全程只读。** 巡检脚本经 `ssh bash -s` stdin 推送执行，不在远端落盘，禁止任何写/删/重启操作。
- **凭据不外泄。** `servers.conf` 和桌面服务器清单含明文密码，报告和对话中不得外发；日志里的密码 hash 不得打印。`servers.conf` 由 skill 内 `.gitignore` 忽略，永不入库；入库模板用 `servers.conf.example`（只含占位符）。
- **语义判断由模型做。** 脚本只做采集和粗分级；ALERT/REVIEW 是否构成真实威胁，必须读完整日志后人工（模型）判断，不许只转发 summary。

## 文件位置

skill 自包含，脚本本体在 skill 目录；桌面仅保留双击入口和报告目录：

```
~/.agents/skills/server-audit/
├── SKILL.md
├── .gitignore            # 忽略本机 servers.conf
└── scripts/
    ├── audit_remote.sh   # 远端只读巡检脚本（核心，新增检查项改这里）
    ├── run_audit.py      # paramiko 执行器，8 台并行，密码优先（本机 id_rsa 会触发 paramiko DSS bug）
    ├── servers.conf.example  # 清单模板（占位符，可入库）
    └── servers.conf      # 本机实际清单 ip|用户|密码|备注（不入库）

~/DeskBox/工具与配置/server-audit/
└── reports\<时间戳>\     # 每台一个 .log + _summary.txt（可用 SERVER_AUDIT_REPORTS 环境变量改位置；原桌面 run_audit.bat 双击入口已随 2026-10-13 桌面归档消失，需要时重建）
```

## 执行

```bash
python "~/.agents/skills/server-audit/scripts/run_audit.py"
```

前置网络条件（先 `ping <ip>` 或 TCP 22 探测，不可达就提示用户拨 VPN，不要硬等）：
- `<SERVER_IP>`（内网网段）：需 Slink VPN（当前会话常已连）
- `<SERVER_IP>`：需 Hillstone VPN
- `<SERVER_IP>`：历史上不可达，网络路径待确认

## 结果解读要点

- `UNREACHABLE` 通常是 VPN 未连，不是服务器宕机；说明后再继续其余服务器。
- 已知正常 REVIEW（不要报成威胁）：kubelet/vLLM/qdrant 多线程、宿主机内网 root 密码登录、
  `rc.local touch /var/lock/subsys/local`（RHEL 系默认）、系统目录 (deleted) 旧二进制
  （包更新未重启）、kube-proxy 子进程 `timeout <defunct>` 僵尸（已知良性）、
  `/etc/shadow` 30 天内 mtime（先核对是否运维自己改密码，例如某台服务器 2026-06-30 就是运维改密）。
- 真高危模式（对应本次 XMRig 事件）：容器 `ssh密码登录=yes 且22映射到0.0.0.0`、
  `/etc/fail2ban/fail2ban` 存在、exe 落在 /etc//tmp//dev/shm、非内网矿池端口外连（3333/4444/5555/7777/14444/45700）。
- K8s PVC >=80% 归为运维问题（存储/日志），与安全分开报告。
- aarch64 + 昇腾服务器无 nvidia-smi 属正常。

## 已知事项

- **`2375暴露=yes` 只看了容器 `ExposedPorts`（容器声明要暴露的端口），与宿主机 `dockerd -H tcp://0.0.0.0:2375` 是两回事。** 后者才是未加密 Docker API（可未授权控制宿主机），audit_remote.sh 第 6 节已单独用 `ss -tln` 检查宿主机 2375；解读报告时注意区分两个字段的含义。
- 密码泄露风险已处置：`servers.conf` 已由 skill 内 `.gitignore` 忽略，且核实从未提交、未推送到远程，密码未离开过本机。**用户已拍板：skill 代码可入库，`servers.conf` 始终只留本机。**
- 网络外连检查：2026-07-20 用户拍板撤销 NON_CN_RE（国内 IP 段排除），国内外公网一视同仁——国内 IDC/跳板同样可能回连矿池。

## 巡检后

对比历史 `reports\` 目录可发现变化（新容器、新监听端口、authorized_keys mtime 变化）。
结论写入记忆 `project_jszx16_xmrig_incident` / `reference_jszx_server_inventory`（如适用）。
