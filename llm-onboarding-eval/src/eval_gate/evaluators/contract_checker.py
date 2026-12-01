from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from eval_gate.protocols.base import ErrorType, ProtocolName, TelemetryEvent


class CaseEvaluation(BaseModel):
    suite: str
    case_id: str
    protocol: ProtocolName
    sub_key: str = ""
    valid: bool = True
    passed: bool = False
    normalized_answer: str | None = None
    reason: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)


def evaluate_protocol_probe(case: dict[str, Any], event: TelemetryEvent) -> CaseEvaluation:
    """Evaluate a single protocol compliance probe event."""
    mode = case.get("mode", "non_stream")
    checks = case.get("checks") or []
    failed_checks: list[str] = []

    if mode == "error_contract":
        lo, hi = case.get("expected_http_status_range", [400, 499])
        status_ok = event.http_status is not None and lo <= event.http_status <= hi
        contract_ok = bool(event.protocol_checks.get("error_contract", False))
        passed = status_ok and contract_ok
        if not status_ok:
            failed_checks.append(f"http_status={event.http_status} not in [{lo},{hi}]")
        if not contract_ok:
            failed_checks.append("invalid_error_json_contract")
        return CaseEvaluation(
            suite="protocol_probes",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key="error_contract",
            valid=event.http_status is not None,
            passed=passed,
            reason="; ".join(failed_checks),
            meta={"checks": {"error_contract": passed}},
        )

    # Non-stream or stream probe
    if event.error_type in (ErrorType.TIMEOUT, ErrorType.NETWORK_ERROR, ErrorType.HTTP_ERROR, ErrorType.PARSE_ERROR):
        return CaseEvaluation(
            suite="protocol_probes",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=mode,
            valid=False,
            passed=False,
            reason=f"{event.error_type.value}: {event.error_message}",
            meta={"checks": event.protocol_checks},
        )

    # Reasoning-only empty visible answer counts as valid response structure or empty warning
    for chk in checks:
        if chk == "usage_total_consistent" and event.protocol == ProtocolName.ANTHROPIC_MESSAGES:
            continue
        if not event.protocol_checks.get(chk, False):
            failed_checks.append(chk)

    # Protocol-specific required checks
    if event.protocol == ProtocolName.ANTHROPIC_MESSAGES:
        for pchk in ("anthropic_type_message", "anthropic_role_assistant", "anthropic_stop_reason_valid"):
            if not event.protocol_checks.get(pchk, False):
                failed_checks.append(pchk)
    elif event.protocol == ProtocolName.OPENAI_RESPONSES:
        for pchk in ("responses_output_array", "responses_usage_io_naming"):
            if not event.protocol_checks.get(pchk, False):
                failed_checks.append(pchk)

    reasoning_only = bool(event.reasoning_text.strip()) and not bool(event.visible_text.strip())
    # If reasoning_only happens on a probe, response itself is structurally valid if all wire fields passed except has_visible_content
    passed = len(failed_checks) == 0
    note = "仅返回思考、无可见答案" if reasoning_only else ""
    return CaseEvaluation(
        suite="protocol_probes",
        case_id=case["case_id"],
        protocol=event.protocol,
        sub_key=mode,
        valid=event.http_status is not None and 200 <= event.http_status < 300,
        passed=passed,
        reason="; ".join(failed_checks) if failed_checks else note,
        meta={"checks": event.protocol_checks, "reasoning_only": reasoning_only, "note": note},
    )
