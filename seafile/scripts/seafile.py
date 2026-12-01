#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Seafile 云盘 CLI —— 零第三方依赖（仅 Python 标准库）。

用途：通过 Seafile Web API 浏览、搜索、下载、上传公司云盘（<SEAFILE_HOST>）文件。
本机 Windows + Git Bash 环境没有 jq，故用 Python 实现，天然支持中文文件名/路径。

子命令：
  config     查看/生成配置（首次自动从本机 Seafile 客户端 accounts.db 提取服务器与 token）
  ping       连通性与认证检查
  repos      列出资料库（含本地已同步目录）
  list       列出库内目录（可递归）
  search     按文件名关键词搜索（大小写不敏感）
  download   下载文件（优先取本地已同步副本，其次走 API）
  upload     上传文件（支持中文文件名，默认不覆盖）
  local      显示本地同步库根目录

用法示例：
  python seafile.py config
  python seafile.py ping
  python seafile.py repos
  python seafile.py list <LIBRARY_NAME> /
  python seafile.py list <LIBRARY_NAME> / --recursive
  python seafile.py search "seafile"
  python seafile.py download <LIBRARY_NAME> /Slink.exe -o D:/downloads/
  python seafile.py upload D:/downloads/xxx.exe <LIBRARY_NAME> /软件
"""

import argparse
import datetime
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(HOME, ".seafile-skill")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
# 本机 Seafile 桌面客户端默认数据目录（含账户 token 与同步库）
CLIENT_DATA_DIR = os.path.join(HOME, "Seafile")
CLIENT_DB = os.path.join(CLIENT_DATA_DIR, "seafile-data", "accounts.db")

TIMEOUT = 60
UA = "zcode-seafile-skill/1.0"


def out(text=""):
    """UTF-8 安全输出（Windows 控制台默认 GBK，需强制 utf-8）。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    print(text)


def load_config():
    if not os.path.exists(CONFIG_FILE):
        return None
    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def auto_detect_config():
    """从本机 Seafile 客户端 accounts.db 自动提取服务器地址与最新账户 token。"""
    if not os.path.exists(CLIENT_DB):
        return None
    try:
        # 只读方式打开，避免干扰正在运行的客户端
        con = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(CLIENT_DB.replace("\\", "/")), uri=True)
        cur = con.execute(
            "SELECT url, username, token, lastVisited FROM Accounts ORDER BY lastVisited DESC"
        )
        row = cur.fetchone()
        con.close()
        if not row:
            return None
        return {
            "server": row[0].rstrip("/"),
            "token": row[2],
            "account": row[1],
            "local_root": CLIENT_DATA_DIR if os.path.isdir(CLIENT_DATA_DIR) else None,
        }
    except Exception as e:
        return None


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def get_config():
    cfg = load_config()
    if cfg is None:
        cfg = auto_detect_config()
        if cfg:
            save_config(cfg)
            out("[自动配置] 已从本机 Seafile 客户端提取：%s（账户 %s）" % (cfg["server"], cfg.get("account", "?")))
            out("配置文件：%s" % CONFIG_FILE)
    if cfg is None:
        out("错误：找不到配置。请先运行: python seafile.py config --server <URL> --token <TOKEN>")
        sys.exit(2)
    return cfg


def api(conf, path, method="GET", params=None, data=None, raw=False, timeout=TIMEOUT):
    """调用 Seafile API，返回解析后的 JSON 或原始 bytes。"""
    url = conf["server"] + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, method=method, data=data)
    req.add_header("Authorization", "Token " + conf["token"])
    req.add_header("User-Agent", UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if raw:
                return body, dict(r.headers)
            return json.loads(body.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            pass
        raise RuntimeError("HTTP %d %s %s" % (e.code, e.reason, body.strip() or ""))


def human_size(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return "%.1f %s" % (n, unit)
        n /= 1024


def fmt_mtime(ms):
    if not ms:
        return ""
    try:
        return datetime.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def fmt_size(n):
    """下载/上传消息用：<1MB 显示 KB/字节，避免 16KB 显示成 0.0 MB。"""
    if n is None:
        return "?"
    n = float(n)
    if n >= 1048576:
        return "%.1f MB" % (n / 1048576)
    if n >= 1024:
        return "%.1f KB" % (n / 1024)
    return "%d B" % n


def find_repo(conf, name_or_id):
    """按名称（精确/包含，中文亦兼容）或 ID 解析资料库。优先 type=repo 的真实库，避免 srepo/grepo 同名干扰。"""
    repos = api(conf, "/api2/repos/")
    if not isinstance(repos, list):
        repos = []
    if name_or_id in ("", "."):
        return repos
    for r in repos:
        if r.get("id") == name_or_id:
            return [r]
    # 精确名称：优先官方库类型
    for want_type in ("repo", None):
        matches = [r for r in repos if r.get("name") == name_or_id
                   and (want_type is None or r.get("type") == want_type)]
        if matches:
            return matches
    # 模糊匹配：同样优先官方库类型
    for want_type in ("repo", None):
        matches = [r for r in repos if name_or_id in r.get("name", "")
                   and (want_type is None or r.get("type") == want_type)]
        if matches:
            return matches
    raise RuntimeError("找不到资料库 %r。可用：%s" % (name_or_id, "、".join(r.get("name", "?") for r in repos)))


def sanitize_remote_path(p):
    """Git Bash (MSYS2) 会把以 / 开头的参数转成 'C:/Program Files/Git/...'，还原为云盘路径。"""
    if not p:
        return "/"
    p = p.replace("\\", "/")
    low = p.lower()
    for root in ("c:/program files/git", "c:/program files (x86)/git"):
        if low == root or low == root + "/":
            return "/"
        if low.startswith(root + "/"):
            return "/" + p[len(root):].lstrip("/")
    if not p.startswith("/"):
        p = "/" + p
    return p


def local_lib_path(conf, repo):
    root = conf.get("local_root") or CLIENT_DATA_DIR
    return os.path.join(root, repo.get("name", ""))


def cmd_config(args):
    if args.server or args.token:
        cfg = load_config() or auto_detect_config() or {"local_root": CLIENT_DATA_DIR}
        if args.server:
            cfg["server"] = args.server.rstrip("/")
        if args.token:
            cfg["token"] = args.token
        save_config(cfg)
        out("配置已保存：%s" % CONFIG_FILE)
    else:
        cfg = load_config()
        if cfg is None:
            detected = auto_detect_config()
            if detected:
                save_config(detected)
                out("[自动配置] 已从本机 Seafile 客户端提取：%s（账户 %s）" % (detected["server"], detected.get("account", "?")))
                cfg = detected
            else:
                out("未找到本机 Seafile 客户端（%s）。请手动指定：" % CLIENT_DB)
                out("  python seafile.py config --server http://<服务器> --token <TOKEN>")
                sys.exit(1)
        out("服务器: %s" % cfg["server"])
        out("账户:   %s" % cfg.get("account", "(手动 token)"))
        out("Token:  %s…%s" % (cfg["token"][:6], cfg["token"][-4:]) if len(cfg["token"]) > 12 else "Token: (已设置)")
        out("本地根: %s" % cfg.get("local_root") or "(无)")
        out("配置文件: %s" % CONFIG_FILE)


def cmd_ping(args):
    conf = get_config()
    try:
        r = api(conf, "/api2/auth/ping/")
        out("连通性 OK：%s" % conf["server"])
        out("认证 OK：%s" % r)
    except RuntimeError as e:
        out("失败：%s" % e)
        out("排查：token 过期/错误时在 Web 端重新生成（资料库 → API Token），或用 config 重新配置。")


def cmd_repos(args):
    conf = get_config()
    repos = api(conf, "/api2/repos/")
    if not isinstance(repos, list):
        out("返回异常：%r" % repos)
        return
    local_root = conf.get("local_root") or CLIENT_DATA_DIR
    seen = set()
    shown = [r for r in repos if (r["id"], r.get("name")) not in seen and not seen.add((r["id"], r.get("name")))]
    out("资料库（%d 个）：" % len(shown))
    for r in shown:
        synced = ""
        lp = local_lib_path(conf, r)
        if os.path.isdir(lp):
            synced = "  [本地已同步]"
        badge = {"repo": "", "srepo": " [子库]", "grepo": " [组库]"}.get(r.get("type"), "")
        out("  %s | %s | %s%s%s" % (r["name"], human_size(r.get("size")), r["id"], badge, synced))
    out("本地同步根目录：%s" % local_root)


def cmd_local(args):
    conf = get_config()
    root = conf.get("local_root") or CLIENT_DATA_DIR
    if not os.path.isdir(root):
        out("本地同步目录不存在：%s" % root)
        return
    out("本地同步根目录：%s" % root)
    for name in sorted(os.listdir(root)):
        p = os.path.join(root, name)
        if os.path.isdir(p) and not name.startswith(".") and name not in ("seafile-data", "ccnet"):
            out("  %s" % name)


def cmd_list(args):
    conf = get_config()
    repos = find_repo(conf, args.repo)
    for repo in repos:
        if len(repos) > 1:
            out("== %s ==" % repo["name"])
        params = {"p": sanitize_remote_path(args.path)}
        if args.recursive:
            params["recursive"] = "1"
        entries = api(conf, "/api2/repos/%s/dir/" % repo["id"], params=params)
        if not isinstance(entries, list):
            out("  (空或异常：%r)" % entries)
            continue
        for e in sorted(entries, key=lambda x: (x.get("type") != "dir", x.get("name", ""))):
            mark = "📁" if e.get("type") == "dir" else "  "
            size = "" if e.get("type") == "dir" else human_size(e.get("size"))
            out("  %s %-12s %s  %s" % (mark, size, fmt_mtime(e.get("mtime")), e.get("name")))


def cmd_search(args):
    conf = get_config()
    kw = args.keyword.lower()
    repos = find_repo(conf, args.repo) if args.repo else api(conf, "/api2/repos/")
    if not isinstance(repos, list):
        repos = []
    hits = []
    seen = set()
    for repo in repos:
        try:
            entries = api(conf, "/api2/repos/%s/dir/?p=/&recursive=1" % repo["id"])
        except RuntimeError:
            continue
        if not isinstance(entries, list):
            continue
        for e in entries:
            name = e.get("name", "")
            if kw in name.lower():
                parent = (e.get("parent_dir") or "").rstrip("/")
                full = parent + "/" + name
                key = (repo["id"], full)
                if key in seen:
                    continue
                seen.add(key)
                hits.append((repo["name"], e.get("type"), full, e.get("size")))
    if not hits:
        out("没有匹配 %r 的文件。" % args.keyword)
        return
    out("匹配 %d 项：" % len(hits))
    for repo, typ, path, size in hits:
        mark = "📁" if typ == "dir" else "  "
        out("  %s [%s] %s%s  %s" % (mark, repo, human_size(size), "" if typ == "dir" else "", path))


def cmd_download(args):
    conf = get_config()
    repos = find_repo(conf, args.repo)
    if len(repos) != 1:
        out("资料库名称不唯一，请指定 ID：%s" % ", ".join(r["id"] for r in repos))
        return
    repo = repos[0]
    remote = sanitize_remote_path(args.path)
    fname = os.path.basename(remote)

    # 本地同步副本优先：C:\Users\<user>\Seafile\<库名>\<路径>
    lp = os.path.join(local_lib_path(conf, repo), remote.lstrip("/"))
    if os.path.isfile(lp):
        dest = args.output or os.path.join(os.getcwd(), fname)
        if os.path.isdir(dest):
            dest = os.path.join(dest, fname)
        shutil.copy2(lp, dest)
        out("已从本地同步副本复制：%s（%s）" % (dest, fmt_size(os.path.getsize(dest))))
        return

    # 走 API 下载（dl=1 直接返回文件字节，urllib 自动跟随重定向）
    out("本地无同步副本，从服务器下载 %s 的 %s …" % (repo["name"], remote))
    try:
        data, headers = api(
            conf, "/api2/repos/%s/file/" % repo["id"],
            params={"p": remote, "dl": "1"}, raw=True,
        )
    except RuntimeError as e:
        if "404" in str(e):
            out("404：远程文件不存在，请先 search/list 确认路径与大小写。")
        else:
            out("下载失败：%s" % e)
        return
    dest = args.output or os.path.join(os.getcwd(), fname)
    if os.path.isdir(dest):
        dest = os.path.join(dest, fname)
    os.makedirs(os.path.dirname(os.path.abspath(dest)) or ".", exist_ok=True)
    with open(dest, "wb") as f:
        f.write(data)
    out("已下载：%s（%s）" % (dest, fmt_size(len(data))))


def cmd_upload(args):
    conf = get_config()
    src = os.path.abspath(args.file)
    if not os.path.isfile(src):
        out("本地文件不存在：%s" % src)
        return
    repos = find_repo(conf, args.repo)
    if len(repos) != 1:
        out("资料库名称不唯一，请指定 ID：%s" % ", ".join(r["id"] for r in repos))
        return
    repo = repos[0]
    parent = sanitize_remote_path(args.path)

    # 基准目录：目标目录存在直接用；不存在则向上找最近的已存在祖先，用 relative_path 自动建子目录
    base, relative_path = parent, None
    while True:
        try:
            link = api(conf, "/api2/repos/%s/upload-link/" % repo["id"], params={"p": base})
            break
        except RuntimeError as e:
            if "404" not in str(e) and "400" not in str(e):
                out("获取上传链接失败：%s" % e)
                return
            if base == "/":
                out("无法上传：目录 %s 不可用（%s）" % (parent, e))
                return
            base = base.rsplit("/", 1)[0] or "/"
    if isinstance(link, dict):
        link = link.get("upload_link") or link.get("url") or ""
    link = str(link).strip()
    if not link:
        out("获取上传链接失败（返回空）。")
        return
    if base != parent:
        relative_path = parent[len(base):].lstrip("/") + "/"

    # 用 curl 做 multipart 上传：python subprocess 拉起不经过 MSYS 路径转换，
    # 中文文件名/路径原生支持（手动 curl 时注意 MSYS 会把 parent_dir=/ 改写成 Git 路径）
    replace = "1" if args.replace else "0"
    cmd = ["curl", "-s", "-L",
           "-H", "Authorization: Token " + conf["token"],
           "-F", "parent_dir=%s" % base,
           "-F", "replace=%s" % replace]
    if relative_path:
        cmd += ["-F", "relative_path=%s" % relative_path]
    cmd += ["-F", "file=@%s" % src, link + "?ret-json=1"]

    out("上传 %s → %s%s%s …" % (
        os.path.basename(src), repo["name"],
        base if base == parent else "（自动建目录）" + base + "/" + relative_path.rstrip("/"),
        "" if base == parent else ""))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    result = (proc.stdout or proc.stderr).strip()
    if result:
        try:
            obj = json.loads(result)
            if isinstance(obj, list) and obj:
                out("上传成功：%s（%s）" % (obj[0].get("name"), fmt_size(obj[0].get("size"))))
                return
        except Exception:
            pass
    out(result or "(无响应)")
    if proc.returncode != 0:
        out("curl 退出码 %d" % proc.returncode)


def main():
    ap = argparse.ArgumentParser(prog="seafile.py", description="Seafile 云盘 CLI（零依赖）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("config", help="查看/生成配置")
    p.add_argument("--server", help="服务器地址，如 http://<SEAFILE_HOST>")
    p.add_argument("--token", help="API token（优先用受限 repo token；留空则自动提取客户端账户 token）")
    p.set_defaults(func=cmd_config)

    sub.add_parser("ping", help="连通性与认证检查").set_defaults(func=cmd_ping)
    sub.add_parser("repos", help="列出资料库").set_defaults(func=cmd_repos)
    sub.add_parser("local", help="显示本地同步库根目录").set_defaults(func=cmd_local)

    p = sub.add_parser("list", help="列出目录")
    p.add_argument("repo", help="资料库名称或 ID")
    p.add_argument("path", nargs="?", default="/", help="目录路径，默认 /")
    p.add_argument("-r", "--recursive", action="store_true", help="递归列出")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("search", help="按文件名搜索")
    p.add_argument("keyword", help="关键词（大小写不敏感）")
    p.add_argument("repo", nargs="?", default=None, help="限定资料库（默认全库）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("download", help="下载文件")
    p.add_argument("repo", help="资料库名称或 ID")
    p.add_argument("path", help="远程文件路径，如 /软件/xxx.exe")
    p.add_argument("-o", "--output", help="本地保存路径或目录，默认当前目录")
    p.set_defaults(func=cmd_download)

    p = sub.add_parser("upload", help="上传文件")
    p.add_argument("file", help="本地文件路径（支持中文名）")
    p.add_argument("repo", help="资料库名称或 ID")
    p.add_argument("path", nargs="?", default="/", help="目标目录，默认 /")
    p.add_argument("--replace", action="store_true", help="覆盖同名文件（默认保留旧文件）")
    p.set_defaults(func=cmd_upload)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
