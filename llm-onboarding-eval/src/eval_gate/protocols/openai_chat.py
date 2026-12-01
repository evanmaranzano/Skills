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

VALID_OPENAI_FINISH_REASONS = {"stop", "length", "tool_calls", "content_filter", "function_call"}


def _build_chat_payload(request: CanonicalRequest) -> dict[str, Any]:
    if request.raw_override is not None:
        payload = dict(request.raw_override)
        payload.setdefault("model", request.model)
        return payload

    messages: list[dict[str, Any]] = []
    for m in request.messages:
        msg: dict[str, Any] = {"role": m.role}
        if m.role == "assistant" and m.tool_calls:
            msg["content"] = m.content or None
            msg["tool_calls"] = [
                {
                    "id": tc.id or f"call_{idx}",
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": tc.arguments_raw
                        if tc.arguments_raw
                        else json.dumps(tc.arguments or {}, ensure_ascii=False),
                    },
                }
                for idx, tc in enumerate(m.tool_calls)
            ]
        elif m.role == "tool":
            msg["content"] = m.content or ""
            if m.tool_call_id:
                msg["tool_call_id"] = m.tool_call_id
            if m.name:
                msg["name"] = m.name
        else:
            msg["content"] = m.content if m.content is not None else ""
        messages.append(msg)

    payload: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
        "stream": request.stream,
    }
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.max_tokens is not None:
        payload["max_tokens"] = request.max_tokens
    if request.max_completion_tokens is not None:
        payload["max_completion_tokens"] = request.max_completion_tokens
    if request.response_format is not None:
        payload["response_format"] = request.response_format
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in request.tools
        ]
    if request.tool_choice is not None:
        payload["tool_choice"] = request.tool_choice
    if request.stream:
        payload["stream_options"] = {"include_usage": True}
    return payload


def _parse_usage(raw_usage: dict[str, Any] | None) -> UsageInfo:
    if not isinstance(raw_usage, dict):
        return UsageInfo(present=False)
    pt_details = raw_usage.get("prompt_tokens_details") or {}
    cached = pt_details.get("cached_tokens")
    if cached is None:
        cached = raw_usage.get("cached_tokens")
    return UsageInfo(
        present=True,
        input_tokens=raw_usage.get("prompt_tokens"),
        output_tokens=raw_usage.get("completion_tokens"),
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


class OpenAIChatAdapter(ProtocolAdapter):
    protocol = ProtocolName.OPENAI_CHAT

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
        url = f"{normalize_base_url(base_url, suffix_v1=True)}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            **extra_headers,
        }
        payload = _build_chat_payload(request)
        raw_req_json = json.dumps(payload, ensure_ascii=False)
        event = TelemetryEvent(
            run_id=run_id,
            protocol=self.protocol,
            role=role,
            suite=suite,
            case_id=case_id,
            sub_key=sub_key,
            repeat_idx=repeat_idx,
            is_stream=bool(payload.get("stream", False)),
            raw_request_json=raw_req_json,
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

            event.protocol_checks.update(
                {
                    "has_usage": present,
                    "usage_non_negative": non_neg,
                    "usage_total_consistent": bool(total_ok),
                    "usage_self_consistent": self_ok,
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
        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Missing choices list"
            event.protocol_checks["has_finish_reason"] = False
            return

        choice0 = choices[0] if isinstance(choices[0], dict) else {}
        event.finish_reason = choice0.get("finish_reason")
        event.protocol_checks["has_finish_reason"] = (
            isinstance(event.finish_reason, str) and event.finish_reason in VALID_OPENAI_FINISH_REASONS
        )
        msg = choice0.get("message") or {}
        content = msg.get("content")
        event.visible_text = content if isinstance(content, str) else ""
        reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        event.reasoning_text = reasoning if isinstance(reasoning, str) else ""

        raw_tcs = msg.get("tool_calls") or []
        if isinstance(raw_tcs, list):
            for tc in raw_tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                args_raw = fn.get("arguments") or ""
                parsed_args = safe_json_loads(args_raw) if isinstance(args_raw, str) else None
                event.tool_calls.append(
                    ParsedToolCall(
                        id=str(tc.get("id") or ""),
                        name=str(fn.get("name") or ""),
                        arguments_raw=args_raw if isinstance(args_raw, str) else json.dumps(args_raw),
                        arguments=parsed_args if isinstance(parsed_args, dict) else None,
                    )
                )

        event.usage = _parse_usage(data.get("usage"))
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
        tc_acc: dict[int, dict[str, str]] = {}
        saw_done = False
        parse_ok = True
        sse_count = 0
        raw_chunks: list[str] = []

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
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                sse_count += 1
                if len(raw_chunks) < 50:
                    raw_chunks.append(data_str[:400])
                if data_str == "[DONE]":
                    saw_done = True
                    continue
                chunk = safe_json_loads(data_str)
                if not isinstance(chunk, dict):
                    parse_ok = False
                    continue

                if event.response_id is None and isinstance(chunk.get("id"), str):
                    event.response_id = chunk.get("id")
                if event.response_model is None and isinstance(chunk.get("model"), str):
                    event.response_model = chunk.get("model")
                if isinstance(chunk.get("usage"), dict):
                    event.usage = _parse_usage(chunk.get("usage"))

                choices = chunk.get("choices") or []
                if isinstance(choices, list) and choices:
                    c0 = choices[0] if isinstance(choices[0], dict) else {}
                    if c0.get("finish_reason") is not None:
                        event.finish_reason = c0.get("finish_reason")
                    delta = c0.get("delta") or {}
                    if isinstance(delta, dict):
                        r_tok = delta.get("reasoning_content") or delta.get("reasoning")
                        if isinstance(r_tok, str) and r_tok:
                            if event.ttft_reasoning_ms is None:
                                event.ttft_reasoning_ms = now_ms
                            reasoning_parts.append(r_tok)
                        c_tok = delta.get("content")
                        if isinstance(c_tok, str) and c_tok:
                            if event.ttft_visible_ms is None:
                                event.ttft_visible_ms = now_ms
                            visible_parts.append(c_tok)
                        tcs = delta.get("tool_calls") or []
                        if isinstance(tcs, list) and tcs:
                            if event.ttft_visible_ms is None:
                                event.ttft_visible_ms = now_ms
                            for tc_delta in tcs:
                                if not isinstance(tc_delta, dict):
                                    continue
                                idx = int(tc_delta.get("index", 0))
                                entry = tc_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                                if tc_delta.get("id"):
                                    entry["id"] = str(tc_delta["id"])
                                fn = tc_delta.get("function") or {}
                                if fn.get("name"):
                                    entry["name"] += str(fn["name"])
                                if fn.get("arguments"):
                                    entry["args"] += str(fn["arguments"])

        event.e2e_ms = (time.perf_counter() - t0) * 1000.0
        event.raw_sse_events_count = sse_count
        event.raw_response_json = "\n".join(raw_chunks)[:20000]
        event.visible_text = "".join(visible_parts)
        event.reasoning_text = "".join(reasoning_parts)
        for idx in sorted(tc_acc.keys()):
            item = tc_acc[idx]
            parsed = safe_json_loads(item["args"])
            event.tool_calls.append(
                ParsedToolCall(
                    id=item["id"],
                    name=item["name"],
                    arguments_raw=item["args"],
                    arguments=parsed if isinstance(parsed, dict) else None,
                )
            )
        event.stream_terminated_cleanly = saw_done and parse_ok
        event.protocol_checks["response_parseable"] = parse_ok and sse_count > 0
        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)
        event.protocol_checks["has_finish_reason"] = (
            isinstance(event.finish_reason, str) and event.finish_reason in VALID_OPENAI_FINISH_REASONS
        )
        event.protocol_checks["stream_clean_end"] = bool(event.stream_terminated_cleanly)
        event.protocol_checks["streaming"] = bool(parse_ok and saw_done)
        if not parse_ok:
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Invalid JSON chunk in SSE stream"
