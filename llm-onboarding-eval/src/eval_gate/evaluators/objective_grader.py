from __future__ import annotations

import csv
import io
import re
from decimal import Decimal, InvalidOperation
from typing import Any

from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.protocols.base import ErrorType, TelemetryEvent


def extract_ans_tag(text: str) -> str:
    m = re.search(r"<ans>(.*?)</ans>", text, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return text.strip()


def _normalize_decimal(raw: str) -> Decimal | None:
    cleaned = extract_ans_tag(raw)
    cleaned = cleaned.replace(",", "").replace("，", "").strip()
    # Extract trailing or standalone numeric token if model included unit
    m = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not m:
        return None
    try:
        return Decimal(m.group(0))
    except InvalidOperation:
        return None


def _parse_csv_matrix(raw: str) -> list[list[str]]:
    cleaned = extract_ans_tag(raw)
    cleaned = re.sub(r"^```(?:csv)?\s*\n?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\n?```$", "", cleaned).strip()
    if not cleaned:
        return []
    reader = csv.reader(io.StringIO(cleaned))
    rows = [[cell.strip() for cell in row] for row in reader if any(c.strip() for c in row)]
    return rows


def normalize_objective_answer(case: dict[str, Any], text: str) -> str:
    grader = case["grader"]
    if grader == "decimal_exact":
        d = _normalize_decimal(text)
        return str(d.normalize()) if d is not None else extract_ans_tag(text)
    if grader == "choice_exact":
        return extract_ans_tag(text).strip().upper()
    if grader == "ordered_list":
        ans = extract_ans_tag(text)
        items = [x.strip() for x in re.split(r"[,，\s]+", ans) if x.strip()]
        return ",".join(items)
    if grader == "csv_table":
        rows = _parse_csv_matrix(text)
        return "\n".join(",".join(r) for r in rows)
    return text.strip()


def evaluate_objective(case: dict[str, Any], event: TelemetryEvent) -> CaseEvaluation:
    if event.error_type != ErrorType.NONE:
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=False,
            passed=False,
            reason=f"{event.error_type.value}: {event.error_message}",
        )

    text = event.visible_text
    grader = case["grader"]
    norm = normalize_objective_answer(case, text)

    if grader == "decimal_exact":
        got = _normalize_decimal(text)
        exp = _normalize_decimal(str(case["expected"]))
        passed = got is not None and exp is not None and got == exp
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=True,
            passed=passed,
            normalized_answer=norm,
            reason="" if passed else f"expected={exp}, got={got}",
        )

    if grader == "choice_exact":
        exp = str(case["expected"]).strip().upper()
        got = extract_ans_tag(text).strip().upper()
        passed = got == exp
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=True,
            passed=passed,
            normalized_answer=norm,
            reason="" if passed else f"expected={exp}, got={got}",
        )

    if grader == "ordered_list":
        exp_items = [str(x).strip() for x in case["expected"]]
        ans = extract_ans_tag(text)
        got_items = [x.strip() for x in re.split(r"[,，]+", ans) if x.strip()]
        passed = got_items == exp_items
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=True,
            passed=passed,
            normalized_answer=norm,
            reason="" if passed else f"expected={exp_items}, got={got_items}",
        )

    if grader == "csv_table":
        exp_rows = _parse_csv_matrix(str(case["expected_csv"]))
        got_rows = _parse_csv_matrix(text)
        passed = got_rows == exp_rows
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=True,
            passed=passed,
            normalized_answer=norm,
            reason="" if passed else f"csv mismatch: got {got_rows}",
        )

    if grader == "constraints":
        c = case["constraints"]
        stripped = text.strip()
        lines = [ln for ln in stripped.splitlines() if ln != ""]
        failures: list[str] = []

        if "exact_text" in c and stripped != c["exact_text"]:
            failures.append(f"exact_text mismatch")
        if "line_count" in c and len(lines) != int(c["line_count"]):
            failures.append(f"line_count={len(lines)}!={c['line_count']}")
        if "exact_lines" in c and lines != c["exact_lines"]:
            failures.append("exact_lines mismatch")
        if "line_prefixes" in c:
            prefs = c["line_prefixes"]
            if len(lines) != len(prefs) or any(not ln.startswith(p) for ln, p in zip(lines, prefs)):
                failures.append("line_prefixes mismatch")
        if "max_line_chars" in c:
            mx = int(c["max_line_chars"])
            if any(len(ln) > mx for ln in lines):
                failures.append(f"line exceeds {mx} chars")
        char_len = len(stripped.replace("\n", "").replace("\r", ""))
        if "min_chars" in c and char_len < int(c["min_chars"]):
            failures.append(f"chars={char_len}<{c['min_chars']}")
        if "max_chars" in c and char_len > int(c["max_chars"]):
            failures.append(f"chars={char_len}>{c['max_chars']}")
        if "starts_with" in c and not stripped.startswith(c["starts_with"]):
            failures.append("starts_with mismatch")
        if "ends_with" in c and not stripped.endswith(c["ends_with"]):
            failures.append("ends_with mismatch")
        for sub in c.get("must_contain", []):
            if sub not in stripped:
                failures.append(f"missing:{sub}")
        for sub in c.get("must_not_contain", []):
            if sub in stripped:
                failures.append(f"forbidden:{sub}")
        if "forbid_regex" in c and re.search(c["forbid_regex"], stripped):
            failures.append(f"matched forbidden regex {c['forbid_regex']}")

        passed = len(failures) == 0
        return CaseEvaluation(
            suite="objective_comprehensive",
            case_id=case["case_id"],
            protocol=event.protocol,
            sub_key=case.get("category", ""),
            valid=True,
            passed=passed,
            normalized_answer=stripped,
            reason="; ".join(failures),
        )

    return CaseEvaluation(
        suite="objective_comprehensive",
        case_id=case["case_id"],
        protocol=event.protocol,
        valid=False,
        passed=False,
        reason=f"unknown grader: {grader}",
    )
