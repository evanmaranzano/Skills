from __future__ import annotations

import asyncio
import statistics
from typing import Any

import httpx
from pydantic import BaseModel

from eval_gate.config import ProtocolEndpointConfig
from eval_gate.protocols import get_adapter
from eval_gate.protocols.base import CanonicalMessage, CanonicalRequest, ErrorType, ProtocolName


class StressLevelResult(BaseModel):
    concurrency: int
    total_requests: int
    success_requests: int
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    e2e_p90_ms: float | None = None
    tps: float | None = None
    goodput_rate: float = 0.0


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    idx = (len(ordered) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(ordered) - 1)
    frac = idx - lo
    return round(ordered[lo] * (1 - frac) + ordered[hi] * frac, 2)


def build_evalscope_perf_command(endpoint: ProtocolEndpointConfig, concurrency: int) -> list[str]:
    return [
        "evalscope",
        "perf",
        "--parallel",
        str(concurrency),
        "--number",
        str(max(concurrency * 2, 10)),
        "--model",
        endpoint.model,
        "--url",
        f"{endpoint.base_url.rstrip('/')}/chat/completions",
        "--api",
        "openai",
    ]


async def run_stress_sweep(
    client: httpx.AsyncClient,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    concurrency_levels: list[int],
    ttft_slo_ms: float = 10000.0,
    e2e_slo_ms: float = 60000.0,
    max_tokens: int = 64,
    stop_on_collapse: bool = True,
) -> list[StressLevelResult]:
    """Run concurrency sweep measuring TTFT, E2E P90, TPS, and SLO Goodput."""
    adapter = get_adapter(protocol)
    api_key = endpoint.resolve_api_key()
    results: list[StressLevelResult] = []

    for conc in concurrency_levels:
        n_req = max(conc * 2, 4)
        sem = asyncio.Semaphore(conc)

        async def _one(idx: int) -> Any:
            async with sem:
                req = CanonicalRequest(
                    model=endpoint.model,
                    messages=[
                        CanonicalMessage(
                            role="user",
                            content="请简要列出网关高可用的 3 个关键指标，每条不超过 10 字。",
                        )
                    ],
                    temperature=0.0,
                    max_tokens=max_tokens,
                    stream=True,
                )
                return await adapter.send(
                    client=client,
                    base_url=endpoint.base_url,
                    api_key=api_key,
                    request=req,
                    extra_headers=endpoint.extra_headers,
                    timeout_s=endpoint.timeout_s,
                    run_id=run_id,
                    role="stress",
                    suite="stress_sweep",
                    case_id=f"STRESS_c{conc}_{idx}",
                )

        events = await asyncio.gather(*[_one(i) for i in range(n_req)])
        ok_events = [e for e in events if e.error_type == ErrorType.NONE]
        ttfts = [e.ttft_visible_ms for e in ok_events if e.ttft_visible_ms is not None]
        e2es = [e.e2e_ms for e in ok_events]
        total_out = sum(e.usage.output_tokens or 0 for e in ok_events)
        total_s = sum(e.e2e_ms for e in ok_events) / 1000.0
        goodput = sum(
            1
            for e in ok_events
            if e.ttft_visible_ms is not None
            and e.ttft_visible_ms <= ttft_slo_ms
            and e.e2e_ms <= e2e_slo_ms
        )
        results.append(
            StressLevelResult(
                concurrency=conc,
                total_requests=n_req,
                success_requests=len(ok_events),
                ttft_p50_ms=_percentile(ttfts, 0.50) if ttfts else None,
                ttft_p95_ms=_percentile(ttfts, 0.95) if ttfts else None,
                e2e_p90_ms=_percentile(e2es, 0.90) if e2es else None,
                tps=round(total_out / total_s, 1) if total_s > 0 else None,
                goodput_rate=round(goodput / n_req, 4) if n_req else 0.0,
            )
        )
        if stop_on_collapse and n_req > 0 and (len(ok_events) / n_req) < 0.5:
            break
    return results
