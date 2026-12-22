"""Morning report generator summarizing runs, timing, resources, PRs, and cost."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 4)


def generate_morning_report(
    *,
    runs: list[dict[str, Any]],
    events: list[dict[str, Any]],
    pull_requests: list[dict[str, Any]] | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Compute an honest, data-driven morning report from persisted records and events."""
    completed_statuses = {"verified", "rejected", "error"}
    completed = [r for r in runs if r.get("status") in completed_statuses]
    verified = [r for r in runs if r.get("status") == "verified"]
    rejected = [r for r in runs if r.get("status") == "rejected"]
    errored = [r for r in runs if r.get("status") == "error"]

    durations = [
        float(r["duration_seconds"])
        for r in completed
        if r.get("duration_seconds") is not None
    ]

    heartbeats = [e for e in events if e.get("stage") == "heartbeat"]
    cpu_samples = [
        float(e["details"]["cpu_percent"])
        for e in heartbeats
        if isinstance(e.get("details"), dict) and e["details"].get("cpu_percent") is not None
    ]
    ram_samples = [
        float(e["details"]["ram_percent"])
        for e in heartbeats
        if isinstance(e.get("details"), dict) and e["details"].get("ram_percent") is not None
    ]
    gpu_samples = [
        float(e["details"]["gpu_memory"]["used_mb"])
        for e in heartbeats
        if isinstance(e.get("details"), dict)
        and isinstance(e["details"].get("gpu_memory"), dict)
        and e["details"]["gpu_memory"].get("used_mb") is not None
    ]

    interruptions = sum(
        1 for e in events if e.get("stage") in ("worker_restart", "interruption", "crash")
    )
    timeouts = sum(
        1
        for r in errored + rejected
        if "timeout" in str(r.get("reason", "")).lower()
    )

    timestamps: dict[str, list[datetime]] = {}
    for e in events:
        if e.get("stage") == "heartbeat":
            continue
        if not e.get("run_id"):
            continue
        ts = e.get("timestamp")
        if isinstance(ts, str):
            try:
                timestamps.setdefault(e["run_id"], []).append(datetime.fromisoformat(ts.replace("Z", "+00:00")))
            except ValueError:
                pass
    # Union actual run intervals. Do not count idle gaps or overlapping work twice.
    intervals = sorted((min(group), max(group)) for group in timestamps.values() if len(group) >= 2)
    end = None
    exec_duration_s = 0.0
    for start, finish in intervals:
        left = max(start, end) if end is not None else start
        exec_duration_s += max(0.0, (finish-left).total_seconds())
        end = max(left, finish)
    exec_duration_s = round(exec_duration_s, 2)

    pr_links = [
        {
            "run_id": pr.get("run_id"),
            "branch_name": pr.get("branch_name"),
            "pr_number": pr.get("pr_number"),
            "pr_url": pr.get("pr_url"),
            "status": pr.get("status"),
        }
        for pr in (pull_requests or [])
    ]

    evidence_refs = [
        {
            "run_id": r.get("run_id"),
            "results_path": f"runs/{r.get('run_id')}/results.json",
            "status": r.get("status"),
        }
        for r in completed
        if r.get("run_id")
    ]

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_runs": len(runs),
        "total_completed_jobs": len(completed),
        "verified_repairs": len(verified),
        "rejected_candidates": len(rejected),
        "errors": len(errored),
        "timeouts": timeouts,
        "median_execution_seconds": _percentile(durations, 50.0),
        "p95_execution_seconds": _percentile(durations, 95.0),
        "peak_resource_usage": {
            "cpu_percent": max(cpu_samples) if cpu_samples else None,
            "ram_percent": max(ram_samples) if ram_samples else None,
            "gpu_memory_used_mb": max(gpu_samples) if gpu_samples else None,
        },
        "heartbeat_count": len(heartbeats),
        "last_heartbeat": heartbeats[-1].get("timestamp") if heartbeats else None,
        "parked_jobs": sum(r.get("status") == "parked" for r in runs),
        "autonomous_execution_duration_seconds": exec_duration_s,
        "interruptions": interruptions,
        "pull_requests": pr_links,
        "evidence_references": evidence_refs,
        "actual_additional_cost_inr": None,
    }

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    return report

def latest_batch(root):
    """Read the newest real coordinator snapshot, including pre-worker failures."""
    import json
    snapshots = [p for p in (root / "night").glob("*/*/*.json")
                 if p.name in {"status.json", "morning.json"} and p.resolve().is_relative_to(root.resolve())]
    for path in sorted(snapshots, key=lambda p:p.stat().st_mtime, reverse=True):
        try:
            report = json.loads(path.read_text())
            parked = [{"target":row.get("target"), "reason":row.get("reason")}
                      for row in report["targets"] if row.get("status")=="parked"]
            return {"parked_jobs":len(parked), "parked_targets":parked,
                    "elapsed_seconds":report["elapsed_seconds"],"batch_targets":len(report["targets"])}
        except (KeyError, ValueError, TypeError, OSError):
            continue
    return {"parked_jobs":0,"parked_targets":[],"elapsed_seconds":None,"batch_targets":0}
