"""Shared helpers for the v2 capacity (stress_v2) and cache18 stages."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from eval_gate.evaluators.stress_runner import _percentile
from eval_gate.protocols.base import ErrorType, ProtocolName, TelemetryEvent, UsageInfo

STRESS_PROMPT = "请简要列出网关高可用的 3 个关键指标，每条不超过 10 字。"

FILLER = (
    "网关高可用依赖多副本部署、健康检查、熔断降级与容量水位监控。"
    "容量规划需要结合历史峰值、增长趋势与故障演练结果。"
    "链路追踪应覆盖入口网关、服务网格与后端存储。"
    "缓存分层要区分本地缓存与分布式缓存的一致性边界。"
    "限流策略需按租户与接口维度分别配置，并保留突发额度。"
    "故障演练应包含单点故障、机房切换与依赖超时三类场景。"
)

CACHE_USAGE_KEYS = (
    "prompt_tokens_details.cached_tokens",
    "prompt_cache_hit_tokens",
    "cached_tokens",
    "input_tokens_details.cached_tokens",
    "cache_read_input_tokens",
)

# A 200 response that carries only reasoning (or no content) is still a usable
# transport-level success for capacity statistics; it never counts as Goodput.
USABLE_ERROR_TYPES = {ErrorType.NONE.value, ErrorType.EMPTY_VISIBLE.value}

STABLE_MIN_SUCCESS_RATE = 0.95
STABLE_MIN_GOODPUT_RATE = 0.80
STABLE_MIN_CONCURRENCY = 4

_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{8,}")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def sanitize_error_text(text: str | None, secret: str = "", limit: int = 300) -> str:
    cleaned = text or ""
    if secret:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SK_RE.sub("[REDACTED]", cleaned)
    return cleaned[:limit]


def get_path(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def extract_error_code(raw_response_json: str | None) -> int | str | None:
    if not raw_response_json:
        return None
    try:
        parsed = json.loads(raw_response_json)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("code") is not None:
        return parsed.get("code")
    err = parsed.get("error")
    if isinstance(err, dict) and err.get("code") is not None:
        return err.get("code")
    return None


def fatal_code_hit(code: Any, fatal_codes: list[int | str]) -> bool:
    if code is None or not fatal_codes:
        return False
    return str(code) in {str(c) for c in fatal_codes}


def ttft_any_ms(ev: TelemetryEvent) -> float | None:
    values = [v for v in (ev.ttft_reasoning_ms, ev.ttft_visible_ms) if v is not None]
    return min(values) if values else None


def stream_complete(sample: dict[str, Any]) -> bool:
    """A v2 streaming sample is complete only when the adapter saw the protocol end marker.

    ``done_seen`` is False for a 2xx stream that ended without ``[DONE]`` /
    ``message_stop`` / ``response.completed``; None means the request never got
    that far (non-stream or transport error), which is not a stream-integrity issue.
    """
    return sample.get("done_seen") is not False


def is_usable_sample(sample: dict[str, Any]) -> bool:
    """v2 success judgment shared by stress_v2 and cache18.

    HTTP 200, a usable error type, and a cleanly terminated stream. A 2xx
    response missing the stream end marker is a failed request; a reasoning-only
    stream that ended cleanly still counts as a transport success.
    """
    return (
        sample.get("status") == 200
        and sample.get("error_type") in USABLE_ERROR_TYPES
        and stream_complete(sample)
    )


def calibration_usable(calibration: dict[str, Any]) -> bool:
    """Calibration counts only with HTTP 200, a usable error type and a clean stream end."""
    return (
        calibration.get("status") == 200
        and calibration.get("error_type") in USABLE_ERROR_TYPES
        and calibration.get("done_seen") is not False
    )


def usage_pair_valid(prompt_tokens: Any, cached_tokens: Any) -> bool:
    """Hit-rate sample validity: positive prompt and 0 <= cached <= prompt."""
    if not isinstance(prompt_tokens, int) or isinstance(prompt_tokens, bool):
        return False
    if not isinstance(cached_tokens, int) or isinstance(cached_tokens, bool):
        return False
    return prompt_tokens > 0 and 0 <= cached_tokens <= prompt_tokens


def usage_anomaly_reasons(
    prompt_tokens: Any, cached_tokens: Any, completion_tokens: Any
) -> list[str]:
    """Reasons a cache-stage usage sample is anomalous; raw values stay untouched."""
    reasons: list[str] = []
    prompt_int = isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool)
    cached_int = isinstance(cached_tokens, int) and not isinstance(cached_tokens, bool)
    completion_int = isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool)
    if prompt_int and prompt_tokens <= 0:
        reasons.append("prompt_tokens<=0")
    if cached_int and cached_tokens < 0:
        reasons.append("cached_tokens<0")
    if prompt_int and cached_int and cached_tokens > prompt_tokens:
        reasons.append("cached_tokens>prompt_tokens")
    if completion_int and completion_tokens < 0:
        reasons.append("completion_tokens<0")
    return reasons


def usage_anomaly_buckets(
    prompt_tokens: Any, cached_tokens: Any, completion_tokens: Any
) -> dict[str, int]:
    """Per-sample anomaly flags for the cache stage (0/1 each).

    Field absence is counted apart from a returned-but-illegal value, so the
    summary can disclose "未返回" separately from negative output/input and
    cached exceeding prompt.
    """
    prompt_int = isinstance(prompt_tokens, int) and not isinstance(prompt_tokens, bool)
    cached_int = isinstance(cached_tokens, int) and not isinstance(cached_tokens, bool)
    completion_int = isinstance(completion_tokens, int) and not isinstance(completion_tokens, bool)
    return {
        "negative_output": int(completion_int and completion_tokens < 0),
        "nonpositive_input": int(prompt_int and prompt_tokens <= 0),
        "cached_exceeds_prompt": int(cached_int and prompt_int and cached_tokens > prompt_tokens),
        "cached_negative": int(cached_int and cached_tokens < 0),
        "missing_prompt_field": int(not prompt_int),
        "missing_cache_field": int(prompt_int and not cached_int),
    }


# Value anomalies that make a sample unusable for the hit rate (field absence is
# reported separately and never counted as 0% hit).
VALUE_ANOMALY_KEYS = (
    "negative_output",
    "nonpositive_input",
    "cached_exceeds_prompt",
    "cached_negative",
)


def usage_sample_valid(
    prompt_tokens: Any, cached_tokens: Any, completion_tokens: Any
) -> bool:
    """Hit-rate validity: both fields present and in range, output not negative."""
    return usage_pair_valid(prompt_tokens, cached_tokens) and not usage_anomaly_reasons(
        prompt_tokens, cached_tokens, completion_tokens
    )


def sample_has_visible_text(sample: dict[str, Any]) -> bool:
    """Goodput eligibility: a sample must carry non-whitespace visible text.

    ``empty_visible`` (whitespace or reasoning-only) and tool-call-only samples
    are transport successes but not Goodput, matching the v2 口径. New samples
    record ``visible_chars``; legacy samples fall back to the ``empty_visible``
    signal.
    """
    if "visible_chars" in sample:
        return int(sample.get("visible_chars") or 0) > 0
    return sample.get("error_type") != ErrorType.EMPTY_VISIBLE.value


def event_to_stress_sample(ev: TelemetryEvent, idx: int, secret: str = "") -> dict[str, Any]:
    status = ev.http_status
    code = extract_error_code(ev.raw_response_json) if status is not None and status >= 400 else None
    any_ms = ttft_any_ms(ev)
    visible_text = ev.visible_text or ""
    return {
        "idx": idx,
        "status": status,
        "error_type": ev.error_type.value,
        "error": sanitize_error_text(ev.error_message, secret, 160),
        "error_code": code,
        "ttft_visible_ms": round(ev.ttft_visible_ms, 1) if ev.ttft_visible_ms is not None else None,
        "ttft_any_ms": round(any_ms, 1) if any_ms is not None else None,
        "e2e_ms": round(ev.e2e_ms, 1),
        "in_tokens": ev.usage.input_tokens,
        "out_tokens": ev.usage.output_tokens,
        "cached_tokens": ev.usage.cached_tokens,
        "done_seen": ev.stream_terminated_cleanly,
        "finish_reason": ev.finish_reason,
        "text_len": len(visible_text),
        "visible_chars": len(visible_text.strip()),
    }


def usage_prompt_tokens(usage: UsageInfo, protocol: ProtocolName) -> int | None:
    """Prompt tokens as the vendor reports them.

    Anthropic's input_tokens excludes cache reads/writes, so the full prompt is
    the sum of all three fields when they are present.
    """
    raw = usage.raw_usage if isinstance(usage.raw_usage, dict) else {}
    if protocol == ProtocolName.ANTHROPIC_MESSAGES:
        base = raw.get("input_tokens")
        if not isinstance(base, int) or isinstance(base, bool):
            base = usage.input_tokens
        if not isinstance(base, int) or isinstance(base, bool):
            return None
        total = base
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool):
                total += val
        return total
    for key in ("prompt_tokens", "input_tokens"):
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    if isinstance(usage.input_tokens, int) and not isinstance(usage.input_tokens, bool):
        return usage.input_tokens
    return None


def usage_cached_tokens(usage: UsageInfo) -> tuple[int | None, str | None]:
    raw = usage.raw_usage if isinstance(usage.raw_usage, dict) else {}
    for key in CACHE_USAGE_KEYS:
        val = get_path(raw, key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val, key
    if isinstance(usage.cached_tokens, int) and not isinstance(usage.cached_tokens, bool):
        return usage.cached_tokens, "cached_tokens"
    return None, None


def estimate_tokens(text: str) -> int:
    """Dependency-free rough estimate; every real size is corrected by server usage."""
    return max(1, int(len(text) / 1.5))


def make_block(target_tokens: float, idx: int) -> str:
    head = f"背景资料第{idx}段："
    per = estimate_tokens(head + FILLER)
    repeat = max(1, int(target_tokens // max(per, 1)))
    return head + FILLER * repeat


def summarize_stress_level(
    conc: int,
    planned: int,
    samples: list[dict[str, Any]],
    ttft_slo_ms: float,
    e2e_slo_ms: float,
) -> dict[str, Any]:
    actual = len(samples)
    oks = [s for s in samples if is_usable_sample(s)]
    good = [
        s
        for s in oks
        if sample_has_visible_text(s)
        and s.get("ttft_visible_ms") is not None
        and s["ttft_visible_ms"] <= ttft_slo_ms
        and s.get("e2e_ms") is not None
        and s["e2e_ms"] <= e2e_slo_ms
    ]
    statuses: dict[str, int] = {}
    err_types: dict[str, int] = {}
    for s in samples:
        key = str(s["status"]) if s.get("status") is not None else (s.get("error_type") or "unknown")
        statuses[key] = statuses.get(key, 0) + 1
        et = s.get("error_type") or "unknown"
        err_types[et] = err_types.get(et, 0) + 1
    n_stream_incomplete = sum(1 for s in samples if s.get("done_seen") is False)
    ttft_vis = [
        s["ttft_visible_ms"]
        for s in oks
        if sample_has_visible_text(s) and s.get("ttft_visible_ms") is not None
    ]
    ttft_any = [s["ttft_any_ms"] for s in oks if s.get("ttft_any_ms") is not None]
    e2es = [s["e2e_ms"] for s in oks if s.get("e2e_ms") is not None]
    out_tok = sum((s.get("out_tokens") or 0) for s in oks)
    total_s = sum(e2es) / 1000.0
    n_429 = statuses.get("429", 0)
    n_5xx = sum(v for k, v in statuses.items() if k.isdigit() and 500 <= int(k) < 600)
    return {
        "concurrency": conc,
        "planned_requests": planned,
        "total_requests": actual,
        "aborted": actual < planned,
        "success_requests": len(oks),
        "success_rate": round(len(oks) / actual, 4) if actual else None,
        "goodput_requests": len(good),
        "goodput_rate": round(len(good) / actual, 4) if actual else None,
        "ttft_p50_ms": _percentile(ttft_vis, 0.50),
        "ttft_p95_ms": _percentile(ttft_vis, 0.95),
        "ttft_any_p50_ms": _percentile(ttft_any, 0.50),
        "ttft_any_p95_ms": _percentile(ttft_any, 0.95),
        "e2e_p50_ms": _percentile(e2es, 0.50),
        "e2e_p90_ms": _percentile(e2es, 0.90),
        "e2e_p95_ms": _percentile(e2es, 0.95),
        "tps": round(out_tok / total_s, 1) if total_s > 0 else None,
        "status_counts": statuses,
        "error_types": err_types,
        "count_429": n_429,
        "count_5xx": n_5xx,
        "count_timeout": err_types.get(ErrorType.TIMEOUT.value, 0),
        "count_network_error": err_types.get(ErrorType.NETWORK_ERROR.value, 0),
        "count_empty_visible": err_types.get(ErrorType.EMPTY_VISIBLE.value, 0),
        "count_stream_incomplete": n_stream_incomplete,
        "samples": samples,
    }


def compute_stable_concurrency(levels: list[dict[str, Any]]) -> int | None:
    """Largest ladder rung from c=4 upward that stays >=95% success and >=80% Goodput."""
    best: int | None = None
    for lvl in sorted(levels, key=lambda x: x["concurrency"]):
        if lvl["concurrency"] < STABLE_MIN_CONCURRENCY:
            continue
        success = lvl.get("success_rate")
        goodput = lvl.get("goodput_rate")
        if success is None or goodput is None:
            break
        if success >= STABLE_MIN_SUCCESS_RATE and goodput >= STABLE_MIN_GOODPUT_RATE:
            best = lvl["concurrency"]
        else:
            break
    return best
