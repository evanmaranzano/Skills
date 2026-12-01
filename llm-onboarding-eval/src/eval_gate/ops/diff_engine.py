from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from eval_gate.config import DriftThresholds


class DriftFinding(BaseModel):
    severity: str  # P0 | P1 | INFO
    metric: str
    prev_value: Any
    curr_value: Any
    message: str


class DiffReport(BaseModel):
    prev_run_id: str
    curr_run_id: str
    provider_name: str
    target_model: str
    prev_conclusion: str
    curr_conclusion: str
    highest_severity: str  # P0 | P1 | INFO | OK
    findings: list[DriftFinding] = Field(default_factory=list)


def compare_summaries(
    prev: dict[str, Any],
    curr: dict[str, Any],
    thresholds: DriftThresholds | None = None,
) -> DiffReport:
    thr = thresholds or DriftThresholds()
    pm = prev.get("metrics_raw") or {}
    cm = curr.get("metrics_raw") or {}
    findings: list[DriftFinding] = []

    # 1. Protocol compliance drop (P0)
    p_comp = pm.get("protocol_compliance_rate")
    c_comp = cm.get("protocol_compliance_rate")
    if p_comp is not None and c_comp is not None and (p_comp - c_comp) >= thr.protocol_compliance_drop_p0:
        findings.append(
            DriftFinding(
                severity="P0",
                metric="protocol_compliance_rate",
                prev_value=p_comp,
                curr_value=c_comp,
                message=f"协议合规率从 {p_comp*100:.2f}% 跌落至 {c_comp*100:.2f}%",
            )
        )
    if pm.get("all_protocols_passed") and not cm.get("all_protocols_passed"):
        findings.append(
            DriftFinding(
                severity="P0",
                metric="all_protocols_passed",
                prev_value=True,
                curr_value=False,
                message="次协议或主协议探针由通过变为未通过",
            )
        )

    # 2. Request success rate drop (P1)
    p_succ = pm.get("request_success_rate")
    c_succ = cm.get("request_success_rate")
    if p_succ is not None and c_succ is not None and (p_succ - c_succ) >= thr.success_rate_drop_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="request_success_rate",
                prev_value=p_succ,
                curr_value=c_succ,
                message=f"请求成功率下降 {(p_succ - c_succ)*100:.2f}% ({p_succ*100:.2f}% -> {c_succ*100:.2f}%)",
            )
        )

    # 3. Effective reply drop / empty reply spike (P1)
    p_eff = pm.get("effective_reply_rate")
    c_eff = cm.get("effective_reply_rate")
    if p_eff is not None and c_eff is not None and (p_eff - c_eff) >= thr.empty_reply_rate_spike_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="effective_reply_rate",
                prev_value=p_eff,
                curr_value=c_eff,
                message=f"有效回复率下降 {(p_eff - c_eff)*100:.2f}%（空回复激增）",
            )
        )

    # 4. Latency degradation (P1)
    p_p90 = pm.get("e2e_p90_ms")
    c_p90 = cm.get("e2e_p90_ms")
    if p_p90 and c_p90 and c_p90 >= p_p90 * thr.e2e_p90_ratio_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="e2e_p90_ms",
                prev_value=round(p_p90, 1),
                curr_value=round(c_p90, 1),
                message=f"端到端 P90 时延劣化超过阈值 ({p_p90:.0f}ms -> {c_p90:.0f}ms)",
            )
        )

    p_ttft = pm.get("ttft_p95_ms")
    c_ttft = cm.get("ttft_p95_ms")
    if p_ttft and c_ttft and c_ttft >= p_ttft * thr.ttft_p95_ratio_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="ttft_p95_ms",
                prev_value=round(p_ttft, 1),
                curr_value=round(c_ttft, 1),
                message=f"TTFT P95 延迟劣化 ({p_ttft:.0f}ms -> {c_ttft:.0f}ms)",
            )
        )

    # 5. Cache hit drop to zero (P1)
    p_cache = pm.get("cache_hit_rate", 0.0)
    c_cache = cm.get("cache_hit_rate", 0.0)
    if thr.cache_hit_drop_to_zero_p1 and p_cache > 0.05 and c_cache == 0.0:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="cache_hit_rate",
                prev_value=p_cache,
                curr_value=c_cache,
                message=f"Prompt 缓存命中率突然归零 ({p_cache*100:.2f}% -> 0%)",
            )
        )

    # 6. Usage anomaly spike (P1)
    c_anom = cm.get("usage_anomaly_rate", 0.0)
    if c_anom >= thr.usage_anomaly_rate_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="usage_anomaly_rate",
                prev_value=pm.get("usage_anomaly_rate", 0.0),
                curr_value=c_anom,
                message=f"检测到计费 usage 异常率 {c_anom*100:.2f}%",
            )
        )

    # 7. Baseline consistency drop (P1)
    p_bl = pm.get("baseline_consistency")
    c_bl = cm.get("baseline_consistency")
    if p_bl is not None and c_bl is not None and (p_bl - c_bl) >= thr.baseline_consistency_drop_p1:
        findings.append(
            DriftFinding(
                severity="P1",
                metric="baseline_consistency",
                prev_value=p_bl,
                curr_value=c_bl,
                message=f"模型验真基线一致率骤降 ({p_bl*100:.1f}% -> {c_bl*100:.1f}%)，疑似暗中换模",
            )
        )

    sev_rank = {"P0": 3, "P1": 2, "INFO": 1, "OK": 0}
    highest = "OK"
    for f in findings:
        if sev_rank.get(f.severity, 0) > sev_rank[highest]:
            highest = f.severity

    return DiffReport(
        prev_run_id=prev.get("run_id", ""),
        curr_run_id=curr.get("run_id", ""),
        provider_name=curr.get("provider_name", ""),
        target_model=curr.get("target_model", ""),
        prev_conclusion=prev.get("conclusion", ""),
        curr_conclusion=curr.get("conclusion", ""),
        highest_severity=highest,
        findings=findings,
    )
