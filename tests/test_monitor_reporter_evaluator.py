"""Unit tests for Phase 12 (monitor & reporter) and Phase 14 (benchmark evaluator)."""

from __future__ import annotations

import json
from pathlib import Path

from backend.services.evaluator import evaluate_benchmark
from backend.services.monitor import EventLogger, sample_resources
from backend.services.reporter import generate_morning_report


def test_event_logger_appends_jsonl_and_redacts_secrets(tmp_path: Path):
    log_path = tmp_path / "events.jsonl"
    logger = EventLogger(log_path)
    logger.log_event(
        run_id="R01",
        case_id="C01",
        stage="pr_publish",
        outcome="error",
        error="Failed with ghp_1234567890abcdef1234567890 and squ_abcdef1234567890",
        details={"github_token": "should_redact", "safe_key": "ok"},
    )
    events = logger.read_events(run_id="R01")
    assert len(events) == 1
    raw = log_path.read_text(encoding="utf-8")
    assert "ghp_1234567890" not in raw
    assert "squ_abcdef123456" not in raw
    assert "should_redact" not in raw
    assert events[0]["details"]["safe_key"] == "ok"


def test_sample_resources_returns_psutil_metrics():
    sample = sample_resources()
    assert 0.0 <= sample["cpu_percent"] <= 100.0
    assert sample["ram_total_mb"] > 0
    assert 0.0 <= sample["ram_percent"] <= 100.0


def test_morning_report_metrics_and_percentiles(tmp_path: Path):
    runs = [
        {"run_id": "R01", "status": "verified", "duration_seconds": 10.0, "reason": "ok"},
        {"run_id": "R02", "status": "rejected", "duration_seconds": 20.0, "reason": "regression"},
        {"run_id": "R03", "status": "error", "duration_seconds": 30.0, "reason": "timeout exceeded"},
    ]
    events = [
        {"timestamp": "2026-12-20T00:00:00+00:00", "stage": "heartbeat", "details": {"cpu_percent": 40.0, "ram_percent": 55.0}},
        {"timestamp": "2026-12-20T01:00:00+00:00", "stage": "heartbeat", "details": {"cpu_percent": 72.5, "ram_percent": 68.0}},
        {"timestamp": "2026-12-20T01:05:00+00:00", "stage": "worker_restart", "outcome": "requeued"},
    ]
    out_path = tmp_path / "morning_report.json"
    report = generate_morning_report(runs=runs, events=events, output_path=out_path)

    assert report["total_completed_jobs"] == 3
    assert report["verified_repairs"] == 1
    assert report["rejected_candidates"] == 1
    assert report["errors"] == 1
    assert report["timeouts"] == 1
    assert report["median_execution_seconds"] == 20.0
    assert report["p95_execution_seconds"] == 30.0
    assert report["peak_resource_usage"]["cpu_percent"] == 72.5
    assert report["autonomous_execution_duration_seconds"] == 3900.0
    assert report["interruptions"] == 1
    assert report["actual_additional_cost_inr"] is None
    assert out_path.exists() and json.loads(out_path.read_text(encoding="utf-8"))["verified_repairs"] == 1


def test_benchmark_evaluator_zero_flagged_reports_na_and_fails_target():
    labels = {
        "B1": {"is_bug": True},
        "C1": {"is_bug": False},
    }
    preds = [
        {"case_id": "B1", "flagged_bug": False, "verified": False, "duration_seconds": 10.0},
        {"case_id": "C1", "flagged_bug": False, "verified": False, "modified_control": False, "duration_seconds": 5.0},
    ]
    res = evaluate_benchmark(predictions=preds, labels=labels)
    assert res["metrics"]["precision"] is None
    assert res["metrics"]["precision_display"] == "N/A"
    assert res["targets_met"]["precision_ge_90pct"] is False
    assert res["metrics"]["recall"] == 0.0
    assert res["targets_met"]["recall_ge_80pct"] is False
    assert res["counts"]["false_negatives"] == 1
    assert res["counts"]["true_negatives"] == 1


def test_benchmark_evaluator_full_10_bug_10_control_scoring():
    labels = {f"B{i}": {"is_bug": True} for i in range(10)}
    labels.update({f"C{i}": {"is_bug": False} for i in range(10)})
    preds = []
    for i in range(10):
        # 9 TP, 1 FN; 8 verified repairs (7 via A, 1 extra won by B in tournament)
        preds.append(
            {
                "case_id": f"B{i}",
                "flagged_bug": i < 9,
                "verified": i < 8,
                "candidate_a_verified": i < 7,
                "duration_seconds": 120.0 + i * 5,
            }
        )
    for i in range(10):
        # 10 TN, 0 FP, 0 controls modified
        preds.append(
            {
                "case_id": f"C{i}",
                "flagged_bug": False,
                "verified": False,
                "modified_control": False,
                "duration_seconds": 60.0,
            }
        )

    res = evaluate_benchmark(
        predictions=preds,
        labels=labels,
        recovery_seconds=[45.0, 90.0],
        continuous_hours=6.2,
        duplicate_pr_count=0,
        actual_additional_cost_inr=0.0,
    )
    assert res["metrics"]["precision"] == 1.0
    assert res["metrics"]["recall"] == 0.9
    assert res["metrics"]["verified_repairs"] == 8
    assert res["metrics"]["tournament_gain_over_a"] == 1
    assert res["metrics"]["correct_controls_modified"] == 0
    assert all(res["targets_met"].values())
