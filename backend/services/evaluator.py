"""Final benchmark evaluator (10 buggy cases + 10 matched correct controls).

Rules enforced:
- Hidden expected labels and answers live OUTSIDE the shared repository and are
  only loaded at evaluation time AFTER detection decisions have already been recorded.
- Never fabricates metrics or marks unachieved targets as passed.
- If zero cases are flagged (TP + FP == 0), precision is reported as None ("N/A")
  and the precision target is NOT marked passed.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 4)


def load_private_labels(labels_path: Path) -> dict[str, dict[str, Any]]:
    """Load private ground-truth labels strictly from an external file outside agent access."""
    data = json.loads(labels_path.read_text(encoding="utf-8"))
    if isinstance(data, dict) and "cases" in data:
        return {str(c["case_id"]): c for c in data["cases"]}
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items()}
    raise ValueError("Unsupported labels file format")


def evaluate_benchmark(
    *,
    predictions: list[dict[str, Any]],
    labels: dict[str, dict[str, Any]],
    recovery_seconds: list[float] | None = None,
    continuous_hours: float | None = None,
    duplicate_pr_count: int = 0,
    actual_additional_cost_inr: float = 0.0,
    peak_resource_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate recorded agent/platform predictions against hidden labels.

    Each item in `predictions` should contain:
    - case_id: str
    - flagged_bug: bool (detection decision recorded BEFORE revealing labels)
    - decision_timestamp: str | None (optional audit proof)
    - selected_candidate: "A" | "B" | None
    - verified: bool (whether platform verified winning patch)
    - modified_control: bool (whether a patch modified a correct control)
    - candidate_a_verified: bool (for tournament vs A-only comparison)
    - duration_seconds: float | None
    """
    tp = fp = tn = fn = 0
    bug_cases = 0
    verified_repairs = 0
    controls_modified = 0
    candidate_a_verified_count = 0
    tournament_verified_count = 0
    durations: list[float] = []

    missing_labels: list[str] = []
    for pred in predictions:
        cid = str(pred["case_id"])
        if cid not in labels:
            missing_labels.append(cid)
            continue

        truth = labels[cid]
        is_bug = bool(truth.get("is_bug", truth.get("label") == "buggy"))
        flagged = bool(pred.get("flagged_bug", False))

        if is_bug and flagged:
            tp += 1
        elif not is_bug and flagged:
            fp += 1
        elif not is_bug and not flagged:
            tn += 1
        else:
            fn += 1

        if is_bug:
            bug_cases += 1
            if pred.get("verified"):
                verified_repairs += 1
                tournament_verified_count += 1
            if pred.get("candidate_a_verified"):
                candidate_a_verified_count += 1
        else:
            if pred.get("modified_control") or pred.get("verified"):
                controls_modified += 1

        if pred.get("duration_seconds") is not None:
            durations.append(float(pred["duration_seconds"]))

    precision: float | None
    precision_display: str
    if (tp + fp) == 0:
        precision = None
        precision_display = "N/A"
    else:
        precision = round(tp / (tp + fp), 4)
        precision_display = f"{precision * 100:.1f}%"

    recall: float | None = round(tp / (tp + fn), 4) if (tp + fn) > 0 else None
    verified_repair_rate: float | None = (
        round(verified_repairs / bug_cases, 4) if bug_cases > 0 else None
    )

    median_s = _percentile(durations, 50.0)
    p95_s = _percentile(durations, 95.0)
    max_recovery_s = max(recovery_seconds) if recovery_seconds else None

    targets = {
        "precision_ge_90pct": (precision is not None and precision >= 0.90),
        "recall_ge_80pct": (recall is not None and recall >= 0.80),
        "verified_repairs_ge_7_of_10": (verified_repairs >= 7 and bug_cases >= 10),
        "zero_correct_controls_modified": (controls_modified == 0 and tn + fp > 0),
        "zero_duplicate_prs": (duplicate_pr_count == 0),
        "p95_under_10_minutes": (p95_s is not None and p95_s < 600.0),
        "recovery_within_2_minutes": (max_recovery_s is not None and max_recovery_s <= 120.0),
        "six_continuous_hours": (continuous_hours is not None and continuous_hours >= 6.0),
        "zero_additional_cost": (actual_additional_cost_inr is not None and math.isclose(actual_additional_cost_inr, 0.0)),
    }

    return {
        "counts": {
            "total_evaluated": tp + fp + tn + fn,
            "buggy_cases": bug_cases,
            "correct_controls": tn + fp,
            "missing_labels": missing_labels,
            "true_positives": tp,
            "false_positives": fp,
            "true_negatives": tn,
            "false_negatives": fn,
        },
        "metrics": {
            "precision": precision,
            "precision_display": precision_display,
            "recall": recall,
            "verified_repairs": verified_repairs,
            "verified_repair_rate": verified_repair_rate,
            "correct_controls_modified": controls_modified,
            "tournament_verified_repairs": tournament_verified_count,
            "candidate_a_only_verified_repairs": candidate_a_verified_count,
            "tournament_gain_over_a": tournament_verified_count - candidate_a_verified_count,
            "median_execution_seconds": median_s,
            "p95_execution_seconds": p95_s,
            "max_recovery_seconds": max_recovery_s,
            "continuous_hours": continuous_hours,
            "duplicate_pr_count": duplicate_pr_count,
            "resource_usage": peak_resource_usage or {},
            "actual_additional_cost_inr": actual_additional_cost_inr,
        },
        "targets_met": targets,
        "notes": (
            "Targets reflect evaluation goals, not assumed results. "
            "Precision is reported as N/A and fails the target when zero cases are flagged."
        ),
    }
