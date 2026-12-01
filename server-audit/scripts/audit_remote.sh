#!/bin/bash
# ============================================================
# audit_remote.sh — 只读安全巡检脚本（在被检服务器上执行）
# 兼容: openEuler / Ubuntu / Rocky, aarch64 / x86_64
# 原则: 只读, 不修改任何文件, 不重启任何服务, 不扫描大数据盘
# 输出约定: [OK]=正常 [ALERT]=明确异常 [REVIEW]=需人工判断 [INFO]=信息
# ============================================================

say()  { echo; echo "===== $1 ====="; }
ok()   { echo "[OK] $1"; }
alert(){ echo "[ALERT] $1"; }
review(){ echo "[REVIEW] $1"; }
info() { echo "[INFO] $1"; }

MINER_RE='xmrig|kinsing|kdevtmpfsi|kthreaddi|minerd|cpuminer|cryptonight|randomx|stratum\+|nanominer|lolminer|phoenixminer|t-rex|nbminer|gminer|teamredminer|donate-level|moneroocean|minexmr|supportxmr|hashvault'

# 受信运维源 IP（可选）：设置后从 SSH 成功登录列表中排除。例如 export SERVER_AUDIT_TRUSTED_SRC=<TRUSTED_IP>
TRUSTED_SRC="${SERVER_AUDIT_TRUSTED_SRC:-}"

# ---------- 1. 基本信息 ----------
say "META"
hostname
date '+%F %T %Z'
cat /etc/os-release 2>/dev/null | grep -E '^(NAME|VERSION)=' | tr '\n' ' '; echo
uname -m; uname -r
CORES=$(nproc 2>/dev/null || echo '?')
info "cpu_cores=$CORES"
uptime
LOAD1=$(awk '{print $1}' /proc/loadavg)
info "load1=$LOAD1 cores=$CORES"
# 负载超过核数 1.5 倍视为可疑
if [ "$CORES" != "?" ]; then
  awk -v l="$LOAD1" -v c="$CORES" 'BEGIN{exit !(l > c*1.5)}' && review "load1($LOAD1) > 1.5x cores($CORES)，需查高负载来源"
fi
free -g | head -2
df -h -x tmpfs -x devtmpfs -x overlay -x shm 2>/dev/null | grep -vE '^/dev/loop|/snap/' | awk 'NR==1 || $5+0 >= 80 {print}' | while read -r line; do
  echo "$line" | grep -q '^Filesystem' && { echo "$line"; continue; }
  case "$line" in
    *kubelet*pvc*|*kubernetes.io*) review "K8s PVC 用量>=80%: $line";;
    *) alert "磁盘用量>=80%: $line";;
  esac
done

# ---------- 2. 进程排查 ----------
say "PROCESS"
ps -eo pid,ppid,user,pcpu,pmem,etime,comm,args --sort=-pcpu 2>/dev/null | head -16
HITS=$(ps aux 2>/dev/null | grep -aiE "$MINER_RE" | grep -v grep)
if [ -n "$HITS" ]; then alert "命中挖矿特征进程:"; echo "$HITS"; else ok "无挖矿特征进程"; fi
# exe 落在 /etc/ 下的进程 = 高度可疑(本次 XMRig 手法)
# exe 链接已删除(deleted): 系统目录二进制 = 包更新后未重启的旧进程(REVIEW);
# 其余路径 = 内存常驻型木马常用手法(ALERT)
SUSP_EXE=""
STALE_EXE=""
for p in $(ls /proc 2>/dev/null | grep -E '^[0-9]+$'); do
  t=$(readlink /proc/$p/exe 2>/dev/null)
  c=$(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | cut -c1-120)
  case "$t" in
    /etc/*|/dev/shm/*|/tmp/*|/var/tmp/*)
      SUSP_EXE="$SUSP_EXE\npid=$p exe=$t cmd=$c";;
    *"(deleted)"*)
      case "$t" in
        /usr/lib/systemd/*|/usr/bin/*|/usr/sbin/*|/lib/*|"/ (deleted)"|"/ (deleted)"*)
          STALE_EXE="$STALE_EXE\npid=$p exe=$t cmd=$c";;
        *) SUSP_EXE="$SUSP_EXE\npid=$p exe=$t (二进制已删除,内存常驻疑似) cmd=$c";;
      esac;;
  esac
done
if [ -n "$SUSP_EXE" ]; then alert "进程可执行文件位于异常路径:"; echo -e "$SUSP_EXE"; else ok "无异常路径可执行文件(/etc,/tmp,/dev/shm,/var/tmp)"; fi
[ -n "$STALE_EXE" ] && { review "系统包更新后仍在运行的旧二进制(建议择机重启):"; echo -e "$STALE_EXE"; }
# 线程数异常(挖矿线程池特征, 参考值>300)
ps -eo pid,nlwp,comm,args 2>/dev/null | awk 'NR>1 && $2>300 && $3!="java" {print}' | head -5 | while read -r l; do review "线程数>300: $l"; done

# ---------- 3. 网络外连 ----------
say "NETWORK"
# 只排除内网/回环, 国内外公网一视同仁(国内 IDC/跳板同样可能回连矿池)
INTERNAL_RE='10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.|127\.|::1|fe80'
info "非内网 established 连接(空=干净):"
ss -tnp state established 2>/dev/null | grep -vE "$INTERNAL_RE" | head -30
ss -tnp state established 2>/dev/null | grep -vE "$INTERNAL_RE" | grep -qiE "$MINER_RE|:3333|:4444|:5555|:7777|:14444|:45700" \
  && alert "存在疑似矿池连接" || ok "无疑似矿池端口外连"
info "监听端口(0.0.0.0 对外):"
ss -tlnp 2>/dev/null | awk 'NR==1 || $4 ~ /^0\.0\.0\.0|^\*/' | head -40
info "UDP 监听(0.0.0.0):"
ss -ulnp 2>/dev/null | awk 'NR==1 || $4 ~ /^0\.0\.0\.0|^\*/' | head -15

# ---------- 4. 持久化机制 ----------
say "PERSISTENCE"
[ -s /etc/ld.so.preload ] && alert "/etc/ld.so.preload 非空: $(cat /etc/ld.so.preload)" || ok "ld.so.preload 为空/不存在"
CRON_HIT=0
for u in $(cut -d: -f1 /etc/passwd 2>/dev/null); do
  c=$(crontab -u "$u" -l 2>/dev/null | grep -vE '^\s*#|^\s*$')
  [ -n "$c" ] && { CRON_HIT=1; info "crontab[$u]:"; echo "$c" | head -10; }
done
[ "$CRON_HIT" = 0 ] && ok "所有用户 crontab 为空"
for d in /etc/cron.d /etc/cron.daily /etc/cron.hourly /etc/cron.weekly /etc/cron.monthly; do
  ls "$d" 2>/dev/null | while read -r f; do info "$d/$f"; done
done
CRON_BAD=$(grep -raliE "$MINER_RE" /etc/cron.d /etc/cron.daily /etc/cron.hourly /var/spool/cron 2>/dev/null | head -5)
if [ -n "$CRON_BAD" ]; then alert "cron 中存在挖矿特征内容:"; echo "$CRON_BAD"; else ok "cron 内容无挖矿特征"; fi
[ -f /etc/rc.local ] && grep -vE '^\s*#|^\s*$|exit 0' /etc/rc.local 2>/dev/null | head -5 | while read -r l; do review "rc.local: $l"; done
grep -hE 'curl|wget|base64|/tmp/' /root/.bashrc /root/.bash_profile /etc/profile.d/*.sh 2>/dev/null | grep -viE '^\s*#' | head -5 | while read -r l; do review "启动脚本可疑行: $l"; done
info "非默认 systemd unit(最近90天新增/修改):"
find /etc/systemd/system /usr/lib/systemd/system -name '*.service' -newermt '-90 days' 2>/dev/null | grep -vE 'getty|wants/' | head -10
info "authorized_keys 清单:"
for kf in /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys; do
  [ -f "$kf" ] || continue
  echo "  $kf keys=$(grep -c 'ssh-' "$kf" 2>/dev/null) mtime=$(stat -c %y "$kf" 2>/dev/null | cut -d. -f1)"
done

# ---------- 5. SSH 服务安全 ----------
say "SSHD"
PW=$(sshd -T 2>/dev/null | grep -i '^passwordauthentication' | awk '{print $2}')
RL=$(sshd -T 2>/dev/null | grep -i '^permitrootlogin' | awk '{print $2}')
[ -z "$PW" ] && PW=$(grep -iE '^\s*PasswordAuthentication' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null | tail -1 | awk '{print $2}')
[ -z "$RL" ] && RL=$(grep -iE '^\s*PermitRootLogin' /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null | tail -1 | awk '{print $2}')
info "PasswordAuthentication=${PW:-default-yes} PermitRootLogin=${RL:-default-yes}"
[ "${PW:-yes}" = "yes" ] && [ "${RL:-yes}" = "yes" ] && review "宿主机 root 密码登录开放(内网可接受, 公网则高危)"
info "最近登录(last -i):"
last -i -n 8 2>/dev/null | head -8
AUTHF=""
for f in /var/log/auth.log /var/log/secure; do [ -f "$f" ] && AUTHF="$f" && break; done
if [ -n "$AUTHF" ]; then
  info "来源=$AUTHF  Accepted 非 ${TRUSTED_SRC:-<未设置受信源>} 登录:"
  if [ -n "$TRUSTED_SRC" ]; then
    grep -h 'Accepted' "$AUTHF"* 2>/dev/null | grep -vF "$TRUSTED_SRC" | tail -10
  else
    grep -h 'Accepted' "$AUTHF"* 2>/dev/null | tail -10
  fi
  FAILN=$(grep -hc 'Failed password' "$AUTHF" 2>/dev/null)
  info "Failed password 次数(本文件): $FAILN"
else
  journalctl -u sshd --since '-7 days' --no-pager 2>/dev/null | grep -E 'Accepted|Failed password' | tail -10
fi

# ---------- 5.5 账号与系统完整性(通用异常) ----------
say "ACCOUNTS_INTEGRITY"
# UID 0 的非 root 账号 = 后门账号
UID0=$(awk -F: '$3==0 && $1!="root" {print $1}' /etc/passwd 2>/dev/null)
[ -n "$UID0" ] && alert "存在 root 之外的 UID 0 账号: $UID0" || ok "无额外 UID 0 账号"
# 空口令账号
EMPTY_PW=$(awk -F: '$2=="" {print $1}' /etc/shadow 2>/dev/null)
[ -n "$EMPTY_PW" ] && alert "存在空口令账号: $EMPTY_PW" || ok "无空口令账号"
# 可登录 shell 的账号清单
info "可登录账号(shell 非 nologin/false):"
awk -F: '$7 !~ /nologin|false/ {print "  "$1" uid="$3}' /etc/passwd 2>/dev/null
# passwd/shadow 近期被改 = 可能加过账号
for f in /etc/passwd /etc/shadow /etc/group; do
  find "$f" -newermt '-30 days' 2>/dev/null | grep -q . && review "$f 最近30天被修改($(stat -c %y "$f" 2>/dev/null | cut -d. -f1)), 核对是否有新增账号"
done
# 隐藏进程粗筛: /proc 与 ps 计数差异
PSN=$(ps -e --no-headers 2>/dev/null | wc -l)
PROCN=$(ls -d /proc/[0-9]* 2>/dev/null | wc -l)
DIFF=$((PROCN - PSN))
[ "$DIFF" -gt 5 ] && review "/proc 进程数($PROCN) 比 ps 可见($PSN) 多 $DIFF, 可能存在隐藏进程" || ok "ps 与 /proc 进程数一致(差 $DIFF)"
# 僵尸进程
ZN=$(ps -eo stat 2>/dev/null | grep -c '^Z')
[ "${ZN:-0}" -gt 0 ] && review "存在 $ZN 个僵尸进程" || ok "无僵尸进程"
# 内存压力
MEMPC=$(free 2>/dev/null | awk '/^Mem:/ {printf "%d", $3/$2*100}')
[ "${MEMPC:-0}" -ge 90 ] && review "内存使用率 ${MEMPC}% (>=90%)" || ok "内存使用率 ${MEMPC}%"
# SSH 爆破来源 TOP5(有日志文件时)
if [ -n "$AUTHF" ]; then
  TOPBRUTE=$(grep -h 'Failed password' "$AUTHF"* 2>/dev/null | grep -oE 'from [0-9.]+' | sort | uniq -c | sort -rn | head -5)
  [ -n "$TOPBRUTE" ] && { info "SSH 失败登录来源 TOP5:"; echo "$TOPBRUTE"; }
fi
# 防火墙状态
if command -v ufw >/dev/null 2>&1; then
  info "ufw: $(ufw status 2>/dev/null | head -1)"
elif command -v firewall-cmd >/dev/null 2>&1; then
  info "firewalld: $(firewall-cmd --state 2>/dev/null)"
else
  N=$(iptables -L INPUT -n 2>/dev/null | grep -cvE '^Chain|^target')
  info "无 ufw/firewalld, iptables INPUT 规则数=$N"
fi
# 待装安全更新(仅 apt 系, 读本地索引不联网)
if command -v apt >/dev/null 2>&1; then
  SECN=$(apt list --upgradable 2>/dev/null | grep -ci security)
  [ "${SECN:-0}" -gt 0 ] && review "有 $SECN 个安全更新待安装" || ok "无待装安全更新(以本地索引为准)"
fi

# ---------- 6. Docker ----------
say "DOCKER"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  docker ps -a --format '[INFO] {{.Names}} | {{.Image}} | {{.Status}} | {{.Ports}}' 2>/dev/null
  info "容器实时资源:"
  docker stats --no-stream --format '[INFO] {{.Name}} CPU={{.CPUPerc}} MEM={{.MemUsage}} PIDS={{.PIDs}}' 2>/dev/null | head -20
  for c in $(docker ps --format '{{.Names}}' 2>/dev/null); do
    # /etc/fail2ban 藏匿点(本次木马手法)
    if docker exec "$c" sh -c 'test -e /etc/fail2ban/fail2ban' 2>/dev/null; then
      alert "容器 $c 存在 /etc/fail2ban/fail2ban (XMRig 藏匿手法)"
    fi
    # 容器内 SSH 密码登录 + 对外映射
    CPW=$(docker exec "$c" sh -c 'sshd -T 2>/dev/null | grep -i ^passwordauthentication | awk "{print \$2}"' 2>/dev/null)
    PORTS_JSON=$(docker inspect -f '{{json .HostConfig.PortBindings}}' "$c" 2>/dev/null)
    PUB=$(echo "$PORTS_JSON" | grep -cE '"22/tcp":\[\{"HostIp":"(0\.0\.0\.0|)"')
    # 容器 22 映射到非 22 宿主机端口(如 2222->22)同样是公网入口, 一并捕获
    HOST22PUB=$(echo "$PORTS_JSON" | grep -cE '"22/tcp":\[\{"HostIp":"(0\.0\.0\.0|)","HostPort":"[^"]+"')
    PRIV=$(docker inspect -f '{{.HostConfig.Privileged}}' "$c" 2>/dev/null)
    D2375=$(docker inspect -f '{{json .Config.ExposedPorts}}' "$c" 2>/dev/null | grep -c '2375')
    LINE="容器 $c: ssh密码登录=${CPW:-unknown} privileged=$PRIV 2375暴露=$([ "$D2375" -gt 0 ] && echo yes || echo no) 22映射宿主端口=$([ "${HOST22PUB:-0}" -gt 0 ] && echo yes || echo no)"
    [ "${CPW:-no}" = "yes" ] && [ "${PUB:-0}" -gt 0 ] && alert "$LINE (公网SSH密码登录=本次入侵路径)" || info "$LINE"
    # 容器内挖矿特征进程
    docker exec "$c" sh -c "ps aux 2>/dev/null | grep -aiE '$MINER_RE' | grep -v grep" 2>/dev/null | head -3 | while read -r l; do alert "容器 $c 内可疑进程: $l"; done
  done
  # 宿主机 2375 未加密 Docker API 监听检查（= 无需认证即可控制宿主机）
  if ss -tln 2>/dev/null | grep -qE ':(2375)\s'; then
    alert "宿主机 2375 端口监听中 (未加密 Docker API, 可未授权控制宿主机)"
  else
    ok "宿主机无 2375 监听"
  fi
  ok "Docker 检查完成"
else
  info "Docker 不存在或未运行, 跳过"
fi

# ---------- 7. containerd / k8s ----------
say "CONTAINERD"
if command -v crictl >/dev/null 2>&1; then
  crictl ps 2>/dev/null | head -25
elif command -v ctr >/dev/null 2>&1; then
  ctr -n k8s.io containers ls 2>/dev/null | head -25
else
  [ -S /run/k3s/containerd/containerd.sock ] && info "存在 k3s containerd sock(无 ctr/crictl 客户端, 跳过)" || info "无 containerd 运行时, 跳过"
fi

# ---------- 8. GPU ----------
say "GPU"
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total --format=csv 2>/dev/null | head -12
  nvidia-smi --query-compute-apps=pid,used_memory --format=csv 2>/dev/null | head -12
else
  info "无 nvidia-smi"
fi

# ---------- 9. 失败服务 ----------
say "FAILED_SERVICES"
systemctl --failed --no-pager --no-legend 2>/dev/null | head -10

say "AUDIT_DONE"
echo "[INFO] 巡检结束时间: $(date '+%F %T')"
