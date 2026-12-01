from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from eval_gate.protocols.base import ProtocolName


class ProtocolEndpointConfig(BaseModel):
    enabled: bool = True
    label: str
    base_url: str
    api_key_env: str = "OPENAI_API_KEY"
    api_key: str | None = None
    model: str
    timeout_s: float = 150.0
    extra_headers: dict[str, str] = Field(default_factory=dict)

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        return os.environ.get(self.api_key_env, "sk-mock-key")


class PricingConfig(BaseModel):
    currency: str = "元"
    input_per_million: float = 0.0
    cached_input_per_million: float = 0.0
    output_per_million: float = 0.0


class ExecutionConfig(BaseModel):
    concurrency: int = 6
    stability_repeat_k: int = 3
    temperature: float = 0.0
    max_tokens_override: int | None = 65536
    auto_fallback_max_tokens: bool = True
    enable_safety: bool = True
    enable_stress: bool = False
    stress_concurrency_levels: list[int] = Field(default_factory=lambda: [1, 4, 8, 16, 32, 64, 100])
    stress_ttft_slo_ms: float = 10000.0
    stress_e2e_slo_ms: float = 60000.0
    cache_wait_seconds: float = 1.0


class PerfConfig(BaseModel):
    """Capacity (stress_v2) and long-dialogue prompt-cache (cache18) settings."""

    concurrency_levels: list[int] = Field(default_factory=lambda: [1, 4, 8, 16, 32, 64, 100])
    stress_max_tokens: int = 2048
    request_timeout_s: float = 180.0
    ttft_slo_ms: float = 10000.0
    e2e_slo_ms: float = 60000.0
    level_cooldown_s: float = 15.0
    success_rate_floor: float = 0.5
    error_budget_ratio: float = 0.10
    error_budget_min: int = 2
    slow_model_ttft_p50_ms: float = 60000.0
    fatal_error_codes: list[int | str] = Field(default_factory=lambda: [5006])
    cache_turns: int = 18
    cache_sessions: int = 2
    cache_first_prompt_tokens: float = 2800.0
    cache_turn_growth_tokens: float = 3150.0
    cache_prompt_cap_tokens: float = 60000.0
    cache_max_tokens: int = 1024
    cache_turn_wait_s: float = 15.0
    cache_temperature: float = 0.0
    cache_gate_first: bool = True


class ProviderConfig(BaseModel):
    target_model: str
    provider_name: str = "default-vendor"
    primary_protocol: ProtocolName = ProtocolName.OPENAI_CHAT
    protocols: dict[ProtocolName, ProtocolEndpointConfig]
    pricing: PricingConfig = Field(default_factory=PricingConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    perf: PerfConfig = Field(default_factory=PerfConfig)

    def enabled_protocols(self) -> list[ProtocolName]:
        ordered: list[ProtocolName] = []
        if (
            self.primary_protocol in self.protocols
            and self.protocols[self.primary_protocol].enabled
        ):
            ordered.append(self.primary_protocol)
        for proto, cfg in self.protocols.items():
            if proto != self.primary_protocol and cfg.enabled:
                ordered.append(proto)
        return ordered


class GateThreshold(BaseModel):
    min: float | None = None
    max: float | None = None
    min_valid_cases: int | None = None
    must_pass: bool = False
    mode: str = "gated"  # gated | display_only
    warn_below: float | None = None
    repeat_k: int | None = None
    backend: str | None = None


class DriftThresholds(BaseModel):
    protocol_compliance_drop_p0: float = 0.001
    success_rate_drop_p1: float = 0.05
    empty_reply_rate_spike_p1: float = 0.05
    e2e_p90_ratio_p1: float = 1.30
    ttft_p95_ratio_p1: float = 1.50
    usage_anomaly_rate_p1: float = 0.001
    cache_hit_drop_to_zero_p1: bool = True
    baseline_consistency_drop_p1: float = 0.15


class GatePolicyConfig(BaseModel):
    version: str = "1.0"
    gates: dict[str, Any] = Field(default_factory=dict)
    drift_thresholds: DriftThresholds = Field(default_factory=DriftThresholds)


def load_yaml(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_provider_config(path: str | Path) -> ProviderConfig:
    return ProviderConfig.model_validate(load_yaml(path))


def load_gate_policy(path: str | Path) -> GatePolicyConfig:
    return GatePolicyConfig.model_validate(load_yaml(path))


def load_capability_matrix(path: str | Path | None = None) -> dict[str, Any]:
    if path is None:
        default_path = Path(__file__).resolve().parents[2] / "configs" / "capability_matrix.yaml"
        path = default_path
    return load_yaml(path)
