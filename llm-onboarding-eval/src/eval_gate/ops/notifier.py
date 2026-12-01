from __future__ import annotations

from typing import Any

import httpx

from eval_gate.ops.diff_engine import DiffReport


def build_feishu_card(diff: DiffReport) -> dict[str, Any]:
    template_color = "red" if diff.highest_severity == "P0" else ("orange" if diff.highest_severity == "P1" else "green")
    lines = [
        f"**供应商**: {diff.provider_name} | **模型**: `{diff.target_model}`",
        f"**对比批次**: `{diff.prev_run_id}` ({diff.prev_conclusion}) → `{diff.curr_run_id}` ({diff.curr_conclusion})",
    ]
    if diff.findings:
        lines.append("**漂移告警明细**:")
        for f in diff.findings:
            lines.append(f"- [{f.severity}] {f.message}")
    else:
        lines.append("本次巡检未发现指标退化或契约漂移。")

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "title": {"tag": "plain_text", "content": f"[{diff.highest_severity}] 大模型巡检漂移告警"},
                "template": template_color,
            },
            "elements": [{"tag": "markdown", "content": "\n".join(lines)}],
        },
    }


def build_wecom_markdown(diff: DiffReport) -> dict[str, Any]:
    lines = [
        f"### [{diff.highest_severity}] 大模型巡检告警",
        f"> 供应商：{diff.provider_name} | 模型：`{diff.target_model}`",
        f"> 批次：`{diff.prev_run_id}` → `{diff.curr_run_id}`（结论：{diff.curr_conclusion}）",
    ]
    for f in diff.findings:
        lines.append(f"- **{f.severity}** {f.message}")
    if not diff.findings:
        lines.append("- 未检测到指标退化")
    return {"msgtype": "markdown", "markdown": {"content": "\n".join(lines)}}


def build_slack_payload(diff: DiffReport) -> dict[str, Any]:
    bullets = "\n".join(f"• *[{f.severity}]* {f.message}" for f in diff.findings) or "• No drift detected."
    return {
        "text": f"[{diff.highest_severity}] LLM Patrol Alert: {diff.provider_name} / {diff.target_model}",
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*[{diff.highest_severity}] LLM Patrol Alert*\n"
                        f"Vendor: `{diff.provider_name}` | Model: `{diff.target_model}`\n"
                        f"Runs: `{diff.prev_run_id}` -> `{diff.curr_run_id}` ({diff.curr_conclusion})\n"
                        f"{bullets}"
                    ),
                },
            }
        ],
    }


def build_notification_payload(channel: str, diff: DiffReport) -> dict[str, Any]:
    if channel == "feishu":
        return build_feishu_card(diff)
    if channel == "wecom":
        return build_wecom_markdown(diff)
    if channel == "slack":
        return build_slack_payload(diff)
    raise ValueError(f"Unsupported notification channel: {channel}")


def send_webhook(webhook_url: str, payload: dict[str, Any], timeout_s: float = 10.0) -> int:
    resp = httpx.post(webhook_url, json=payload, timeout=timeout_s)
    resp.raise_for_status()
    return resp.status_code
