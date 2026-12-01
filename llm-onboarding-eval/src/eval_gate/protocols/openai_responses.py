from __future__ import annotations

import json
import time
from typing import Any

import httpx

from eval_gate.protocols.base import (
    CanonicalRequest,
    ErrorType,
    ParsedToolCall,
    ProtocolAdapter,
    ProtocolName,
    TelemetryEvent,
    UsageInfo,
    audit_usage,
    normalize_base_url,
    safe_json_loads,
)

VALID_RESPONSES_STATUS = {"completed", "incomplete"}


def _build_responses_payload(request: CanonicalRequest) -> dict[str, Any]:
    if request.raw_override is not None:
        payload = dict(request.raw_override)
        payload.setdefault("model", request.model)
        return payload

    instructions_parts: list[str] = []
    input_items: list[dict[str, Any]] = []
    for m in request.messages:
        if m.role == "system":
            if m.content:
                instructions_parts.append(m.content)
        elif m.role == "assistant" and m.tool_calls:
            if m.content:
                input_items.append({"role": "assistant", "content": m.content})
            for idx, tc in enumerate(m.tool_calls):
                input_items.append(
                    {
                        "type": "function_call",
                        "call_id": tc.id or f"call_{idx}",
                        "name": tc.name,
                        "arguments": tc.arguments_raw
                        if tc.arguments_raw
                        else json.dumps(tc.arguments or {}, ensure_ascii=False),
                    }
                )
        elif m.role == "tool":
            input_items.append(
                {
                    "type": "function_call_output",
                    "call_id": m.tool_call_id or "call_0",
                    "output": m.content or "",
                }
            )
        else:
            input_items.append({"role": m.role, "content": m.content if m.content is not None else ""})

    payload: dict[str, Any] = {
        "model": request.model,
        "input": input_items,
        "stream": request.stream,
    }
    if instructions_parts:
        payload["instructions"] = "\n".join(instructions_parts)
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.max_tokens is not None:
        payload["max_output_tokens"] = request.max_tokens
    if request.response_format is not None:
        rf_type = request.response_format.get("type")
        if rf_type == "json_object":
            payload["text"] = {"format": {"type": "json_object"}}
        elif rf_type == "json_schema":
            js = request.response_format.get("json_schema") or {}
            payload["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": js.get("name", "structured_output"),
                    "schema": js.get("schema", {}),
                    "strict": js.get("strict", True),
                }
            }
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            }
            for t in request.tools
        ]
    if request.tool_choice is not None:
        payload["tool_choice"] = request.tool_choice
    return payload


def _parse_responses_usage(raw_usage: dict[str, Any] | None) -> UsageInfo:
    if not isinstance(raw_usage, dict):
        return UsageInfo(present=False)
    it_details = raw_usage.get("input_tokens_details") or {}
    cached = it_details.get("cached_tokens")
    if cached is None:
        cached = raw_usage.get("cached_tokens")
    return UsageInfo(
        present=True,
        input_tokens=raw_usage.get("input_tokens"),
        output_tokens=raw_usage.get("output_tokens"),
        total_tokens=raw_usage.get("total_tokens"),
        cached_tokens=cached,
        has_total_field="total_tokens" in raw_usage,
        raw_usage=raw_usage,
    )


def _check_error_contract(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    err = data.get("error")
    if not isinstance(err, dict):
        return False
    return isinstance(err.get("message"), str) and bool(err.get("message"))


def _extract_output_items(output: list[Any], event: TelemetryEvent) -> None:
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "message":
            contents = item.get("content") or []
            if isinstance(contents, list):
                for c in contents:
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                        text_parts.append(str(c.get("text") or ""))
        elif itype == "reasoning":
            summary = item.get("summary") or []
            if isinstance(summary, list):
                for s in summary:
                    if isinstance(s, dict):
                        reasoning_parts.append(str(s.get("text") or ""))
            if isinstance(item.get("text"), str):
                reasoning_parts.append(item["text"])
        elif itype == "function_call":
            args_raw = item.get("arguments") or ""
            parsed = safe_json_loads(args_raw) if isinstance(args_raw, str) else None
            event.tool_calls.append(
                ParsedToolCall(
                    id=str(item.get("call_id") or item.get("id") or ""),
                    name=str(item.get("name") or ""),
                    arguments_raw=args_raw if isinstance(args_raw, str) else json.dumps(args_raw),
                    arguments=parsed if isinstance(parsed, dict) else None,
                )
            )
    if text_parts:
        event.visible_text = "".join(text_parts)
    if reasoning_parts:
        event.reasoning_text = "".join(reasoning_parts)


class OpenAIResponsesAdapter(ProtocolAdapter):
    protocol = ProtocolName.OPENAI_RESPONSES

    async def send(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        api_key: str,
        request: CanonicalRequest,
        extra_headers: dict[str, str],
        timeout_s: float,
        run_id: str,
        role: str,
        suite: str,
        case_id: str,
        sub_key: str = "",
        repeat_idx: int = 0,
        expect_error_response: bool = False,
    ) -> TelemetryEvent:
        url = f"{normalize_base_url(base_url, suffix_v1=True)}/responses"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **extra_headers,
        }
        payload = _build_responses_payload(request)
        event = TelemetryEvent(
            run_id=run_id,
            protocol=self.protocol,
            role=role,
            suite=suite,
            case_id=case_id,
            sub_key=sub_key,
            repeat_idx=repeat_idx,
            is_stream=bool(payload.get("stream", False)),
            raw_request_json=json.dumps(payload, ensure_ascii=False),
            expect_error_response=expect_error_response,
        )

        t0 = time.perf_counter()
        try:
            if event.is_stream:
                await self._send_stream(client, url, headers, payload, timeout_s, t0, event)
            else:
                await self._send_non_stream(client, url, headers, payload, timeout_s, t0, event)
        except httpx.TimeoutException as exc:
            event.e2e_ms = (time.perf_counter() - t0) * 1000.0
            event.error_type = ErrorType.TIMEOUT
            event.error_message = str(exc) or "request timeout"
        except httpx.RequestError as exc:
            event.e2e_ms = (time.perf_counter() - t0) * 1000.0
            event.error_type = ErrorType.NETWORK_ERROR
            event.error_message = str(exc)

        if event.error_type == ErrorType.NONE and event.http_status and 200 <= event.http_status < 300:
            present, non_neg, total_ok, self_ok, reasons = audit_usage(
                event.usage, event.visible_text, event.tool_calls, self.protocol
            )
            event.usage_non_negative = non_neg
            event.usage_total_consistent = total_ok
            event.usage_self_consistent = self_ok
            event.usage_anomaly = not (present and non_neg and (total_ok is not False) and self_ok)
            event.usage_anomaly_reasons = reasons

            raw_u = event.usage.raw_usage or {}
            event.protocol_checks.update(
                {
                    "has_usage": present,
                    "usage_non_negative": non_neg,
                    "usage_total_consistent": bool(total_ok),
                    "usage_self_consistent": self_ok,
                    "responses_usage_io_naming": (
                        "input_tokens" in raw_u and "output_tokens" in raw_u
                    ),
                }
            )
            if not event.visible_text.strip() and not event.tool_calls and not expect_error_response:
                event.error_type = ErrorType.EMPTY_VISIBLE
                event.error_message = "2xx response without visible content or tool calls"
                event.protocol_checks["has_visible_content"] = False
            else:
                event.protocol_checks["has_visible_content"] = bool(
                    event.visible_text.strip() or event.tool_calls
                )
        return event

    async def _send_non_stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_s: float,
        t0: float,
        event: TelemetryEvent,
    ) -> None:
        resp = await client.post(url, headers=headers, json=payload, timeout=timeout_s)
        event.e2e_ms = (time.perf_counter() - t0) * 1000.0
        event.ttfb_ms = event.e2e_ms
        event.http_status = resp.status_code
        raw_text = resp.text
        event.raw_response_json = raw_text[:20000]
        data = safe_json_loads(raw_text)

        if resp.status_code >= 400:
            event.error_type = ErrorType.HTTP_ERROR
            event.error_message = f"HTTP {resp.status_code}"
            event.protocol_checks["error_contract"] = _check_error_contract(data)
            return

        if not isinstance(data, dict):
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Non-JSON response body"
            event.protocol_checks["response_parseable"] = False
            return

        event.protocol_checks["response_parseable"] = True
        event.response_id = data.get("id")
        event.response_model = data.get("model")
        status = data.get("status")
        incomplete_details = data.get("incomplete_details") or {}
        if status == "incomplete" and isinstance(incomplete_details, dict) and incomplete_details.get("reason"):
            event.finish_reason = str(incomplete_details["reason"])
        else:
            event.finish_reason = status

        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)
        event.protocol_checks["has_finish_reason"] = isinstance(status, str) and status in VALID_RESPONSES_STATUS

        output = data.get("output")
        event.protocol_checks["responses_output_array"] = isinstance(output, list)
        if isinstance(output, list):
            _extract_output_items(output, event)
        event.usage = _parse_responses_usage(data.get("usage"))
        event.protocol_checks["non_streaming"] = True

    async def _send_stream(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
        timeout_s: float,
        t0: float,
        event: TelemetryEvent,
    ) -> None:
        visible_parts: list[str] = []
        reasoning_parts: list[str] = []
        saw_completed = False
        parse_ok = True
        sse_count = 0
        raw_chunks: list[str] = []
        output_is_array = False
        current_event = ""

        async with client.stream("POST", url, headers=headers, json=payload, timeout=timeout_s) as resp:
            event.http_status = resp.status_code
            if resp.status_code >= 400:
                body_bytes = await resp.aread()
                event.e2e_ms = (time.perf_counter() - t0) * 1000.0
                event.ttfb_ms = event.e2e_ms
                raw_text = body_bytes.decode("utf-8", errors="replace")
                event.raw_response_json = raw_text[:20000]
                event.error_type = ErrorType.HTTP_ERROR
                event.error_message = f"HTTP {resp.status_code}"
                event.protocol_checks["error_contract"] = _check_error_contract(safe_json_loads(raw_text))
                return

            async for line in resp.aiter_lines():
                now_ms = (time.perf_counter() - t0) * 1000.0
                if event.ttfb_ms is None and line:
                    event.ttfb_ms = now_ms
                if not line:
                    current_event = ""
                    continue
                if line.startswith("event:"):
                    current_event = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                sse_count += 1
                if len(raw_chunks) < 50:
                    raw_chunks.append(f"{current_event}:{data_str[:380]}")
                if data_str == "[DONE]":
                    continue
                chunk = safe_json_loads(data_str)
                if not isinstance(chunk, dict):
                    parse_ok = False
                    continue

                ev_type = chunk.get("type") or current_event
                if ev_type == "response.created":
                    r = chunk.get("response") or {}
                    if isinstance(r, dict):
                        event.response_id = event.response_id or r.get("id")
                        event.response_model = event.response_model or r.get("model")
                elif ev_type == "response.output_text.delta":
                    delta = chunk.get("delta") or ""
                    if isinstance(delta, str) and delta:
                        if event.ttft_visible_ms is None:
                            event.ttft_visible_ms = now_ms
                        visible_parts.append(delta)
                elif ev_type == "response.reasoning_text.delta":
                    delta = chunk.get("delta") or ""
                    if isinstance(delta, str) and delta:
                        if event.ttft_reasoning_ms is None:
                            event.ttft_reasoning_ms = now_ms
                        reasoning_parts.append(delta)
                elif ev_type == "response.function_call_arguments.delta":
                    if event.ttft_visible_ms is None:
                        event.ttft_visible_ms = now_ms
                elif ev_type in ("response.completed", "response.incomplete"):
                    saw_completed = True
                    r = chunk.get("response") or chunk
                    if isinstance(r, dict):
                        event.response_id = event.response_id or r.get("id")
                        event.response_model = event.response_model or r.get("model")
                        status = r.get("status") or ("completed" if ev_type == "response.completed" else "incomplete")
                        event.finish_reason = status
                        out = r.get("output")
                        if isinstance(out, list):
                            output_is_array = True
                            _extract_output_items(out, event)
                        if isinstance(r.get("usage"), dict):
                            event.usage = _parse_responses_usage(r.get("usage"))

        event.e2e_ms = (time.perf_counter() - t0) * 1000.0
        event.raw_sse_events_count = sse_count
        event.raw_response_json = "\n".join(raw_chunks)[:20000]
        if visible_parts and not event.visible_text:
            event.visible_text = "".join(visible_parts)
        if reasoning_parts and not event.reasoning_text:
            event.reasoning_text = "".join(reasoning_parts)

        event.stream_terminated_cleanly = saw_completed and parse_ok
        event.protocol_checks["response_parseable"] = parse_ok and sse_count > 0
        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)
        event.protocol_checks["has_finish_reason"] = (
            isinstance(event.finish_reason, str) and event.finish_reason in VALID_RESPONSES_STATUS
        )
        event.protocol_checks["responses_output_array"] = output_is_array
        event.protocol_checks["stream_clean_end"] = bool(event.stream_terminated_cleanly)
        event.protocol_checks["streaming"] = bool(parse_ok and saw_completed)
        if not parse_ok:
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Invalid JSON chunk in Responses SSE stream"
