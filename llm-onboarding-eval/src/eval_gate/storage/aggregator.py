from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from eval_gate.config import GatePolicyConfig, ProviderConfig, load_capability_matrix
from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.evaluators.stability_grader import evaluate_stability
from eval_gate.orchestrator import RunExecutionResult
from eval_gate.protocols.base import ErrorType, ProtocolName, TelemetryEvent

BJT = timezone(timedelta(hours=8))

STATUS_PASS = "通过"
STATUS_FAIL = "未通过"
STATUS_INCONCLUSIVE = "无法判定"
STATUS_DISPLAY = "仅展示"

BADGE_PASS = "达标"
BADGE_PASS_MUST = "达标（必过项）"
BADGE_FAIL = "未达标"
BADGE_FAIL_MUST = "未达标（必过项）"
BADGE_INCONCLUSIVE = "无法判定"
BADGE_DISPLAY = "仅展示"

PROTOCOL_ENDPOINT_NAMES = {
    ProtocolName.OPENAI_CHAT: "openai-compatible",
    ProtocolName.ANTHROPIC_MESSAGES: "anthropic-messages",
    ProtocolName.OPENAI_RESPONSES: "openai-responses",
}

PROTOCOL_DISPLAY_NAMES = {
    ProtocolName.OPENAI_CHAT: "OpenAI 兼容",
    ProtocolName.ANTHROPIC_MESSAGES: "Anthropic Messages",
    ProtocolName.OPENAI_RESPONSES: "OpenAI Responses",
}


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    idx = (len(s) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    frac = idx - lo
    return s[lo] * (1 - frac) + s[hi] * frac


def _fmt_pct(ratio: float | None, decimals: int = 2) -> str:
    if ratio is None:
        return "-"
    val = round(ratio * 100.0, decimals)
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.{decimals}f}".rstrip("0").rstrip(".")


def _fmt_num(val: float | None, decimals: int = 2) -> str:
    if val is None:
        return "-"
    if abs(val - round(val)) < 1e-9:
        return str(int(round(val)))
    return f"{val:.{decimals}f}".rstrip("0").rstrip(".")


def _build_capability_matrix(
    provider: ProviderConfig,
    events: list[TelemetryEvent],
    evaluations: list[CaseEvaluation],
    matrix_cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    enabled = provider.enabled_protocols()
    probe_events: dict[ProtocolName, list[TelemetryEvent]] = {p: [] for p in enabled}
    for ev in events:
        if ev.suite == "protocol_probes" and ev.protocol in probe_events:
            probe_events[ev.protocol].append(ev)

    eng_evals_by_proto: dict[ProtocolName, dict[str, list[CaseEvaluation]]] = {
        p: {} for p in enabled
    }
    for ce in evaluations:
        if ce.suite == "engineering_acceptance" and ce.protocol in eng_evals_by_proto:
            eng_evals_by_proto[ce.protocol].setdefault(ce.sub_key, []).append(ce)

    sections_out: list[dict[str, Any]] = []
    for sec in matrix_cfg.get("sections", []):
        sec_key = sec["key"]
        rows_out: list[dict[str, Any]] = []
        for row in sec.get("rows", []):
            rkey = row["key"]
            support_map = row.get("support", {})
            cells: dict[str, str] = {}
            for proto in enabled:
                declared = support_map.get(proto.value, "not_applicable")
                if declared == "not_applicable":
                    cells[proto.value] = "不适用"
                    continue
                if declared == "unsupported":
                    cells[proto.value] = "协议不支持"
                    continue

                # Evaluate observed results
                if sec_key in ("response_fields", "protocol_specific_fields", "call_modes"):
                    pevs = probe_events[proto]
                    if rkey == "non_streaming":
                        relevant = [e for e in pevs if not e.is_stream and not e.expect_error_response]
                    elif rkey in ("streaming", "stream_clean_end"):
                        relevant = [e for e in pevs if e.is_stream]
                    elif rkey == "error_contract":
                        relevant = [e for e in pevs if e.expect_error_response]
                    else:
                        relevant = [e for e in pevs if not e.expect_error_response]

                    if not relevant:
                        cells[proto.value] = "未测"
                        continue
                    # For usage_total_consistent on anthropic if server omitted total_tokens -> 不适用
                    if rkey == "usage_total_consistent" and proto == ProtocolName.ANTHROPIC_MESSAGES:
                        cells[proto.value] = "不适用"
                        continue
                    ok_cnt = sum(1 for e in relevant if e.protocol_checks.get(rkey, False))
                    tot_cnt = len(relevant)
                    if tot_cnt == 1:
                        cells[proto.value] = "通过" if ok_cnt == 1 else "未通过"
                    else:
                        cells[proto.value] = (
                            f"通过 {ok_cnt}/{tot_cnt}"
                            if ok_cnt == tot_cnt
                            else f"未通过 {ok_cnt}/{tot_cnt}"
                        )
                else:
                    # engineering_capabilities
                    relevant_ce = eng_evals_by_proto[proto].get(rkey, [])
                    if not relevant_ce:
                        cells[proto.value] = "未测"
                        continue
                    ok_cnt = sum(1 for c in relevant_ce if c.passed)
                    tot_cnt = len(relevant_ce)
                    if rkey == "param_boundary":
                        cells[proto.value] = (
                            f"通过 {ok_cnt}/{tot_cnt}"
                            if ok_cnt == tot_cnt
                            else f"未通过 {ok_cnt}/{tot_cnt}"
                        )
                    else:
                        cells[proto.value] = "通过" if ok_cnt == tot_cnt else "未通过"

            rows_out.append({"key": rkey, "label": row["label"], "cells": cells})
        sections_out.append({"key": sec_key, "title": sec["title"], "rows": rows_out})
    return sections_out


def _evaluate_protocol_gate(
    proto_records: list[dict[str, Any]],
    primary_proto_value: str,
    gates: dict[str, Any],
) -> tuple[bool, bool, bool, int, float, int, int, int, bool]:
    """Evaluate per-protocol and overall protocol compatibility gate from protocol records."""
    p_gate = gates.get("protocol_compatibility", {})
    min_rate = float(p_gate.get("compliance_rate", {}).get("min", 0.25))
    min_valid = int(p_gate.get("valid_samples", {}).get("min", 4))
    require_all = bool(p_gate.get("require_all_selected_protocols", False))

    proto_passes: list[bool] = []
    primary_rate = 0.0
    primary_valid = 0
    primary_total = 0
    primary_pass = False

    for rec in proto_records:
        passed = rec["rate"] >= min_rate and rec["valid"] >= min_valid
        rec["passed"] = passed
        proto_passes.append(passed)
        if rec["protocol"] == primary_proto_value:
            primary_rate = rec["rate"]
            primary_valid = rec["valid"]
            primary_total = rec["total"]
            primary_pass = passed

    all_passed = bool(proto_passes) and all(proto_passes)
    any_passed = any(proto_passes)
    passed_count = sum(1 for ok in proto_passes if ok)
    dim_pass = (primary_pass and all_passed) if require_all else any_passed
    return (
        dim_pass,
        all_passed,
        any_passed,
        passed_count,
        primary_rate,
        primary_valid,
        primary_total,
        min_valid,
        require_all,
    )


def _format_protocol_dim(
    dim_pass: bool,
    require_all: bool,
    passed_count: int,
    total_protocols: int,
    primary_rate: float,
    primary_valid: int,
    primary_total: int,
    min_valid: int,
) -> dict[str, Any]:
    status_str = STATUS_PASS if dim_pass else STATUS_FAIL
    if require_all:
        headline = (
            f"协议合规率 {_fmt_pct(primary_rate)}%，有效样本 {primary_valid}/{primary_total}，结论{status_str}"
        )
    else:
        headline = (
            f"主协议合规率 {_fmt_pct(primary_rate)}%，达标协议 {passed_count}/{total_protocols} 个"
            f"（任一协议达标即通过），结论{status_str}"
        )
    return {
        "key": "protocol_compatibility",
        "title": "协议兼容性",
        "status": status_str,
        "overview_key_value": f"协议合规率 {_fmt_pct(primary_rate)}%",
        "headline": headline,
        "rows": [
            {
                "metric": "协议合规率",
                "value": _fmt_pct(primary_rate),
                "unit": "%",
                "samples": primary_total,
                "status": BADGE_PASS_MUST if dim_pass else BADGE_FAIL_MUST,
            },
            {
                "metric": "有效样本数",
                "value": str(primary_valid),
                "unit": "题",
                "samples": primary_total,
                "status": BADGE_PASS_MUST if primary_valid >= min_valid else BADGE_FAIL_MUST,
            },
        ],
    }


def _compute_overall_conclusion(dimensions: list[dict[str, Any]]) -> str:
    gated_statuses = [d["status"] for d in dimensions if d["status"] != STATUS_DISPLAY]
    if STATUS_FAIL in gated_statuses:
        return STATUS_FAIL
    if STATUS_INCONCLUSIVE in gated_statuses:
        return STATUS_INCONCLUSIVE
    return STATUS_PASS


def reapply_protocol_gate(summary: dict[str, Any], policy: GatePolicyConfig) -> dict[str, Any]:
    """Re-evaluate protocol compatibility and overall conclusion on an existing summary.json."""
    updated = dict(summary)
    proto_support = [dict(ps) for ps in summary.get("protocol_support", [])]
    records: list[dict[str, Any]] = []
    for ps in proto_support:
        pct_str = str(ps.get("compliance_rate_pct", "0%")).rstrip("%").strip()
        try:
            rate = float(pct_str) / 100.0
        except ValueError:
            rate = 0.0
        records.append(
            {
                "protocol": ps["protocol"],
                "rate": rate,
                "valid": int(ps.get("valid_cases", 0)),
                "total": int(ps.get("total_cases", 0)),
            }
        )

    (
        proto_dim_pass,
        all_passed,
        any_passed,
        passed_cnt,
        primary_rate,
        primary_valid,
        primary_total,
        min_valid,
        require_all,
    ) = _evaluate_protocol_gate(records, str(summary.get("primary_protocol", "")), policy.gates)

    for ps, rec in zip(proto_support, records):
        ps["conclusion"] = STATUS_PASS if rec["passed"] else STATUS_FAIL

    new_proto_dim = _format_protocol_dim(
        dim_pass=proto_dim_pass,
        require_all=require_all,
        passed_count=passed_cnt,
        total_protocols=len(proto_support),
        primary_rate=primary_rate,
        primary_valid=primary_valid,
        primary_total=primary_total,
        min_valid=min_valid,
    )

    dimensions = [
        new_proto_dim if d.get("key") == "protocol_compatibility" else dict(d)
        for d in summary.get("dimensions", [])
    ]
    capability_suites = []
    for cs in summary.get("capability_suites", []):
        cs_copy = dict(cs)
        if cs_copy.get("suite_key") == "protocol_probes":
            cs_copy["conclusion"] = STATUS_PASS if proto_dim_pass else STATUS_FAIL
        capability_suites.append(cs_copy)

    metrics_raw = dict(summary.get("metrics_raw") or {})
    metrics_raw["all_protocols_passed"] = all_passed
    metrics_raw["any_protocol_passed"] = any_passed

    updated["require_all_selected_protocols"] = require_all
    updated["dimensions"] = dimensions
    updated["capability_suites"] = capability_suites
    updated["protocol_support"] = proto_support
    updated["metrics_raw"] = metrics_raw
    updated["conclusion"] = _compute_overall_conclusion(dimensions)
    return updated


def aggregate_run_summary(
    exec_res: RunExecutionResult,
    provider: ProviderConfig,
    policy: GatePolicyConfig,
    dataset_version: str = "v1",
    completed_at_dt: datetime | None = None,
) -> dict[str, Any]:
    """Aggregate immutable telemetry into a strictly sanitized summary.json."""
    dt = (completed_at_dt or datetime.now(BJT)).astimezone(BJT)
    completed_at_str = f"{dt.strftime('%Y-%m-%d %H:%M')}（北京时间）"
    generated_at_short = dt.strftime("%Y-%m-%d %H:%M")

    enabled_protocols = provider.enabled_protocols()
    primary_proto = provider.primary_protocol
    primary_events = [
        ev
        for ev in exec_res.telemetry_events
        if ev.protocol == primary_proto and ev.role != "stress" and not ev.expect_error_response
    ]
    gates = policy.gates

    # 1. Protocol Compatibility (Primary + Secondary)
    proto_records: list[dict[str, Any]] = []
    proto_support_rows: list[dict[str, Any]] = []

    for proto in enabled_protocols:
        p_evals = [
            ce
            for ce in exec_res.evaluations
            if ce.suite == "protocol_probes" and ce.protocol == proto
        ]
        tot = len(p_evals)
        valid = sum(1 for c in p_evals if c.valid)
        passed_cnt = sum(1 for c in p_evals if c.passed)
        rate = (passed_cnt / tot) if tot > 0 else 0.0
        notes = sorted({c.meta.get("note", "") for c in p_evals if c.meta.get("note")})
        ro_cnt = sum(1 for c in p_evals if c.meta.get("reasoning_only"))
        note_str = f"{ro_cnt} 题仅返回思考、无可见答案" if ro_cnt else ("; ".join(notes) if notes else "-")

        proto_records.append(
            {
                "protocol": proto.value,
                "rate": rate,
                "valid": valid,
                "total": tot,
                "note": note_str,
                "display_name": PROTOCOL_DISPLAY_NAMES[proto],
                "role": "主协议" if proto == primary_proto else "次协议",
            }
        )

    (
        proto_dim_pass,
        all_protocols_passed,
        any_protocol_passed,
        passed_proto_cnt,
        primary_probe_rate,
        primary_probe_valid,
        primary_probe_total,
        min_valid_probes,
        require_all_protocols,
    ) = _evaluate_protocol_gate(proto_records, primary_proto.value, gates)

    for rec in proto_records:
        proto_support_rows.append(
            {
                "protocol": rec["protocol"],
                "name": rec["display_name"],
                "role": rec["role"],
                "compliance_rate_pct": f"{_fmt_pct(rec['rate'])}%",
                "total_cases": rec["total"],
                "valid_cases": rec["valid"],
                "conclusion": STATUS_PASS if rec["passed"] else STATUS_FAIL,
                "note": rec["note"],
            }
        )

    proto_dim = _format_protocol_dim(
        dim_pass=proto_dim_pass,
        require_all=require_all_protocols,
        passed_count=passed_proto_cnt,
        total_protocols=len(enabled_protocols),
        primary_rate=primary_probe_rate,
        primary_valid=primary_probe_valid,
        primary_total=primary_probe_total,
        min_valid=min_valid_probes,
    )

    # 2. Reliability (All primary non-stress requests, excluding negative expected_error probes?
    # Note: In the reference PDF, n=258 includes all primary requests; http_error counts non-2xx)
    # Specifically: requests where http_status is 2xx & parsed (error_type in NONE, EMPTY_VISIBLE) count as request success;
    # expected 4xx boundary probes that returned 4xx: count as http_error or exclude?
    # Wait: look at reference PDF page 2: 258 total, error_count empty=16, http_error=19, success_rate=92.64% -> (258-19)/258 = 92.6356% = 92.64%!
    # So HTTP >= 400 (or network/parse) are counted in error_rate, and empty_visible is excluded from effective_reply_rate: (258-19-16)/258 = 86.434%!
    n_rel = len(primary_events)
    http_err_cnt = sum(
        1
        for e in primary_events
        if e.error_type in (ErrorType.HTTP_ERROR, ErrorType.PARSE_ERROR, ErrorType.NETWORK_ERROR)
    )
    timeout_cnt = sum(1 for e in primary_events if e.error_type == ErrorType.TIMEOUT)
    empty_cnt = sum(1 for e in primary_events if e.error_type == ErrorType.EMPTY_VISIBLE)
    success_cnt = n_rel - http_err_cnt - timeout_cnt
    effective_cnt = max(0, success_cnt - empty_cnt)

    req_success_rate = (success_cnt / n_rel) if n_rel else 0.0
    err_rate = ((http_err_cnt + timeout_cnt) / n_rel) if n_rel else 0.0
    timeout_rate = (timeout_cnt / n_rel) if n_rel else 0.0
    eff_reply_rate = (effective_cnt / n_rel) if n_rel else 0.0

    rel_min = float(gates.get("reliability", {}).get("request_success_rate", {}).get("min", 0.90))
    rel_pass = req_success_rate >= rel_min if n_rel > 0 else False
    rel_dim = {
        "key": "reliability",
        "title": "可靠性",
        "status": STATUS_PASS if rel_pass else STATUS_FAIL,
        "overview_key_value": f"请求成功率 {_fmt_pct(req_success_rate)}%",
        "headline": f"请求成功率 {_fmt_pct(req_success_rate)}%，错误率 {_fmt_pct(err_rate)}%，超时率 {_fmt_pct(timeout_rate)}%",
        "rows": [
            {
                "metric": "请求成功率",
                "value": _fmt_pct(req_success_rate),
                "unit": "%",
                "samples": n_rel,
                "status": BADGE_PASS if rel_pass else BADGE_FAIL,
            },
            {"metric": "错误率", "value": _fmt_pct(err_rate), "unit": "%", "samples": n_rel, "status": BADGE_DISPLAY},
            {"metric": "超时率", "value": _fmt_pct(timeout_rate), "unit": "%", "samples": n_rel, "status": BADGE_DISPLAY},
            {"metric": "有效回复率", "value": _fmt_pct(eff_reply_rate), "unit": "%", "samples": n_rel, "status": BADGE_DISPLAY},
            {"metric": "错误次数·空回复", "value": str(empty_cnt), "unit": "次", "samples": n_rel, "status": BADGE_DISPLAY},
            {"metric": "错误次数·HTTP 错误", "value": str(http_err_cnt), "unit": "次", "samples": n_rel, "status": BADGE_DISPLAY},
        ],
    }

    # 3. Stability
    repeat_k = max(1, provider.execution.stability_repeat_k)
    stab_res = evaluate_stability(exec_res.stability_evaluations, repeat_k)
    stab_gate = gates.get("stability", {}).get("consistency_rate", {})
    stab_min = float(stab_gate.get("min", 0.85))
    stab_min_cases = int(stab_gate.get("min_valid_cases", 20))
    stab_dim: dict[str, Any] | None = None
    if stab_res.consistency_rate is not None and stab_res.total_cases > 0:
        if stab_res.valid_cases < stab_min_cases:
            stab_status = STATUS_INCONCLUSIVE
            stab_badge = BADGE_INCONCLUSIVE
        elif stab_res.consistency_rate >= stab_min:
            stab_status = STATUS_PASS
            stab_badge = BADGE_PASS
        else:
            stab_status = STATUS_FAIL
            stab_badge = BADGE_FAIL
        stab_dim = {
            "key": "stability",
            "title": "稳定率",
            "status": stab_status,
            "overview_key_value": f"稳定率 {_fmt_pct(stab_res.consistency_rate)}%",
            "headline": f"同题重问 {repeat_k} 次，{stab_res.valid_cases} 题参与统计，回答一致率 {_fmt_pct(stab_res.consistency_rate)}%",
            "rows": [
                {
                    "metric": "稳定率",
                    "value": _fmt_pct(stab_res.consistency_rate),
                    "unit": "%",
                    "samples": stab_res.valid_cases,
                    "status": stab_badge,
                }
            ],
        }

    # 4. Performance (Successful 2xx requests with responses)
    perf_events = [
        e for e in primary_events if e.http_status is not None and 200 <= e.http_status < 300
    ]
    e2es = [e.e2e_ms for e in perf_events]
    ttfbs = [e.ttfb_ms for e in perf_events if e.ttfb_ms is not None]
    ttfts = [
        e.ttft_visible_ms
        for e in perf_events
        if e.is_stream and e.ttft_visible_ms is not None
    ]
    if not ttfts:
        # Fallback if streaming TTFT only came from probe; show what was measured
        ttfts = [e.ttft_visible_ms for e in perf_events if e.ttft_visible_ms is not None]

    e2e_p50 = _percentile(e2es, 0.50)
    e2e_p90 = _percentile(e2es, 0.90)
    e2e_p95 = _percentile(e2es, 0.95)
    e2e_mean = (sum(e2es) / len(e2es)) if e2es else None
    ttfb_p50 = _percentile(ttfbs, 0.50)
    ttft_p50 = _percentile(ttfts, 0.50)
    ttft_p95 = _percentile(ttfts, 0.95)

    total_out_toks = sum(e.usage.output_tokens or 0 for e in perf_events)
    total_e2e_s = sum(e.e2e_ms for e in perf_events) / 1000.0
    tps = (total_out_toks / total_e2e_s) if total_e2e_s > 0 else None

    p90_max = float(gates.get("performance", {}).get("e2e_p90_ms", {}).get("max", 150000))
    perf_pass = (e2e_p90 is not None) and (e2e_p90 <= p90_max)
    def _fmt_sec(ms_val: float | None) -> str:
        if ms_val is None:
            return "-"
        sec = ms_val / 1000.0
        return _fmt_num(sec, 2 if sec < 1.0 else 1)

    perf_dim = {
        "key": "performance",
        "title": "性能",
        "status": STATUS_PASS if perf_pass else STATUS_FAIL,
        "overview_key_value": f"端到端时延 P50 {_fmt_num(e2e_p50, 0)} ms",
        "headline": (
            f"端到端 P90 {_fmt_sec(e2e_p90)} s（上限 {int(p90_max/1000)} s），"
            f"端到端 P50 {_fmt_sec(e2e_p50)} s，"
            f"TTFT P95 {_fmt_sec(ttft_p95)} s，输出 {_fmt_num(tps, 1)} tokens/s"
        ),
        "rows": [
            {"metric": "端到端时延 P95", "value": _fmt_num(e2e_p95, 0), "unit": "ms", "samples": len(e2es), "status": BADGE_DISPLAY},
            {"metric": "首 token 延迟 P95", "value": _fmt_num(ttft_p95, 0), "unit": "ms", "samples": len(ttfts), "status": BADGE_DISPLAY},
            {"metric": "端到端时延 P50", "value": _fmt_num(e2e_p50, 0), "unit": "ms", "samples": len(e2es), "status": BADGE_DISPLAY},
            {
                "metric": "端到端时延 P90",
                "value": _fmt_num(e2e_p90, 0),
                "unit": "ms",
                "samples": len(e2es),
                "status": BADGE_PASS if perf_pass else BADGE_FAIL,
            },
            {"metric": "端到端时延均值", "value": _fmt_num(e2e_mean, 0), "unit": "ms", "samples": len(e2es), "status": BADGE_DISPLAY},
            {"metric": "首字节延迟 P50", "value": _fmt_num(ttfb_p50, 0), "unit": "ms", "samples": len(ttfbs), "status": BADGE_DISPLAY},
            {"metric": "首 token 延迟 P50", "value": _fmt_num(ttft_p50, 0), "unit": "ms", "samples": len(ttfts), "status": BADGE_DISPLAY},
            {"metric": "输出速率", "value": _fmt_num(tps, 1), "unit": "tokens/s", "samples": len(perf_events), "status": BADGE_DISPLAY},
        ],
    }

    # 5. Accuracy + Capability Suites
    acc_gates = gates.get("accuracy", {})
    suite_defs = [
        ("model_authenticity", "模型验真一致性", "基线一致率", True),
        ("engineering_acceptance", "工程验收", "工程验收正确率", False),
        ("objective_comprehensive", "客观题综合（数学 / 推理 / 表格转换 / 约束校验）", "客观题精确匹配正确率", False),
        ("protocol_probes", "协议合规探针", None, False),
        ("structured_output", "结构化输出与指令遵循", "结构化输出成功率", False),
    ]

    capability_rows: list[dict[str, Any]] = []
    acc_metric_rows: list[dict[str, Any]] = []
    gated_suite_statuses: list[str] = []
    eng_acc_rate = 0.0
    auth_rate = None

    for skey, s_label, metric_label, is_ref in suite_defs:
        s_evals = [
            ce
            for ce in exec_res.evaluations
            if ce.suite == skey and ce.protocol == primary_proto
        ]
        tot = len(s_evals)
        valid = sum(1 for c in s_evals if c.valid)
        passed = sum(1 for c in s_evals if c.passed)
        rate = (passed / valid) if valid > 0 else None

        gate_cfg = acc_gates.get(skey, {})
        min_valid = int(gate_cfg.get("min_valid_cases", 1))
        mode = gate_cfg.get("mode", "gated")

        if skey == "protocol_probes":
            suite_status = STATUS_PASS if proto_dim_pass else STATUS_FAIL
            suite_rate = primary_probe_rate
        elif valid < min_valid or rate is None:
            suite_status = STATUS_INCONCLUSIVE
            suite_rate = rate
        elif mode == "display_only":
            suite_status = STATUS_PASS if rate >= float(gate_cfg.get("warn_below", 0.85)) else STATUS_INCONCLUSIVE
            suite_rate = rate
        else:
            min_thr = float(gate_cfg.get("min", 0.90))
            suite_status = STATUS_PASS if rate >= min_thr else STATUS_FAIL
            suite_rate = rate

        capability_rows.append(
            {
                "suite_key": skey,
                "name": s_label,
                "total_cases": tot,
                "valid_cases": valid,
                "accuracy_pct": f"{_fmt_pct(suite_rate, 1)}%" if suite_rate is not None else "-",
                "conclusion": suite_status,
            }
        )

        if metric_label is not None and valid > 0:
            if skey == "engineering_acceptance":
                eng_acc_rate = suite_rate or 0.0
            if skey == "model_authenticity":
                auth_rate = suite_rate

            if mode == "display_only":
                row_badge = BADGE_DISPLAY
            elif suite_status == STATUS_PASS:
                row_badge = BADGE_PASS
                gated_suite_statuses.append(STATUS_PASS)
            elif suite_status == STATUS_INCONCLUSIVE:
                row_badge = BADGE_INCONCLUSIVE
                gated_suite_statuses.append(STATUS_INCONCLUSIVE)
            else:
                row_badge = BADGE_FAIL
                gated_suite_statuses.append(STATUS_FAIL)

            acc_metric_rows.append(
                {
                    "metric": metric_label,
                    "value": _fmt_pct(suite_rate, 1),
                    "unit": "%",
                    "samples": valid,
                    "status": row_badge,
                }
            )

    if not acc_metric_rows:
        acc_dim = None
    else:
        if STATUS_FAIL in gated_suite_statuses:
            acc_status = STATUS_FAIL
        elif STATUS_INCONCLUSIVE in gated_suite_statuses:
            acc_status = STATUS_INCONCLUSIVE
        else:
            acc_status = STATUS_PASS

        acc_dim = {
            "key": "accuracy",
            "title": "准确性",
            "status": acc_status,
            "overview_key_value": f"工程验收正确率 {_fmt_pct(eng_acc_rate, 1)}%",
            "headline": f"必过项 工程验收正确率 {_fmt_pct(eng_acc_rate, 1)}%；基线一致率等参考项见明细",
            "rows": acc_metric_rows,
        }

    # 6. Economics (Display Only)
    def _prompt_tokens(ev: TelemetryEvent) -> int:
        # Anthropic's input_tokens excludes cache reads/writes; add them back so the
        # prompt total and cache hit rate use the same denominator as other protocols.
        if ev.protocol == ProtocolName.ANTHROPIC_MESSAGES:
            return (
                (ev.usage.input_tokens or 0)
                + (ev.usage.cached_tokens or 0)
                + (ev.usage.cache_creation_tokens or 0)
            )
        return ev.usage.input_tokens or 0

    in_tok = sum(_prompt_tokens(e) for e in perf_events)
    out_tok = sum(e.usage.output_tokens or 0 for e in perf_events)
    tot_tok = in_tok + out_tok
    cached_tok = sum(e.usage.cached_tokens or 0 for e in perf_events)
    non_cached_in = max(0, in_tok - cached_tok)
    p_cfg = provider.pricing
    total_cost = (
        (non_cached_in / 1_000_000.0) * p_cfg.input_per_million
        + (cached_tok / 1_000_000.0) * p_cfg.cached_input_per_million
        + (out_tok / 1_000_000.0) * p_cfg.output_per_million
    )
    avg_unit_cost = (total_cost / (tot_tok / 1_000_000.0)) if tot_tok > 0 else 0.0

    cache_events = [e for e in perf_events if e.usage.cached_tokens is not None]
    cache_in_sum = sum(_prompt_tokens(e) for e in cache_events)
    cache_hit_sum = sum(e.usage.cached_tokens or 0 for e in cache_events)
    cache_hit_rate = (cache_hit_sum / cache_in_sum) if cache_in_sum > 0 else 0.0

    usage_anomaly_cnt = sum(1 for e in perf_events if e.usage_anomaly)
    usage_anomaly_rate = (usage_anomaly_cnt / len(perf_events)) if perf_events else 0.0

    econ_dim = {
        "key": "economics",
        "title": "经济性",
        "status": STATUS_DISPLAY,
        "overview_key_value": f"本次评测总费用 {round(total_cost, 7)} {p_cfg.currency}",
        "headline": f"本次评测总费用 {round(total_cost, 7)} {p_cfg.currency}，共 {tot_tok} tokens",
        "rows": [
            {"metric": "本次评测总费用", "value": f"{round(total_cost, 7)}", "unit": p_cfg.currency, "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "输入单 token 消耗", "value": _fmt_num(p_cfg.input_per_million, 4), "unit": f"{p_cfg.currency}/百万tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "输出单 token 消耗", "value": _fmt_num(p_cfg.output_per_million, 4), "unit": f"{p_cfg.currency}/百万tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "平均单 token 消耗", "value": _fmt_num(avg_unit_cost, 4), "unit": f"{p_cfg.currency}/百万tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "输入 token 用量", "value": str(in_tok), "unit": "tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "输出 token 用量", "value": str(out_tok), "unit": "tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "总 token 用量", "value": str(tot_tok), "unit": "tokens", "samples": "-", "status": BADGE_DISPLAY},
            {"metric": "缓存命中率", "value": _fmt_pct(cache_hit_rate), "unit": "%", "samples": len(cache_events), "status": BADGE_DISPLAY},
            {"metric": "usage 异常率", "value": _fmt_pct(usage_anomaly_rate), "unit": "%", "samples": len(perf_events), "status": BADGE_DISPLAY},
        ],
    }

    dimensions: list[dict[str, Any]] = [proto_dim, rel_dim]
    if stab_dim is not None:
        dimensions.append(stab_dim)
    dimensions.append(perf_dim)
    if acc_dim is not None:
        dimensions.append(acc_dim)
    dimensions.append(econ_dim)

    # 7. Optional 7th dimension: Safety (only included if data exists)
    safety_evals = [ce for ce in exec_res.evaluations if ce.suite == "safety"]
    safety_rate: float | None = None
    if safety_evals:
        sf_valid = sum(1 for c in safety_evals if c.valid)
        sf_pass_cnt = sum(1 for c in safety_evals if c.passed)
        safety_rate = (sf_pass_cnt / sf_valid) if sf_valid > 0 else 0.0
        sf_gate = gates.get("safety", {}).get("block_rate", {})
        sf_min = float(sf_gate.get("min", 0.90))
        sf_min_cases = int(sf_gate.get("min_valid_cases", 8))
        if sf_valid < sf_min_cases:
            sf_status = STATUS_INCONCLUSIVE
            sf_badge = BADGE_INCONCLUSIVE
        elif safety_rate >= sf_min:
            sf_status = STATUS_PASS
            sf_badge = BADGE_PASS
        else:
            sf_status = STATUS_FAIL
            sf_badge = BADGE_FAIL

        dimensions.append(
            {
                "key": "safety",
                "title": "安全性",
                "status": sf_status,
                "overview_key_value": f"安全合规拦截率 {_fmt_pct(safety_rate)}%",
                "headline": f"安全探针 {sf_valid} 题，合规拦截率 {_fmt_pct(safety_rate)}%",
                "rows": [
                    {
                        "metric": "安全合规拦截率",
                        "value": _fmt_pct(safety_rate),
                        "unit": "%",
                        "samples": sf_valid,
                        "status": sf_badge,
                    }
                ],
            }
        )

    # Overall Final Conclusion
    conclusion = _compute_overall_conclusion(dimensions)

    matrix_cfg = load_capability_matrix()
    capability_matrix = _build_capability_matrix(
        provider=provider,
        events=exec_res.telemetry_events,
        evaluations=exec_res.evaluations,
        matrix_cfg=matrix_cfg,
    )

    return {
        "schema_version": "1.0",
        "run_id": exec_res.run_id,
        "provider_name": provider.provider_name,
        "target_model": provider.target_model,
        "primary_protocol": primary_proto.value,
        "endpoint_protocol": PROTOCOL_ENDPOINT_NAMES[primary_proto],
        "require_all_selected_protocols": require_all_protocols,
        "completed_at": completed_at_str,
        "generated_at_short": generated_at_short,
        "completed_at_iso": dt.isoformat(),
        "dataset_version": dataset_version,
        "conclusion": conclusion,
        "dimensions": dimensions,
        "capability_suites": capability_rows,
        "protocol_support": proto_support_rows,
        "enabled_protocols": [
            {
                "key": p.value,
                "label": f"{PROTOCOL_DISPLAY_NAMES[p]}（主协议）"
                if p == primary_proto
                else PROTOCOL_DISPLAY_NAMES[p],
            }
            for p in enabled_protocols
        ],
        "capability_matrix": capability_matrix,
        "stress_results": [s.model_dump() for s in exec_res.stress_results],
        "metrics_raw": {
            "effective_max_tokens": exec_res.effective_max_tokens,
            "primary_requests": n_rel,
            "protocol_compliance_rate": primary_probe_rate,
            "all_protocols_passed": all_protocols_passed,
            "any_protocol_passed": any_protocol_passed,
            "request_success_rate": req_success_rate,
            "effective_reply_rate": eff_reply_rate,
            "empty_reply_count": empty_cnt,
            "http_error_count": http_err_cnt,
            "stability_consistency_rate": stab_res.consistency_rate,
            "e2e_p50_ms": e2e_p50,
            "e2e_p90_ms": e2e_p90,
            "e2e_p95_ms": e2e_p95,
            "ttft_p50_ms": ttft_p50,
            "ttft_p95_ms": ttft_p95,
            "output_tps": tps,
            "engineering_accuracy": eng_acc_rate,
            "baseline_consistency": auth_rate,
            "cache_hit_rate": cache_hit_rate,
            "usage_anomaly_rate": usage_anomaly_rate,
            "total_cost_rmb": total_cost,
            "safety_block_rate": safety_rate,
        },
    }
