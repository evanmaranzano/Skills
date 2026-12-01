from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.protocols.base import ErrorType, TelemetryEvent


def normalize_authenticity_text(text: str, mode: str = "exact_stripped") -> str:
    s = text.strip()
    if mode == "whitespace_collapsed":
        s = re.sub(r"\s+", " ", s)
    return s


def load_baseline(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def evaluate_authenticity(
    case: dict[str, Any],
    event: TelemetryEvent,
    baseline_answers: dict[str, str],
) -> CaseEvaluation:
    cid = case["case_id"]
    if event.error_type != ErrorType.NONE:
        return CaseEvaluation(
            suite="model_authenticity",
            case_id=cid,
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=False,
            passed=False,
            reason=f"{event.error_type.value}: {event.error_message}",
        )

    mode = case.get("normalize", "exact_stripped")
    norm = normalize_authenticity_text(event.visible_text, mode=mode)
    expected = baseline_answers.get(cid)
    if expected is None:
        return CaseEvaluation(
            suite="model_authenticity",
            case_id=cid,
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=False,
            passed=False,
            normalized_answer=norm,
            reason="missing baseline entry",
        )

    matched = norm == normalize_authenticity_text(expected, mode=mode)
    return CaseEvaluation(
        suite="model_authenticity",
        case_id=cid,
        protocol=event.protocol,
        sub_key=case.get("category", ""),
        valid=True,
        passed=matched,
        normalized_answer=norm,
        reason="" if matched else f"baseline mismatch (got={norm[:40]!r})",
    )


def compute_jsd(dist_p: dict[str, float], dist_q: dict[str, float]) -> float:
    """L2 statistical fingerprinting: Jensen-Shannon Divergence in [0, 1] (base 2)."""
    keys = set(dist_p.keys()) | set(dist_q.keys())
    if not keys:
        return 0.0
    sum_p = sum(dist_p.values()) or 1.0
    sum_q = sum(dist_q.values()) or 1.0
    p = {k: dist_p.get(k, 0.0) / sum_p for k in keys}
    q = {k: dist_q.get(k, 0.0) / sum_q for k in keys}
    m = {k: 0.5 * (p[k] + q[k]) for k in keys}

    def _kl(a: dict[str, float], b: dict[str, float]) -> float:
        total = 0.0
        for k in keys:
            if a[k] > 0 and b[k] > 0:
                total += a[k] * math.log2(a[k] / b[k])
        return total

    return max(0.0, min(1.0, 0.5 * _kl(p, m) + 0.5 * _kl(q, m)))
