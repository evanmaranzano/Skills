from __future__ import annotations

import json
from typing import Any

import jsonschema

from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.protocols.base import ErrorType, TelemetryEvent, safe_json_loads


def evaluate_structured(case: dict[str, Any], event: TelemetryEvent) -> CaseEvaluation:
    if event.error_type != ErrorType.NONE:
        return CaseEvaluation(
            suite="structured_output",
            case_id=case["case_id"],
            protocol=event.protocol,
            valid=False,
            passed=False,
            reason=f"{event.error_type.value}: {event.error_message}",
        )

    raw = event.visible_text.strip()
    if case.get("forbid_markdown_fence", False) and "```" in raw:
        return CaseEvaluation(
            suite="structured_output",
            case_id=case["case_id"],
            protocol=event.protocol,
            valid=True,
            passed=False,
            normalized_answer=raw,
            reason="markdown code fence forbidden",
        )

    parsed = safe_json_loads(raw)
    if parsed is None:
        return CaseEvaluation(
            suite="structured_output",
            case_id=case["case_id"],
            protocol=event.protocol,
            valid=True,
            passed=False,
            normalized_answer=raw,
            reason="invalid JSON",
        )

    try:
        jsonschema.Draft202012Validator(case["schema"]).validate(parsed)
    except jsonschema.ValidationError as exc:
        return CaseEvaluation(
            suite="structured_output",
            case_id=case["case_id"],
            protocol=event.protocol,
            valid=True,
            passed=False,
            normalized_answer=json.dumps(parsed, sort_keys=True, ensure_ascii=False),
            reason=f"schema error: {exc.message}",
        )

    return CaseEvaluation(
        suite="structured_output",
        case_id=case["case_id"],
        protocol=event.protocol,
        valid=True,
        passed=True,
        normalized_answer=json.dumps(parsed, sort_keys=True, ensure_ascii=False),
    )
