"""cache18: 2 independent sessions x 18 turns of streaming prompt-cache probing.

Semantics (kept identical to the archived 2026-12-01 run):
  * first prompt ~2.8K tokens, ~+3.15K per turn, final prompt <= 60K
  * max_tokens 1024, temperature 0, streaming, 15s between turns
  * every session starts with a run+session-unique prefix (turn 1 is cold)
  * hit rate = sum(cached_tokens) / sum(prompt_tokens), only over samples that
    returned both, with prompt > 0, 0 <= cached <= prompt and completion >= 0;
    a missing cache field is "not returned", never 0%, and an anomalous usage
    sample (negative output/input, cached out of range) is kept raw but excluded
    from the hit rate and from max_context_tokens
  * stream completeness is checked with the same judgment as stress_v2: a 2xx
    stream missing its end marker is a failed sample, never a success
  * 429 gets a bounded 15s/30s backoff (counted, never hidden); a configured
    fatal vendor code on any HTTP error stops the model immediately
  * any failed turn stops the current session and that model's remaining
    sessions (the stable prefix is broken); other models continue
  * the first model's calibration request gates the remaining models
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from eval_gate.config import ProtocolEndpointConfig
from eval_gate.evaluators.perf_common import (
    VALUE_ANOMALY_KEYS,
    _percentile,
    calibration_usable,
    estimate_tokens,
    extract_error_code,
    fatal_code_hit,
    is_usable_sample,
    make_block,
    sanitize_error_text,
    ttft_any_ms,
    usage_anomaly_buckets,
    usage_anomaly_reasons,
    usage_cached_tokens,
    usage_prompt_tokens,
    usage_sample_valid,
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
class CacheV2Options:
    turns: int = 18
    sessions: int = 2
    first_prompt_tokens: float = 2800.0
    turn_growth_tokens: float = 3150.0
    prompt_cap_tokens: float = 60000.0
    max_tokens: int = 1024
    temperature: float = 0.0
    turn_wait_s: float = 15.0
    timeout_s: float = 180.0
    backoff_429_s: list[float] = field(default_factory=lambda: [15.0, 30.0])
    fatal_error_codes: list[int | str] = field(default_factory=lambda: [5006])


def cache_params_dict(options: CacheV2Options) -> dict[str, Any]:
    return {
        "turns": options.turns,
        "sessions": options.sessions,
        "first_prompt_target_tokens": options.first_prompt_tokens,
        "per_turn_growth_target_tokens": options.turn_growth_tokens,
        "prompt_cap_tokens": options.prompt_cap_tokens,
        "max_tokens": options.max_tokens,
        "temperature": options.temperature,
        "streaming": True,
        "turn_wait_s": options.turn_wait_s,
        "timeout_s": options.timeout_s,
        "backoff_429_s": list(options.backoff_429_s),
        "tokenizer": "dependency-free char/1.5 estimate, corrected by server prompt_tokens",
    }


def _synthetic_timeout(run_id: str, protocol: ProtocolName, case_id: str, timeout_s: float) -> TelemetryEvent:
    return TelemetryEvent(
        run_id=run_id,
        protocol=protocol,
        role="cache",
        suite="cache18",
        case_id=case_id,
        is_stream=True,
        error_type=ErrorType.TIMEOUT,
        error_message=f"overall deadline {timeout_s:.0f}s",
        e2e_ms=timeout_s * 1000.0,
    )


def _fatal_code(ev: TelemetryEvent, options: CacheV2Options) -> int | str | None:
    """The configured fatal vendor code carried by an HTTP error, if any."""
    if ev.http_status is None or ev.http_status < 400:
        return None
    code = extract_error_code(ev.raw_response_json)
    return code if fatal_code_hit(code, options.fatal_error_codes) else None


async def _send_request(
    client: httpx.AsyncClient,
    adapter: Any,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    case_id: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    options: CacheV2Options,
    api_key: str,
) -> tuple[TelemetryEvent, int, float]:
    retries = 0
    waited = 0.0
    while True:
        req = CanonicalRequest(
            model=endpoint.model,
            messages=[CanonicalMessage(role=m["role"], content=m["content"]) for m in messages],
            temperature=options.temperature,
            max_tokens=max_tokens,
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
                    role="cache",
                    suite="cache18",
                    case_id=case_id,
                ),
                timeout=options.timeout_s,
            )
        except asyncio.TimeoutError:
            ev = _synthetic_timeout(run_id, protocol, case_id, options.timeout_s)
        # Any HTTP error is classified before any backoff or context trimming:
        # a configured fatal code is returned at once and never retried.
        if _fatal_code(ev, options) is not None:
            return ev, retries, waited
        if ev.http_status != 429:
            return ev, retries, waited
        if retries >= len(options.backoff_429_s):
            return ev, retries, waited
        wait_s = options.backoff_429_s[retries]
        retries += 1
        waited += wait_s
        await asyncio.sleep(wait_s)


def _calibration_payload(options: CacheV2Options) -> str:
    return make_block(options.first_prompt_tokens, 0) + "\n\n请用一句话总结第0段要点。"


async def _calibrate(
    client: httpx.AsyncClient,
    adapter: Any,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    slug: str,
    options: CacheV2Options,
    api_key: str,
) -> tuple[float, dict[str, Any]]:
    text = _calibration_payload(options)
    ev, retries, waited = await _send_request(
        client,
        adapter,
        protocol,
        endpoint,
        run_id,
        f"CACHE_{slug}_calibration",
        [{"role": "user", "content": text}],
        16,
        options,
        api_key,
    )
    pin = usage_prompt_tokens(ev.usage, protocol)
    est = estimate_tokens(text)
    ratio = (pin / est) if pin and est else 1.0
    calibration = {
        "status": ev.http_status,
        "error_type": ev.error_type.value,
        "error_code": extract_error_code(ev.raw_response_json)
        if ev.http_status is not None and ev.http_status >= 400
        else None,
        "error": sanitize_error_text(ev.error_message, api_key, 200),
        "done_seen": ev.stream_terminated_cleanly,
        "prompt_tokens": pin,
        "estimated_tokens": est,
        "ratio": round(ratio, 4),
        "retries_429": retries,
        "backoff_waited_s": round(waited, 1),
    }
    return ratio, calibration


def _calibration_ok(calibration: dict[str, Any]) -> bool:
    return calibration_usable(calibration)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _has_usage_pair(row: dict[str, Any]) -> bool:
    return _is_int(row.get("prompt_tokens")) and _is_int(row.get("cached_tokens"))


def _row_anomaly_buckets(row: dict[str, Any]) -> dict[str, int]:
    return usage_anomaly_buckets(
        row.get("prompt_tokens"), row.get("cached_tokens"), row.get("completion_tokens")
    )


def _sum_anomaly_buckets(rows: list[dict[str, Any]]) -> dict[str, int]:
    totals = {key: 0 for key in usage_anomaly_buckets(None, None, None)}
    for row in rows:
        for key, value in _row_anomaly_buckets(row).items():
            totals[key] += value
    return totals


def _row_value_anomaly(row: dict[str, Any]) -> bool:
    buckets = _row_anomaly_buckets(row)
    return any(buckets[key] for key in VALUE_ANOMALY_KEYS)


def _hit_row(row: dict[str, Any]) -> bool:
    """A row usable for the hit rate: transport success plus valid usage (incl. output >= 0)."""
    return is_usable_sample(row) and usage_sample_valid(
        row.get("prompt_tokens"), row.get("cached_tokens"), row.get("completion_tokens")
    )


def build_cache_doc(
    *,
    stage_meta: dict[str, Any],
    params: dict[str, Any],
    sessions: list[dict[str, Any]],
    calibration: dict[str, Any],
    stopped_reason: str | None,
    partial: bool = False,
) -> dict[str, Any]:
    turns_out: list[dict[str, Any]] = []
    for turn in range(1, int(params["turns"]) + 1):
        items = [row for sess in sessions for row in sess["turns"] if row["turn"] == turn]
        ins = [r["prompt_tokens"] for r in items if _is_int(r.get("prompt_tokens"))]
        caches = [r["cached_tokens"] for r in items if _is_int(r.get("cached_tokens"))]
        pair_rows = [r for r in items if _has_usage_pair(r)]
        valid_rows = [r for r in pair_rows if _hit_row(r)]
        pair_in = sum(r["prompt_tokens"] for r in valid_rows)
        pair_cached = sum(r["cached_tokens"] for r in valid_rows)
        anomaly_counts = _sum_anomaly_buckets(items)
        anomaly_n = sum(1 for r in items if _row_value_anomaly(r))
        ttfts = [r["ttft_visible_ms"] for r in items if r.get("ttft_visible_ms") is not None]
        turns_out.append(
            {
                "turn": turn,
                "n": len(items),
                "statuses": sorted({str(r["status"]) for r in items}),
                "avg_prompt_tokens": round(sum(ins) / len(ins), 1) if ins else None,
                "avg_cached_tokens": round(sum(caches) / len(caches), 1) if caches else None,
                "hit_pct": round(pair_cached / pair_in * 100, 2)
                if valid_rows and pair_in
                else None,
                "hit_coverage": len(pair_rows),
                "valid_n": len(valid_rows),
                "invalid_n": sum(
                    1
                    for r in pair_rows
                    if not usage_sample_valid(
                        r["prompt_tokens"], r["cached_tokens"], r.get("completion_tokens")
                    )
                ),
                "anomaly_n": anomaly_n,
                "anomaly_counts": anomaly_counts,
                "valid_coverage": round(len(valid_rows) / len(items), 4) if items else None,
                "stream_incomplete_n": sum(1 for r in items if r.get("done_seen") is False),
                "ttft_p50_ms": _percentile(ttfts, 0.50),
            }
        )

    all_rows = [row for sess in sessions for row in sess["turns"]]
    both = [r for r in all_rows if _has_usage_pair(r)]
    valid_rows = [r for r in both if _hit_row(r)]
    total_in = sum(r["prompt_tokens"] for r in valid_rows)
    total_cached = sum(r["cached_tokens"] for r in valid_rows)
    fields = sorted({r["cache_field"] for r in all_rows if r.get("cache_field")})
    prompts = [r["prompt_tokens"] for r in all_rows if _is_int(r.get("prompt_tokens"))]
    # Negative output is a usage anomaly: keep such rows out of the context peak.
    ctx_totals = [
        r["prompt_tokens"] + (r.get("completion_tokens") or 0)
        for r in all_rows
        if _is_int(r.get("prompt_tokens"))
        and not usage_anomaly_reasons(
            r.get("prompt_tokens"), r.get("cached_tokens"), r.get("completion_tokens")
        )
    ]
    ok_rows = [r for r in all_rows if is_usable_sample(r)]
    anomaly_counts = _sum_anomaly_buckets(all_rows)
    return {
        **stage_meta,
        "params": params,
        "calibration": calibration,
        "sessions": sessions,
        "turns": turns_out,
        "requests": len(all_rows),
        "ok_requests": len(ok_rows),
        "usage_prompt_returned": len(prompts),
        "usage_cache_returned": len(both),
        "usage_valid_samples": len(valid_rows),
        "usage_invalid_samples": sum(
            1
            for r in both
            if not usage_sample_valid(
                r["prompt_tokens"], r["cached_tokens"], r.get("completion_tokens")
            )
        ),
        "usage_anomaly_samples": sum(1 for r in all_rows if _row_value_anomaly(r)),
        "usage_anomaly_counts": anomaly_counts,
        "usage_missing_field_samples": anomaly_counts["missing_prompt_field"]
        + anomaly_counts["missing_cache_field"],
        "usage_valid_coverage": round(len(valid_rows) / len(all_rows), 4)
        if all_rows
        else None,
        "stream_incomplete_samples": sum(1 for r in all_rows if r.get("done_seen") is False),
        "usage_cache_field": ",".join(fields) if fields else None,
        "usage_cache_field_returned": bool(fields),
        "usage_coverage_note": (
            "weighted hit rate uses only usable samples with a clean stream end, both "
            "prompt_tokens and a cache field where prompt_tokens > 0, "
            "0 <= cached_tokens <= prompt_tokens and completion_tokens is not negative"
        ),
        "total_input_tokens": total_in,
        "total_cached_tokens": total_cached,
        "overall_hit_pct": round(total_cached / total_in * 100, 2) if total_in else None,
        "last_turn_hit_pct": turns_out[-1]["hit_pct"] if turns_out else None,
        "max_prompt_tokens": max(prompts) if prompts else None,
        "max_context_tokens": max(ctx_totals) if ctx_totals else None,
        "context_limit_events": sum(len(s.get("context_limit_events") or []) for s in sessions),
        "truncated_for_context": any(s.get("truncated_for_context") for s in sessions),
        "stopped_reason": stopped_reason,
        "partial": partial,
        "finished_at": utc_now_iso(),
    }


def build_skipped_cache_doc(
    *,
    stage_meta: dict[str, Any],
    params: dict[str, Any],
    reason: str,
) -> dict[str, Any]:
    calibration = {
        "status": None,
        "error_type": "skipped",
        "error_code": None,
        "error": "",
        "prompt_tokens": None,
        "estimated_tokens": None,
        "ratio": 1.0,
        "retries_429": 0,
        "backoff_waited_s": 0.0,
        "skipped_by_gate": True,
    }
    return build_cache_doc(
        stage_meta=stage_meta,
        params=params,
        sessions=[],
        calibration=calibration,
        stopped_reason=reason,
    )


async def _run_session(
    client: httpx.AsyncClient,
    adapter: Any,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    slug: str,
    session_idx: int,
    run_prefix: str,
    ratio0: float,
    options: CacheV2Options,
    sess: dict[str, Any],
    api_key: str,
    on_turn: Callable[[], None],
) -> tuple[bool, str | None]:
    """Run one session; returns (stop_model, stopped_reason)."""
    messages: list[dict[str, str]] = []
    ratio = ratio0 if ratio0 > 0 else 1.0
    prev_prompt = 0
    soft_cap = options.prompt_cap_tokens

    for turn in range(1, options.turns + 1):
        target = min(options.first_prompt_tokens + options.turn_growth_tokens * (turn - 1), soft_cap)
        if turn == 1:
            est = min(options.first_prompt_tokens / ratio, soft_cap * 0.5)
        else:
            deficit = target - prev_prompt
            est = max(60.0, deficit / ratio)
        room = soft_cap - prev_prompt - options.max_tokens
        if room < 60:
            est = 24.0
        else:
            est = min(est, room / ratio)
        prefix = run_prefix if turn == 1 else ""
        user_text = (
            prefix
            + make_block(est, session_idx * 100 + turn)
            + f"\n\n请用一句话总结第{turn}段要点。"
        )
        messages.append({"role": "user", "content": user_text})

        ev, retries, waited = await _send_request(
            client,
            adapter,
            protocol,
            endpoint,
            run_id,
            f"CACHE_s{session_idx + 1}_t{turn}",
            messages,
            options.max_tokens,
            options,
            api_key,
        )
        fatal_code = _fatal_code(ev, options)
        trimmed = False
        if ev.http_status == 400 and fatal_code is None:
            # Context window too small for the planned growth: shrink this block,
            # then drop the oldest (user, assistant) pairs if it still fails.
            # A configured fatal code on any retry stops the model at once.
            messages.pop()
            soft_cap = max(2048.0, prev_prompt * 0.9 if prev_prompt else soft_cap * 0.5)
            sess["truncated_for_context"] = True
            trimmed = True
            est2 = max(24.0, min(est / 4.0, max(24.0, soft_cap - prev_prompt - options.max_tokens)))
            user_text = (
                prefix
                + make_block(est2, session_idx * 100 + turn)
                + f"\n\n请用一句话总结第{turn}段要点。"
            )
            messages.append({"role": "user", "content": user_text})
            ev, r2, w2 = await _send_request(
                client,
                adapter,
                protocol,
                endpoint,
                run_id,
                f"CACHE_s{session_idx + 1}_t{turn}_trim",
                messages,
                options.max_tokens,
                options,
                api_key,
            )
            retries += r2
            waited += w2
            dropped = 0
            while (
                ev.http_status == 400
                and _fatal_code(ev, options) is None
                and len(messages) >= 3
            ):
                del messages[:2]
                dropped += 1
                ev, r3, w3 = await _send_request(
                    client,
                    adapter,
                    protocol,
                    endpoint,
                    run_id,
                    f"CACHE_s{session_idx + 1}_t{turn}_drop{dropped}",
                    messages,
                    options.max_tokens,
                    options,
                    api_key,
                )
                retries += r3
                waited += w3
            fatal_code = _fatal_code(ev, options)
            sess["context_limit_events"].append(
                {
                    "turn": turn,
                    "new_prompt_cap": soft_cap,
                    "dropped_pairs": dropped,
                    "final_status": ev.http_status,
                    "fatal_error_code": fatal_code,
                }
            )

        pin = usage_prompt_tokens(ev.usage, protocol)
        cached, field = usage_cached_tokens(ev.usage)
        pout = ev.usage.output_tokens
        any_ms = ttft_any_ms(ev)
        if turn == 1 and isinstance(pin, int) and not isinstance(pin, bool) and pin > 0 and est > 0:
            ratio = pin / est
        if isinstance(pin, int) and not isinstance(pin, bool) and pin > 0:
            prev_prompt = pin
        has_pair = (
            isinstance(pin, int)
            and not isinstance(pin, bool)
            and isinstance(cached, int)
            and not isinstance(cached, bool)
        )
        usage_valid = usage_sample_valid(pin, cached, pout) if has_pair else None
        row = {
            "turn": turn,
            "status": ev.http_status,
            "error_type": ev.error_type.value,
            "error_code": extract_error_code(ev.raw_response_json)
            if ev.http_status is not None and ev.http_status >= 400
            else None,
            "error": sanitize_error_text(ev.error_message, api_key, 200),
            "retries_429": retries,
            "backoff_waited_s": round(waited, 1),
            "prompt_tokens": pin,
            "cached_tokens": cached,
            "cache_field": field,
            "hit_pct": round(cached / pin * 100, 2)
            if usage_valid and ev.stream_terminated_cleanly is not False
            else None,
            "usage_valid": usage_valid,
            "usage_anomaly_reasons": usage_anomaly_reasons(pin, cached, pout),
            "completion_tokens": pout,
            "ttft_visible_ms": round(ev.ttft_visible_ms, 1)
            if ev.ttft_visible_ms is not None
            else None,
            "ttft_any_ms": round(any_ms, 1) if any_ms is not None else None,
            "e2e_ms": round(ev.e2e_ms, 1),
            "finish_reason": ev.finish_reason,
            "done_seen": ev.stream_terminated_cleanly,
            "reply_chars": len(ev.visible_text or ""),
            "context_trimmed": trimmed,
        }
        sess["turns"].append(row)
        on_turn()

        if fatal_code is not None:
            return True, (
                f"fatal error code {fatal_code} at s{session_idx + 1} t{turn} "
                f"(HTTP {ev.http_status})"
            )
        if ev.http_status == 429:
            return True, f"HTTP 429 (code={row['error_code']}) at s{session_idx + 1} t{turn}"
        if not is_usable_sample(row):
            # A failed turn breaks the session's stable prefix; per the v2 口径
            # stop this model's remaining sessions too (other models continue).
            stream_note = " stream_incomplete" if row.get("done_seen") is False else ""
            return True, (
                f"turn {turn} failed: status={ev.http_status} "
                f"error_type={ev.error_type.value}{stream_note}"
            )
        messages.append({"role": "assistant", "content": ev.visible_text or "(empty)"})
        if turn < options.turns and options.turn_wait_s > 0:
            await asyncio.sleep(options.turn_wait_s)
    return False, None


async def run_cache_v2(
    client: httpx.AsyncClient,
    protocol: ProtocolName,
    endpoint: ProtocolEndpointConfig,
    run_id: str,
    slug: str,
    options: CacheV2Options,
    out_path: Path,
) -> dict[str, Any]:
    adapter = get_adapter(protocol)
    api_key = endpoint.resolve_api_key()
    params = cache_params_dict(options)
    stage_meta = {
        "stage": "cache18",
        "run_id": run_id,
        "slug": slug,
        "model": endpoint.model,
        "protocol": protocol.value,
        "base_url": endpoint.base_url,
        "started_at": utc_now_iso(),
    }
    sessions: list[dict[str, Any]] = []
    stopped_reason: str | None = None
    run_nonce = uuid.uuid4().hex[:8]

    def _partial_doc() -> dict[str, Any]:
        return build_cache_doc(
            stage_meta=stage_meta,
            params=params,
            sessions=sessions,
            calibration=calibration,
            stopped_reason=stopped_reason,
            partial=True,
        )

    ratio, calibration = await _calibrate(
        client, adapter, protocol, endpoint, run_id, slug, options, api_key
    )
    if not _calibration_ok(calibration):
        detail = (
            f"status={calibration.get('status')}, error_type={calibration.get('error_type')}, "
            f"code={calibration.get('error_code')}"
        )
        if calibration.get("done_seen") is False:
            detail += ", stream_incomplete"
        stopped_reason = f"calibration failed ({detail})"
        doc = build_cache_doc(
            stage_meta=stage_meta,
            params=params,
            sessions=[],
            calibration=calibration,
            stopped_reason=stopped_reason,
        )
        write_json(out_path, doc)
        return doc

    for session_idx in range(options.sessions):
        sess: dict[str, Any] = {
            "session": session_idx + 1,
            "run_prefix": f"[run:{run_nonce}-s{session_idx + 1}] ",
            "turns": [],
            "context_limit_events": [],
            "truncated_for_context": False,
        }
        sessions.append(sess)
        stop_model, reason = await _run_session(
            client,
            adapter,
            protocol,
            endpoint,
            run_id,
            slug,
            session_idx,
            sess["run_prefix"],
            ratio,
            options,
            sess,
            api_key,
            lambda: write_json(out_path, _partial_doc()),
        )
        if reason:
            stopped_reason = reason
        if stop_model:
            break

    doc = build_cache_doc(
        stage_meta=stage_meta,
        params=params,
        sessions=sessions,
        calibration=calibration,
        stopped_reason=stopped_reason,
    )
    write_json(out_path, doc)
    return doc
