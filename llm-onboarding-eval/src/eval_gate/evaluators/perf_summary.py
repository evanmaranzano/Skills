"""Recompute and render the three v2 summary tables from per-request samples."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from eval_gate.evaluators.cache18 import build_cache_doc
from eval_gate.evaluators.perf_common import calibration_usable, summarize_stress_level

NA = "未测"
NR = "未返回"


def _calibration_failed(cal: dict[str, Any]) -> bool:
    """Mirror the v2 calibration gate: 200 + usable error type + clean stream end."""
    if not cal:
        return False
    return not calibration_usable(cal)


def _load(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _pct_str(x: float | None) -> str:
    return NR if x is None else f"{x * 100:.1f}%"


def _pct_direct(x: float | None) -> str:
    return NR if x is None else f"{x:.1f}%"


def _ms_str(x: float | None) -> str:
    return NR if x is None else f"{x:.0f}"


def _num_str(x: float | None, nd: int = 1) -> str:
    return NR if x is None else f"{x:.{nd}f}"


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


def _cache_anomaly_note(doc: dict[str, Any]) -> str | None:
    """One-line usage-anomaly disclosure with valid-sample coverage, or None."""
    anomaly_n = doc.get("usage_anomaly_samples") or 0
    invalid_n = doc.get("usage_invalid_samples") or 0
    if not anomaly_n and not invalid_n:
        return None
    counts_text = _anomaly_counts_text(doc.get("usage_anomaly_counts"))
    total = doc.get("requests") or 0
    valid = doc.get("usage_valid_samples") or 0
    coverage = doc.get("usage_valid_coverage")
    cov_text = f"{coverage * 100:.1f}%" if coverage is not None else "无"
    head = counts_text or f"{max(anomaly_n, invalid_n)} 个样本"
    return f"用量异常（{head}），有效样本 {valid}/{total}（覆盖率 {cov_text}）"


def _last_turn_cell(doc: dict[str, Any]) -> str:
    turns = doc.get("turns") or []
    if not turns:
        return NA
    row = turns[-1]
    if not row.get("n"):
        return NA
    statuses = row.get("statuses") or []
    if statuses and all(s != "200" for s in statuses):
        first = statuses[0]
        return "失败(超时/错误)" if first == "None" else f"失败({first})"
    if not row.get("valid_n") and row.get("stream_incomplete_n"):
        return "流未完整"
    if not row.get("valid_n") and row.get("invalid_n"):
        return "用量异常"
    value = doc.get("last_turn_hit_pct")
    return NR if value is None else f"{value:.1f}%"


def _recompute_stress(doc: dict[str, Any], manifest: dict[str, Any]) -> dict[int, dict[str, Any]]:
    opts = manifest.get("stress_options") or {}
    ttft_slo = float(opts.get("ttft_slo_ms", 10000.0))
    e2e_slo = float(opts.get("e2e_slo_ms", 60000.0))
    out: dict[int, dict[str, Any]] = {}
    for lvl in doc.get("levels") or []:
        conc = int(lvl.get("concurrency", 0))
        out[conc] = summarize_stress_level(
            conc=conc,
            planned=int(lvl.get("planned_requests") or lvl.get("total_requests") or 0),
            samples=lvl.get("samples") or [],
            ttft_slo_ms=ttft_slo,
            e2e_slo_ms=e2e_slo,
        )
    return out


def _recompute_cache(doc: dict[str, Any]) -> dict[str, Any]:
    return build_cache_doc(
        stage_meta={
            "stage": "cache18",
            "run_id": doc.get("run_id"),
            "slug": doc.get("slug"),
            "model": doc.get("model"),
            "protocol": doc.get("protocol"),
        },
        params=doc.get("params") or {"turns": 18},
        sessions=doc.get("sessions") or [],
        calibration=doc.get("calibration") or {},
        stopped_reason=doc.get("stopped_reason"),
    )


def _stress_checks(
    model: str, doc: dict[str, Any], recomputed: dict[int, dict[str, Any]], anomalies: list[str]
) -> None:
    for lvl in doc.get("levels") or []:
        conc = int(lvl.get("concurrency", 0))
        rc = recomputed.get(conc)
        if rc is None:
            continue
        if lvl.get("total_requests") != rc["total_requests"]:
            anomalies.append(
                f"{model} c={conc}: total_requests {lvl.get('total_requests')} != sample count {rc['total_requests']}"
            )
        for field in ("success_rate", "goodput_rate"):
            stored = lvl.get(field)
            fresh = rc.get(field)
            if stored is not None and fresh is not None and abs(stored - fresh) > 1e-6:
                anomalies.append(f"{model} c={conc}: {field} {stored} != recomputed {fresh}")
        for field in ("ttft_p50_ms", "ttft_p95_ms", "ttft_any_p50_ms", "e2e_p90_ms", "e2e_p95_ms"):
            stored = lvl.get(field)
            fresh = rc.get(field)
            if stored is not None and fresh is not None and abs(stored - fresh) > 0.05:
                anomalies.append(f"{model} c={conc}: {field} {stored} != recomputed {fresh}")
        for field in ("count_429", "count_5xx", "count_timeout", "count_network_error"):
            if lvl.get(field, 0) != rc.get(field, 0):
                anomalies.append(
                    f"{model} c={conc}: {field} {lvl.get(field)} != recomputed {rc.get(field)}"
                )
        if lvl.get("aborted"):
            anomalies.append(
                f"{model} c={conc}: level aborted, {lvl.get('total_requests')}/{lvl.get('planned_requests')} requests were sent"
            )


def _cache_checks(model: str, doc: dict[str, Any], anomalies: list[str]) -> None:
    rc = _recompute_cache(doc)
    stored = doc.get("overall_hit_pct")
    fresh = rc.get("overall_hit_pct")
    if stored is None and fresh is not None:
        anomalies.append(f"{model}: cache overall_hit_pct is null but samples can recompute {fresh}")
    elif stored is not None and fresh is None:
        anomalies.append(
            f"{model}: cache overall_hit_pct {stored} but recomputed none (no valid usage samples)"
        )
    elif stored is not None and fresh is not None and abs(stored - fresh) > 0.01:
        anomalies.append(f"{model}: cache overall_hit_pct {stored} != recomputed {fresh}")
    if doc.get("total_input_tokens") != rc.get("total_input_tokens"):
        anomalies.append(
            f"{model}: cache total_input_tokens {doc.get('total_input_tokens')} != recomputed {rc.get('total_input_tokens')}"
        )
    if doc.get("total_cached_tokens") != rc.get("total_cached_tokens"):
        anomalies.append(
            f"{model}: cache total_cached_tokens {doc.get('total_cached_tokens')} != recomputed {rc.get('total_cached_tokens')}"
        )
    for field in (
        "requests",
        "ok_requests",
        "usage_valid_samples",
        "usage_invalid_samples",
        "usage_anomaly_samples",
        "stream_incomplete_samples",
    ):
        if doc.get(field) != rc.get(field):
            anomalies.append(
                f"{model}: cache {field} {doc.get(field)} != recomputed {rc.get(field)}"
            )
    turns = {t["turn"]: t for t in doc.get("turns") or []}
    rturns = {t["turn"]: t for t in rc.get("turns") or []}
    for turn, row in turns.items():
        other = rturns.get(turn)
        if other is None:
            continue
        a, b = row.get("hit_pct"), other.get("hit_pct")
        if a is not None and b is not None and abs(a - b) > 0.01:
            anomalies.append(f"{model}: cache T{turn} hit_pct {a} != recomputed {b}")
        for field in ("valid_n", "invalid_n", "stream_incomplete_n"):
            if row.get(field) != other.get(field):
                anomalies.append(
                    f"{model}: cache T{turn} {field} {row.get(field)} != recomputed {other.get(field)}"
                )
    if doc.get("last_turn_hit_pct") is not None and rc.get("last_turn_hit_pct") is not None:
        if abs(doc["last_turn_hit_pct"] - rc["last_turn_hit_pct"]) > 0.01:
            anomalies.append(
                f"{model}: cache last_turn_hit_pct {doc['last_turn_hit_pct']} != recomputed {rc['last_turn_hit_pct']}"
            )
    if doc.get("usage_cache_field_returned") and not doc.get("usage_cache_returned"):
        anomalies.append(f"{model}: cache field present but no sample returned both prompt and cache tokens")


def _overall_table(
    models: list[dict[str, Any]],
    stress: dict[str, dict[str, Any]],
    cache: dict[str, dict[str, Any]],
    recomputed: dict[str, dict[int, dict[str, Any]]],
) -> list[str]:
    lines = ["## 一、总表", ""]
    lines.append(
        "| 模型 | 压测最高档 | 该档 Goodput | 全阶梯峰值 Goodput | 稳定并发 | 全阶梯 429/5xx/超时/网络 | 缓存整体命中率 | 末轮命中率 | max prompt | max context | 备注 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for m in models:
        slug = m["slug"]
        s = stress.get(slug)
        c = cache.get(slug)
        note: list[str] = []
        if s and s.get("levels"):
            top = s["levels"][-1]
            peak = max(
                (lvl for lvl in s["levels"] if lvl.get("goodput_rate") is not None),
                key=lambda lvl: lvl["goodput_rate"],
                default=None,
            )
            top_cell = f"c={top['concurrency']}"
            top_gp = _pct_str(top.get("goodput_rate"))
            peak_cell = f"{_pct_str(peak['goodput_rate'])} (c={peak['concurrency']})" if peak else NA
            errs = "{}/{}/{}/{}".format(
                sum(lvl.get("count_429", 0) for lvl in s["levels"]),
                sum(lvl.get("count_5xx", 0) for lvl in s["levels"]),
                sum(lvl.get("count_timeout", 0) for lvl in s["levels"]),
                sum(lvl.get("count_network_error", 0) for lvl in s["levels"]),
            )
            stable = s.get("stable_concurrency")
            stable_cell = str(stable) if stable is not None else "无"
            if s.get("stopped_reason"):
                note.append("压测止损：" + s["stopped_reason"])
        else:
            top_cell = top_gp = peak_cell = errs = stable_cell = NA
            if s and s.get("fatal_error"):
                note.append("压测运行失败")
            else:
                note.append("压测未测")
        if c is not None:
            cal = c.get("calibration") or {}
            max_context_cell = NA
            if cal.get("skipped_by_gate"):
                cache_hit = f"{NA}（首模型校准阻断）"
                last_hit = NA
                max_prompt_cell = NA
                note.append("缓存未测（首模型校准阻断）")
            elif _calibration_failed(cal):
                code = cal.get("error_code")
                code_sfx = f"/{code}" if code is not None else ""
                stream_sfx = "·流未完整" if cal.get("done_seen") is False else ""
                cache_hit = f"校准失败({cal.get('status')}{code_sfx}{stream_sfx})"
                last_hit = NA
                max_prompt_cell = NA
                note.append("缓存校准失败")
            else:
                total_expected = int((c.get("params") or {}).get("turns", 18)) * int(
                    (c.get("params") or {}).get("sessions", 2)
                )
                partial = (c.get("ok_requests") or 0) < total_expected
                overall = c.get("overall_hit_pct")
                if overall is not None:
                    cache_hit = _pct_direct(overall) + ("(部分)" if partial else "")
                elif (
                    c.get("usage_invalid_samples")
                    or c.get("usage_anomaly_samples")
                    or c.get("stream_incomplete_samples")
                ):
                    cache_hit = "无有效样本"
                else:
                    cache_hit = NR
                last_hit = _last_turn_cell(c)
                max_prompt_cell = (
                    NA if (c.get("ok_requests") or 0) == 0 else (c.get("max_prompt_tokens") or NR)
                )
                if c.get("stopped_reason"):
                    note.append("缓存止损：" + c["stopped_reason"])
                if c.get("truncated_for_context"):
                    note.append("缓存触发上下文截断")
                if c.get("stream_incomplete_samples"):
                    note.append(f"缓存缺流结束标记 {c['stream_incomplete_samples']} 个")
                anomaly_note = _cache_anomaly_note(c)
                if anomaly_note:
                    note.append("缓存" + anomaly_note)
                if (c.get("usage_cache_returned") or 0) == 0 and (c.get("usage_prompt_returned") or 0) > 0:
                    note.append("缓存字段未返回")
                elif (c.get("usage_cache_returned") or 0) < (c.get("usage_prompt_returned") or 0):
                    note.append("部分请求未返回缓存字段")
            max_context_cell = c.get("max_context_tokens") or NR
        else:
            cache_hit = last_hit = max_prompt_cell = max_context_cell = NA
            note.append("缓存未测")
        lines.append(
            f"| {slug} | {top_cell} | {top_gp} | {peak_cell} | {stable_cell} | {errs} | "
            f"{cache_hit} | {last_hit} | {max_prompt_cell} | {max_context_cell} | "
            f"{'；'.join(note) if note else '—'} |"
        )
    lines.append("")
    return lines


def _stress_table(
    models: list[dict[str, Any]],
    stress: dict[str, dict[str, Any]],
    recomputed: dict[str, dict[int, dict[str, Any]]],
) -> list[str]:
    lines = ["## 二、并发表（Goodput = 可见 TTFT≤SLO 且 E2E≤SLO，分母含失败请求）", ""]
    lines.append(
        "| 模型 | 并发 | 请求(实发/计划) | 成功(率) | Goodput | TTFT-vis P50 | TTFT-vis P95 | TTFT-any P50 | E2E P50 | E2E P90 | E2E P95 | TPS | 429 | 5xx | 超时 | 网络 | 备注 |"
    )
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for m in models:
        slug = m["slug"]
        doc = stress.get(slug)
        if not doc or not doc.get("levels"):
            lines.append(f"| {slug} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | 未测 |")
            continue
        ran = {int(lvl["concurrency"]): lvl for lvl in doc["levels"]}
        requested = doc.get("levels_requested") or sorted(ran)
        stop_reason = doc.get("stopped_reason")
        for conc in requested:
            lvl = ran.get(conc)
            if not lvl:
                note = "未测（止损后不再升档）" if stop_reason else "未测"
                lines.append(f"| {slug} | {conc} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {NA} | {note} |")
                continue
            rc = recomputed.get(slug, {}).get(conc, {})
            req_cell = f"{lvl.get('total_requests')}"
            if lvl.get("aborted"):
                req_cell = f"{lvl.get('total_requests')}/{lvl.get('planned_requests')}（中止）"
            note_bits = []
            fatal = next(
                (
                    s
                    for s in (lvl.get("samples") or [])
                    if s.get("error_code") is not None
                    and str(s["error_code"]) in {str(x) for x in (doc.get("stop_loss") or {}).get("fatal_error_codes", [])}
                ),
                None,
            )
            if fatal is not None:
                note_bits.append(f"致命码 {fatal.get('error_code')}")
            if lvl.get("count_empty_visible"):
                note_bits.append(f"仅 reasoning/空可见 {lvl['count_empty_visible']}")
            if lvl.get("count_stream_incomplete"):
                note_bits.append(f"缺流结束标记 {lvl['count_stream_incomplete']}")
            if conc == doc["levels"][-1]["concurrency"] and stop_reason:
                note_bits.append("止损：" + stop_reason)
            lines.append(
                "| {} | {} | {} | {}/{} ({}) | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    slug,
                    conc,
                    req_cell,
                    lvl.get("success_requests"),
                    lvl.get("total_requests"),
                    _pct_str(lvl.get("success_rate")),
                    _pct_str(lvl.get("goodput_rate")),
                    _ms_str(lvl.get("ttft_p50_ms")),
                    _ms_str(lvl.get("ttft_p95_ms")),
                    _ms_str(lvl.get("ttft_any_p50_ms")),
                    _ms_str(lvl.get("e2e_p50_ms")),
                    _ms_str(lvl.get("e2e_p90_ms")),
                    _ms_str(lvl.get("e2e_p95_ms")),
                    _num_str(lvl.get("tps")),
                    lvl.get("count_429", 0),
                    lvl.get("count_5xx", 0),
                    lvl.get("count_timeout", 0),
                    lvl.get("count_network_error", 0),
                    "；".join(note_bits) if note_bits else "—",
                )
            )
    lines.append("")
    return lines


def _cache_table(models: list[dict[str, Any]], cache: dict[str, dict[str, Any]]) -> list[str]:
    turns_n = 18
    sessions_n = 2
    for doc in cache.values():
        p = (doc or {}).get("params") or {}
        if p.get("turns"):
            turns_n = int(p["turns"])
            sessions_n = int(p.get("sessions", sessions_n))
            break
    lines = [
        f"## 三、缓存表（{sessions_n} 段独立会话 × {turns_n} 轮，命中率 = Σcached/Σprompt，仅统计有效样本）",
        "",
    ]
    header = (
        "| 模型 | 请求(成功) | usage 覆盖 | 缓存字段 | "
        + " | ".join(f"T{i}" for i in range(1, turns_n + 1))
        + " | 整体命中率 | 末轮命中率 | max prompt | max context | 备注 |"
    )
    lines.append(header)
    lines.append("|---|---|---|---|" + "---|" * turns_n + "---|---|---|---|---|")
    for m in models:
        slug = m["slug"]
        doc = cache.get(slug)
        if not doc or not doc.get("turns"):
            lines.append(
                f"| {slug} | {NA} | {NA} | {NA} | "
                + " | ".join([NA] * turns_n)
                + " | "
                + " | ".join([NA] * 5)
                + " |"
            )
            continue
        turns = {t["turn"]: t for t in doc.get("turns") or []}
        cal = doc.get("calibration") or {}
        note_bits = []
        if cal.get("skipped_by_gate"):
            note_bits.append("首模型校准阻断，未测")
        elif _calibration_failed(cal):
            code = cal.get("error_code")
            code_sfx = f"/{code}" if code is not None else ""
            stream_sfx = "·流未完整" if cal.get("done_seen") is False else ""
            note_bits.append(f"校准失败({cal.get('status')}{code_sfx}{stream_sfx})")
        if doc.get("stopped_reason"):
            note_bits.append("止损：" + doc["stopped_reason"])
        if doc.get("truncated_for_context"):
            note_bits.append(f"上下文截断 {doc.get('context_limit_events')} 次")
        if doc.get("stream_incomplete_samples"):
            note_bits.append(f"缺流结束标记 {doc['stream_incomplete_samples']} 个")
        anomaly_note = _cache_anomaly_note(doc)
        if anomaly_note:
            note_bits.append(anomaly_note)
        if (doc.get("usage_cache_returned") or 0) == 0 and (doc.get("usage_prompt_returned") or 0) > 0:
            note_bits.append("缓存字段未返回")
        elif (doc.get("usage_cache_returned") or 0) < (doc.get("usage_prompt_returned") or 0):
            note_bits.append("部分请求未返回缓存字段")

        def cell(turn: int) -> str:
            row = turns.get(turn)
            if not row or not row.get("n"):
                return NA
            statuses = row.get("statuses") or []
            if statuses and all(s != "200" for s in statuses):
                first = statuses[0]
                return "失败(超时/错误)" if first == "None" else f"失败({first})"
            if not row.get("valid_n") and row.get("stream_incomplete_n"):
                return "流未完整"
            if not row.get("valid_n") and row.get("invalid_n"):
                return "用量异常"
            value = row.get("hit_pct")
            return NR if value is None else f"{value:.1f}%"

        ok = doc.get("ok_requests") or 0
        total_expected = int((doc.get("params") or {}).get("turns", 18)) * int(
            (doc.get("params") or {}).get("sessions", 2)
        )
        overall_value = doc.get("overall_hit_pct")
        if overall_value is not None:
            overall = _pct_direct(overall_value)
            if ok and ok < total_expected:
                overall += "(部分)"
        elif doc.get("usage_invalid_samples") or doc.get("usage_anomaly_samples") or doc.get(
            "stream_incomplete_samples"
        ):
            overall = "无有效样本"
        else:
            overall = NR
        last = _last_turn_cell(doc)
        max_prompt = NA if ok == 0 else (doc.get("max_prompt_tokens") or NR)
        max_context = NA if ok == 0 else (doc.get("max_context_tokens") or NR)
        coverage = f"{doc.get('usage_cache_returned', 0)}/{doc.get('usage_prompt_returned', 0)}"
        field = doc.get("usage_cache_field") or (NA if ok == 0 else NR)
        lines.append(
            f"| {slug} | {doc.get('requests', 0)}({ok}) | {coverage} | {field} | "
            + " | ".join(cell(i) for i in range(1, turns_n + 1))
            + f" | {overall} | {last} | {max_prompt} | {max_context} | "
            + ("；".join(note_bits) if note_bits else "—")
            + " |"
        )
    lines.append("")
    return lines


def build_summary_markdown(
    run_dir: Path,
    manifest: dict[str, Any],
    stress_docs: dict[str, dict[str, Any]],
    cache_docs: dict[str, dict[str, Any]],
) -> str:
    models = manifest.get("models") or []
    anomalies: list[str] = []
    recomputed: dict[str, dict[int, dict[str, Any]]] = {}

    for m in models:
        slug = m["slug"]
        s = stress_docs.get(slug)
        if s and s.get("levels"):
            recomputed[slug] = _recompute_stress(s, manifest)
            _stress_checks(slug, s, recomputed[slug], anomalies)
            if s.get("stopped_reason"):
                anomalies.append(f"{slug}: 压测止损 — {s['stopped_reason']}")
            for lvl in s["levels"]:
                if lvl.get("count_stream_incomplete"):
                    anomalies.append(
                        f"{slug}: 压测 c={lvl.get('concurrency')} 有 {lvl['count_stream_incomplete']} "
                        "个样本缺流结束标记，已判失败"
                    )
        elif s and s.get("fatal_error"):
            anomalies.append(f"{slug}: 压测运行失败 — {s['fatal_error'][:200]}")
        c = cache_docs.get(slug)
        if c and c.get("requests"):
            _cache_checks(slug, c, anomalies)
            if c.get("stream_incomplete_samples"):
                anomalies.append(
                    f"{slug}: 缓存 {c['stream_incomplete_samples']} 个样本缺流结束标记，已判失败并排除出有效样本"
                )
            anomaly_note = _cache_anomaly_note(c)
            if anomaly_note:
                anomalies.append(
                    f"{slug}: 缓存 {anomaly_note}；异常样本已从命中率与 max_context_tokens 剔除"
                )
            missing_fields = c.get("usage_missing_field_samples") or 0
            if missing_fields and not (
                c.get("usage_anomaly_samples") or c.get("usage_invalid_samples")
            ):
                counts_text = _anomaly_counts_text(c.get("usage_anomaly_counts"))
                detail = f"（{counts_text}）" if counts_text else ""
                anomalies.append(
                    f"{slug}: 缓存 {missing_fields} 个样本缺用量字段{detail}，"
                    "字段缺失记「未返回」，不按 0% 计入命中率"
                )
        if c and c.get("stopped_reason"):
            anomalies.append(f"{slug}: 缓存止损 — {c['stopped_reason']}")
        if c and (c.get("calibration") or {}).get("skipped_by_gate"):
            anomalies.append(f"{slug}: 缓存未测（首模型校准阻断）")

    opts = manifest.get("stress_options") or {}
    copts = manifest.get("cache_options") or {}
    lines: list[str] = []
    lines.append("# v2 容量与长对话缓存汇总（stress_v2 + cache18）")
    lines.append("")
    lines.append(f"运行编号：{manifest.get('run_id')}　生成时间：{manifest.get('finished_at') or ''}")
    lines.append("")
    lines.append("口径与可核验性：")
    lines.append("")
    lines.append(
        f"- 压测：并发阶梯 {'/'.join(str(x) for x in opts.get('levels', []))}，"
        f"每档请求数 max(2×并发, 4)，max_tokens={opts.get('max_tokens')}，"
        f"单请求总超时 {opts.get('timeout_s')}s，不重试，档间冷却 {opts.get('cooldown_s')}s。"
    )
    lines.append(
        f"- Goodput = 该档全部已发请求中「可见首字 TTFT ≤ {opts.get('ttft_slo_ms')}ms 且 E2E ≤ {opts.get('e2e_slo_ms')}ms」的占比，分母含失败请求；"
        "仅 reasoning/无可见内容的 200 响应计入成功率但不计入 Goodput。"
    )
    lines.append(
        f"- 止损：单档成功率 < {float(opts.get('success_rate_floor', 0.5)):.0%}，或 429+5xx ≥ max({opts.get('error_budget_min')}, 该档请求数×{float(opts.get('error_budget_ratio', 0.1)):.0%})，"
        f"或可见 TTFT P50 > {opts.get('slow_ttft_p50_ms')}ms（c≥4）；配置的致命错误码立即停止。未跑档标「未测」。"
    )
    lines.append(
        f"- 稳定并发：从 c=4 起连续满足成功率 ≥95% 且 Goodput ≥80% 的最大档；c=1 只有 4 个请求，仅作参考。"
    )
    lines.append(
        f"- 缓存：每模型 {copts.get('sessions')} 段独立会话 × {copts.get('turns')} 轮，streaming，首轮约 {copts.get('first_prompt_tokens')} tokens、逐轮约 +{copts.get('turn_growth_tokens')}，末轮 ≤ {copts.get('prompt_cap_tokens')}；"
        f"max_tokens={copts.get('max_tokens')}，temperature={copts.get('temperature')}，轮间等待 {copts.get('turn_wait_s')}s。"
    )
    lines.append(
        "- 命中率 = Σcached_tokens / Σprompt_tokens，只统计同时返回 prompt_tokens 与缓存字段、且 prompt_tokens > 0、0 ≤ cached_tokens ≤ prompt_tokens、completion_tokens ≥ 0 的有效样本；字段缺失记「未返回」，不按 0% 计；用量异常样本保留原始值但从命中率剔除，且不进入 max_context_tokens。"
    )
    lines.append(
        "- 流完整性：2xx 但缺结束标记（[DONE]/message_stop/response.completed）的请求判失败，不计入成功率、Goodput、成功延迟与有效缓存样本；仅 reasoning 且正常结束的流计传输成功、不计 Goodput。"
    )
    lines.append(
        "- 渲染与校验：三张表直接渲染存档 JSON 的聚合字段；「异常清单与校验」用逐请求/逐轮样本重算成功率、Goodput、分位数、计数、命中率与覆盖率，差异逐条列出。"
    )
    lines.append(
        "- 每档、每轮的逐请求样本（状态码、错误类型、TTFT、E2E、tokens）保存在 `stress_v2/<slug>.json` 与 `cache18/<slug>.json`。"
    )
    lines.append("")
    lines.extend(_overall_table(models, stress_docs, cache_docs, recomputed))
    lines.extend(_stress_table(models, stress_docs, recomputed))
    lines.extend(_cache_table(models, cache_docs))
    lines.append("## 四、异常清单与校验")
    lines.append("")
    if anomalies:
        for item in anomalies:
            lines.append(f"- {item}")
    else:
        lines.append("- 无异常，聚合值与样本重算一致。")
    lines.append("")
    lines.append("## 五、产物路径")
    lines.append("")
    lines.append(f"- 压测逐档 JSON（含逐请求样本）：`{run_dir / 'stress_v2'}`")
    lines.append(f"- 18 轮缓存 JSON（含逐轮样本）：`{run_dir / 'cache18'}`")
    lines.append(f"- 运行清单：`{run_dir / 'manifest.json'}`")
    lines.append("")
    return "\n".join(lines)
