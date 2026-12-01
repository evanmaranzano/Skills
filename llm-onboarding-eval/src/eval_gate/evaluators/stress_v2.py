"""stress_v2: guarded concurrency sweep with per-request samples.

Semantics (kept identical to the archived 2026-12-01 run):
  * levels 1/4/8/16/32/64/100, n_req = max(2 x concurrency, 4)
  * max_tokens 2048, whole-request deadline 180s, no retry
  * a 2xx stream missing its end marker is a failed sample (shared v2 judgment);
    reasoning-only clean streams count as transport success, never Goodput
  * Goodput = share of ALL sent requests with visible TTFT <= 10s AND E2E <= 60s
  * stop-loss: success < 50%, or 429+5xx >= max(2, 10% of requests), or
    visible TTFT P50 > 60s (from c=4)
  * a configured fatal vendor code stops the sweep immediately
  * 15s cooldown between levels; models are always run one at a time
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from eval_gate.config import ProtocolEndpointConfig
from eval_gate.evaluators.perf_common import (
    STRESS_PROMPT,
    compute_stable_concurrency,
    event_to_stress_sample,
    fatal_code_hit,
    sanitize_error_text,
    summarize_stress_level,
    utc_now_iso,
    write_json,
)
from eval_gate.protocols import get_adapter
from eval_gate.protocols.base import (
    CanonicalMessage,
    CanonicalRequest,
    ErrorType,
    ProtocolName,
    TelemetryEvent,
)


@dataclass
class StressV2Options:
    levels: list[int] = field(default_factory=lambda: [1, 4, 8, 16, 32, 64, 100])
    max_tokens: int = 2048
    timeout_s: float = 180.0
    ttft_slo_ms: float = 10000.0
    e2e_slo_ms: float = 60000.0
    cooldown_s: float = 15.0
    success_rate_floor: float = 0.5
    error_budget_ratio: float = 0.10
    error_budget_min: int = 2
    slow_ttft_p50_ms: float = 60000.0
    fatal_error_codes: list[int | str] = field(default_factory=list)


def _synthetic_event(
    run_id: str,
    protocol: ProtocolName,
    conc: int,
    idx: int,
    error_type: ErrorType,
    message: str,
    e2e_ms: float,
) -> TelemetryEvent:
    return TelemetryEvent(
        run_id=run_id,
        protocol=protocol,
        role="stress",
        suite="stress_sweep_v2",
        case_id=f"STRESS_c{conc}_{idx}",
        is_stream=True,
        error_type=error_type,
        error_message=message,
        e2e_ms=e2e_ms,
    )


def _stop_reason(
    stats: dict[str, Any],
    fatal: dict[str, Any] | None,
    options: StressV2Options,
) -> str | None:
    conc = stats["concurrency"]
    if fatal is not None:
        return f"fatal error code {fatal.get('error_code')} at concurrency {conc} (HTTP {fatal.get('status')})"
    if stats["success_rate"] is not None and stats["success_rate"] < options.success_rate_floor:
        return (
            f"success rate {stats['success_rate']:.0%} < {options.success_rate_floor:.0%} "
            f"at concurrency {conc} ({stats['success_requests']}/{stats['total_requests']})"
        )
    bad = stats["count_429"] + stats["count_5xx"]
    budget = max(options.error_budget_min, math.ceil(options.error_budget_ratio * stats["total_requests"]))
    if bad >= budget:
        return (
            f"429/5xx >= max({options.error_budget_min},{options.error_budget_ratio:.0%}) "
            f"at concurrency {conc} ({stats['count_429']} 429, {stats['count_5xx']} 5xx "
            f"of {stats['total_requests']})"
        )
    if (
        conc >= 4
        and stats["ttft_p50_ms"] is not None
        and stats["ttft_p50_ms"] > options.slow_ttft_p50_ms
    ):
        return (
            f"very slow model: visible TTFT P50 {stats['ttft_p50_ms']:.0f}ms > "
            f"{options.slow_ttft_p50_ms:.0f}ms at concurrency {conc}"
        )
    return None


async def run_stress_v2(
    client: httpx.AsyncClient,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    slug: str,
    options: StressV2Options,
    out_path: Path,
) -> dict[str, Any]:
    adapter = get_adapter(protocol)
    api_key = endpoint.resolve_api_key()
    doc: dict[str, Any] = {
        "stage": "stress_v2",
        "run_id": run_id,
        "slug": slug,
        "model": endpoint.model,
        "protocol": protocol.value,
        "base_url": endpoint.base_url,
        "prompt": STRESS_PROMPT,
        "max_tokens": options.max_tokens,
        "timeout_s": options.timeout_s,
        "goodput_definition": (
            f"visible TTFT <= {options.ttft_slo_ms:.0f}ms AND E2E <= {options.e2e_slo_ms:.0f}ms; "
            "denominator = all sent requests"
        ),
        "stop_loss": {
            "success_rate_floor": options.success_rate_floor,
            "error_budget": f"max({options.error_budget_min}, {options.error_budget_ratio:.0%})",
            "slow_model_ttft_p50_ms": options.slow_ttft_p50_ms,
            "fatal_error_codes": list(options.fatal_error_codes),
        },
        "levels_requested": list(options.levels),
        "levels": [],
        "stopped_reason": None,
        "levels_not_run": [],
        "started_at": utc_now_iso(),
    }

    for idx, conc in enumerate(options.levels):
        n_req = max(2 * conc, 4)
        sem = asyncio.Semaphore(conc)
        abort = asyncio.Event()

        async def _one(request_idx: int, _conc: int = conc) -> dict[str, Any] | None:
            if abort.is_set():
                return None
            async with sem:
                if abort.is_set():
                    return None
                req = CanonicalRequest(
                    model=endpoint.model,
                    messages=[CanonicalMessage(role="user", content=STRESS_PROMPT)],
                    temperature=0.0,
                    max_tokens=options.max_tokens,
                    stream=True,
                )
                try:
                    ev = await asyncio.wait_for(
                        adapter.send(
                            client=client,
                            base_url=endpoint.base_url,
                            api_key=api_key,
                            request=req,
                            extra_headers=endpoint.extra_headers,
                            timeout_s=options.timeout_s,
                            run_id=run_id,
                            role="stress",
                            suite="stress_sweep_v2",
                            case_id=f"STRESS_c{_conc}_{request_idx}",
                        ),
                        timeout=options.timeout_s,
                    )
                except asyncio.TimeoutError:
                    ev = _synthetic_event(
                        run_id,
                        protocol,
                        _conc,
                        request_idx,
                        ErrorType.TIMEOUT,
                        f"overall deadline {options.timeout_s:.0f}s",
                        options.timeout_s * 1000.0,
                    )
                except Exception as exc:  # noqa: BLE001 - a driver failure must be recorded, not hidden
                    ev = _synthetic_event(
                        run_id,
                        protocol,
                        _conc,
                        request_idx,
                        ErrorType.NETWORK_ERROR,
                        sanitize_error_text(f"{type(exc).__name__}: {exc}", api_key, 160),
                        0.0,
                    )
                sample = event_to_stress_sample(ev, request_idx, api_key)
                if fatal_code_hit(sample.get("error_code"), options.fatal_error_codes):
                    abort.set()
                return sample

        results = await asyncio.gather(*[_one(i) for i in range(n_req)])
        samples = [s for s in results if s is not None]
        stats = summarize_stress_level(
            conc=conc,
            planned=n_req,
            samples=samples,
            ttft_slo_ms=options.ttft_slo_ms,
            e2e_slo_ms=options.e2e_slo_ms,
        )
        doc["levels"].append(stats)
        write_json(out_path, doc)

        fatal = next(
            (s for s in samples if fatal_code_hit(s.get("error_code"), options.fatal_error_codes)),
            None,
        )
        reason = _stop_reason(stats, fatal, options)
        if reason:
            doc["stopped_reason"] = reason
            doc["levels_not_run"] = list(options.levels[idx + 1 :])
            write_json(out_path, doc)
            break
        if options.cooldown_s > 0 and idx < len(options.levels) - 1:
            await asyncio.sleep(options.cooldown_s)

    doc["stable_concurrency"] = compute_stable_concurrency(doc["levels"])
    doc["finished_at"] = utc_now_iso()
    write_json(out_path, doc)
    return doc
