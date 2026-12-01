from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"


def _status_class(val: str) -> str:
    if val.startswith("通过") or val.startswith("达标"):
        return "status-badge status-pass"
    if val.startswith("未通过") or val.startswith("未达标"):
        return "status-badge status-fail"
    if val == "无法判定":
        return "status-badge status-inconclusive"
    if val == "仅展示":
        return "status-badge status-display"
    return "status-badge status-muted"


def _get_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    env.globals["status_class"] = _status_class
    return env


def render_vendor_html(
    summary: dict[str, Any],
    stress_v2: dict[str, Any] | None = None,
    cache18: dict[str, Any] | None = None,
    policy_meta: dict[str, Any] | None = None,
) -> str:
    """Pure deterministic function from sanitized summary.json -> vendor HTML.

    ``stress_v2`` / ``cache18`` / ``policy_meta`` are optional aggregated
    appendix payloads. When omitted, the template renders exactly as before.
    """
    env = _get_env()
    css_text = (TEMPLATE_DIR / "vendor_report.css").read_text(encoding="utf-8")
    has_safety = any(d.get("key") == "safety" for d in summary.get("dimensions", []))
    tmpl = env.get_template("vendor_report.html.j2")
    return tmpl.render(
        summary=summary,
        css_text=css_text,
        has_safety=has_safety,
        stress_v2=stress_v2,
        cache18=cache18,
        policy_meta=policy_meta,
    )


def render_internal_html(
    summary: dict[str, Any],
    debug_details: dict[str, Any],
    output_html_path: str | Path,
) -> Path:
    env = _get_env()
    tmpl = env.get_template("internal_debug.html.j2")
    html = tmpl.render(summary=summary, details=debug_details)
    out = Path(output_html_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out


def _render_pdf_playwright(html_text: str, output_pdf_path: Path, summary: dict[str, Any]) -> None:
    from playwright.sync_api import sync_playwright

    run_id = summary.get("run_id", "")
    gen_short = summary.get("generated_at_short", "")
    footer_html = (
        '<div style="width:100%; font-size:9px; color:#6b7280; '
        "font-family:'Microsoft YaHei','PingFang SC',sans-serif; "
        'padding:0 16mm; display:flex; justify-content:flex-start;">'
        f"<span>报告编号 {run_id} · 生成时间 {gen_short} · 第 <span class=\"pageNumber\"></span> 页</span>"
        "</div>"
    )
    header_html = "<div></div>"

    with sync_playwright() as p:
        browser = None
        last_err: Exception | None = None
        for channel in ("chrome", "msedge", None):
            try:
                if channel:
                    browser = p.chromium.launch(channel=channel, headless=True)
                else:
                    browser = p.chromium.launch(headless=True)
                break
            except Exception as exc:
                last_err = exc
                continue
        if browser is None:
            raise RuntimeError(f"Unable to launch Chromium/Chrome/Edge for PDF rendering: {last_err}")

        try:
            page = browser.new_page()
            page.set_content(html_text, wait_until="load")
            page.pdf(
                path=str(output_pdf_path),
                format="A4",
                print_background=True,
                display_header_footer=True,
                header_template=header_html,
                footer_template=footer_html,
                margin={"top": "18mm", "bottom": "20mm", "left": "16mm", "right": "16mm"},
            )
        finally:
            browser.close()


def _render_pdf_weasyprint(html_text: str, output_pdf_path: Path, summary: dict[str, Any]) -> None:
    import weasyprint  # type: ignore

    run_id = summary.get("run_id", "")
    gen_short = summary.get("generated_at_short", "")
    extra_css = (
        "@page { @bottom-left { "
        f'content: "报告编号 {run_id} · 生成时间 {gen_short} · 第 " counter(page) " 页"; '
        'font-size: 9px; color: #6b7280; font-family: "Microsoft YaHei", "Noto Sans CJK SC", sans-serif; } }'
    )
    weasyprint.HTML(string=html_text).write_pdf(
        str(output_pdf_path),
        stylesheets=[weasyprint.CSS(string=extra_css)],
    )


def render_vendor_pdf(
    summary: dict[str, Any],
    output_pdf_path: str | Path,
    backend: str = "auto",
    stress_v2: dict[str, Any] | None = None,
    cache18: dict[str, Any] | None = None,
    policy_meta: dict[str, Any] | None = None,
) -> Path:
    out = Path(output_pdf_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_vendor_html(
        summary, stress_v2=stress_v2, cache18=cache18, policy_meta=policy_meta
    )

    chosen = backend
    if chosen == "auto":
        if os.name == "nt":
            chosen = "playwright"
        else:
            try:
                import weasyprint  # noqa: F401
                chosen = "weasyprint"
            except ImportError:
                chosen = "playwright"

    if chosen == "weasyprint":
        _render_pdf_weasyprint(html_text, out, summary)
    else:
        _render_pdf_playwright(html_text, out, summary)
    return out
