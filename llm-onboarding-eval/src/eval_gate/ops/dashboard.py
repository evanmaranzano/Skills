from __future__ import annotations

import html
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from eval_gate.storage.repo import EvalRepository


def _build_dashboard_html(runs: list[dict[str, Any]]) -> str:
    rows_html = []
    for r in runs:
        m = r.get("metrics_raw") or {}
        conc = r.get("conclusion", "-")
        badge_cls = "pass" if conc == "通过" else ("fail" if conc == "未通过" else "warn")
        rows_html.append(
            "<tr>"
            f"<td><code>{html.escape(str(r.get('run_id', '')))}</code></td>"
            f"<td>{html.escape(str(r.get('provider_name', '')))}</td>"
            f"<td>{html.escape(str(r.get('target_model', '')))}</td>"
            f"<td>{html.escape(str(r.get('endpoint_protocol', '')))}</td>"
            f"<td><span class='badge {badge_cls}'>{html.escape(conc)}</span></td>"
            f"<td>{m.get('request_success_rate', 0)*100:.2f}%</td>"
            f"<td>{m.get('e2e_p90_ms', 0) or 0:.0f} ms</td>"
            f"<td>{m.get('cache_hit_rate', 0)*100:.1f}%</td>"
            f"<td>{m.get('total_cost_rmb', 0):.4f} 元</td>"
            f"<td>{html.escape(str(r.get('generated_at_short', '')))}</td>"
            "</tr>"
        )

    # Inline SVG bar chart comparing P90 latency across latest runs
    bars_svg = []
    sample = list(reversed(runs[:10]))
    max_p90 = max([(x.get("metrics_raw") or {}).get("e2e_p90_ms") or 1.0 for x in sample] + [1.0])
    for idx, r in enumerate(sample):
        p90 = (r.get("metrics_raw") or {}).get("e2e_p90_ms") or 0.0
        h = max(4, int((p90 / max_p90) * 110))
        x = 30 + idx * 62
        y = 130 - h
        color = "#1e8e3e" if r.get("conclusion") == "通过" else "#d93025"
        bars_svg.append(
            f'<rect x="{x}" y="{y}" width="36" height="{h}" fill="{color}" rx="3"/>'
            f'<text x="{x+18}" y="148" text-anchor="middle" font-size="10" fill="#4b5563">{html.escape(str(r.get("run_id",""))[:6])}</text>'
            f'<text x="{x+18}" y="{y-4}" text-anchor="middle" font-size="10" fill="#111827">{int(p90)}</text>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>LLM 准入评测趋势看板</title>
  <style>
    body {{ font-family: "Microsoft YaHei", sans-serif; margin: 24px; background: #f8fafc; color: #111827; }}
    .card {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 8px; padding: 18px; margin-bottom: 18px; }}
    h1 {{ margin: 0 0 6px; font-size: 20px; }}
    .sub {{ color: #6b7280; font-size: 13px; margin: 0 0 16px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ border-bottom: 1px solid #e5e7eb; padding: 9px 10px; text-align: left; }}
    th {{ background: #ebf3fa; font-weight: 600; }}
    .badge {{ padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; }}
    .pass {{ background: #dcfce7; color: #166534; }}
    .fail {{ background: #fee2e2; color: #991b1b; }}
    .warn {{ background: #ffedd5; color: #9a3412; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>模型接入评测与多供应商横向对比看板</h1>
    <p class="sub">离线自包含视图 · 共记录 {len(runs)} 次评测运行</p>
    <svg width="680" height="165" viewBox="0 0 680 165" style="max-width:100%;">
      <line x1="20" y1="130" x2="660" y2="130" stroke="#cbd5e1" stroke-width="1"/>
      {''.join(bars_svg)}
    </svg>
    <div style="font-size:11px; color:#6b7280;">最近运行 E2E P90 时延 (ms) 趋势（绿=通过 / 红=未通过）</div>
  </div>
  <div class="card">
    <table>
      <thead>
        <tr>
          <th>Run ID</th><th>供应商</th><th>目标模型</th><th>主协议</th><th>结论</th>
          <th>请求成功率</th><th>E2E P90</th><th>缓存命中</th><th>费用</th><th>完成时间</th>
        </tr>
      </thead>
      <tbody>
        {''.join(rows_html) if rows_html else '<tr><td colspan="10">暂无评测记录</td></tr>'}
      </tbody>
    </table>
  </div>
</body>
</html>"""


def create_dashboard_app(db_path: str | Path) -> FastAPI:
    app = FastAPI(title="eval-gate-dashboard")
    repo = EvalRepository(db_path)

    @app.get("/", response_class=HTMLResponse)
    def index(provider: str | None = None, model: str | None = None) -> str:
        runs = repo.list_runs(provider_name=provider, target_model=model, limit=100)
        return _build_dashboard_html(runs)

    @app.get("/api/runs", response_class=JSONResponse)
    def api_runs(provider: str | None = None, model: str | None = None) -> list[dict[str, Any]]:
        return repo.list_runs(provider_name=provider, target_model=model, limit=100)

    return app
