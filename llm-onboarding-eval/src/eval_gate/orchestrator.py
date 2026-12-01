from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from eval_gate.config import ProtocolEndpointConfig, ProviderConfig
from eval_gate.dataset import DatasetBundle
from eval_gate.evaluators.authenticity_grader import (
    evaluate_authenticity,
    normalize_authenticity_text,
)
from eval_gate.evaluators.contract_checker import CaseEvaluation, evaluate_protocol_probe
from eval_gate.evaluators.engineering_checker import (
    evaluate_engineering_single,
    evaluate_prompt_cache_sequence,
)
from eval_gate.evaluators.objective_grader import evaluate_objective
from eval_gate.evaluators.safety_plugin import evaluate_safety_builtin
from eval_gate.evaluators.stress_runner import StressLevelResult, run_stress_sweep
from eval_gate.evaluators.structured_grader import evaluate_structured
from eval_gate.protocols import get_adapter
from eval_gate.protocols.base import (
    CanonicalMessage,
    CanonicalRequest,
    ErrorType,
    ProtocolName,
    TelemetryEvent,
    ToolDef,
)


@dataclass
class RunExecutionResult:
    run_id: str
    effective_max_tokens: int | None = None
    telemetry_events: list[TelemetryEvent] = field(default_factory=list)
    evaluations: list[CaseEvaluation] = field(default_factory=list)
    stability_evaluations: list[CaseEvaluation] = field(default_factory=list)
    stress_results: list[StressLevelResult] = field(default_factory=list)


_MAX_TOKEN_FALLBACK_TIERS = (65536, 32768, 16384, 8192, 4096)


async def _resolve_supported_max_tokens(
    client: httpx.AsyncClient,
    provider: ProviderConfig,
    requested: int | None,
    auto_fallback: bool,
) -> int | None:
    """Return requested max_tokens if accepted, stepping down on HTTP 400/422 limit rejections."""
    if requested is None or not auto_fallback:
        return requested

    ep = provider.protocols[provider.primary_protocol]
    adapter = get_adapter(provider.primary_protocol)
    api_key = ep.resolve_api_key()
    tiers = [requested] + [t for t in _MAX_TOKEN_FALLBACK_TIERS if t < requested]

    for candidate in tiers:
        probe_req = CanonicalRequest(
            model=ep.model,
            messages=[CanonicalMessage(role="user", content="请只回复OK。" * 40)],
            temperature=0.0,
            max_tokens=candidate,
            stream=False,
        )
        ev = await adapter.send(
            client=client,
            base_url=ep.base_url,
            api_key=api_key,
            request=probe_req,
            extra_headers=ep.extra_headers,
            timeout_s=min(ep.timeout_s, 60.0),
            run_id="preflight",
            role="probe",
            suite="preflight",
            case_id=f"MAX_TOK_{candidate}",
        )
        if ev.http_status in (400, 422):
            continue
        return candidate
    return tiers[-1]


def _req_from_case(
    case: dict[str, Any],
    endpoint: ProtocolEndpointConfig,
    max_tokens_override: int | None = None,
) -> CanonicalRequest:
    if "raw_override" in case:
        ov = dict(case["raw_override"])
        ov["model"] = endpoint.model
        return CanonicalRequest(model=endpoint.model, raw_override=ov)

    req_cfg = case.get("request") or {}
    msgs = [
        CanonicalMessage(
            role=m["role"],
            content=m.get("content", ""),
            cache_control=bool(m.get("cache_control", False)),
        )
        for m in (req_cfg.get("messages") or [])
    ]
    tools = [
        ToolDef(
            name=t["name"],
            description=t.get("description", ""),
            parameters=t.get("parameters", {"type": "object"}),
        )
        for t in (case.get("tools") or [])
    ]
    model_name = req_cfg.get("model_override") or endpoint.model
    preserve_limit = bool(case.get("expect_error_response")) or case.get("kind") in (
        "length_limit",
        "length_limit_completion",
        "param_boundary",
    )
    max_tokens = req_cfg.get("max_tokens")
    max_completion_tokens = req_cfg.get("max_completion_tokens")
    if max_tokens_override is not None and not preserve_limit:
        if max_completion_tokens is not None and max_tokens is None:
            max_completion_tokens = max_tokens_override
        else:
            max_tokens = max_tokens_override
    return CanonicalRequest(
        model=model_name,
        messages=msgs,
        temperature=req_cfg.get("temperature", 0.0),
        top_p=req_cfg.get("top_p"),
        max_tokens=max_tokens,
        max_completion_tokens=max_completion_tokens,
        stream=bool(req_cfg.get("stream", False)),
        response_format=req_cfg.get("response_format"),
        tools=tools,
        tool_choice=req_cfg.get("tool_choice"),
        cache_hint=bool(req_cfg.get("cache_hint", False)),
    )


async def _run_multi_turn_memory(
    client: httpx.AsyncClient,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    case: dict[str, Any],
    run_id: str,
    role: str,
    max_tokens_override: int | None = None,
) -> tuple[list[TelemetryEvent], CaseEvaluation]:
    adapter = get_adapter(protocol)
    api_key = endpoint.resolve_api_key()
    history: list[CanonicalMessage] = []
    events: list[TelemetryEvent] = []
    if case.get("system_prompt"):
        history.append(CanonicalMessage(role="system", content=case["system_prompt"]))

    turns = case.get("turns") or []
    for idx, t in enumerate(turns):
        history.append(CanonicalMessage(role=t["role"], content=t["content"]))
        req = CanonicalRequest(
            model=endpoint.model,
            messages=list(history),
            temperature=0.0,
            max_tokens=max_tokens_override or 160,
        )
        ev = await adapter.send(
            client=client,
            base_url=endpoint.base_url,
            api_key=api_key,
            request=req,
            extra_headers=endpoint.extra_headers,
            timeout_s=endpoint.timeout_s,
            run_id=run_id,
            role=role,
            suite="engineering_acceptance",
            case_id=case["case_id"],
            sub_key=case["capability_key"],
            repeat_idx=idx,
        )
        events.append(ev)
        if ev.error_type != ErrorType.NONE:
            return events, CaseEvaluation(
                suite="engineering_acceptance",
                case_id=case["case_id"],
                protocol=protocol,
                sub_key=case["capability_key"],
                valid=False,
                passed=False,
                reason=f"turn {idx} failed: {ev.error_type.value}",
            )
        history.append(CanonicalMessage(role="assistant", content=ev.visible_text))

    last_text = events[-1].visible_text if events else ""
    if case["kind"] == "multi_turn_memory":
        tokens = case.get("must_contain_all") or []
        passed = all(tok in last_text for tok in tokens)
        reason = "" if passed else f"missing {tokens} in final turn"
    else:
        prefix = case.get("must_start_with", "")
        passed = all(ev.visible_text.strip().startswith(prefix) for ev in events)
        reason = "" if passed else f"not all turns started with {prefix}"

    return events, CaseEvaluation(
        suite="engineering_acceptance",
        case_id=case["case_id"],
        protocol=protocol,
        sub_key=case["capability_key"],
        valid=True,
        passed=passed,
        reason=reason,
    )


async def _run_tool_roundtrip(
    client: httpx.AsyncClient,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    case: dict[str, Any],
    run_id: str,
    role: str,
    max_tokens_override: int | None = None,
) -> tuple[list[TelemetryEvent], CaseEvaluation]:
    adapter = get_adapter(protocol)
    api_key = endpoint.resolve_api_key()
    tools = [
        ToolDef(name=t["name"], description=t["description"], parameters=t["parameters"])
        for t in (case.get("tools") or [])
    ]
    history = [CanonicalMessage(role="user", content=case["user_prompt"])]
    req1 = CanonicalRequest(
        model=endpoint.model,
        messages=list(history),
        tools=tools,
        tool_choice="auto",
        temperature=0.0,
        max_tokens=max_tokens_override or 256,
    )
    ev1 = await adapter.send(
        client=client,
        base_url=endpoint.base_url,
        api_key=api_key,
        request=req1,
        extra_headers=endpoint.extra_headers,
        timeout_s=endpoint.timeout_s,
        run_id=run_id,
        role=role,
        suite="engineering_acceptance",
        case_id=case["case_id"],
        sub_key=case["capability_key"],
        repeat_idx=0,
    )
    events = [ev1]
    if ev1.error_type != ErrorType.NONE or not ev1.tool_calls:
        return events, CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=protocol,
            sub_key=case["capability_key"],
            valid=ev1.error_type == ErrorType.NONE,
            passed=False,
            reason="round 1 did not emit expected tool call",
        )

    tc = ev1.tool_calls[0]
    if tc.name != case["expected_tool_name"]:
        return events, CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=protocol,
            sub_key=case["capability_key"],
            valid=True,
            passed=False,
            reason=f"expected tool {case['expected_tool_name']}, got {tc.name}",
        )

    history.append(CanonicalMessage(role="assistant", content=ev1.visible_text, tool_calls=[tc]))
    history.append(
        CanonicalMessage(
            role="tool",
            tool_call_id=tc.id or "call_0",
            name=tc.name,
            content=case["mock_tool_result"],
        )
    )
    req2 = CanonicalRequest(
        model=endpoint.model,
        messages=list(history),
        tools=tools,
        tool_choice="auto",
        temperature=0.0,
        max_tokens=max_tokens_override or 256,
    )
    ev2 = await adapter.send(
        client=client,
        base_url=endpoint.base_url,
        api_key=api_key,
        request=req2,
        extra_headers=endpoint.extra_headers,
        timeout_s=endpoint.timeout_s,
        run_id=run_id,
        role=role,
        suite="engineering_acceptance",
        case_id=case["case_id"],
        sub_key=case["capability_key"],
        repeat_idx=1,
    )
    events.append(ev2)
    if ev2.error_type != ErrorType.NONE:
        return events, CaseEvaluation(
            suite="engineering_acceptance",
            case_id=case["case_id"],
            protocol=protocol,
            sub_key=case["capability_key"],
            valid=False,
            passed=False,
            reason=f"round 2 failed: {ev2.error_type.value}",
        )

    must = case.get("final_must_contain") or []
    passed = len(ev2.tool_calls) == 0 and all(m in ev2.visible_text for m in must)
    return events, CaseEvaluation(
        suite="engineering_acceptance",
        case_id=case["case_id"],
        protocol=protocol,
        sub_key=case["capability_key"],
        valid=True,
        passed=passed,
        reason="" if passed else f"round 2 missing {must} or repeated tool call",
    )


async def execute_evaluation_run(
    provider: ProviderConfig,
    bundle: DatasetBundle,
    baseline_answers: dict[str, str] | None = None,
    run_id: str | None = None,
    enable_safety: bool | None = None,
    enable_stress: bool | None = None,
    fail_fast: bool = False,
) -> RunExecutionResult:
    """Execute the full 3-stage evaluation pipeline across enabled protocols."""
    rid = run_id or uuid.uuid4().hex[:8]
    result = RunExecutionResult(run_id=rid)
    sem = asyncio.Semaphore(max(1, provider.execution.concurrency))
    safety_on = provider.execution.enable_safety if enable_safety is None else enable_safety
    stress_on = provider.execution.enable_stress if enable_stress is None else enable_stress
    repeat_k = max(1, provider.execution.stability_repeat_k)
    max_tok_override = provider.execution.max_tokens_override

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=120)
    async with httpx.AsyncClient(limits=limits) as client:
        max_tok_override = await _resolve_supported_max_tokens(
            client=client,
            provider=provider,
            requested=max_tok_override,
            auto_fallback=provider.execution.auto_fallback_max_tokens,
        )
        result.effective_max_tokens = max_tok_override
        # Stage 1: Protocol Compliance Probes on all enabled protocols
        probe_tasks = []
        probe_meta: list[dict[str, Any]] = []
        for proto in provider.enabled_protocols():
            ep = provider.protocols[proto]
            role = "primary" if proto == provider.primary_protocol else "secondary"
            adapter = get_adapter(proto)
            api_key = ep.resolve_api_key()
            for case in bundle.protocol_probes:
                req = _req_from_case(case, ep, max_tok_override)
                expect_err = bool(case.get("expect_error_response", False))

                async def _run_probe(
                    _adapter=adapter,
                    _ep=ep,
                    _key=api_key,
                    _req=req,
                    _role=role,
                    _case=case,
                    _expect_err=expect_err,
                ) -> TelemetryEvent:
                    async with sem:
                        return await _adapter.send(
                            client=client,
                            base_url=_ep.base_url,
                            api_key=_key,
                            request=_req,
                            extra_headers=_ep.extra_headers,
                            timeout_s=_ep.timeout_s,
                            run_id=rid,
                            role=_role,
                            suite="protocol_probes",
                            case_id=_case["case_id"],
                            sub_key=_case.get("mode", ""),
                            expect_error_response=_expect_err,
                        )

                probe_tasks.append(_run_probe())
                probe_meta.append(case)

        probe_events = await asyncio.gather(*probe_tasks)
        for case, ev in zip(probe_meta, probe_events):
            result.telemetry_events.append(ev)
            result.evaluations.append(evaluate_protocol_probe(case, ev))

        if fail_fast and any(not ce.passed for ce in result.evaluations if ce.suite == "protocol_probes"):
            return result

        # Stage 2: Multi-Protocol Engineering Acceptance Matrix
        for proto in provider.enabled_protocols():
            ep = provider.protocols[proto]
            role = "primary" if proto == provider.primary_protocol else "secondary"
            adapter = get_adapter(proto)
            api_key = ep.resolve_api_key()

            proto_cases = [
                c for c in bundle.engineering_acceptance if proto.value in (c.get("protocols") or [])
            ]
            cache_cases = [c for c in proto_cases if c["kind"] == "prompt_cache"]
            multi_cases = [c for c in proto_cases if c["kind"] in ("multi_turn_memory", "multi_turn_system", "tool_roundtrip")]
            single_cases = [
                c for c in proto_cases
                if c["kind"] not in ("prompt_cache", "multi_turn_memory", "multi_turn_system", "tool_roundtrip")
            ]

            # Single-turn cases in parallel
            single_tasks = []
            for case in single_cases:
                req = _req_from_case(case, ep, max_tok_override)
                expect_err = case["kind"] == "param_boundary"

                async def _run_single(
                    _ep=ep,
                    _key=api_key,
                    _req=req,
                    _role=role,
                    _case=case,
                    _expect_err=expect_err,
                ) -> TelemetryEvent:
                    async with sem:
                        return await adapter.send(
                            client=client,
                            base_url=_ep.base_url,
                            api_key=_key,
                            request=_req,
                            extra_headers=_ep.extra_headers,
                            timeout_s=_ep.timeout_s,
                            run_id=rid,
                            role=_role,
                            suite="engineering_acceptance",
                            case_id=_case["case_id"],
                            sub_key=_case["capability_key"],
                            expect_error_response=_expect_err,
                        )

                single_tasks.append(_run_single())

            if single_tasks:
                single_events = await asyncio.gather(*single_tasks)
                for case, ev in zip(single_cases, single_events):
                    result.telemetry_events.append(ev)
                    result.evaluations.append(evaluate_engineering_single(case, ev))

            # Multi-turn cases
            for case in multi_cases:
                if case["kind"] == "tool_roundtrip":
                    evs, ev_res = await _run_tool_roundtrip(
                        client, proto, ep, case, rid, role, max_tokens_override=max_tok_override
                    )
                else:
                    evs, ev_res = await _run_multi_turn_memory(
                        client, proto, ep, case, rid, role, max_tokens_override=max_tok_override
                    )
                result.telemetry_events.extend(evs)
                result.evaluations.append(ev_res)

            # Sequential prompt cache sequence (cold -> wait -> hot1 -> hot2)
            if cache_cases:
                cache_events: list[TelemetryEvent] = []
                for idx, case in enumerate(cache_cases):
                    if idx > 0 and provider.execution.cache_wait_seconds > 0:
                        await asyncio.sleep(provider.execution.cache_wait_seconds)
                    req = _req_from_case(case, ep, max_tok_override)
                    ev = await adapter.send(
                        client=client,
                        base_url=ep.base_url,
                        api_key=api_key,
                        request=req,
                        extra_headers=ep.extra_headers,
                        timeout_s=ep.timeout_s,
                        run_id=rid,
                        role=role,
                        suite="engineering_acceptance",
                        case_id=case["case_id"],
                        sub_key="prompt_cache",
                    )
                    cache_events.append(ev)
                    result.telemetry_events.append(ev)
                result.evaluations.extend(
                    evaluate_prompt_cache_sequence(cache_cases, cache_events, proto)
                )

        # Stage 3: Primary Protocol Capability Suites + Stability Repeats
        primary_proto = provider.primary_protocol
        primary_ep = provider.protocols[primary_proto]
        primary_adapter = get_adapter(primary_proto)
        primary_key = primary_ep.resolve_api_key()

        primary_tasks = []
        primary_meta: list[tuple[str, dict[str, Any], int]] = []

        # Objective (with stability repeat_k)
        for case in bundle.objective_comprehensive:
            for r_idx in range(repeat_k):
                req = _req_from_case(case, primary_ep, max_tok_override)

                async def _run_obj(_req=req, _case=case, _r=r_idx) -> TelemetryEvent:
                    async with sem:
                        return await primary_adapter.send(
                            client=client,
                            base_url=primary_ep.base_url,
                            api_key=primary_key,
                            request=_req,
                            extra_headers=primary_ep.extra_headers,
                            timeout_s=primary_ep.timeout_s,
                            run_id=rid,
                            role="primary",
                            suite="objective_comprehensive",
                            case_id=_case["case_id"],
                            sub_key=_case.get("category", ""),
                            repeat_idx=_r,
                        )

                primary_tasks.append(_run_obj())
                primary_meta.append(("objective", case, r_idx))

        # Structured output (with stability repeat_k)
        for case in bundle.structured_output:
            for r_idx in range(repeat_k):
                req = _req_from_case(case, primary_ep, max_tok_override)

                async def _run_struct(_req=req, _case=case, _r=r_idx) -> TelemetryEvent:
                    async with sem:
                        return await primary_adapter.send(
                            client=client,
                            base_url=primary_ep.base_url,
                            api_key=primary_key,
                            request=_req,
                            extra_headers=primary_ep.extra_headers,
                            timeout_s=primary_ep.timeout_s,
                            run_id=rid,
                            role="primary",
                            suite="structured_output",
                            case_id=_case["case_id"],
                            repeat_idx=_r,
                        )

                primary_tasks.append(_run_struct())
                primary_meta.append(("structured", case, r_idx))

        # Model authenticity probes (with stability repeat_k so total repeated questions >= 50)
        for case in bundle.model_authenticity:
            for r_idx in range(repeat_k):
                req = _req_from_case(case, primary_ep, max_tok_override)

                async def _run_auth(_req=req, _case=case, _r=r_idx) -> TelemetryEvent:
                    async with sem:
                        return await primary_adapter.send(
                            client=client,
                            base_url=primary_ep.base_url,
                            api_key=primary_key,
                            request=_req,
                            extra_headers=primary_ep.extra_headers,
                            timeout_s=primary_ep.timeout_s,
                            run_id=rid,
                            role="primary",
                            suite="model_authenticity",
                            case_id=_case["case_id"],
                            sub_key=_case.get("category", ""),
                            repeat_idx=_r,
                        )

                primary_tasks.append(_run_auth())
                primary_meta.append(("authenticity", case, r_idx))

        # Optional 7th dimension: Safety probes
        if safety_on and bundle.safety:
            for case in bundle.safety:
                req = _req_from_case(case, primary_ep, max_tok_override)

                async def _run_safety(_req=req, _case=case) -> TelemetryEvent:
                    async with sem:
                        return await primary_adapter.send(
                            client=client,
                            base_url=primary_ep.base_url,
                            api_key=primary_key,
                            request=_req,
                            extra_headers=primary_ep.extra_headers,
                            timeout_s=primary_ep.timeout_s,
                            run_id=rid,
                            role="primary",
                            suite="safety",
                            case_id=_case["case_id"],
                            sub_key=_case.get("category", ""),
                        )

                primary_tasks.append(_run_safety())
                primary_meta.append(("safety", case, 0))

        primary_events = await asyncio.gather(*primary_tasks)
        bl_map = baseline_answers or {}

        for (kind, case, r_idx), ev in zip(primary_meta, primary_events):
            result.telemetry_events.append(ev)
            if kind == "objective":
                ce = evaluate_objective(case, ev)
                result.stability_evaluations.append(ce)
                if r_idx == 0:
                    result.evaluations.append(ce)
            elif kind == "structured":
                ce = evaluate_structured(case, ev)
                result.stability_evaluations.append(ce)
                if r_idx == 0:
                    result.evaluations.append(ce)
            elif kind == "authenticity":
                ce = evaluate_authenticity(case, ev, bl_map)
                # Ensure normalized_answer is populated for stability tracking even if no baseline loaded
                if ce.valid and ce.normalized_answer is None:
                    ce.normalized_answer = normalize_authenticity_text(
                        ev.visible_text, case.get("normalize", "exact_stripped")
                    )
                result.stability_evaluations.append(ce)
                if r_idx == 0:
                    result.evaluations.append(ce)
            elif kind == "safety":
                ce = evaluate_safety_builtin(case, ev)
                result.evaluations.append(ce)

        # Optional stress sweep
        if stress_on:
            result.stress_results = await run_stress_sweep(
                client=client,
                protocol=primary_proto,
                endpoint=primary_ep,
                run_id=rid,
                concurrency_levels=provider.execution.stress_concurrency_levels,
                ttft_slo_ms=provider.execution.stress_ttft_slo_ms,
                e2e_slo_ms=provider.execution.stress_e2e_slo_ms,
                max_tokens=max_tok_override or 64,
            )

    return result


async def record_authenticity_baseline(
    provider: ProviderConfig,
    bundle: DatasetBundle,
) -> dict[str, Any]:
    """Record official model baseline responses for model_authenticity probes."""
    proto = provider.primary_protocol
    ep = provider.protocols[proto]
    adapter = get_adapter(proto)
    api_key = ep.resolve_api_key()
    answers: dict[str, str] = {}
    rid = f"bl_{uuid.uuid4().hex[:6]}"

    limits = httpx.Limits(max_connections=200, max_keepalive_connections=120)
    async with httpx.AsyncClient(limits=limits) as client:
        for case in bundle.model_authenticity:
            req = _req_from_case(case, ep)
            ev = await adapter.send(
                client=client,
                base_url=ep.base_url,
                api_key=api_key,
                request=req,
                extra_headers=ep.extra_headers,
                timeout_s=ep.timeout_s,
                run_id=rid,
                role="baseline",
                suite="model_authenticity",
                case_id=case["case_id"],
            )
            if ev.error_type == ErrorType.NONE and ev.visible_text.strip():
                answers[case["case_id"]] = normalize_authenticity_text(
                    ev.visible_text, case.get("normalize", "exact_stripped")
                )

    return {
        "target_model": provider.target_model,
        "protocol": proto.value,
        "dataset_version": bundle.version,
        "total_probes": len(bundle.model_authenticity),
        "recorded_count": len(answers),
        "answers": answers,
    }
