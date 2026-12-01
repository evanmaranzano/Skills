from __future__ import annotations

import json
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum
from typing import Any

import httpx
from pydantic import BaseModel, Field


class ProtocolName(str, Enum):
    OPENAI_CHAT = "openai_chat"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    OPENAI_RESPONSES = "openai_responses"


class ErrorType(str, Enum):
    NONE = "none"
    HTTP_ERROR = "http_error"
    TIMEOUT = "timeout"
    PARSE_ERROR = "parse_error"
    EMPTY_VISIBLE = "empty_visible"
    NETWORK_ERROR = "network_error"


class ToolDef(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]


class ParsedToolCall(BaseModel):
    id: str = ""
    name: str
    arguments_raw: str = ""
    arguments: dict[str, Any] | None = None


class CanonicalMessage(BaseModel):
    role: str  # system | user | assistant | tool
    content: str | None = ""
    tool_calls: list[ParsedToolCall] = Field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    cache_control: bool = False


class CanonicalRequest(BaseModel):
    model: str
    messages: list[CanonicalMessage] = Field(default_factory=list)
    temperature: float | None = 0.0
    top_p: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    stream: bool = False
    response_format: dict[str, Any] | None = None
    tools: list[ToolDef] = Field(default_factory=list)
    tool_choice: str | dict[str, Any] | None = None  # auto | required | none
    cache_hint: bool = False
    raw_override: dict[str, Any] | None = None


class UsageInfo(BaseModel):
    present: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    cache_creation_tokens: int | None = None
    has_total_field: bool = False
    raw_usage: dict[str, Any] | None = None


class TelemetryEvent(BaseModel):
    run_id: str
    event_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    protocol: ProtocolName
    role: str = "primary"  # primary | secondary
    suite: str
    case_id: str
    sub_key: str = ""
    repeat_idx: int = 0
    is_stream: bool = False
    request_ts: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    http_status: int | None = None
    error_type: ErrorType = ErrorType.NONE
    error_message: str = ""

    ttfb_ms: float | None = None
    ttft_reasoning_ms: float | None = None
    ttft_visible_ms: float | None = None
    e2e_ms: float = 0.0

    response_id: str | None = None
    response_model: str | None = None
    visible_text: str = ""
    reasoning_text: str = ""
    tool_calls: list[ParsedToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    stream_terminated_cleanly: bool | None = None

    usage: UsageInfo = Field(default_factory=UsageInfo)
    usage_non_negative: bool | None = None
    usage_total_consistent: bool | None = None
    usage_self_consistent: bool | None = None
    usage_anomaly: bool = False
    usage_anomaly_reasons: list[str] = Field(default_factory=list)

    protocol_checks: dict[str, bool] = Field(default_factory=dict)
    raw_request_json: str = ""
    raw_response_json: str = ""
    raw_sse_events_count: int = 0
    expect_error_response: bool = False


def audit_usage(
    usage: UsageInfo,
    visible_text: str,
    tool_calls: list[ParsedToolCall],
    protocol: ProtocolName,
) -> tuple[bool, bool, bool | None, bool, list[str]]:
    """Verify usage completeness, non-negativity, arithmetic consistency, and output coherence."""
    reasons: list[str] = []
    if not usage.present:
        reasons.append("missing_usage")
        return False, False, (None if protocol == ProtocolName.ANTHROPIC_MESSAGES else False), False, reasons

    nums = [
        v
        for v in (
            usage.input_tokens,
            usage.output_tokens,
            usage.total_tokens,
            usage.cached_tokens,
            usage.cache_creation_tokens,
        )
        if v is not None
    ]
    non_negative = all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in nums)
    if usage.input_tokens is None or usage.output_tokens is None:
        non_negative = False
        reasons.append("missing_input_or_output_tokens")
    elif not non_negative:
        reasons.append("negative_or_non_int_usage")

    total_consistent: bool | None
    if protocol == ProtocolName.ANTHROPIC_MESSAGES and not usage.has_total_field:
        total_consistent = None
    else:
        if (
            usage.total_tokens is not None
            and usage.input_tokens is not None
            and usage.output_tokens is not None
        ):
            total_consistent = usage.input_tokens + usage.output_tokens == usage.total_tokens
            if not total_consistent:
                reasons.append(
                    f"total_mismatch:{usage.input_tokens}+{usage.output_tokens}!={usage.total_tokens}"
                )
        else:
            total_consistent = False
            reasons.append("missing_total_tokens")

    self_consistent = True
    if not non_negative:
        self_consistent = False
    # Anthropic reports uncached input only; its prompt total adds cache reads/writes.
    if protocol == ProtocolName.ANTHROPIC_MESSAGES:
        prompt_total = (
            (usage.input_tokens or 0)
            + (usage.cached_tokens or 0)
            + (usage.cache_creation_tokens or 0)
        )
    else:
        prompt_total = usage.input_tokens
    if (
        usage.cached_tokens is not None
        and usage.input_tokens is not None
        and usage.cached_tokens > prompt_total
    ):
        self_consistent = False
        reasons.append(f"cached_gt_input:{usage.cached_tokens}>{prompt_total}")

    has_output = bool(visible_text.strip()) or len(tool_calls) > 0
    if has_output and (usage.output_tokens is None or usage.output_tokens <= 0):
        self_consistent = False
        reasons.append("non_empty_output_but_zero_output_tokens")

    return True, non_negative, total_consistent, self_consistent, reasons


def normalize_base_url(base_url: str, suffix_v1: bool = True) -> str:
    url = base_url.rstrip("/")
    if suffix_v1 and not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


def safe_json_loads(raw: str) -> Any | None:
    try:
        return json.loads(raw)
    except Exception:
        return None


class ProtocolAdapter(ABC):
    protocol: ProtocolName

    @abstractmethod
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
        raise NotImplementedError
