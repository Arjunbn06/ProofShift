"""Verification tests for Phase 3 (Shared Contracts) and Phase 4 (Development Benchmark).

These tests validate contract files and run the development-only pricing fixture
against buggy, correct, valid_candidate.diff, and regression_candidate.diff revisions
using isolated temporary copies so the repository is never mutated.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTRACTS_DIR = ROOT / "contracts"
DEV_BENCH = ROOT / "benchmark" / "development"
BUGGY_DIR = DEV_BENCH / "buggy"
CORRECT_DIR = DEV_BENCH / "correct"
REPRODUCER = DEV_BENCH / "reproducer" / "test_reproducer.py"
HIDDEN_CHECK = DEV_BENCH / "hidden_checks" / "test_dev_hidden.py"
VALID_PATCH = DEV_BENCH / "patches" / "valid_candidate.diff"
REGRESSION_PATCH = DEV_BENCH / "patches" / "regression_candidate.diff"


def _run_pytest(target: Path, pythonpath: Path, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(pythonpath)
    rootdir = target if target.is_dir() else target.parent
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            str(target),
            "-v",
            "--tb=short",
            "-p",
            "no:cacheprovider",
            f"--rootdir={rootdir}",
            f"--confcutdir={rootdir}",
        ],
        cwd=str(cwd or rootdir),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _apply_patch(snapshot_dir: Path, patch_file: Path) -> subprocess.CompletedProcess[str]:
    check = subprocess.run(
        ["git", "apply", "--check", "--unsafe-paths", str(patch_file)],
        cwd=str(snapshot_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert check.returncode == 0, f"git apply --check failed for {patch_file.name}: {check.stderr}"

    applied = subprocess.run(
        ["git", "apply", "--unsafe-paths", str(patch_file)],
        cwd=str(snapshot_dir),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert applied.returncode == 0, f"git apply failed for {patch_file.name}: {applied.stderr}"
    return applied


def test_run_contract_schema_structure():
    schema = json.loads((CONTRACTS_DIR / "run.json").read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["x-lifecycle"] == [
        "queued",
        "running",
        "testing",
        "verified",
        "rejected",
        "error",
    ]
    assert schema["x-artifact-layout"]["agent_produced"] == [
        "A.diff",
        "B.diff",
        "test_reproducer.py",
    ]
    defs = schema["$defs"]
    assert defs["RunRequest"]["required"] == ["case_id", "base_sha", "seed"]
    assert defs["RunCreateResponse"]["required"] == ["run_id", "status"]
    assert defs["RunStatusResponse"]["required"] == ["status", "attempt", "candidate"]


def test_results_contract_schema_structure():
    schema = json.loads((CONTRACTS_DIR / "results.json").read_text(encoding="utf-8"))
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    candidate_props = schema["$defs"]["CandidateEvidence"]["required"]
    expected_required = {
        "candidate_id",
        "original_test_outcome",
        "patched_test_outcome",
        "expected_failure_reason",
        "regression_count",
        "hidden_test_outcome",
        "sonarqube_quality_gate_status",
        "sonarqube_scan_id",
        "new_high_severity_issues",
        "changed_lines",
        "execution_duration_seconds",
        "log_paths",
        "verification_status",
        "rejection_reason",
    }
    assert expected_required.issubset(set(candidate_props))


def test_dev_benchmark_manifest_flags_development_only():
    manifest = json.loads((DEV_BENCH / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["development_only"] is True
    assert manifest["exclude_from_final_benchmark"] is True
    assert manifest["allowed_source_paths"] == ["src/pricing/"]


def test_buggy_revision_passes_regression_and_fails_reproducer_and_hidden():
    regression = _run_pytest(BUGGY_DIR / "tests", BUGGY_DIR / "src", cwd=BUGGY_DIR)
    assert regression.returncode == 0, regression.stdout + regression.stderr

    reproducer = _run_pytest(REPRODUCER, BUGGY_DIR / "src", cwd=BUGGY_DIR)
    assert reproducer.returncode == 1
    assert "AssertionError" in reproducer.stdout or "assert 180.0 == 176.0" in reproducer.stdout

    hidden = _run_pytest(HIDDEN_CHECK, BUGGY_DIR / "src", cwd=BUGGY_DIR)
    assert hidden.returncode == 1


def test_correct_revision_passes_all_checks():
    regression = _run_pytest(CORRECT_DIR / "tests", CORRECT_DIR / "src", cwd=CORRECT_DIR)
    assert regression.returncode == 0, regression.stdout + regression.stderr

    reproducer = _run_pytest(REPRODUCER, CORRECT_DIR / "src", cwd=CORRECT_DIR)
    assert reproducer.returncode == 0, reproducer.stdout + reproducer.stderr

    hidden = _run_pytest(HIDDEN_CHECK, CORRECT_DIR / "src", cwd=CORRECT_DIR)
    assert hidden.returncode == 0, hidden.stdout + hidden.stderr


def test_valid_candidate_patch_passes_all_checks(tmp_path: Path):
    snapshot = tmp_path / "candidate_a"
    shutil.copytree(BUGGY_DIR, snapshot)
    _apply_patch(snapshot, VALID_PATCH)

    assert _run_pytest(REPRODUCER, snapshot / "src", cwd=snapshot).returncode == 0
    assert _run_pytest(snapshot / "tests", snapshot / "src", cwd=snapshot).returncode == 0
    assert _run_pytest(HIDDEN_CHECK, snapshot / "src", cwd=snapshot).returncode == 0


def test_regression_candidate_patch_passes_reproducer_but_fails_regression(tmp_path: Path):
    snapshot = tmp_path / "candidate_b"
    shutil.copytree(BUGGY_DIR, snapshot)
    _apply_patch(snapshot, REGRESSION_PATCH)

    reproducer = _run_pytest(REPRODUCER, snapshot / "src", cwd=snapshot)
    assert reproducer.returncode == 0, reproducer.stdout + reproducer.stderr

    regression = _run_pytest(snapshot / "tests", snapshot / "src", cwd=snapshot)
    assert regression.returncode == 1
    assert "test_calculate_line_total_zero_quantity" in regression.stdout
