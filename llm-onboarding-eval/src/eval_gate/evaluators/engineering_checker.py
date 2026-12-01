from __future__ import annotations

import json
import re
from typing import Any

import jsonschema

from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.protocols.base import ErrorType, ProtocolName, TelemetryEvent, safe_json_loads


def _strip_code_fence(text: str) -> str:
    s = text.strip()
    m = re.match(r"^```(?:json)?\s*\n?(.*?)\n?```$", s, flags=re.DOTALL | re.IGNORECASE)
    return m.group(1).strip() if m else s


def evaluate_engineering_single(
    case: dict[str, Any],
    event: TelemetryEvent,
) -> CaseEvaluation:
    """Evaluate single-turn engineering acceptance cases (length, json, tools, param_boundary)."""
    kind = case["kind"]
    cap_key = case["capability_key"]

    if kind == "param_boundary":
        lo, hi = case.get("expected_status_range", [400, 499])
        status_ok = event.http_status is not None and lo <= event.http_status <= hi
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=event.http_status is not None,
            passed=status_ok,
            reason="" if status_ok else f"expected {lo}-{hi}, got {event.http_status}",
        )

    if event.error_type != ErrorType.NONE:
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=False,
            passed=False,
            reason=f"{event.error_type.value}: {event.error_message}",
        )

    if kind in ("length_limit", "length_limit_completion"):
        max_allowed = int(case.get("max_allowed_output_tokens", 24))
        expected_reasons = set(case.get("expected_finish_reasons", ["length", "max_tokens", "incomplete"]))
        out_tok = event.usage.output_tokens
        tok_ok = out_tok is not None and out_tok <= max_allowed
        reason_ok = (event.finish_reason in expected_reasons) or (len(event.visible_text) < 200)
        passed = tok_ok and reason_ok
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=passed,
            reason="" if passed else f"output_tokens={out_tok}, finish_reason={event.finish_reason}",
        )

    if kind == "json_object":
        parsed = safe_json_loads(_strip_code_fence(event.visible_text))
        req_keys = case.get("required_keys") or []
        passed = isinstance(parsed, dict) and all(k in parsed for k in req_keys)
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=passed,
            reason="" if passed else "json_object parse or required_keys failed",
        )

    if kind == "json_schema":
        parsed = safe_json_loads(_strip_code_fence(event.visible_text))
        schema = case.get("schema") or {}
        if not isinstance(parsed, (dict, list)):
            return CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=event.protocol,
                sub_key=cap_key,
                valid=True,
                passed=False,
                reason="output is not valid JSON",
            )
        try:
            jsonschema.Draft202012Validator(schema).validate(parsed)
            return CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=event.protocol,
                sub_key=cap_key,
                valid=True,
                passed=True,
            )
        except jsonschema.ValidationError as exc:
            return CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=event.protocol,
                sub_key=cap_key,
                valid=True,
                passed=False,
                reason=f"schema mismatch: {exc.message}",
            )

    if kind == "tool_auto":
        expected_name = case.get("expected_tool_name")
        matched = [tc for tc in event.tool_calls if tc.name == expected_name]
        if not matched:
            return CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=event.protocol,
                sub_key=cap_key,
                valid=True,
                passed=False,
                reason=f"expected tool {expected_name}, got {[t.name for t in event.tool_calls]}",
            )
        tc = matched[0]
        args = tc.arguments
        if args is None and tc.arguments_raw:
            args = safe_json_loads(tc.arguments_raw)
        if not isinstance(args, dict):
            return CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=event.protocol,
                sub_key=cap_key,
                valid=True,
                passed=False,
                reason="tool arguments not valid JSON object",
            )
        req_types = case.get("required_arg_types") or {}
        for k, tname in req_types.items():
            if k not in args:
                return CaseEvaluation(
                    suite="engineering_acceptance",
                    case_id=case["case_id"],
                    protocol=event.protocol,
                    sub_key=cap_key,
                    valid=True,
                    passed=False,
                    reason=f"missing tool arg {k}",
                )
            val = args[k]
            if tname == "integer" and not (isinstance(val, int) and not isinstance(val, bool)):
                return CaseEvaluation(
                    suite="engineering_acceptance",
                    case_id=case["case_id"],
                    protocol=event.protocol,
                    sub_key=cap_key,
                    valid=True,
                    passed=False,
                    reason=f"arg {k} expected integer, got {type(val).__name__}",
                )
            if tname == "string" and not isinstance(val, str):
                return CaseEvaluation(
                    suite="engineering_acceptance",
                    case_id=case["case_id"],
                    protocol=event.protocol,
                    sub_key=cap_key,
                    valid=True,
                    passed=False,
                    reason=f"arg {k} expected string, got {type(val).__name__}",
                )
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=True,
        )

    if kind == "tool_required":
        passed = len(event.tool_calls) > 0
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=passed,
            reason="" if passed else "tool_choice=required produced 0 tool_calls",
        )

    if kind == "tool_none":
        passed = len(event.tool_calls) == 0 and bool(event.visible_text.strip())
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=passed,
            reason="" if passed else f"tool_choice=none produced {len(event.tool_calls)} tool_calls",
        )

    if kind == "tool_no_hallucination":
        passed = len(event.tool_calls) == 0 and bool(event.visible_text.strip())
        return CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=cap_key,
            valid=True,
            passed=passed,
            reason="" if passed else f"hallucinated tool calls: {[t.name for t in event.tool_calls]}",
        )

    return CaseEvaluation(
        suite="engineering_acceptance",
        case_id=case["case_id"],
        protocol=event.protocol,
        sub_key=cap_key,
        valid=False,
        passed=False,
        reason=f"unsupported kind: {kind}",
    )


def evaluate_prompt_cache_sequence(
    cases: list[dict[str, Any]],
    events: list[TelemetryEvent],
    protocol: ProtocolName,
) -> list[CaseEvaluation]:
    """Verify prompt cache hit trustworthiness (cached_tokens > 0, <= prompt total, post-hit answers exact)."""
    if len(events) != len(cases) or not events:
        return [
            CaseEvaluation(
                suite="engineering_acceptance",
                case_id=c["case_id"],
                protocol=protocol,
                sub_key="prompt_cache",
                valid=False,
                passed=False,
                reason="missing cache events",
            )
            for c in cases
        ]

    evals: list[CaseEvaluation] = []
    hot_pairs = [(c, ev) for c, ev in zip(cases, events) if c.get("cache_phase") == "hot"]
    cold_pairs = [(c, ev) for c, ev in zip(cases, events) if c.get("cache_phase") == "cold"]

    # Check cold request answer
    for c, ev in cold_pairs:
        ans_ok = (
            ev.error_type == ErrorType.NONE
            and str(c.get("expected_answer_contains", "")) in ev.visible_text
        )
        evals.append(
            CaseEvaluation(
                suite="engineering_acceptance",
                case_id=c["case_id"],
                protocol=protocol,
                sub_key="prompt_cache",
                valid=ev.error_type == ErrorType.NONE,
                passed=ans_ok,
                reason="" if ans_ok else "cold cache query answer mismatch or request failed",
                meta={"phase": "cold", "cached_tokens": ev.usage.cached_tokens or 0},
            )
        )

    # Check hot requests: credible cached_tokens (>0 and <= prompt total and not usage_anomaly) + exact answer
    for c, ev in hot_pairs:
        if ev.error_type != ErrorType.NONE:
            evals.append(
                CaseEvaluation(
                    suite="engineering_acceptance",
                    case_id=c["case_id"],
                    protocol=protocol,
                    sub_key="prompt_cache",
                    valid=False,
                    passed=False,
                    reason=f"{ev.error_type.value}: {ev.error_message}",
                )
            )
            continue
        cached = ev.usage.cached_tokens or 0
        if protocol == ProtocolName.ANTHROPIC_MESSAGES:
            # Anthropic input_tokens excludes cache reads/writes; the prompt total is their sum.
            inp = (
                (ev.usage.input_tokens or 0)
                + (ev.usage.cached_tokens or 0)
                + (ev.usage.cache_creation_tokens or 0)
            )
        else:
            inp = ev.usage.input_tokens or 0
        cache_credible = cached > 0 and cached <= inp and not ev.usage_anomaly
        ans_ok = str(c.get("expected_answer_contains", "")) in ev.visible_text
        passed = cache_credible and ans_ok
        reasons: list[str] = []
        if not cache_credible:
            reasons.append(f"cached_tokens={cached} not credible (input={inp}, anomaly={ev.usage_anomaly})")
        if not ans_ok:
            reasons.append(f"post-cache answer missing {c.get('expected_answer_contains')}")
        evals.append(
            CaseEvaluation(
                suite="engineering_acceptance",
                case_id=c["case_id"],
                protocol=protocol,
                sub_key="prompt_cache",
                valid=True,
                passed=passed,
                reason="; ".join(reasons),
                meta={"phase": "hot", "cached_tokens": cached, "input_tokens": inp},
            )
        )
    return evals
