from __future__ import annotations

from collections import defaultdict

from pydantic import BaseModel

from eval_gate.evaluators.contract_checker import CaseEvaluation


class StabilitySummary(BaseModel):
    repeat_k: int
    total_cases: int
    valid_cases: int
    consistency_rate: float | None = None


def evaluate_stability(
    evaluations_by_repeat: list[CaseEvaluation],
    repeat_k: int,
) -> StabilitySummary:
    """Compute cross-repeat answer consistency for cases with >=2 valid repeats."""
    if repeat_k <= 1:
        return StabilitySummary(repeat_k=repeat_k, total_cases=0, valid_cases=0, consistency_rate=None)

    grouped: dict[str, list[str]] = defaultdict(list)
    all_case_ids: set[str] = set()
    for ev in evaluations_by_repeat:
        all_case_ids.add(ev.case_id)
        if ev.valid and ev.normalized_answer is not None:
            grouped[ev.case_id].append(ev.normalized_answer)

    valid_cases = 0
    consistent_pairs = 0
    total_pairs = 0

    for cid, answers in grouped.items():
        if len(answers) < 2:
            continue
        valid_cases += 1
        # Pairwise agreement ratio across repeats for this question
        n = len(answers)
        for i in range(n):
            for j in range(i + 1, n):
                total_pairs += 1
                if answers[i] == answers[j]:
                    consistent_pairs += 1

    rate = (consistent_pairs / total_pairs) if total_pairs > 0 else None
    return StabilitySummary(
        repeat_k=repeat_k,
        total_cases=len(all_case_ids),
        valid_cases=valid_cases,
        consistency_rate=rate,
    )
