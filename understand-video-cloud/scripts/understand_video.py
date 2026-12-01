# -*- coding: utf-8 -*-
"""
understand-video-cloud 核心执行器
云端视频理解：多 provider 统一轮询（Gemini 优先 → 阿里云百炼 qwen → agnes-2.5-pro 第四顺位），内联 base64 上传。
- 支持 >75MB 视频自动拆分、分批上传、结果组合
- 支持多视频并发（默认 10）
- 每个模型允许重试 2 次；全部失败时报错并列出失败原因
- 模型内置语音识别，无需独立 ASR
- agnes-2.5-pro 并发容易断连，内部串行化（全局锁）并调大超时

用法:
  python understand_video.py <视频路径1> [视频路径2 ...] [--concurrency N] [--export <目录>] [--models 模型1,模型2]
"""

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

VERSION = "1.1.0"
APP_NAME = "understand-video-cloud"

# ---------------- 配置 ----------------

# ===== API Key 只从环境变量 / 本地配置读取，代码中不保存任何密钥 =====
BAILIAN_DEFAULT_BASE = "https://llm-914ige5g3onpgt0d.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"

GEMINI_API_BASE = "https://api2.gemai.cc/v1beta"
GEMINI_MODELS = ["[福利]gemini-3.7-flash"]
GEMINI_KEY_ENV = "GEMINI_API_KEY"

BAILIAN_CONFIG_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "UnderstandLocalVideo", "config", "config.local.json"
)
BAILIAN_KEY_ENV = "DASHSCOPE_API_KEY"

AGNES_BASE_URL = "https://apihub.agnes-ai.com/v1"
AGNES_MODEL = "agnes-2.5-pro"
AGNES_KEY_ENV = "AGNES_API_KEY"
AGNES_CONFIG_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "UnderstandLocalVideo", "config", "agnes.json"
)
AGNES_MAX_TOKENS = 8192  # 该模型带思考模式，正文+思考共用配额，需给足（用户建议 >=3000）

# 统一轮询队列（顺序即优先级；agnes-2.5-pro 为第四顺位）
ROTATION = [
    ("gemini",  "[福利]gemini-3.7-flash"),
    ("bailian", "qwen3.7-plus-2026-05-26"),
    ("bailian", "qwen3.7-max-2026-06-08"),
    ("agnes",   "agnes-2.5-pro"),                  # 第四顺位
    ("bailian", "kimi-k2.7-code"),
    ("bailian", "qwen3.7-flash"),
    ("bailian", "qwen3.7-flash-2026-07-15"),
    ("bailian", "qwen3.8-max"),
]

def filter_rotation(only):
    """--models 过滤队列：only 为模型名集合，None 表示不过滤。"""
    if not only:
        return ROTATION
    selected = [(p, m) for p, m in ROTATION if m in only]
    unknown = only - {m for _, m in ROTATION}
    if unknown:
        log(f"警告: --models 中的模型不在轮询队列内，已忽略: {', '.join(sorted(unknown))}")
    return selected

MAX_RETRIES = 2           # 每个模型的失败重试次数
MAX_VIDEO_BYTES = 75 * 1024 * 1024  # 75MB 原始体积上限
CONCURRENCY = 10          # 默认任务并发数
HTTP_TIMEOUT = 900        # 单次推理最长等待

TRANSCRIBE_PROMPT = """请仔细观看这个视频，完成以下任务：
1. 完整转录视频中出现的全部语音/旁白/对话/字幕文字，逐句按时间顺序列出（附时间戳更佳）。
2. 详细描述视频的画面内容（场景、人物/对象、动作、镜头变化等）。
3. 总结视频的主题和内容要点。
请用中文回答。如果视频没有语音或字幕，请明确说明。"""

# ---------------- 通用工具 ----------------

def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def http_json(url, data, headers, timeout=HTTP_TIMEOUT):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def ffprobe_duration(path):
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        return float(out)
    except Exception:
        return None


def split_video(path, out_dir, target_bytes):
    """按目标字节数估算分段时长，用 ffmpeg 无损分段。返回分段文件列表。"""
    size = os.path.getsize(path)
    duration = ffprobe_duration(path)
    if not duration or duration <= 0:
        raise RuntimeError("无法读取视频时长，无法拆分")
    n = max(1, int(size / target_bytes) + (1 if size % target_bytes else 0))
    seg_duration = duration / n
    segs = []
    for i in range(n):
        seg = os.path.join(out_dir, f"seg_{i:03d}.mp4")
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", str(i * seg_duration),
               "-i", path, "-t", str(seg_duration + 0.2), "-c", "copy", seg]
        subprocess.run(cmd, capture_output=True, timeout=600)
        if os.path.exists(seg) and os.path.getsize(seg) > 0:
            segs.append(seg)
        else:
            # 复制失败时退回重新编码
            cmd2 = ["ffmpeg", "-y", "-v", "error", "-ss", str(i * seg_duration),
                    "-i", path, "-t", str(seg_duration + 0.2), "-c:v", "libx264",
                    "-preset", "veryfast", "-c:a", "aac", seg]
            subprocess.run(cmd2, capture_output=True, timeout=900)
            if os.path.exists(seg) and os.path.getsize(seg) > 0:
                segs.append(seg)
    return segs


# ---------------- Provider 基类 ----------------

class BaseProvider:
    name = "base"

    def available(self):
        return False

    def call(self, model, video_b64, timeout=HTTP_TIMEOUT):
        """单模型调用：返回 (text, usage)。子类必须实现。"""
        raise NotImplementedError


# ---------------- Gemini Provider ----------------

class GeminiProvider(BaseProvider):
    name = "gemini"

    def __init__(self):
        # 只从环境变量读取
        self.api_key = os.environ.get(GEMINI_KEY_ENV, "").strip()
        self.base = GEMINI_API_BASE
        if not self.api_key:
            log("Gemini: 未设置 GEMINI_API_KEY，跳过")

    def available(self):
        return bool(self.api_key)

    def call(self, model, video_b64, timeout=HTTP_TIMEOUT):
        payload = {
            "contents": [{"role": "user", "parts": [
                {"text": TRANSCRIBE_PROMPT},
                {"inline_data": {"mime_type": "video/mp4", "data": video_b64}},
            ]}],
            "generationConfig": {"maxOutputTokens": 8192},
        }
        model_quoted = urllib.request.quote(model, safe="")
        url = f"{self.base}/models/{model_quoted}:generateContent"
        body = http_json(
            url,
            json.dumps(payload).encode("utf-8"),
            {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            timeout,
        )
        text = "".join(p.get("text", "") for p in body["candidates"][0]["content"]["parts"])
        return text, body.get("usageMetadata", {})


# ---------------- Bailian Provider ----------------

class BailianProvider(BaseProvider):
    name = "bailian"

    def __init__(self):
        # Key 只从环境变量读取；base 可用环境变量或本地 runtime 配置
        self.base = os.environ.get("BAILIAN_BASE_URL", "").strip() or BAILIAN_DEFAULT_BASE
        self.api_key = os.environ.get(BAILIAN_KEY_ENV, "").strip()
        try:
            if os.path.exists(BAILIAN_CONFIG_PATH):
                with open(BAILIAN_CONFIG_PATH, encoding="utf-8") as f:
                    cfg = json.load(f)
                base = cfg.get("compatible_base", "").strip()
                if base:
                    self.base = base
        except Exception as e:
            log(f"Bailian: 读取本地配置失败: {e}")
        if not self.base:
            log("Bailian: 未找到 compatible_base，跳过")

    def available(self):
        return bool(self.api_key) and bool(self.base)

    def call(self, model, video_b64, timeout=HTTP_TIMEOUT):
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": TRANSCRIBE_PROMPT},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{video_b64}"}},
            ]}],
            "max_tokens": 8192,
        }
        body = http_json(
            self.base.rstrip("/") + "/chat/completions",
            json.dumps(payload).encode("utf-8"),
            {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            timeout,
        )
        text = body["choices"][0]["message"]["content"]
        return text, body.get("usage", {})


# ---------------- Agnes Provider ----------------

class AgnesProvider(BaseProvider):
    """agnes-2.5-pro（第四顺位）。OpenAI 兼容端点，视频走 video_url data URL。
    该模型单次 30-40s 视频耗时 160-270s，2 并发会断连，故全局串行化。"""
    name = "agnes"
    _lock = threading.Lock()  # agnes 并发断连，串行化所有请求

    def __init__(self):
        # Key 只从环境变量读取；base 可用环境变量或本地 agnes.json
        self.base = os.environ.get("AGNES_BASE_URL", "").strip() or AGNES_BASE_URL
        self.api_key = os.environ.get(AGNES_KEY_ENV, "").strip()
        try:
            if os.path.exists(AGNES_CONFIG_PATH):
                with open(AGNES_CONFIG_PATH, encoding="utf-8") as f:
                    cfg = json.load(f)
                base = cfg.get("base_url", "").strip()
                if base:
                    self.base = base
        except Exception as e:
            log(f"Agnes: 读取本地配置失败: {e}")
        if not self.api_key:
            log("Agnes: 未设置 AGNES_API_KEY，跳过")

    def available(self):
        return bool(self.api_key)

    def call(self, model, video_b64, timeout=HTTP_TIMEOUT):
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": TRANSCRIBE_PROMPT},
                {"type": "video_url", "video_url": {"url": f"data:video/mp4;base64,{video_b64}"}},
            ]}],
            "max_tokens": AGNES_MAX_TOKENS,
            "reasoning_effort": "none",  # 关闭思考模式，正文直接输出，避免被思考耗尽配额
        }
        with AgnesProvider._lock:
            body = http_json(
                self.base.rstrip("/") + "/chat/completions",
                json.dumps(payload).encode("utf-8"),
                {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                timeout,
            )
        text = body["choices"][0]["message"]["content"] or ""
        if not text:
            # 兜底：思考模式未关掉时从 reasoning_content 提取正文
            reasoning = body["choices"][0]["message"].get("reasoning_content", "")
            if reasoning:
                text = reasoning[-1500:]
        return text, body.get("usage", {})


class ProviderExhausted(Exception):
    def __init__(self, providers, cause=None):
        self.providers = providers
        self.cause = cause
        super().__init__(f"全部模型不可用: {providers}")


def short_err(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:150]}"
    if isinstance(e, urllib.error.URLError):
        return f"网络错误: {e.reason}"
    return f"{type(e).__name__}: {str(e)[:150]}"


# ---------------- 统一轮询 ----------------

def run_rotation(providers, video_b64, seg_name="", rotation=None):
    """按轮询队列顺序执行，每模型重试 MAX_RETRIES 次。
    rotation 为 None 时用全量 ROTATION；--models 可收窄。
    全部失败抛 ProviderExhausted。"""
    failed = []
    last_err = None
    for pname, model in (rotation or ROTATION):
        p = providers.get(pname)
        if p is None or not p.available():
            continue
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                text, usage = p.call(model, video_b64)
                log(f"{pname}[{model}] 成功 (尝试{attempt})")
                return {"provider": pname, "model": model, "text": text,
                        "usage": usage, "attempts": attempt, "segment": seg_name}
            except Exception as e:
                last_err = e
                code = e.code if isinstance(e, urllib.error.HTTPError) else None
                log(f"{pname}[{model}] 尝试{attempt}/{MAX_RETRIES} 失败: {short_err(e)}")
                if code == 429:
                    time.sleep(2 * attempt)  # 限流退避
        log(f"{pname} 模型 {model} 重试耗尽，轮询下一个")
        if pname not in failed:
            failed.append(pname)
    raise ProviderExhausted(",".join(failed) if failed else "无可用 provider", last_err)


# ---------------- 主逻辑 ----------------

def merge_results(parts, video_path):
    """合并分段转录结果：拼接文本 + 标注来源分段。"""
    sections = []
    for i, p in enumerate(parts):
        header = f"\n\n--- 分段 {i+1}/{len(parts)}（{p.get('model','')}）---\n" if len(parts) > 1 else ""
        sections.append(header + p["text"])
    merged = {
        "provider": parts[0]["provider"],
        "model": parts[0]["model"],
        "text": "".join(sections),
        "parts": parts,
        "video_path": video_path,
    }
    return merged


def analyze_single(video_path, providers, rotation=None):
    """分析单个视频：检查体积 -> 直接上传或拆分 -> 返回结果 dict。"""
    size = os.path.getsize(video_path)
    base_name = os.path.basename(video_path)
    tmpdir = None
    segments = [video_path] if size <= MAX_VIDEO_BYTES else None

    if size > MAX_VIDEO_BYTES:
        log(f"{base_name}: 大小 {size/1048576:.1f}MB 超过 75MB 上限，开始拆分")
        tmpdir = tempfile.mkdtemp(prefix="uvc_split_")
        segments = split_video(video_path, tmpdir, MAX_VIDEO_BYTES // 2)
        log(f"{base_name}: 拆分为 {len(segments)} 段")

    parts = []
    for seg in segments:
        b64 = base64.b64encode(open(seg, "rb").read()).decode("ascii")
        seg_name = os.path.basename(seg)
        seg_result = run_rotation(providers, b64, seg_name, rotation)
        parts.append(seg_result)

    if tmpdir:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return merge_results(parts, video_path)


def build_providers():
    providers = {}
    for cls in (GeminiProvider, BailianProvider, AgnesProvider):
        p = cls()
        if p.available():
            providers[p.name] = p
    if not providers:
        raise RuntimeError("没有任何可用 provider（请配置 GEMINI_API_KEY / 百炼配置 / AGNES_API_KEY）")
    return providers


def analyze_many(video_paths, concurrency=CONCURRENCY, rotation=None):
    providers = build_providers()
    sem = threading.Semaphore(concurrency)
    results = [None] * len(video_paths)
    errors = [None] * len(video_paths)

    def worker(idx, path):
        with sem:
            try:
                results[idx] = analyze_single(path, providers, rotation)
            except Exception as e:
                errors[idx] = str(e)
                log(f"任务 {path} 失败: {e}")

    threads = [threading.Thread(target=worker, args=(i, p)) for i, p in enumerate(video_paths)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    return results, errors


def main(argv):
    if not argv:
        print("用法: python understand_video.py <视频1> [视频2 ...] [--concurrency N] [--export 目录] [--models 模型1,模型2]")
        return 1
    paths = []
    concurrency = CONCURRENCY
    export_dir = None
    only_models = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--concurrency" and i + 1 < len(argv):
            concurrency = int(argv[i + 1])
            i += 2
        elif a == "--export" and i + 1 < len(argv):
            export_dir = argv[i + 1]
            i += 2
        elif a == "--models" and i + 1 < len(argv):
            only_models = {m.strip() for m in argv[i + 1].split(",") if m.strip()}
            i += 2
        elif os.path.isfile(a):
            paths.append(os.path.abspath(a))
            i += 1
        else:
            i += 1
    if not paths:
        print("未找到有效视频文件")
        return 1

    rotation = filter_rotation(only_models)
    if not rotation:
        print("--models 过滤后轮询队列为空")
        return 1

    log(f"understand-video-cloud v{VERSION} | 任务数={len(paths)} 并发={concurrency} 队列={[m for _, m in rotation]}")
    t0 = time.time()
    results, errors = analyze_many(paths, concurrency, rotation)

    for i, (p, r, e) in enumerate(zip(paths, results, errors)):
        if r:
            log(f"完成 [{i+1}/{len(paths)}] {os.path.basename(p)}: provider={r['provider']} model={r['model']} 文本{len(r['text'])}字符")
        else:
            log(f"失败 [{i+1}/{len(paths)}] {os.path.basename(p)}: {e}")

    if export_dir:
        os.makedirs(export_dir, exist_ok=True)
        for p, r, e in zip(paths, results, errors):
            stem = os.path.splitext(os.path.basename(p))[0]
            if r:
                with open(os.path.join(export_dir, f"{stem}.txt"), "w", encoding="utf-8") as f:
                    f.write(f"# 来源: {p}\n# provider: {r['provider']} | model: {r['model']}\n\n{r['text']}")
                with open(os.path.join(export_dir, f"{stem}.json"), "w", encoding="utf-8") as f:
                    json.dump(r, f, ensure_ascii=False, indent=2)
            else:
                with open(os.path.join(export_dir, f"{stem}.err.txt"), "w", encoding="utf-8") as f:
                    f.write(str(e))
        log(f"结果已导出到 {export_dir}")

    log(f"总耗时 {time.time()-t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
