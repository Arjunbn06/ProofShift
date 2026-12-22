"""Results, logs, metrics, and reporting endpoints."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import select

from backend.models import Event, PullRequest, Run
from backend.services.reporter import generate_morning_report, latest_batch

router = APIRouter(tags=["results"])

_MAX_LOG_READ_BYTES = 128 * 1024  # 128 KiB per file in API responses


def _safe_read_text(path: Path, run_dir: Path) -> str | None:
    try:
        resolved = path.resolve()
        resolved.relative_to(run_dir.resolve())
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    raw = resolved.read_bytes()
    if len(raw) > _MAX_LOG_READ_BYTES:
        return raw[-_MAX_LOG_READ_BYTES:].decode("utf-8", errors="replace") + "\n[truncated]\n"
    return raw.decode("utf-8", errors="replace")


@router.get("/runs/{run_id}/results")
def get_run_results(run_id: str, request: Request) -> dict[str, Any]:
    """Return full `results.json` verification evidence for a completed run."""
    session_factory = request.app.state.session_factory
    settings = request.app.state.settings

    with session_factory() as session:
        run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        if run.results_json:
            return json.loads(run.results_json)

    results_path = settings.runs_dir / run_id / "results.json"
    if results_path.is_file():
        return json.loads(results_path.read_text(encoding="utf-8"))

    raise HTTPException(status_code=404, detail=f"Results not yet available for run {run_id}")


@router.get("/runs/{run_id}/logs")
def get_run_logs(run_id: str, request: Request) -> dict[str, Any]:
    """Return structured events, candidate diffs, and safe log excerpts for a run."""
    session_factory = request.app.state.session_factory
    settings = request.app.state.settings
    event_logger = request.app.state.event_logger

    with session_factory() as session:
        run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run not found: {run_id}")
        db_events = [
            {
                "stage": e.stage,
                "outcome": e.outcome,
                "attempt": e.attempt,
                "candidate": e.candidate,
                "duration_seconds": e.duration_seconds,
                "error": e.error,
                "timestamp": e.timestamp.isoformat(),
            }
            for e in session.execute(
                select(Event).where(Event.run_id == run_id).order_by(Event.id.asc())
            )
            .scalars()
            .all()
        ]

    run_dir = settings.runs_dir / run_id
    logs: dict[str, str] = {}
    diffs: dict[str, str] = {}

    if run_dir.is_dir():
        for cid in ("A",):
            diff_file = run_dir / f"{cid}.diff"
            content = _safe_read_text(diff_file, run_dir)
            if content is not None:
                diffs[cid] = content

        # Collect stdout/patch/sonar logs, explicitly excluding hidden_check logs to prevent leakage.
        logs_root = run_dir / "logs"
        if logs_root.is_dir():
            for log_file in sorted(logs_root.rglob("*")):
                if not log_file.is_file():
                    continue
                if "hidden" in log_file.name.lower():
                    continue
                if log_file.suffix not in (".log", ".diff"):
                    continue
                rel = log_file.relative_to(run_dir).as_posix()
                text = _safe_read_text(log_file, run_dir)
                if text is not None:
                    logs[rel] = text

    return {
        "run_id": run_id,
        "events": db_events,
        "jsonl_events": event_logger.read_events(run_id=run_id, limit=200),
        "diffs": diffs,
        "logs": logs,
    }


@router.get("/metrics/summary", tags=["monitoring"])
def get_metrics_summary(request: Request) -> dict[str, Any]:
    """Return real aggregated metrics computed directly from SQLite and `events.jsonl`."""
    session_factory = request.app.state.session_factory
    event_logger = request.app.state.event_logger

    with session_factory() as session:
        runs = session.execute(select(Run)).scalars().all()
        prs = session.execute(select(PullRequest)).scalars().all()
        run_dicts = [
            {
                "run_id": r.run_id,
                "status": r.status,
                "duration_seconds": r.duration_seconds,
                "reason": r.reason,
            }
            for r in runs
        ]
        pr_dicts = [
            {
                "run_id": p.run_id,
                "branch_name": p.branch_name,
                "pr_number": p.pr_number,
                "pr_url": p.pr_url,
                "status": p.status,
            }
            for p in prs
        ]

    events = event_logger.read_events(limit=0)
    report = generate_morning_report(runs=run_dicts, events=events, pull_requests=pr_dicts)
    completed = report["total_completed_jobs"]
    verified = report["verified_repairs"]
    active = sum(1 for r in run_dicts if r["status"] in ("queued", "running", "testing"))

    return {
        **latest_batch(request.app.state.settings.runs_dir),
        "heartbeat_count": report["heartbeat_count"],
        "last_heartbeat": report["last_heartbeat"],
        "total_runs": report["total_runs"],
        "verified_fixes": verified,
        "rejected_candidates": report["rejected_candidates"],
        "errors": report["errors"],
        "active_jobs": active,
        "repair_success_rate": round((verified / completed) * 100.0, 2) if completed > 0 else None,
        "autonomous_execution_duration_seconds": report["autonomous_execution_duration_seconds"],
        "median_execution_seconds": report["median_execution_seconds"],
        "p95_execution_seconds": report["p95_execution_seconds"],
        "peak_resource_usage": report["peak_resource_usage"],
        "actual_additional_cost_inr": None,
    }


@router.get("/metrics/resources", tags=["monitoring"])
def get_resource_samples(request: Request, limit: int = 120) -> list[dict[str, Any]]:
    """Return recent psutil CPU/RAM/GPU heartbeat samples from `events.jsonl`."""
    event_logger = request.app.state.event_logger
    heartbeats = event_logger.read_events(stage="heartbeat", limit=max(1, min(limit, 1000)))
    samples: list[dict[str, Any]] = []
    for hb in heartbeats:
        details = hb.get("details") or {}
        gpu = details.get("gpu_memory") or {}
        samples.append(
            {
                "timestamp": hb.get("timestamp"),
                "cpu_percent": details.get("cpu_percent"),
                "ram_percent": details.get("ram_percent"),
                "ram_used_mb": details.get("ram_used_mb"),
                "gpu_used_mb": gpu.get("used_mb") if isinstance(gpu, dict) else None,
                "queue_depth": details.get("queue_depth"),
            }
        )
    return samples


@router.get("/reports/morning", tags=["monitoring"])
def get_morning_report(request: Request) -> dict[str, Any]:
    """Generate and return the current morning report from persisted records."""
    session_factory = request.app.state.session_factory
    event_logger = request.app.state.event_logger
    settings = request.app.state.settings

    with session_factory() as session:
        runs = session.execute(select(Run)).scalars().all()
        prs = session.execute(select(PullRequest)).scalars().all()
        run_dicts = [
            {
                "run_id": r.run_id,
                "status": r.status,
                "duration_seconds": r.duration_seconds,
                "reason": r.reason,
            }
            for r in runs
        ]
        pr_dicts = [
            {
                "run_id": p.run_id,
                "branch_name": p.branch_name,
                "pr_number": p.pr_number,
                "pr_url": p.pr_url,
                "status": p.status,
            }
            for p in prs
        ]

    events = event_logger.read_events(limit=0)
    report = generate_morning_report(
        runs=run_dicts,
        events=events,
        pull_requests=pr_dicts,
    )
    report.update(latest_batch(settings.runs_dir))
    from backend.atomic import publish
    publish(settings.runs_dir / "morning_report.json",json.dumps(report,indent=2),root=settings.runs_dir)
    return report
