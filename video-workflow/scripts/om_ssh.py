#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""15 服务器 SSH 助手（用户已显式授权本次部署使用）。
密码从桌面凭据文件运行时读入：不回显、不落盘、不写入任何日志。
用法：
  from om_ssh import run, run_env, put, get, workbench_admin
  code, out, err = run("node --version")
  put("C:/local/file", "/remote/file")
"""
import os
import sys
from pathlib import Path

import paramiko


def _load_env_file():
    """读取脚本同目录或 skill 根的 .env；不覆盖已存在的环境变量（环境变量优先）。"""
    here = Path(__file__).resolve().parent
    for p in (here / ".env", here.parent / ".env"):
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            os.environ.setdefault(key, val.strip().strip('"').strip("'"))


_load_env_file()

PORT = 22
USER = "root"


def _host() -> str:
    """15 号机地址（.env / 环境变量 JSZX_TL_HOST）；缺失即报错，不回退硬编码。"""
    h = os.environ.get("JSZX_TL_HOST")
    if not h:
        raise RuntimeError("缺少 JSZX_TL_HOST：复制 skill 根 .env.example 为 .env 并填写，或设置环境变量 JSZX_TL_HOST")
    return h


def _cred_file() -> str:
    """「服务器信息整理<日期>.md」取文件名日期最新的一版（任意用户名可用）。

    2026-10-13 起权威合并版在 DeskBox\\文档\\服务器与运维\\（桌面已全量归档清空）；
    兼容旧 Desktop 位置与 WSL /mnt/c 直读，候选取文件名日期最大者。
    """
    import glob, re
    home = Path.home()
    patterns = [
        home / "DeskBox" / "文档" / "服务器与运维" / "服务器信息整理*.md",        # 权威（1012 起，10-13 迁入）
        home / "Desktop" / "服务器信息整理*.md",                                 # 旧位置（<=0817，桌面已清空）
        home / "Desktop" / "01_文档" / "服务器与运维" / "服务器信息整理*.md",    # 09-13~10-12 位置（已迁走）
        Path("/mnt/c/Users") / "*" / "DeskBox" / "文档" / "服务器与运维" / "服务器信息整理*.md",  # WSL 直读 Windows 侧
    ]
    def _date(p: str) -> str:
        m = re.search(r"(\d{4})", Path(p).name)
        return m.group(1) if m else "0000"
    candidates = sorted((c for p in patterns for c in glob.glob(str(p))), key=_date)
    if not candidates:
        raise RuntimeError(f"未找到 服务器信息整理*.md（已查 {len(patterns)} 处，基准 {home}）")
    return candidates[-1]


def _root_pwd() -> str:
    host = _host()
    with open(_cred_file(), encoding="utf-8") as f:
        for line in f:
            if host in line and "`root`" in line and "/" in line:
                for part in (p.strip() for p in line.split("|")):
                    if part.startswith("`root`") and "/" in part:
                        return part.split("/", 1)[1].strip().strip("`").strip()
    raise RuntimeError(f"root credential for {host} not found")


def workbench_admin() -> tuple[str, str]:
    """从凭据文件读工作台 admin 账号/密码（运行时读入，不回显）。"""
    with open(_cred_file(), encoding="utf-8") as f:
        content = f.read()
    import re
    m = re.search(r"admin 密码 \d{4}-\d{2}-\d{2} 已重置\*\*[：:]\s*`?([0-9A-Za-z]+)`?", content)
    if not m:
        raise RuntimeError("workbench admin password not found")
    return ("admin", m.group(1))


def client() -> paramiko.SSHClient:
    c = paramiko.SSHClient()
    c.load_system_host_keys()
    known_hosts = Path.home() / ".ssh" / "known_hosts"
    if known_hosts.exists():
        c.load_host_keys(str(known_hosts))
    c.set_missing_host_key_policy(paramiko.RejectPolicy())
    c.connect(_host(), port=PORT, username=USER, password=_root_pwd(),
              timeout=15, allow_agent=False, look_for_keys=False)
    return c


def run(cmd: str, timeout: int = 900) -> tuple[int, str, str]:
    c = client()
    try:
        _, stdout, stderr = c.exec_command(cmd, timeout=timeout)
        code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return code, out, err
    finally:
        c.close()


def run_env(cmd: str, env: dict, timeout: int = 1800) -> tuple[int, str, str]:
    """运行命令并注入环境变量：经 SSH stdin 通道逐行传输 NAME=VALUE，
    远端 shell export 后 exec 命令。凭据**不落盘、不进远端进程 cmdline**
    （/proc/<pid>/environ 仅 root 可读）。用于 h3_batch 等需凭据的脚本。
    """
    c = client()
    try:
        wrapper = 'while IFS= read -r __l; do export "$__l"; done; ' + cmd
        stdin, stdout, stderr = c.exec_command(wrapper, timeout=timeout)
        for k, v in env.items():
            stdin.write(f"{k}={v}\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        code = stdout.channel.recv_exit_status()
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return code, out, err
    finally:
        c.close()


def put(local: str, remote: str) -> None:
    c = client()
    try:
        sftp = c.open_sftp()
        sftp.put(local, remote)
        sftp.close()
    finally:
        c.close()


def get(remote: str, local: str) -> None:
    c = client()
    try:
        sftp = c.open_sftp()
        sftp.get(remote, local)
        sftp.close()
    finally:
        c.close()


if __name__ == "__main__":
    # 自检：只读命令
    code, out, _ = run("hostname; uptime")
    print(out)
    sys.exit(code)
