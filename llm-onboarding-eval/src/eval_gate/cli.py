from __future__ import annotations

import asyncio
import json
import re
import sys
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import httpx
import uvicorn
from rich.console import Console
from rich.table import Table

from eval_gate.config import (
    ProtocolEndpointConfig,
    ProviderConfig,
    load_gate_policy,
    load_provider_config,
)
from eval_gate.dataset import load_dataset_bundle, validate_dataset_bundle
from eval_gate.evaluators.authenticity_grader import load_baseline
from eval_gate.evaluators.cache18 import (
    CacheV2Options,
    build_skipped_cache_doc,
    cache_params_dict,
    run_cache_v2,
)
from eval_gate.evaluators.perf_common import (
    calibration_usable,
    sanitize_error_text,
    utc_now_iso,
    write_json,
)
from eval_gate.evaluators.perf_summary import build_summary_markdown
from eval_gate.evaluators.stress_v2 import StressV2Options, run_stress_v2
from eval_gate.evaluators.vendor_report import (
    build_cache_payload,
    build_policy_meta,
    build_stress_payload,
    collect_verdicts,
    diff_verdicts,
    load_report_manifest,
    rejudge_summary,
)
from eval_gate.ops.dashboard import create_dashboard_app
from eval_gate.ops.diff_engine import compare_summaries
from eval_gate.ops.mock_server import create_mock_app
from eval_gate.ops.notifier import build_notification_payload, send_webhook
from eval_gate.orchestrator import execute_evaluation_run, record_authenticity_baseline
from eval_gate.protocols.base import ProtocolName
from eval_gate.reporting.renderer import (
    render_internal_html,
    render_vendor_html,
    render_vendor_pdf,
)
from eval_gate.storage.aggregator import (
    STATUS_INCONCLUSIVE,
    STATUS_PASS,
    aggregate_run_summary,
)
from eval_gate.storage.repo import EvalRepository

console = Console()
SKILL_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATASET_DIR = str(SKILL_ROOT / "datasets" / "v1")
DEFAULT_POLICY_PATH = str(SKILL_ROOT / "configs" / "gate_policy.default.yaml")


@click.group()
def main() -> None:
    """Standardized 3-protocol LLM onboarding evaluation & reporting CLI."""


@main.command("validate-dataset")
@click.argument("dataset_dir", default=DEFAULT_DATASET_DIR, type=click.Path(exists=True, file_okay=False))
def validate_dataset_cmd(dataset_dir: str) -> None:
    """Validate dataset schema, unique case IDs, and deterministic ground truths."""
    errors = validate_dataset_bundle(dataset_dir)
    if errors:
        for err in errors:
            console.print(f"[red]ERROR:[/red] {err}")
        sys.exit(3)
    bundle = load_dataset_bundle(dataset_dir)
    console.print(
        f"[green]Dataset valid[/green] (version={bundle.version}): "
        f"probes={len(bundle.protocol_probes)}, "
        f"engineering={len(bundle.engineering_acceptance)}, "
        f"objective={len(bundle.objective_comprehensive)}, "
        f"structured={len(bundle.structured_output)}, "
        f"authenticity={len(bundle.model_authenticity)}, "
        f"safety={len(bundle.safety)}"
    )


@main.command("record-baseline")
@click.option("--config", "config_path", required=True, type=click.Path(exists=True))
@click.option("--dataset", "dataset_dir", default=DEFAULT_DATASET_DIR, type=click.Path(exists=True))
@click.option("--out", "out_path", required=True, type=click.Path())
def record_baseline_cmd(config_path: str, dataset_dir: str, out_path: str) -> None:
    """Record official model baseline responses for model_authenticity verification."""
    provider = load_provider_config(config_path)
    bundle = load_dataset_bundle(dataset_dir)
    bl = asyncio.run(record_authenticity_baseline(provider, bundle))
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(bl, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print(
        f"[green]Baseline saved[/green] -> {out} ({bl['recorded_count']}/{bl['total_probes']} probes)"
    )


@main.command("run")
@click.option("--config", "config_path", required=True, type=click.Path(exists=True))
@click.option("--policy", "policy_path", default=DEFAULT_POLICY_PATH, type=click.Path(exists=True))
@click.option("--dataset", "dataset_dir", default=DEFAULT_DATASET_DIR, type=click.Path(exists=True))
@click.option("--baseline", "baseline_path", default=None, type=click.Path(exists=True))
@click.option("--out-dir", "out_dir", default="runs", type=click.Path())
@click.option("--run-id", default=None, help="Optional fixed 8-char run ID")
@click.option("--enable-safety/--no-safety", "enable_safety", default=None, help="Enable or disable 7th dimension safety probes (enabled by default)")
@click.option("--with-stress", is_flag=True, default=None, help="Run concurrency stress sweep")
@click.option("--fail-fast", is_flag=True, default=False, help="Stop after protocol probes if any formal protocol fails")
@click.option("--no-pdf", is_flag=True, default=False, help="Skip PDF generation (write summary & HTML only)")
def run_cmd(
    config_path: str,
    policy_path: str,
    dataset_dir: str,
    baseline_path: str | None,
    out_dir: str,
    run_id: str | None,
    enable_safety: bool | None,
    with_stress: bool | None,
    fail_fast: bool,
    no_pdf: bool,
) -> None:
    """Execute full 3-protocol onboarding evaluation and generate reports."""
    try:
        provider = load_provider_config(config_path)
        policy = load_gate_policy(policy_path)
        bundle = load_dataset_bundle(dataset_dir)
        baseline_answers: dict[str, str] = {}
        if baseline_path:
            bl_data = load_baseline(baseline_path)
            baseline_answers = bl_data.get("answers") or {}
    except Exception as exc:
        console.print(f"[red]Configuration/Dataset error:[/red] {exc}")
        sys.exit(3)

    try:
        exec_res = asyncio.run(
            execute_evaluation_run(
                provider=provider,
                bundle=bundle,
                baseline_answers=baseline_answers,
                run_id=run_id,
                enable_safety=enable_safety,
                enable_stress=True if with_stress else None,
                fail_fast=fail_fast,
            )
        )
        summary = aggregate_run_summary(
            exec_res=exec_res,
            provider=provider,
            policy=policy,
            dataset_version=bundle.version,
        )
    except Exception as exc:
        console.print(f"[red]Execution failed:[/red] {exc}")
        sys.exit(3)

    out_root = Path(out_dir)
    run_dir = out_root / exec_res.run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    # Save immutable telemetry and summary into central SQLite DB + run directory
    repo = EvalRepository(out_root / "eval_gate.sqlite")
    repo.save_run(summary, exec_res.telemetry_events, exec_res.evaluations)

    summary_path = run_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    vendor_html_path = run_dir / f"report_vendor_{exec_res.run_id}.html"
    vendor_html_path.write_text(render_vendor_html(summary), encoding="utf-8")

    debug_details = repo.load_run_debug_details(exec_res.run_id)
    internal_html_path = run_dir / f"report_internal_{exec_res.run_id}.html"
    render_internal_html(summary, debug_details, internal_html_path)

    pdf_path: Path | None = None
    if not no_pdf:
        pdf_path = run_dir / f"report_vendor_{exec_res.run_id}.pdf"
        render_vendor_pdf(summary, pdf_path)

    # Console overview table
    tbl = Table(title=f"评测完成 · 报告编号 {exec_res.run_id} · 结论: {summary['conclusion']}")
    tbl.add_column("维度")
    tbl.add_column("关键值")
    tbl.add_column("状态")
    for d in summary["dimensions"]:
        tbl.add_row(d["title"], d["overview_key_value"], d["status"])
    console.print(tbl)
    console.print(f"Summary JSON : {summary_path}")
    console.print(f"Internal HTML: {internal_html_path}")
    if pdf_path:
        console.print(f"Vendor PDF   : {pdf_path}")

    conc = summary["conclusion"]
    if conc == STATUS_PASS:
        sys.exit(0)
    if conc == STATUS_INCONCLUSIVE:
        sys.exit(2)
    sys.exit(1)


@dataclass
class _PerfModel:
    slug: str
    config_path: str
    provider: ProviderConfig
    protocol: ProtocolName
    endpoint: ProtocolEndpointConfig


def _parse_levels(raw: str) -> list[int]:
    levels = [int(x.strip()) for x in raw.split(",") if x.strip()]
    if not levels or any(level <= 0 for level in levels):
        raise click.ClickException("--levels must be a comma-separated list of positive integers")
    return levels


def _parse_codes(raw: str) -> list[int | str]:
    if raw.strip() == "":
        return []
    codes: list[int | str] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            codes.append(int(token))
        except ValueError:
            codes.append(token)
    return codes


def _slugify(model: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", model).strip("-._")
    return slug or "model"


def _cache_calibration_failed(doc: dict[str, Any]) -> bool:
    cal = doc.get("calibration") or {}
    if cal.get("skipped_by_gate"):
        return True
    return not calibration_usable(cal)


def _console_cache_cell(doc: dict[str, Any], key: str) -> str:
    value = doc.get(key)
    if value is not None:
        return f"{value:.1f}%"
    return "无有效样本" if (doc.get("requests") or 0) > 0 else "未测"


def _cache_stage_meta(run_id: str, slug: str, endpoint: ProtocolEndpointConfig, protocol: ProtocolName) -> dict[str, Any]:
    return {
        "stage": "cache18",
        "run_id": run_id,
        "slug": slug,
        "model": endpoint.model,
        "protocol": protocol.value,
        "base_url": endpoint.base_url,
        "started_at": utc_now_iso(),
    }


async def _execute_perf(
    config_paths: tuple[str, ...],
    stage: str,
    out_dir: str,
    run_id: str | None,
    protocol_name: str | None,
    levels_raw: str | None,
    stress_max_tokens: int | None,
    timeout_s: float | None,
    ttft_slo_ms: float | None,
    e2e_slo_ms: float | None,
    cooldown_s: float | None,
    slow_ttft_p50_ms: float | None,
    fatal_codes_raw: str | None,
    turns: int | None,
    sessions: int | None,
    cache_max_tokens: int | None,
    turn_wait_s: float | None,
    first_prompt_tokens: float | None,
    turn_growth_tokens: float | None,
    prompt_cap_tokens: float | None,
    gate_first: bool | None,
) -> None:
    loaded: list[_PerfModel] = []
    for path in config_paths:
        provider = load_provider_config(path)
        proto = ProtocolName(protocol_name) if protocol_name else provider.primary_protocol
        if proto not in provider.protocols or not provider.protocols[proto].enabled:
            raise ValueError(f"{path}: protocol {proto.value} is not enabled")
        loaded.append(
            _PerfModel(
                slug=_slugify(provider.target_model),
                config_path=path,
                provider=provider,
                protocol=proto,
                endpoint=provider.protocols[proto],
            )
        )
    seen: dict[str, int] = {}
    for model in loaded:
        count = seen.get(model.slug, 0) + 1
        seen[model.slug] = count
        if count > 1:
            model.slug = f"{model.slug}-{count}"

    perf_cfg = loaded[0].provider.perf
    stress_opts = StressV2Options(
        levels=_parse_levels(levels_raw) if levels_raw is not None else list(perf_cfg.concurrency_levels),
        max_tokens=stress_max_tokens if stress_max_tokens is not None else perf_cfg.stress_max_tokens,
        timeout_s=timeout_s if timeout_s is not None else perf_cfg.request_timeout_s,
        ttft_slo_ms=ttft_slo_ms if ttft_slo_ms is not None else perf_cfg.ttft_slo_ms,
        e2e_slo_ms=e2e_slo_ms if e2e_slo_ms is not None else perf_cfg.e2e_slo_ms,
        cooldown_s=cooldown_s if cooldown_s is not None else perf_cfg.level_cooldown_s,
        success_rate_floor=perf_cfg.success_rate_floor,
        error_budget_ratio=perf_cfg.error_budget_ratio,
        error_budget_min=perf_cfg.error_budget_min,
        slow_ttft_p50_ms=slow_ttft_p50_ms
        if slow_ttft_p50_ms is not None
        else perf_cfg.slow_model_ttft_p50_ms,
        fatal_error_codes=_parse_codes(fatal_codes_raw)
        if fatal_codes_raw is not None
        else list(perf_cfg.fatal_error_codes),
    )
    cache_opts = CacheV2Options(
        turns=turns if turns is not None else perf_cfg.cache_turns,
        sessions=sessions if sessions is not None else perf_cfg.cache_sessions,
        first_prompt_tokens=first_prompt_tokens
        if first_prompt_tokens is not None
        else perf_cfg.cache_first_prompt_tokens,
        turn_growth_tokens=turn_growth_tokens
        if turn_growth_tokens is not None
        else perf_cfg.cache_turn_growth_tokens,
        prompt_cap_tokens=prompt_cap_tokens
        if prompt_cap_tokens is not None
        else perf_cfg.cache_prompt_cap_tokens,
        max_tokens=cache_max_tokens if cache_max_tokens is not None else perf_cfg.cache_max_tokens,
        temperature=perf_cfg.cache_temperature,
        turn_wait_s=turn_wait_s if turn_wait_s is not None else perf_cfg.cache_turn_wait_s,
        timeout_s=timeout_s if timeout_s is not None else perf_cfg.request_timeout_s,
        fatal_error_codes=_parse_codes(fatal_codes_raw)
        if fatal_codes_raw is not None
        else list(perf_cfg.fatal_error_codes),
    )
    gate_on = perf_cfg.cache_gate_first if gate_first is None else gate_first
    if cache_opts.turns < 1 or cache_opts.sessions < 1:
        raise ValueError("--turns and --sessions must be >= 1")
    if stress_opts.max_tokens < 1 or cache_opts.max_tokens < 1:
        raise ValueError("max_tokens values must be >= 1")
    if stress_opts.timeout_s <= 0:
        raise ValueError("--timeout-s must be > 0")

    rid = run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = Path(out_dir) / rid
    if run_dir.exists():
        rid = f"{rid}-{uuid.uuid4().hex[:4]}"
        run_dir = Path(out_dir) / rid
    stress_dir = run_dir / "stress_v2"
    cache_dir = run_dir / "cache18"
    stress_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    manifest: dict[str, Any] = {
        "run_id": rid,
        "stage": stage,
        "started_at": utc_now_iso(),
        "finished_at": None,
        "stress_options": asdict(stress_opts),
        "cache_options": asdict(cache_opts),
        "models": [
            {
                "slug": model.slug,
                "config": model.config_path,
                "provider_name": model.provider.provider_name,
                "target_model": model.provider.target_model,
                "protocol": model.protocol.value,
                "base_url": model.endpoint.base_url,
            }
            for model in loaded
        ],
    }
    write_json(run_dir / "manifest.json", manifest)

    stress_docs: dict[str, dict[str, Any]] = {}
    cache_docs: dict[str, dict[str, Any]] = {}
    limits = httpx.Limits(
        max_connections=max(stress_opts.levels) + 20,
        max_keepalive_connections=max(stress_opts.levels) + 10,
    )
    async with httpx.AsyncClient(limits=limits) as client:
        if stage in ("stress", "both"):
            for model in loaded:
                out_path = stress_dir / f"{model.slug}.json"
                try:
                    doc = await run_stress_v2(
                        client=client,
                        protocol=model.protocol,
                        endpoint=model.endpoint,
                        run_id=rid,
                        slug=model.slug,
                        options=stress_opts,
                        out_path=out_path,
                    )
                except Exception as exc:  # noqa: BLE001 - record, then continue with other models
                    doc = {
                        "stage": "stress_v2",
                        "run_id": rid,
                        "slug": model.slug,
                        "model": model.endpoint.model,
                        "protocol": model.protocol.value,
                        "fatal_error": sanitize_error_text(
                            f"{type(exc).__name__}: {exc}", model.endpoint.resolve_api_key(), 2000
                        ),
                        "finished_at": utc_now_iso(),
                    }
                    write_json(out_path, doc)
                    console.print(f"[red]stress {model.slug} failed:[/red] {exc}")
                stress_docs[model.slug] = doc

        if stage in ("cache", "both"):
            gate_reason: str | None = None
            for idx, model in enumerate(loaded):
                out_path = cache_dir / f"{model.slug}.json"
                if gate_reason is not None:
                    doc = build_skipped_cache_doc(
                        stage_meta=_cache_stage_meta(rid, model.slug, model.endpoint, model.protocol),
                        params=cache_params_dict(cache_opts),
                        reason=gate_reason,
                    )
                    write_json(out_path, doc)
                    cache_docs[model.slug] = doc
                    continue
                try:
                    doc = await run_cache_v2(
                        client=client,
                        protocol=model.protocol,
                        endpoint=model.endpoint,
                        run_id=rid,
                        slug=model.slug,
                        options=cache_opts,
                        out_path=out_path,
                    )
                except Exception as exc:  # noqa: BLE001 - record, then continue with other models
                    doc = {
                        "stage": "cache18",
                        "run_id": rid,
                        "slug": model.slug,
                        "model": model.endpoint.model,
                        "protocol": model.protocol.value,
                        "fatal_error": sanitize_error_text(
                            f"{type(exc).__name__}: {exc}", model.endpoint.resolve_api_key(), 2000
                        ),
                        "finished_at": utc_now_iso(),
                    }
                    write_json(out_path, doc)
                    console.print(f"[red]cache {model.slug} failed:[/red] {exc}")
                cache_docs[model.slug] = doc
                if idx == 0 and gate_on and _cache_calibration_failed(doc):
                    gate_reason = (
                        f"skipped: gate model {model.slug} "
                        f"{doc.get('stopped_reason') or 'calibration failed'}"
                    )

    manifest["finished_at"] = utc_now_iso()
    write_json(run_dir / "manifest.json", manifest)
    summary_md = build_summary_markdown(run_dir, manifest, stress_docs, cache_docs)
    (run_dir / "summary_v2.md").write_text(summary_md, encoding="utf-8")

    tbl = Table(title=f"perf 完成 · 运行编号 {rid}")
    tbl.add_column("模型")
    tbl.add_column("压测最高档")
    tbl.add_column("该档 Goodput")
    tbl.add_column("稳定并发")
    tbl.add_column("缓存整体命中率")
    tbl.add_column("末轮命中率")
    for model in loaded:
        s = stress_docs.get(model.slug) or {}
        levels = s.get("levels") or []
        top = levels[-1] if levels else None
        c = cache_docs.get(model.slug) or {}
        tbl.add_row(
            model.slug,
            f"c={top['concurrency']}" if top else "未测",
            f"{top['goodput_rate'] * 100:.1f}%"
            if top and top.get("goodput_rate") is not None
            else "未测",
            str(s.get("stable_concurrency"))
            if s.get("stable_concurrency") is not None
            else ("无" if levels else "未测"),
            _console_cache_cell(c, "overall_hit_pct"),
            _console_cache_cell(c, "last_turn_hit_pct"),
        )
    console.print(tbl)
    console.print(f"Run dir      : {run_dir}")
    console.print(f"Stress JSON  : {stress_dir}")
    console.print(f"Cache JSON   : {cache_dir}")
    console.print(f"Summary      : {run_dir / 'summary_v2.md'}")


@main.command("perf")
@click.option("--config", "config_paths", multiple=True, required=True, type=click.Path(exists=True))
@click.option("--stage", type=click.Choice(["stress", "cache", "both"]), default="both")
@click.option("--out-dir", "out_dir", default="perf_runs", type=click.Path())
@click.option("--run-id", default=None, help="Optional fixed run ID")
@click.option("--protocol", "protocol_name", default=None, type=click.Choice([p.value for p in ProtocolName]))
@click.option("--levels", "levels_raw", default=None, help="Comma-separated concurrency ladder (default 1,4,8,16,32,64,100)")
@click.option("--max-tokens", "stress_max_tokens", type=int, default=None, help="Stress max_tokens (default 2048)")
@click.option("--timeout-s", type=float, default=None, help="Whole-request deadline seconds (default 180)")
@click.option("--ttft-slo-ms", type=float, default=None, help="Visible TTFT SLO (default 10000)")
@click.option("--e2e-slo-ms", type=float, default=None, help="E2E SLO (default 60000)")
@click.option("--cooldown-s", type=float, default=None, help="Cooldown between levels (default 15)")
@click.option("--slow-ttft-p50-ms", type=float, default=None, help="Slow-model stop threshold (default 60000)")
@click.option("--fatal-codes", "fatal_codes_raw", default=None, help="Comma-separated fatal error codes; empty string disables")
@click.option("--turns", type=int, default=None, help="Cache turns per session (default 18)")
@click.option("--sessions", type=int, default=None, help="Cache sessions per model (default 2)")
@click.option("--cache-max-tokens", type=int, default=None, help="Cache max_tokens (default 1024)")
@click.option("--turn-wait-s", type=float, default=None, help="Wait between cache turns (default 15)")
@click.option("--first-prompt-tokens", type=float, default=None, help="First prompt target tokens (default 2800)")
@click.option("--turn-growth-tokens", type=float, default=None, help="Per-turn growth tokens (default 3150)")
@click.option("--prompt-cap-tokens", type=float, default=None, help="Prompt cap tokens (default 60000)")
@click.option("--gate-first/--no-gate-first", "gate_first", default=None, help="Skip remaining models when the first calibration fails")
def perf_cmd(
    config_paths: tuple[str, ...],
    stage: str,
    out_dir: str,
    run_id: str | None,
    protocol_name: str | None,
    levels_raw: str | None,
    stress_max_tokens: int | None,
    timeout_s: float | None,
    ttft_slo_ms: float | None,
    e2e_slo_ms: float | None,
    cooldown_s: float | None,
    slow_ttft_p50_ms: float | None,
    fatal_codes_raw: str | None,
    turns: int | None,
    sessions: int | None,
    cache_max_tokens: int | None,
    turn_wait_s: float | None,
    first_prompt_tokens: float | None,
    turn_growth_tokens: float | None,
    prompt_cap_tokens: float | None,
    gate_first: bool | None,
) -> None:
    """Run stress_v2 capacity sweep and/or cache18 long-dialogue prompt-cache probes."""
    try:
        asyncio.run(
            _execute_perf(
                config_paths=config_paths,
                stage=stage,
                out_dir=out_dir,
                run_id=run_id,
                protocol_name=protocol_name,
                levels_raw=levels_raw,
                stress_max_tokens=stress_max_tokens,
                timeout_s=timeout_s,
                ttft_slo_ms=ttft_slo_ms,
                e2e_slo_ms=e2e_slo_ms,
                cooldown_s=cooldown_s,
                slow_ttft_p50_ms=slow_ttft_p50_ms,
                fatal_codes_raw=fatal_codes_raw,
                turns=turns,
                sessions=sessions,
                cache_max_tokens=cache_max_tokens,
                turn_wait_s=turn_wait_s,
                first_prompt_tokens=first_prompt_tokens,
                turn_growth_tokens=turn_growth_tokens,
                prompt_cap_tokens=prompt_cap_tokens,
                gate_first=gate_first,
            )
        )
    except click.ClickException:
        raise
    except Exception as exc:
        console.print(f"[red]Perf run failed:[/red] {exc}")
        sys.exit(3)


@main.command("render")
@click.option("--summary", "summary_path", required=True, type=click.Path(exists=True))
@click.option("--pdf", "pdf_path", required=True, type=click.Path())
@click.option("--html", "html_path", default=None, type=click.Path())
@click.option("--backend", default="auto", type=click.Choice(["auto", "playwright", "weasyprint"]))
def render_cmd(summary_path: str, pdf_path: str, html_path: str | None, backend: str) -> None:
    """Deterministically re-render vendor PDF/HTML from a saved summary.json."""
    summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    if html_path:
        Path(html_path).parent.mkdir(parents=True, exist_ok=True)
        Path(html_path).write_text(render_vendor_html(summary), encoding="utf-8")
    out_pdf = render_vendor_pdf(summary, pdf_path, backend=backend)
    console.print(f"[green]Rendered PDF[/green] -> {out_pdf}")


@main.command("vendor-report")
@click.option("--manifest", "manifest_path", required=True, type=click.Path(exists=True))
@click.option("--policy", "policy_path", default=DEFAULT_POLICY_PATH, type=click.Path(exists=True))
@click.option("--out-dir", "out_dir", required=True, type=click.Path())
@click.option(
    "--policy-date",
    default=None,
    help="Policy effective date shown in the report (default: manifest policy_date, else policy file mtime)",
)
@click.option("--backend", default="auto", type=click.Choice(["auto", "playwright", "weasyprint"]))
@click.option("--html-dir", default=None, type=click.Path())
@click.option("--audit-out", default=None, type=click.Path())
@click.option("--dry-run", is_flag=True, default=False, help="Re-judge and audit only; render nothing")
@click.option(
    "--fail-on-mismatch",
    is_flag=True,
    default=False,
    help="Exit 2 when recomputed verdicts differ from the stored verdicts",
)
def vendor_report_cmd(
    manifest_path: str,
    policy_path: str,
    out_dir: str,
    policy_date: str | None,
    backend: str,
    html_dir: str | None,
    audit_out: str | None,
    dry_run: bool,
    fail_on_mismatch: bool,
) -> None:
    """Re-judge saved summaries under a gate policy and render vendor PDFs with v2 appendices."""
    try:
        policy = load_gate_policy(policy_path)
        manifest = load_report_manifest(manifest_path)
    except Exception as exc:
        console.print(f"[red]Configuration error:[/red] {exc}")
        sys.exit(3)

    if not policy_date:
        policy_date = manifest.get("policy_date") or datetime.fromtimestamp(
            Path(policy_path).stat().st_mtime
        ).strftime("%Y-%m-%d")
    policy_meta = build_policy_meta(policy, policy_date)

    out_root = Path(out_dir)
    audit_models: list[dict[str, Any]] = []
    mismatch_count = 0
    changed_count = 0
    display_count = 0

    tbl = Table(title=f"供应商版报告 · 裁决口径 {policy_date}")
    tbl.add_column("模型")
    tbl.add_column("结论")
    tbl.add_column("判定变化")
    tbl.add_column("输出")

    for entry in manifest["models"]:
        slug = entry["slug"]
        summary = json.loads(Path(entry["summary"]).read_text(encoding="utf-8"))
        rejudged, display_changes = rejudge_summary(summary, policy)
        stored_verdicts = collect_verdicts(summary)
        new_verdicts = collect_verdicts(rejudged)
        verdict_diffs = diff_verdicts(stored_verdicts, new_verdicts)
        if verdict_diffs:
            changed_count += 1
        if fail_on_mismatch and verdict_diffs:
            mismatch_count += 1
        if display_changes:
            display_count += 1

        stress_payload = None
        if entry["stress_v2"] is not None:
            stress_doc = json.loads(Path(entry["stress_v2"]).read_text(encoding="utf-8"))
            stress_payload = build_stress_payload(stress_doc)
        cache_payload = None
        if entry["cache18"] is not None:
            cache_doc = json.loads(Path(entry["cache18"]).read_text(encoding="utf-8"))
            cache_payload = build_cache_payload(cache_doc)

        run_id = summary.get("run_id") or slug
        output_text = "dry-run"
        if not dry_run:
            out_pdf = out_root / slug / f"report_vendor_{run_id}.pdf"
            render_vendor_pdf(
                rejudged,
                out_pdf,
                backend=backend,
                stress_v2=stress_payload,
                cache18=cache_payload,
                policy_meta=policy_meta,
            )
            if html_dir:
                html_path = Path(html_dir) / slug / f"report_vendor_{run_id}.html"
                html_path.parent.mkdir(parents=True, exist_ok=True)
                html_path.write_text(
                    render_vendor_html(
                        rejudged,
                        stress_v2=stress_payload,
                        cache18=cache_payload,
                        policy_meta=policy_meta,
                    ),
                    encoding="utf-8",
                )
            output_text = str(out_pdf)

        old_conclusion = stored_verdicts.get("conclusion")
        new_conclusion = new_verdicts.get("conclusion")
        conclusion_text = (
            f"{old_conclusion} → {new_conclusion}"
            if old_conclusion != new_conclusion
            else str(new_conclusion)
        )
        tbl.add_row(slug, conclusion_text, str(len(verdict_diffs)), output_text)

        audit_models.append(
            {
                "slug": slug,
                "provider": entry.get("provider") or "",
                "run_id": run_id,
                "stored": stored_verdicts,
                "recomputed": new_verdicts,
                "verdict_diffs": verdict_diffs,
                "display_corrections": display_changes,
                "stress_v2": {
                    "levels": len(stress_payload["rows"]) if stress_payload else 0,
                    "levels_not_run": stress_payload["levels_not_run"]
                    if stress_payload
                    else [],
                },
                "cache18_status": cache_payload["status"] if cache_payload else "absent",
            }
        )

    console.print(tbl)
    console.print(
        f"Models: {len(audit_models)} · 判定有变化: {changed_count} · "
        f"展示值修正: {display_count}"
    )
    if audit_out:
        audit = {
            "policy": {
                "path": str(policy_path),
                "date": policy_date,
                "version": policy.version,
                "thresholds": policy_meta["thresholds"],
            },
            "models": audit_models,
            "summary": {
                "total": len(audit_models),
                "with_verdict_changes": changed_count,
                "with_display_corrections": display_count,
                "mismatches": mismatch_count,
            },
        }
        audit_path = Path(audit_out)
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text(
            json.dumps(audit, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        console.print(f"Audit        : {audit_path}")
    if mismatch_count:
        sys.exit(2)


@main.command("diff")
@click.option("--prev", "prev_path", required=True, type=click.Path(exists=True))
@click.option("--curr", "curr_path", required=True, type=click.Path(exists=True))
@click.option("--policy", "policy_path", default=None, type=click.Path(exists=True))
def diff_cmd(prev_path: str, curr_path: str, policy_path: str | None) -> None:
    """Compare two summary.json snapshots for drift and regressions."""
    prev = json.loads(Path(prev_path).read_text(encoding="utf-8"))
    curr = json.loads(Path(curr_path).read_text(encoding="utf-8"))
    thresholds = load_gate_policy(policy_path).drift_thresholds if policy_path else None
    diff_rep = compare_summaries(prev, curr, thresholds=thresholds)
    console.print(json.dumps(diff_rep.model_dump(), ensure_ascii=False, indent=2))
    if diff_rep.highest_severity in ("P0", "P1"):
        sys.exit(1)


@main.command("notify")
@click.option("--prev", "prev_path", required=True, type=click.Path(exists=True))
@click.option("--curr", "curr_path", required=True, type=click.Path(exists=True))
@click.option("--channel", default="feishu", type=click.Choice(["feishu", "wecom", "slack"]))
@click.option("--webhook", default=None, help="Webhook URL")
@click.option("--dry-run", is_flag=True, default=False)
@click.option("--out", "out_path", default=None, type=click.Path())
def notify_cmd(
    prev_path: str,
    curr_path: str,
    channel: str,
    webhook: str | None,
    dry_run: bool,
    out_path: str | None,
) -> None:
    """Build or send Feishu/WeCom/Slack drift alert payload."""
    prev = json.loads(Path(prev_path).read_text(encoding="utf-8"))
    curr = json.loads(Path(curr_path).read_text(encoding="utf-8"))
    diff_rep = compare_summaries(prev, curr)
    payload = build_notification_payload(channel, diff_rep)
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out_path:
        Path(out_path).write_text(text, encoding="utf-8")
    if dry_run or not webhook:
        console.print(text)
        return
    status = send_webhook(webhook, payload)
    console.print(f"[green]Webhook sent[/green] ({channel}) HTTP {status}")


@main.command("mock-server")
@click.option("--host", default="127.0.0.1")
@click.option("--port", default=18080, type=int)
@click.option(
    "--scenario",
    default="perfect",
    type=click.Choice(["perfect", "realistic-mixed", "bad-billing", "protocol-broken"]),
)
def mock_server_cmd(host: str, port: int, scenario: str) -> None:
    """Start local 3-protocol mock FastAPI server for zero-cost testing."""
    app = create_mock_app(scenario=scenario)
    uvicorn.run(app, host=host, port=port, log_level="warning")


@main.command("dashboard")
@click.option("--db", "db_path", default="runs/eval_gate.sqlite", type=click.Path())
@click.option("--host", default="127.0.0.1")
@click.option("--port", default=8501, type=int)
def dashboard_cmd(db_path: str, host: str, port: int) -> None:
    """Launch local offline HTML trend & vendor comparison dashboard."""
    app = create_dashboard_app(db_path)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
