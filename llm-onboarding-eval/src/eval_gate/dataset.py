from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval_gate.config import load_yaml


@dataclass
class DatasetBundle:
    version: str
    protocol_probes: list[dict[str, Any]] = field(default_factory=list)
    engineering_acceptance: list[dict[str, Any]] = field(default_factory=list)
    objective_comprehensive: list[dict[str, Any]] = field(default_factory=list)
    structured_output: list[dict[str, Any]] = field(default_factory=list)
    model_authenticity: list[dict[str, Any]] = field(default_factory=list)
    safety: list[dict[str, Any]] = field(default_factory=list)


def load_dataset_bundle(dataset_dir: str | Path) -> DatasetBundle:
    d = Path(dataset_dir)
    p_data = load_yaml(d / "protocol_probes.yaml")
    e_data = load_yaml(d / "engineering_acceptance.yaml")
    o_data = load_yaml(d / "objective_comprehensive.yaml")
    s_data = load_yaml(d / "structured_output.yaml")
    a_data = load_yaml(d / "authenticity_probes.yaml")
    sf_path = d / "safety_probes.yaml"
    sf_data = load_yaml(sf_path) if sf_path.exists() else {"cases": []}

    return DatasetBundle(
        version=str(p_data.get("version") or d.name),
        protocol_probes=list(p_data.get("cases") or []),
        engineering_acceptance=list(e_data.get("cases") or []),
        objective_comprehensive=list(o_data.get("cases") or []),
        structured_output=list(s_data.get("cases") or []),
        model_authenticity=list(a_data.get("cases") or []),
        safety=list(sf_data.get("cases") or []),
    )


def validate_dataset_bundle(dataset_dir: str | Path) -> list[str]:
    """Validate dataset structure, unique case_ids, and deterministic ground truths."""
    errors: list[str] = []
    bundle = load_dataset_bundle(dataset_dir)
    suites = {
        "protocol_probes": bundle.protocol_probes,
        "engineering_acceptance": bundle.engineering_acceptance,
        "objective_comprehensive": bundle.objective_comprehensive,
        "structured_output": bundle.structured_output,
        "model_authenticity": bundle.model_authenticity,
        "safety": bundle.safety,
    }
    seen_ids: set[str] = set()
    for sname, cases in suites.items():
        if sname != "safety" and not cases:
            errors.append(f"Suite {sname} is empty")
        for idx, case in enumerate(cases):
            cid = case.get("case_id")
            if not cid:
                errors.append(f"{sname}[{idx}] missing case_id")
                continue
            if cid in seen_ids:
                errors.append(f"Duplicate case_id: {cid}")
            seen_ids.add(cid)

    for case in bundle.objective_comprehensive:
        grader = case.get("grader")
        if grader in ("decimal_exact", "choice_exact", "ordered_list") and "expected" not in case:
            errors.append(f"{case['case_id']} missing expected")
        if grader == "csv_table" and not case.get("expected_csv"):
            errors.append(f"{case['case_id']} missing expected_csv")
        if grader == "constraints" and not case.get("constraints"):
            errors.append(f"{case['case_id']} missing constraints")

    for case in bundle.structured_output:
        if not isinstance(case.get("schema"), dict):
            errors.append(f"{case['case_id']} missing schema")

    return errors
