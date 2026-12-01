#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_audit.py — 全服务器只读安全巡检执行器
servers.conf 含明文密码, 绝不可 git commit / 上传 / 外发; 本文件不含任何凭据.
如不慎 push, 须立刻: 1) 全服务器改密码  2) git filter-repo 清历史  3) 强推覆盖远程.
用法: python run_audit.py [servers.conf] [audit_remote.sh]
- 逐台 SSH(密钥优先, 密码兜底), 通过 stdin 推送 audit_remote.sh 执行
- 报告保存到 reports/<时间戳>/<ip>.log, 并汇总 ALERT/REVIEW 行
全程只读: 不在远端创建/修改/删除任何文件(脚本经 stdin 执行, 不落地)
"""
import os
import sys
import socket
import shlex
import datetime
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed

warnings.filterwarnings("ignore")
import paramiko

BASE = os.path.dirname(os.path.abspath(__file__))
CONF = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE, "servers.conf")
SCRIPT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(BASE, "audit_remote.sh")
# 报告输出目录: 默认 DeskBox\工具与配置\server-audit\reports (2026-10-13 桌面并入 DeskBox),
# DeskBox 不存在时回退旧 ~/Desktop 路径; 可用环境变量覆盖
_HOME = os.path.expanduser("~")
_DESKBOX = os.path.join(_HOME, "DeskBox")
REPORTS_ROOT = os.environ.get(
    "SERVER_AUDIT_REPORTS",
    os.path.join(_DESKBOX, "工具与配置", "server-audit", "reports")
    if os.path.isdir(_DESKBOX) else
    os.path.join(_HOME, "Desktop", "server-audit", "reports"))
KEY = os.path.expanduser(r"~\.ssh\id_rsa")
CONN_TIMEOUT = 8
EXEC_TIMEOUT = 420

def load_servers(path):
    servers = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            ip, user, pw, note = (line.split("|") + ["", "", "", ""])[:4]
            servers.append({"ip": ip.strip(), "user": user.strip(),
                            "pw": pw.strip(), "note": note.strip()})
    return servers

def tcp_open(ip, port=22, timeout=5):
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False

def run_one(srv, script_text):
    ip = srv["ip"]
    if not tcp_open(ip):
        return ip, srv["note"], None, "UNREACHABLE: 22端口不可达(VPN未连?)"
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        # paramiko 对该 id_rsa 会误走 DSS 签名崩溃, 故密码优先; 无密码才用密钥
        auth = None
        if srv["pw"]:
            try:
                client.connect(ip, username=srv["user"], password=srv["pw"],
                               timeout=CONN_TIMEOUT, banner_timeout=CONN_TIMEOUT,
                               auth_timeout=CONN_TIMEOUT, look_for_keys=False, allow_agent=False)
                auth = "password"
            except paramiko.AuthenticationException:
                client.close()
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        if auth is None:
            client.connect(ip, username=srv["user"], key_filename=KEY if os.path.exists(KEY) else None,
                           timeout=CONN_TIMEOUT, banner_timeout=CONN_TIMEOUT,
                           auth_timeout=CONN_TIMEOUT, look_for_keys=False, allow_agent=False)
            auth = "key"
        cmd = "bash -s"
        trusted = os.environ.get("SERVER_AUDIT_TRUSTED_SRC", "").strip()
        if trusted:
            cmd = f"SERVER_AUDIT_TRUSTED_SRC={shlex.quote(trusted)} bash -s"
        stdin, stdout, stderr = client.exec_command(cmd, timeout=EXEC_TIMEOUT)
        # bash 读 stdin 按字节流, 需显式按 utf-8 编码写入, 避免中文脚本在远端乱码
        stdin.write(script_text.encode("utf-8"))
        stdin.channel.shutdown_write()
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        if err.strip():
            out += "\n===== STDERR =====\n" + err
        return ip, srv["note"], out, f"OK auth={auth}"
    except Exception as e:  # noqa: BLE001
        return ip, srv["note"], None, f"FAILED: {type(e).__name__}: {e}"
    finally:
        client.close()

def summarize(text):
    lines = [l for l in text.splitlines()
             if l.startswith(("[ALERT]", "[REVIEW]"))]
    return lines

def main():
    with open(SCRIPT, encoding="utf-8") as f:
        script_text = f.read().replace("\r\n", "\n")
    servers = load_servers(CONF)
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    outdir = os.path.join(REPORTS_ROOT, ts)
    os.makedirs(outdir, exist_ok=True)
    print(f"共 {len(servers)} 台, 报告目录: {outdir}\n")

    results = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(run_one, s, script_text): s for s in servers}
        for fut in as_completed(futs):
            ip, note, out, status = fut.result()
            results[ip] = (note, out, status)
            print(f"[{status}] {ip} ({note})")
            if out:
                with open(os.path.join(outdir, f"{ip}.log"), "w", encoding="utf-8") as f:
                    f.write(out)

    print("\n" + "=" * 60)
    print("汇总 (ALERT=明确异常, REVIEW=需人工判断)")
    print("=" * 60)
    summary_path = os.path.join(outdir, "_summary.txt")
    with open(summary_path, "w", encoding="utf-8") as sf:
        for s in servers:
            ip = s["ip"]
            note, out, status = results.get(ip, ("", None, "NO RESULT"))
            sf.write(f"\n### {ip} ({note}) — {status}\n")
            print(f"\n### {ip} ({note}) — {status}")
            if out:
                hits = summarize(out)
                if hits:
                    for h in hits:
                        sf.write(h + "\n")
                        print(h)
                else:
                    sf.write("无 ALERT/REVIEW\n")
                    print("无 ALERT/REVIEW")
    print(f"\n汇总已写入 {summary_path}")

if __name__ == "__main__":
    main()
