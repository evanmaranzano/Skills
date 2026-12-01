from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from eval_gate.evaluators.contract_checker import CaseEvaluation
from eval_gate.protocols.base import ErrorType, TelemetryEvent


class EvalRepository:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    provider_name TEXT NOT NULL,
                    target_model TEXT NOT NULL,
                    primary_protocol TEXT NOT NULL,
                    conclusion TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    dataset_version TEXT NOT NULL,
                    total_cost_rmb REAL DEFAULT 0.0
                );
                CREATE TABLE IF NOT EXISTS telemetry_events (
                    event_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    role TEXT NOT NULL,
                    suite TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    sub_key TEXT,
                    repeat_idx INTEGER,
                    http_status INTEGER,
                    error_type TEXT NOT NULL,
                    error_message TEXT,
                    ttfb_ms REAL,
                    ttft_reasoning_ms REAL,
                    ttft_visible_ms REAL,
                    e2e_ms REAL,
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    total_tokens INTEGER,
                    cached_tokens INTEGER,
                    usage_anomaly INTEGER,
                    usage_anomaly_reasons TEXT,
                    raw_request_json TEXT,
                    raw_response_json TEXT,
                    visible_text TEXT,
                    reasoning_text TEXT
                );
                CREATE TABLE IF NOT EXISTS case_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    suite TEXT NOT NULL,
                    case_id TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    sub_key TEXT,
                    valid INTEGER NOT NULL,
                    passed INTEGER NOT NULL,
                    reason TEXT
                );
                CREATE TABLE IF NOT EXISTS run_summaries (
                    run_id TEXT PRIMARY KEY,
                    summary_json TEXT NOT NULL
                );
                """
            )

    def save_run(
        self,
        summary: dict[str, Any],
        events: list[TelemetryEvent],
        evaluations: list[CaseEvaluation],
    ) -> None:
        run_id = summary["run_id"]
        econ_cost = summary.get("metrics_raw", {}).get("total_cost_rmb", 0.0)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs
                (run_id, provider_name, target_model, primary_protocol, conclusion, completed_at, dataset_version, total_cost_rmb)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    summary.get("provider_name", ""),
                    summary.get("target_model", ""),
                    summary.get("primary_protocol", ""),
                    summary.get("conclusion", ""),
                    summary.get("completed_at", ""),
                    summary.get("dataset_version", ""),
                    float(econ_cost or 0.0),
                ),
            )
            conn.execute("DELETE FROM telemetry_events WHERE run_id = ?", (run_id,))
            conn.execute("DELETE FROM case_results WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO telemetry_events (
                    event_id, run_id, protocol, role, suite, case_id, sub_key, repeat_idx,
                    http_status, error_type, error_message, ttfb_ms, ttft_reasoning_ms,
                    ttft_visible_ms, e2e_ms, input_tokens, output_tokens, total_tokens,
                    cached_tokens, usage_anomaly, usage_anomaly_reasons, raw_request_json,
                    raw_response_json, visible_text, reasoning_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        ev.event_id,
                        run_id,
                        ev.protocol.value,
                        ev.role,
                        ev.suite,
                        ev.case_id,
                        ev.sub_key,
                        ev.repeat_idx,
                        ev.http_status,
                        ev.error_type.value,
                        ev.error_message,
                        ev.ttfb_ms,
                        ev.ttft_reasoning_ms,
                        ev.ttft_visible_ms,
                        ev.e2e_ms,
                        ev.usage.input_tokens,
                        ev.usage.output_tokens,
                        ev.usage.total_tokens,
                        ev.usage.cached_tokens,
                        1 if ev.usage_anomaly else 0,
                        json.dumps(ev.usage_anomaly_reasons, ensure_ascii=False),
                        ev.raw_request_json[:4000],
                        ev.raw_response_json[:8000],
                        ev.visible_text[:4000],
                        ev.reasoning_text[:4000],
                    )
                    for ev in events
                ],
            )
            conn.executemany(
                """
                INSERT INTO case_results (run_id, suite, case_id, protocol, sub_key, valid, passed, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        ce.suite,
                        ce.case_id,
                        ce.protocol.value,
                        ce.sub_key,
                        1 if ce.valid else 0,
                        1 if ce.passed else 0,
                        ce.reason,
                    )
                    for ce in evaluations
                ],
            )
            conn.execute(
                "INSERT OR REPLACE INTO run_summaries (run_id, summary_json) VALUES (?, ?)",
                (run_id, json.dumps(summary, ensure_ascii=False)),
            )

    def load_summary(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT summary_json FROM run_summaries WHERE run_id = ?", (run_id,)
            ).fetchone()
            return json.loads(row["summary_json"]) if row else None

    def list_runs(
        self,
        provider_name: str | None = None,
        target_model: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = "SELECT summary_json FROM run_summaries rs JOIN runs r ON rs.run_id = r.run_id WHERE 1=1"
        params: list[Any] = []
        if provider_name:
            query += " AND r.provider_name = ?"
            params.append(provider_name)
        if target_model:
            query += " AND r.target_model = ?"
            params.append(target_model)
        query += " ORDER BY r.completed_at DESC LIMIT ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [json.loads(r["summary_json"]) for r in rows]

    def load_run_debug_details(self, run_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            failed_cases = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM case_results WHERE run_id = ? AND passed = 0 ORDER BY suite, protocol, case_id",
                    (run_id,),
                ).fetchall()
            ]
            error_events = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT event_id, protocol, suite, case_id, http_status, error_type,
                           error_message, usage_anomaly, usage_anomaly_reasons,
                           raw_request_json, raw_response_json, visible_text, reasoning_text
                    FROM telemetry_events
                    WHERE run_id = ? AND (error_type != ? OR usage_anomaly = 1)
                    ORDER BY protocol, suite, case_id
                    """,
                    (run_id, ErrorType.NONE.value),
                ).fetchall()
            ]
            return {"failed_cases": failed_cases, "error_events": error_events}
