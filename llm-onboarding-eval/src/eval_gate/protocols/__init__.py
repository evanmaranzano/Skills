"""Native three-protocol wire adapters (no third-party SDK masking)."""

from eval_gate.protocols.anthropic_messages import AnthropicMessagesAdapter
from eval_gate.protocols.base import (
    CanonicalMessage,
    CanonicalRequest,
    ErrorType,
    ParsedToolCall,
    ProtocolAdapter,
    ProtocolName,
    TelemetryEvent,
    ToolDef,
    UsageInfo,
    audit_usage,
)
from eval_gate.protocols.openai_chat import OpenAIChatAdapter
from eval_gate.protocols.openai_responses import OpenAIResponsesAdapter


def get_adapter(protocol: ProtocolName) -> ProtocolAdapter:
    if protocol == ProtocolName.OPENAI_CHAT:
        return OpenAIChatAdapter()
    if protocol == ProtocolName.ANTHROPIC_MESSAGES:
        return AnthropicMessagesAdapter()
    if protocol == ProtocolName.OPENAI_RESPONSES:
        return OpenAIResponsesAdapter()
    raise ValueError(f"Unsupported protocol: {protocol}")


__all__ = [
    "AnthropicMessagesAdapter",
    "CanonicalMessage",
    "CanonicalRequest",
    "ErrorType",
    "OpenAIChatAdapter",
    "OpenAIResponsesAdapter",
    "ParsedToolCall",
    "ProtocolAdapter",
    "ProtocolName",
    "TelemetryEvent",
    "ToolDef",
    "UsageInfo",
    "audit_usage",
    "get_adapter",
]
