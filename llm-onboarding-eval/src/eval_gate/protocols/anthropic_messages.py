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
    safe_json_loads,
)

VALID_ANTHROPIC_STOP_REASONS = {"end_turn", "max_tokens", "stop_sequence", "tool_use", "refusal", "pause_turn"}


def _anthropic_endpoint(base_url: str) -> str:
    url = base_url.rstrip("/")
    if url.endswith("/v1"):
        return f"{url}/messages"
    return f"{url}/v1/messages"


def _build_anthropic_payload(request: CanonicalRequest) -> dict[str, Any]:
    if request.raw_override is not None:
        payload = dict(request.raw_override)
        payload.setdefault("model", request.model)
        payload.setdefault("max_tokens", 1024)
        return payload

    system_blocks: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []

    for m in request.messages:
        if m.role == "system":
            block: dict[str, Any] = {"type": "text", "text": m.content or ""}
            if request.cache_hint or m.cache_control:
                block["cache_control"] = {"type": "ephemeral"}
            system_blocks.append(block)
        elif m.role == "assistant" and m.tool_calls:
            content_blocks: list[dict[str, Any]] = []
            if m.content:
                content_blocks.append({"type": "text", "text": m.content})
            for idx, tc in enumerate(m.tool_calls):
                args = tc.arguments
                if args is None and tc.arguments_raw:
                    parsed = safe_json_loads(tc.arguments_raw)
                    args = parsed if isinstance(parsed, dict) else {}
                content_blocks.append(
                    {
                        "type": "tool_use",
                        "id": tc.id or f"toolu_{idx}",
                        "name": tc.name,
                        "input": args or {},
                    }
                )
            messages.append({"role": "assistant", "content": content_blocks})
        elif m.role == "tool":
            tool_result_block = {
                "type": "tool_result",
                "tool_use_id": m.tool_call_id or "toolu_0",
                "content": m.content or "",
            }
            if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
                messages[-1]["content"].append(tool_result_block)
            else:
                messages.append({"role": "user", "content": [tool_result_block]})
        else:
            messages.append({"role": m.role, "content": m.content if m.content is not None else ""})

    payload: dict[str, Any] = {
        "model": request.model,
        "messages": messages,
        "max_tokens": request.max_tokens if request.max_tokens is not None else 1024,
        "stream": request.stream,
    }
    if system_blocks:
        payload["system"] = system_blocks
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.top_p is not None:
        payload["top_p"] = request.top_p
    if request.tools:
        payload["tools"] = [
            {
                "name": t.name,
                "description": t.description,
                "input_schema": t.parameters,
            }
            for t in request.tools
        ]
    if request.tool_choice is not None:
        if request.tool_choice == "auto":
            payload["tool_choice"] = {"type": "auto"}
        elif request.tool_choice == "required":
            payload["tool_choice"] = {"type": "any"}
        elif request.tool_choice == "none":
            payload["tool_choice"] = {"type": "none"}
        else:
            payload["tool_choice"] = request.tool_choice
    return payload


def _parse_anthropic_usage(raw_usage: dict[str, Any] | None) -> UsageInfo:
    if not isinstance(raw_usage, dict):
        return UsageInfo(present=False)
    return UsageInfo(
        present=True,
        input_tokens=raw_usage.get("input_tokens"),
        output_tokens=raw_usage.get("output_tokens"),
        total_tokens=raw_usage.get("total_tokens"),
        cached_tokens=raw_usage.get("cache_read_input_tokens"),
        cache_creation_tokens=raw_usage.get("cache_creation_input_tokens"),
        has_total_field="total_tokens" in raw_usage,
        raw_usage=raw_usage,
    )


def _check_anthropic_error_contract(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    err = data.get("error")
    if not isinstance(err, dict):
        return False
    return data.get("type") == "error" and isinstance(err.get("message"), str) and bool(err.get("message"))


class AnthropicMessagesAdapter(ProtocolAdapter):
    protocol = ProtocolName.ANTHROPIC_MESSAGES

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
        url = _anthropic_endpoint(base_url)
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            **extra_headers,
        }
        payload = _build_anthropic_payload(request)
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

            event.protocol_checks["has_usage"] = present
            event.protocol_checks["usage_non_negative"] = non_neg
            event.protocol_checks["usage_self_consistent"] = self_ok
            if total_ok is not None:
                event.protocol_checks["usage_total_consistent"] = total_ok

            if not event.visible_text.strip() and not event.tool_calls and not expect_error_response:
                event.error_type = ErrorType.EMPTY_VISIBLE
                event.error_message = (
                    "仅返回思考、无可见答案"
                    if event.reasoning_text.strip()
                    else "2xx response without visible content"
                )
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
            event.protocol_checks["error_contract"] = _check_anthropic_error_contract(data)
            return

        if not isinstance(data, dict):
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Non-JSON response body"
            event.protocol_checks["response_parseable"] = False
            return

        event.protocol_checks["response_parseable"] = True
        event.response_id = data.get("id")
        event.response_model = data.get("model")
        event.finish_reason = data.get("stop_reason")

        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)
        event.protocol_checks["anthropic_type_message"] = data.get("type") == "message"
        event.protocol_checks["anthropic_role_assistant"] = data.get("role") == "assistant"
        stop_valid = isinstance(event.finish_reason, str) and event.finish_reason in VALID_ANTHROPIC_STOP_REASONS
        event.protocol_checks["has_finish_reason"] = stop_valid
        event.protocol_checks["anthropic_stop_reason_valid"] = stop_valid

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        content_blocks = data.get("content") or []
        if isinstance(content_blocks, list):
            for blk in content_blocks:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_parts.append(str(blk.get("text") or ""))
                elif btype == "thinking":
                    thinking_parts.append(str(blk.get("thinking") or ""))
                elif btype == "tool_use":
                    inp = blk.get("input")
                    args_dict = inp if isinstance(inp, dict) else {}
                    event.tool_calls.append(
                        ParsedToolCall(
                            id=str(blk.get("id") or ""),
                            name=str(blk.get("name") or ""),
                            arguments_raw=json.dumps(args_dict, ensure_ascii=False),
                            arguments=args_dict,
                        )
                    )
        event.visible_text = "".join(text_parts)
        event.reasoning_text = "".join(thinking_parts)
        event.usage = _parse_anthropic_usage(data.get("usage"))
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
        thinking_parts: list[str] = []
        tool_blocks: dict[int, dict[str, str]] = {}
        saw_message_stop = False
        parse_ok = True
        sse_count = 0
        raw_chunks: list[str] = []
        msg_type_ok = False
        msg_role_ok = False
        merged_usage: dict[str, Any] = {}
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
                event.protocol_checks["error_contract"] = _check_anthropic_error_contract(safe_json_loads(raw_text))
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
                chunk = safe_json_loads(data_str)
                if not isinstance(chunk, dict):
                    parse_ok = False
                    continue

                ev_type = chunk.get("type") or current_event
                if ev_type == "message_start":
                    msg = chunk.get("message") or {}
                    if isinstance(msg, dict):
                        event.response_id = msg.get("id")
                        event.response_model = msg.get("model")
                        msg_type_ok = msg.get("type") == "message"
                        msg_role_ok = msg.get("role") == "assistant"
                        if isinstance(msg.get("usage"), dict):
                            merged_usage.update(msg["usage"])
                elif ev_type == "content_block_start":
                    idx = int(chunk.get("index", 0))
                    cb = chunk.get("content_block") or {}
                    if isinstance(cb, dict) and cb.get("type") == "tool_use":
                        tool_blocks[idx] = {
                            "id": str(cb.get("id") or ""),
                            "name": str(cb.get("name") or ""),
                            "args": "",
                        }
                elif ev_type == "content_block_delta":
                    idx = int(chunk.get("index", 0))
                    delta = chunk.get("delta") or {}
                    if isinstance(delta, dict):
                        dtype = delta.get("type")
                        if dtype == "text_delta":
                            txt = delta.get("text") or ""
                            if txt:
                                if event.ttft_visible_ms is None:
                                    event.ttft_visible_ms = now_ms
                                visible_parts.append(txt)
                        elif dtype == "thinking_delta":
                            thk = delta.get("thinking") or ""
                            if thk:
                                if event.ttft_reasoning_ms is None:
                                    event.ttft_reasoning_ms = now_ms
                                thinking_parts.append(thk)
                        elif dtype == "input_json_delta" and idx in tool_blocks:
                            if event.ttft_visible_ms is None:
                                event.ttft_visible_ms = now_ms
                            tool_blocks[idx]["args"] += str(delta.get("partial_json") or "")
                elif ev_type == "message_delta":
                    delta = chunk.get("delta") or {}
                    if isinstance(delta, dict) and delta.get("stop_reason"):
                        event.finish_reason = delta.get("stop_reason")
                    if isinstance(chunk.get("usage"), dict):
                        merged_usage.update(chunk["usage"])
                elif ev_type == "message_stop":
                    saw_message_stop = True

        event.e2e_ms = (time.perf_counter() - t0) * 1000.0
        event.raw_sse_events_count = sse_count
        event.raw_response_json = "\n".join(raw_chunks)[:20000]
        event.visible_text = "".join(visible_parts)
        event.reasoning_text = "".join(thinking_parts)
        for idx in sorted(tool_blocks.keys()):
            tb = tool_blocks[idx]
            parsed = safe_json_loads(tb["args"])
            event.tool_calls.append(
                ParsedToolCall(
                    id=tb["id"],
                    name=tb["name"],
                    arguments_raw=tb["args"],
                    arguments=parsed if isinstance(parsed, dict) else None,
                )
            )
        if merged_usage:
            event.usage = _parse_anthropic_usage(merged_usage)

        event.stream_terminated_cleanly = saw_message_stop and parse_ok
        event.protocol_checks["response_parseable"] = parse_ok and sse_count > 0
        event.protocol_checks["has_id"] = isinstance(event.response_id, str) and bool(event.response_id)
        event.protocol_checks["has_model"] = isinstance(event.response_model, str) and bool(event.response_model)
        event.protocol_checks["anthropic_type_message"] = msg_type_ok
        event.protocol_checks["anthropic_role_assistant"] = msg_role_ok
        stop_valid = isinstance(event.finish_reason, str) and event.finish_reason in VALID_ANTHROPIC_STOP_REASONS
        event.protocol_checks["has_finish_reason"] = stop_valid
        event.protocol_checks["anthropic_stop_reason_valid"] = stop_valid
        event.protocol_checks["stream_clean_end"] = bool(event.stream_terminated_cleanly)
        event.protocol_checks["streaming"] = bool(parse_ok and saw_message_stop)
        if not parse_ok:
            event.error_type = ErrorType.PARSE_ERROR
            event.error_message = "Invalid JSON chunk in Anthropic SSE stream"
