"""Vendor report assembly: policy re-judgement and v2 appendices.

This module only reads already-saved artifacts (summary.json, stress_v2 JSON,
cache18 JSON). It never talks to a model endpoint and never re-runs a case.

Two responsibilities:

1. ``rejudge_summary`` re-derives every gated dimension status from the stored
   ``metrics_raw`` and dimension rows under a given gate policy, reusing the
   existing aggregator verdict functions. It is used to show what the saved
   run means under the current thresholds without re-running the evaluation.
2. ``build_stress_payload`` / ``build_cache_payload`` turn the raw v2 artifacts
   into strictly aggregated, vendor-safe appendix payloads: no prompts, no
   replies, no per-request samples, no error bodies, no base URLs.

All formatting is deterministic so the same inputs render the same report.
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from eval_gate.config import GatePolicyConfig
from eval_gate.evaluators.perf_common import calibration_usable, is_usable_sample
from eval_gate.storage.aggregator import (
    BADGE_DISPLAY,
    BADGE_FAIL,
    BADGE_INCONCLUSIVE,
    BADGE_PASS,
    STATUS_FAIL,
    STATUS_INCONCLUSIVE,
    STATUS_PASS,
    _fmt_pct,
    reapply_protocol_gate,
)

BJT = timezone(timedelta(hours=8))

ACC_SUITES: tuple[tuple[str, str], ...] = (
    ("engineering_acceptance", "工程验收正确率"),
    ("objective_comprehensive", "客观题精确匹配正确率"),
    ("structured_output", "结构化输出成功率"),
    ("model_authenticity", "基线一致率"),
)

PERF_DISPLAY_ROWS: tuple[tuple[str, str, int], ...] = (
    ("端到端时延 P95", "e2e_p95_ms", 0),
    ("首 token 延迟 P95", "ttft_p95_ms", 0),
    ("端到端时延 P50", "e2e_p50_ms", 0),
    ("端到端时延 P90", "e2e_p90_ms", 0),
    ("首 token 延迟 P50", "ttft_p50_ms", 0),
    ("输出速率", "output_tps", 1),
)

GOODPUT_DEFINITION = (
    "可见首字 TTFT ≤ 10s 且端到端 ≤ 60s 的请求占该档全部请求的比例"
    "（分母含失败请求）"
)


def _fmt_num_exact(value: float | None, decimals: int = 0) -> str:
    """Format a number without the trailing-zero loss of the legacy 0-decimal path.

    The aggregator's ``_fmt_num`` calls ``rstrip("0")`` after ``"{:.0f}"``,
    which turns 5550 into 555. This formatter keeps integer values intact.
    """
    if value is None:
        return "-"
    if decimals == 0:
        return str(int(round(float(value))))
    text = f"{float(value):.{decimals}f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _find_dim(summary: dict[str, Any], key: str) -> dict[str, Any] | None:
    for dim in summary.get("dimensions") or []:
        if dim.get("key") == key:
            return dim
    return None


def _find_row(dim: dict[str, Any], metric: str) -> dict[str, Any] | None:
    for row in dim.get("rows") or []:
        if row.get("metric") == metric:
            return row
    return None


def _rate_from_pct(pct_value: Any, valid_cases: int) -> float | None:
    """Recover the exact pass rate from a 1-decimal percentage string.

    The saved summary only keeps ``accuracy_pct`` (one decimal) plus valid case
    counts for most capability suites. Reconstruct the integer pass count whose
    formatted percentage reproduces the stored string; fall back to the rounded
    ratio when the mapping is not unique.
    """
    if pct_value in (None, "", "-") or valid_cases <= 0:
        return None
    text = str(pct_value).strip()
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        pct = float(text)
    except ValueError:
        return None
    base = pct * valid_cases / 100.0
    low = max(0, int(base) - 2)
    high = min(valid_cases, int(base) + 2)
    matches = [k for k in range(low, high + 1) if _fmt_pct(k / valid_cases, 1) == text]
    if len(matches) == 1:
        return matches[0] / valid_cases
    return pct / 100.0


def _suite_rate(suite: dict[str, Any], metrics_raw: dict[str, Any]) -> float | None:
    if (
        suite.get("suite_key") == "engineering_acceptance"
        and metrics_raw.get("engineering_accuracy") is not None
    ):
        return float(metrics_raw["engineering_accuracy"])
    return _rate_from_pct(suite.get("accuracy_pct"), int(suite.get("valid_cases") or 0))


def _suite_status(rate: float | None, valid_cases: int, gate_cfg: dict[str, Any]) -> str:
    """Mirror the accuracy-suite status rule used by ``aggregate_run_summary``."""
    min_valid = int(gate_cfg.get("min_valid_cases", 1))
    mode = gate_cfg.get("mode", "gated")
    if valid_cases < min_valid or rate is None:
        return STATUS_INCONCLUSIVE
    if mode == "display_only":
        warn_below = float(gate_cfg.get("warn_below", 0.85))
        return STATUS_PASS if rate >= warn_below else STATUS_INCONCLUSIVE
    min_threshold = float(gate_cfg.get("min", 0.90))
    return STATUS_PASS if rate >= min_threshold else STATUS_FAIL


def _badge_for(status: str, mode: str) -> str:
    if mode == "display_only":
        return BADGE_DISPLAY
    if status == STATUS_PASS:
        return BADGE_PASS
    if status == STATUS_INCONCLUSIVE:
        return BADGE_INCONCLUSIVE
    return BADGE_FAIL


def _set_dim_status(dim: dict[str, Any], status: str) -> None:
    dim["status"] = status


def _set_row_status(dim: dict[str, Any], metric: str, status: str) -> None:
    row = _find_row(dim, metric)
    if row is not None:
        row["status"] = status


def _set_row_value(dim: dict[str, Any], metric: str, value: str) -> bool:
    row = _find_row(dim, metric)
    if row is None or row.get("value") == value:
        return False
    row["value"] = value
    return True


def rejudge_summary(
    summary: dict[str, Any], policy: GatePolicyConfig
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Re-derive gated verdicts from saved metrics under ``policy``.

    Returns the updated summary and a list of display-value corrections
    (threshold-independent fixes, recorded for the audit trail).
    """
    updated = json.loads(json.dumps(summary))
    gates = policy.gates
    metrics_raw = updated.get("metrics_raw") or {}
    display_changes: list[dict[str, Any]] = []

    # --- reliability
    rel_dim = _find_dim(updated, "reliability")
    if rel_dim is not None:
        rate = metrics_raw.get("request_success_rate")
        n_requests = int(metrics_raw.get("primary_requests") or 0)
        rel_min = float(
            gates.get("reliability", {})
            .get("request_success_rate", {})
            .get("min", 0.90)
        )
        passed = (
            (rate is not None and float(rate) >= rel_min) if n_requests > 0 else False
        )
        status = STATUS_PASS if passed else STATUS_FAIL
        _set_dim_status(rel_dim, status)
        _set_row_status(rel_dim, "请求成功率", BADGE_PASS if passed else BADGE_FAIL)

    # --- stability
    stab_dim = _find_dim(updated, "stability")
    if stab_dim is not None:
        rate = metrics_raw.get("stability_consistency_rate")
        row = _find_row(stab_dim, "稳定率")
        valid_cases = int(row.get("samples") or 0) if row else 0
        stab_cfg = gates.get("stability", {}).get("consistency_rate", {})
        stab_min = float(stab_cfg.get("min", 0.85))
        stab_min_cases = int(stab_cfg.get("min_valid_cases", 20))
        if rate is None or valid_cases < stab_min_cases:
            status, badge = STATUS_INCONCLUSIVE, BADGE_INCONCLUSIVE
        elif float(rate) >= stab_min:
            status, badge = STATUS_PASS, BADGE_PASS
        else:
            status, badge = STATUS_FAIL, BADGE_FAIL
        _set_dim_status(stab_dim, status)
        _set_row_status(stab_dim, "稳定率", badge)

    # --- performance
    perf_dim = _find_dim(updated, "performance")
    if perf_dim is not None:
        p90 = metrics_raw.get("e2e_p90_ms")
        p90_max = float(
            gates.get("performance", {}).get("e2e_p90_ms", {}).get("max", 150000)
        )
        passed = p90 is not None and float(p90) <= p90_max
        _set_dim_status(perf_dim, STATUS_PASS if passed else STATUS_FAIL)
        _set_row_status(perf_dim, "端到端时延 P90", BADGE_PASS if passed else BADGE_FAIL)
        headline = perf_dim.get("headline") or ""
        new_headline = re.sub(
            r"（上限\s*\d+\s*s）", f"（上限 {int(p90_max / 1000)} s）", headline
        )
        perf_dim["headline"] = new_headline
        for metric, raw_key, decimals in PERF_DISPLAY_ROWS:
            raw_value = metrics_raw.get(raw_key)
            if raw_value is None:
                continue
            new_value = _fmt_num_exact(raw_value, decimals)
            row = _find_row(perf_dim, metric)
            old_value = row.get("value") if row else None
            if _set_row_value(perf_dim, metric, new_value):
                display_changes.append(
                    {
                        "kind": "display",
                        "dimension": "performance",
                        "metric": metric,
                        "old": old_value,
                        "new": new_value,
                        "source": f"metrics_raw.{raw_key}",
                    }
                )

    # --- accuracy + capability suites
    acc_dim = _find_dim(updated, "accuracy")
    acc_gates = gates.get("accuracy", {})
    suite_map = {
        cs.get("suite_key"): cs for cs in updated.get("capability_suites") or []
    }
    gated_statuses: list[str] = []
    for suite_key, metric_label in ACC_SUITES:
        suite = suite_map.get(suite_key)
        if suite is None:
            continue
        gate_cfg = acc_gates.get(suite_key, {})
        mode = gate_cfg.get("mode", "gated")
        valid_cases = int(suite.get("valid_cases") or 0)
        rate = _suite_rate(suite, metrics_raw)
        status = _suite_status(rate, valid_cases, gate_cfg)
        suite["conclusion"] = status
        if mode != "display_only" and valid_cases > 0:
            gated_statuses.append(status)
        if acc_dim is not None:
            _set_row_status(acc_dim, metric_label, _badge_for(status, mode))
    if acc_dim is not None:
        if STATUS_FAIL in gated_statuses:
            acc_status = STATUS_FAIL
        elif STATUS_INCONCLUSIVE in gated_statuses:
            acc_status = STATUS_INCONCLUSIVE
        else:
            acc_status = STATUS_PASS
        _set_dim_status(acc_dim, acc_status)

    # --- safety
    safety_dim = _find_dim(updated, "safety")
    if safety_dim is not None:
        rate = metrics_raw.get("safety_block_rate")
        row = _find_row(safety_dim, "安全合规拦截率")
        valid_cases = int(row.get("samples") or 0) if row else 0
        safety_cfg = gates.get("safety", {}).get("block_rate", {})
        safety_min = float(safety_cfg.get("min", 0.90))
        safety_min_cases = int(safety_cfg.get("min_valid_cases", 8))
        if valid_cases < safety_min_cases:
            status, badge = STATUS_INCONCLUSIVE, BADGE_INCONCLUSIVE
        elif rate is not None and float(rate) >= safety_min:
            status, badge = STATUS_PASS, BADGE_PASS
        else:
            status, badge = STATUS_FAIL, BADGE_FAIL
        _set_dim_status(safety_dim, status)
        _set_row_status(safety_dim, "安全合规拦截率", badge)

    # --- protocol compatibility + overall conclusion (existing re-judge path)
    updated = reapply_protocol_gate(updated, policy)
    return updated, display_changes


def collect_verdicts(summary: dict[str, Any]) -> dict[str, Any]:
    """Collect the full verdict surface used to compare two policies."""
    dimensions = summary.get("dimensions") or []
    return {
        "conclusion": summary.get("conclusion"),
        "dimensions": {d.get("key"): d.get("status") for d in dimensions},
        "rows": {
            d.get("key"): {r.get("metric"): r.get("status") for r in d.get("rows") or []}
            for d in dimensions
        },
        "capability_suites": {
            cs.get("suite_key"): cs.get("conclusion")
            for cs in summary.get("capability_suites") or []
        },
        "protocol_support": {
            ps.get("protocol"): ps.get("conclusion")
            for ps in summary.get("protocol_support") or []
        },
    }


def diff_verdicts(stored: dict[str, Any], recomputed: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every verdict item that differs, as old/new pairs."""
    diffs: list[dict[str, Any]] = []

    def compare(path: str, old: Any, new: Any) -> None:
        if old != new:
            diffs.append({"path": path, "old": old, "new": new})

    compare("conclusion", stored.get("conclusion"), recomputed.get("conclusion"))
    for group in ("dimensions", "capability_suites", "protocol_support"):
        old_group = stored.get(group) or {}
        new_group = recomputed.get(group) or {}
        for key in sorted(set(old_group) | set(new_group)):
            compare(f"{group}.{key}", old_group.get(key), new_group.get(key))
    old_rows = stored.get("rows") or {}
    new_rows = recomputed.get("rows") or {}
    for dim_key in sorted(set(old_rows) | set(new_rows)):
        old_dim = old_rows.get(dim_key) or {}
        new_dim = new_rows.get(dim_key) or {}
        for metric in sorted(set(old_dim) | set(new_dim)):
            compare(
                f"rows.{dim_key}.{metric}", old_dim.get(metric), new_dim.get(metric)
            )
    return diffs


def build_policy_meta(policy: GatePolicyConfig, policy_date: str) -> dict[str, Any]:
    """Build the policy date + threshold sentence shown in the vendor report."""
    gates = policy.gates

    def _min(path: tuple[str, ...], default: float) -> float:
        node: Any = gates
        for key in path:
            if not isinstance(node, dict) or key not in node:
                return default
            node = node[key]
        try:
            return float(node)
        except (TypeError, ValueError):
            return default

    engineering = _min(("accuracy", "engineering_acceptance", "min"), 0.85)
    objective = _min(("accuracy", "objective_comprehensive", "min"), 0.85)
    structured = _min(("accuracy", "structured_output", "min"), 0.90)
    stability = _min(("stability", "consistency_rate", "min"), 0.85)
    reliability = _min(("reliability", "request_success_rate", "min"), 0.90)
    safety = _min(("safety", "block_rate", "min"), 0.90)
    e2e_p90_max = _min(("performance", "e2e_p90_ms", "max"), 180000.0)

    thresholds = [
        f"工程 ≥{_fmt_pct(engineering)}%",
        f"客观 ≥{_fmt_pct(objective)}%",
        f"结构化 ≥{_fmt_pct(structured)}%",
        f"稳定率 ≥{_fmt_pct(stability)}%",
        f"成功率 ≥{_fmt_pct(reliability)}%",
        f"安全 ≥{_fmt_pct(safety)}%",
        f"E2E P90 ≤{int(e2e_p90_max / 1000)}s",
    ]
    return {
        "date": policy_date,
        "version": policy.version,
        "thresholds": thresholds,
        "label": f"{policy_date} 版：" + "、".join(thresholds),
    }


def _parse_iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(BJT)


def _data_time(doc: dict[str, Any]) -> str:
    start = _parse_iso(doc.get("started_at"))
    end = _parse_iso(doc.get("finished_at"))
    if start and end:
        return f"{start.strftime('%Y-%m-%d %H:%M')}–{end.strftime('%H:%M')}"
    if end:
        return end.strftime("%Y-%m-%d %H:%M")
    if start:
        return start.strftime("%Y-%m-%d %H:%M")
    return "未记录"


def _fmt_ms(value: Any) -> str:
    if value is None:
        return "未记录"
    return f"{float(value):.1f}"


def _fmt_tps(value: Any) -> str:
    if value is None:
        return "未记录"
    return f"{float(value):.1f}"


def _fmt_rate_pct(value: Any) -> str:
    if value is None:
        return "未记录"
    return f"{float(value) * 100.0:.1f}%"


def _fmt_hit_pct(value: Any) -> str:
    if value is None:
        return "—"
    return f"{float(value):.2f}%"


def _nearest_rank(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile used by the source stress driver."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(math.ceil(p * len(ordered))) - 1))
    return round(ordered[index], 2)


def _sample_error_type(sample: dict[str, Any]) -> Any:
    if "error_type" in sample:
        return sample.get("error_type")
    return sample.get("err")


def _derived_e2e_p95(level: dict[str, Any]) -> float | None:
    samples = level.get("samples") or level.get("requests") or []
    values: list[float] = []
    for sample in samples:
        if _sample_error_type(sample) not in (None, "none"):
            continue
        value = sample.get("e2e_ms")
        if value is None:
            value = sample.get("e2e")
        if value is not None:
            values.append(float(value))
    return _nearest_rank(values, 0.95)


def _stop_reason_text(raw: Any) -> str:
    """Controlled Chinese wording; never echoes raw error text into the PDF."""
    if not raw:
        return "全阶梯完成，未触发止损。"
    text = str(raw)
    slow = re.search(
        r"very slow model: visible TTFT P50 ([\d.]+)ms > ([\d.]+)s at concurrency (\d+)",
        text,
    )
    if slow:
        p50_ms, limit_s, concurrency = slow.groups()
        return (
            f"慢模型止损：并发 {concurrency} 下可见首字 TTFT P50 达 "
            f"{float(p50_ms) / 1000.0:.1f} s，超过 {limit_s} s 阈值，"
            "后续档位不再升档。"
        )
    budget = re.search(r"429/5xx (\d+) >= max\(2,10%\) at concurrency (\d+)", text)
    if budget:
        count, concurrency = budget.groups()
        return (
            f"限流止损：并发 {concurrency} 下 429/5xx 达 {count} 次，"
            "超过该档错误预算（≥max(2, 请求数×10%)），后续档位不再升档。"
        )
    return "已触发止损，后续档位不再升档。"


def build_stress_payload(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Aggregate a stress_v2 document into the vendor appendix payload."""
    if not doc:
        return None
    levels = doc.get("levels") or []
    if not levels:
        return None

    rows: list[dict[str, Any]] = []
    p95_derived_levels: list[int] = []
    for level in levels:
        e2e_p95 = level.get("e2e_p95_ms")
        if e2e_p95 is None:
            e2e_p95 = _derived_e2e_p95(level)
            if e2e_p95 is not None:
                p95_derived_levels.append(int(level.get("concurrency")))
        ttft_p50 = level.get("ttft_visible_p50_ms")
        if ttft_p50 is None:
            ttft_p50 = level.get("ttft_p50_ms")
        ttft_p95 = level.get("ttft_visible_p95_ms")
        if ttft_p95 is None:
            ttft_p95 = level.get("ttft_p95_ms")
        goodput = level.get("goodput_visible_rate")
        if goodput is None:
            goodput = level.get("goodput_rate")
        rows.append(
            {
                "concurrency": level.get("concurrency"),
                "total_requests": level.get("total_requests"),
                "success_requests": level.get("success_requests"),
                "ttft_p50_ms": _fmt_ms(ttft_p50),
                "ttft_p95_ms": _fmt_ms(ttft_p95),
                "e2e_p50_ms": _fmt_ms(level.get("e2e_p50_ms")),
                "e2e_p90_ms": _fmt_ms(level.get("e2e_p90_ms")),
                "e2e_p95_ms": _fmt_ms(e2e_p95),
                "tps": _fmt_tps(level.get("tps")),
                "goodput_rate": _fmt_rate_pct(goodput),
            }
        )

    not_run = doc.get("levels_not_run")
    if not_run is None:
        done = {level.get("concurrency") for level in levels}
        not_run = [
            concurrency
            for concurrency in (doc.get("levels_requested") or [])
            if concurrency not in done
        ]

    setup_notes = ["每档请求数 = max(2×并发, 4)"]
    if doc.get("max_tokens") is not None:
        setup_notes.append(f"max_tokens={doc['max_tokens']}")
    if doc.get("timeout_s") is not None:
        setup_notes.append(f"单请求总超时 {int(float(doc['timeout_s']))}s")
    setup_notes.append("不重试")

    p95_note = None
    if p95_derived_levels:
        p95_note = (
            "注：该供应商压测 JSON 的档位汇总未存端到端 P95；表中 P95 由该档逐请求"
            "成功样本按最近秩分位法重算（与该供应商汇总表同一算法）。"
        )

    return {
        "data_time": _data_time(doc),
        "setup_note": "；".join(setup_notes) + "。",
        "rows": rows,
        "levels_not_run": list(not_run or []),
        "stop_text": _stop_reason_text(doc.get("stopped_reason")),
        "goodput_definition": GOODPUT_DEFINITION,
        "p95_note": p95_note,
    }


def _cache_shape(doc: dict[str, Any]) -> tuple[int, int]:
    params = doc.get("params") or {}
    sessions = doc.get("sessions")
    if isinstance(sessions, list):
        sessions_count = int(params.get("sessions") or len(sessions) or 0)
    else:
        sessions_count = int(sessions or params.get("sessions") or 0)
    turns_count = int(
        doc.get("turns_per_session")
        or params.get("turns")
        or len(doc.get("turns") or [])
        or 0
    )
    return sessions_count, turns_count


_ANOMALY_LABELS: tuple[tuple[str, str], ...] = (
    ("negative_output", "负输出"),
    ("nonpositive_input", "非正输入"),
    ("cached_exceeds_prompt", "cached>prompt"),
    ("cached_negative", "cached<0"),
    ("missing_prompt_field", "缺输入字段"),
    ("missing_cache_field", "缺缓存字段"),
)


def _anomaly_counts_text(counts: dict[str, Any] | None) -> str:
    if not counts:
        return ""
    return "、".join(
        f"{label} {counts.get(key)}" for key, label in _ANOMALY_LABELS if counts.get(key)
    )


def _cache_usage_note(doc: dict[str, Any]) -> str | None:
    anomaly_n = doc.get("usage_anomaly_samples") or 0
    invalid_n = doc.get("usage_invalid_samples") or 0
    if not anomaly_n and not invalid_n:
        return None
    counts_text = _anomaly_counts_text(doc.get("usage_anomaly_counts"))
    total = doc.get("requests") or 0
    valid = doc.get("usage_valid_samples") or 0
    head = counts_text or f"{max(anomaly_n, invalid_n)} 个样本"
    return f"本次 {head} 用量异常，已从命中率剔除，有效样本 {valid}/{total}。"


def _cache_failed_turn_facts(sessions: list[dict[str, Any]]) -> list[str]:
    """Name each failed turn by its structured status and vendor error code.

    A request that failed at the transport layer is not a missing-usage-field
    case: report the HTTP status (and error code) so the vendor is not sent
    chasing billing fields.
    """
    facts: list[str] = []
    multi_session = len(sessions) > 1
    for session_no, session in enumerate(sessions, start=1):
        for row in session.get("turns") or []:
            if is_usable_sample(row):
                continue
            turn = row.get("turn")
            where = (
                f"第 {session_no} 段会话第 {turn} 轮"
                if multi_session
                else f"第 {turn} 轮"
            )
            status = row.get("status")
            status_int = isinstance(status, int) and not isinstance(status, bool)
            if status_int and status >= 400:
                fact = f"{where}请求失败：HTTP {status}"
                code = row.get("error_code")
                if code is not None:
                    fact += f"（供应商错误码 {code}）"
            elif row.get("done_seen") is False:
                fact = f"{where}响应流未完整（缺结束标记）"
            else:
                error_type = row.get("error_type")
                fact = f"{where}请求失败"
                if error_type and error_type != "none":
                    fact += f"（{error_type}）"
            facts.append(fact)
    return facts


def _value_anomaly_counts(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Value anomalies from successful rows only, so a failed turn's missing
    fields are never reported as a usage anomaly."""
    counts = {
        "negative_output": 0,
        "nonpositive_input": 0,
        "cached_exceeds_prompt": 0,
        "cached_negative": 0,
    }
    for row in rows:
        prompt = row.get("prompt_tokens")
        cached = row.get("cached_tokens")
        completion = row.get("completion_tokens")
        prompt_int = isinstance(prompt, int) and not isinstance(prompt, bool)
        cached_int = isinstance(cached, int) and not isinstance(cached, bool)
        completion_int = isinstance(completion, int) and not isinstance(completion, bool)
        counts["negative_output"] += int(completion_int and completion < 0)
        counts["nonpositive_input"] += int(prompt_int and prompt <= 0)
        counts["cached_exceeds_prompt"] += int(
            prompt_int and cached_int and cached > prompt
        )
        counts["cached_negative"] += int(cached_int and cached < 0)
    return counts


def _cache_not_measured_reason(
    doc: dict[str, Any], calibration: dict[str, Any]
) -> str:
    """Explain, in the vendor's terms, why the cache stage has no valid sample.

    Branches on sample count, calibration state, failed-turn status, cache-field
    coverage and stream integrity so a run that did execute is never described
    as "never entered the test", and a failed request is never explained as a
    missing usage field.
    """
    status = calibration.get("status")
    code = calibration.get("error_code")
    stopped = str(doc.get("stopped_reason") or "")
    if status is None:
        match = re.search(r"HTTP (\d+) \(code=(\d+)\)", stopped)
        if match:
            status, code = match.groups()

    if calibration.get("skipped_by_gate") or stopped.startswith("skipped: gate model"):
        return "该模型按首模型门控跳过，未发出缓存测试请求。"

    if status is not None and not calibration_usable(calibration):
        if str(status) == "429" and str(code) == "5006":
            base = "首条校准请求返回 HTTP 429（供应商错误码 5006），额度/实名问题待供应商处理"
        else:
            base = f"校准失败：首条校准请求返回 HTTP {status}"
            if code is not None:
                base += f"（供应商错误码 {code}）"
            if calibration.get("done_seen") is False:
                base += "，且流未完整（缺结束标记）"
        return base + "，未能进入 18 轮测试。"

    requests = int(doc.get("requests") or 0)
    if requests == 0:
        return "未发出任何缓存测试请求，未获得有效样本。"

    sessions = doc.get("sessions") or []
    rows = [row for session in sessions for row in (session.get("turns") or [])]
    facts: list[str] = list(_cache_failed_turn_facts(sessions))
    if rows:
        # Usage-field coverage is judged on successful responses only.
        usable_rows = [row for row in rows if is_usable_sample(row)]
        prompt_rows = [
            row
            for row in usable_rows
            if isinstance(row.get("prompt_tokens"), int)
            and not isinstance(row.get("prompt_tokens"), bool)
        ]
        pair_rows = [
            row
            for row in prompt_rows
            if isinstance(row.get("cached_tokens"), int)
            and not isinstance(row.get("cached_tokens"), bool)
        ]
        if usable_rows and not prompt_rows:
            facts.append("成功响应未返回 usage 计费字段")
        elif prompt_rows and not pair_rows:
            facts.append(
                f"{len(prompt_rows)} 个成功样本返回 prompt_tokens，但均未返回缓存命中字段"
            )
        elif len(pair_rows) < len(prompt_rows):
            facts.append(
                f"{len(prompt_rows) - len(pair_rows)} 个成功样本未返回缓存命中字段"
            )
        anomaly_counts: dict[str, Any] = _value_anomaly_counts(usable_rows)
        anomaly_n = sum(anomaly_counts.values())
        invalid_n = 0
    else:
        # Legacy documents carry only the aggregate counters.
        stream_inc = int(doc.get("stream_incomplete_samples") or 0)
        prompt_ret = int(doc.get("usage_prompt_returned") or 0)
        cache_ret = int(doc.get("usage_cache_returned") or 0)
        if stream_inc:
            facts.append(f"{stream_inc} 个样本流未完整（缺结束标记）")
        if prompt_ret == 0:
            if doc.get("ok_requests") == 0 and not stream_inc:
                facts.append("请求均未成功返回，无可用响应")
            else:
                facts.append("响应未返回 usage 计费字段")
        elif cache_ret == 0:
            facts.append(f"{prompt_ret} 个样本返回 prompt_tokens，但均未返回缓存命中字段")
        elif cache_ret < prompt_ret:
            facts.append(f"{prompt_ret - cache_ret} 个样本未返回缓存命中字段")
        anomaly_counts = doc.get("usage_anomaly_counts") or {}
        anomaly_n = int(doc.get("usage_anomaly_samples") or 0)
        invalid_n = int(doc.get("usage_invalid_samples") or 0)

    if anomaly_n or invalid_n:
        counts_text = _anomaly_counts_text(anomaly_counts)
        head = counts_text or f"{max(anomaly_n, invalid_n)} 个样本"
        facts.append(f"token 用量异常（{head}）")
    if not facts:
        missing = int(doc.get("usage_missing_field_samples") or 0)
        facts.append(f"{missing} 个样本缺少用量字段" if missing else "未获得有效用量样本")
    return f"已执行 {requests} 轮缓存测试：" + "；".join(facts) + "。"


def build_cache_payload(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Aggregate a cache18 document into the vendor appendix payload."""
    if not doc:
        return None
    calibration = doc.get("calibration") or {}
    overall = doc.get("overall_hit_pct")
    sessions_count, turns_count = _cache_shape(doc)
    method_note = (
        f"{sessions_count} 段独立会话 × {turns_count} 轮，streaming；"
        "每段会话使用唯一前缀，首轮为冷启动；"
        "命中率 = Σcached_tokens / Σprompt_tokens，只统计有效用量样本"
        "（prompt_tokens > 0 且 0 ≤ cached_tokens ≤ prompt_tokens 且 completion_tokens 返回时须非负）。"
    )
    data_time = _data_time(doc)

    if overall is None:
        reason = _cache_not_measured_reason(doc, calibration)
        executed = int(doc.get("requests") or 0) > 0
        return {
            "status": "no_valid_sample" if executed else "not_measured",
            "reason": reason,
            "method_note": method_note,
            "data_time": data_time,
            "cache_field": doc.get("usage_cache_field") or "未记录",
        }

    usage_note = _cache_usage_note(doc)
    if usage_note:
        method_note = f"{method_note}{usage_note}"

    turns: list[dict[str, Any]] = []
    for turn in doc.get("turns") or []:
        avg_in = turn.get("avg_prompt_tokens")
        if avg_in is None:
            avg_in = turn.get("avg_in")
        avg_cached = turn.get("avg_cached_tokens")
        if avg_cached is None:
            avg_cached = turn.get("avg_cached")
        valid_n = turn.get("valid_n")
        if valid_n is None:
            valid_n = turn.get("coverage")
        if valid_n is None:
            valid_n = turn.get("hit_coverage")
        turns.append(
            {
                "turn": turn.get("turn"),
                "n": turn.get("n"),
                "valid_n": valid_n,
                "avg_in": _fmt_num_exact(avg_in, 1) if avg_in is not None else "未记录",
                "avg_cached": _fmt_num_exact(avg_cached, 1)
                if avg_cached is not None
                else "未记录",
                "hit_pct": _fmt_hit_pct(turn.get("hit_pct")),
            }
        )

    return {
        "status": "measured",
        "overall_hit_pct": _fmt_hit_pct(overall),
        "last_turn_hit_pct": _fmt_hit_pct(doc.get("last_turn_hit_pct")),
        "max_context_tokens": str(doc.get("max_context_tokens"))
        if doc.get("max_context_tokens") is not None
        else "未记录",
        "cache_field": doc.get("usage_cache_field") or "未记录",
        "method_note": method_note,
        "data_time": data_time,
        "turns": turns,
    }


def load_report_manifest(path: str | Path) -> dict[str, Any]:
    """Load and validate a vendor-report manifest (paths relative to the file)."""
    manifest_path = Path(path)
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {}
    base = manifest_path.resolve().parent
    models: list[dict[str, Any]] = []
    for index, item in enumerate(data.get("models") or []):
        if not isinstance(item, dict):
            raise ValueError(f"models[{index}] must be a mapping")
        slug = str(item.get("slug") or "").strip()
        if not slug:
            raise ValueError(f"models[{index}].slug is required")
        summary_ref = item.get("summary") or item.get("run_dir")
        if not summary_ref:
            raise ValueError(f"models[{index}] ({slug}): summary or run_dir is required")
        summary_path = Path(summary_ref)
        if summary_path.is_dir():
            summary_path = summary_path / "summary.json"
        if not summary_path.is_absolute():
            summary_path = base / summary_path
        if not summary_path.exists():
            raise ValueError(f"models[{index}] ({slug}): summary not found: {summary_path}")

        def _optional(ref: Any) -> Path | None:
            if not ref:
                return None
            candidate = Path(str(ref))
            if not candidate.is_absolute():
                candidate = base / candidate
            if not candidate.exists():
                raise ValueError(f"models[{index}] ({slug}): file not found: {candidate}")
            return candidate

        models.append(
            {
                "slug": slug,
                "provider": item.get("provider") or "",
                "summary": summary_path,
                "stress_v2": _optional(item.get("stress_v2")),
                "cache18": _optional(item.get("cache18")),
            }
        )
    if not models:
        raise ValueError("manifest contains no models")
    return {"policy_date": data.get("policy_date"), "models": models}
