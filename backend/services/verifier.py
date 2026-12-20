"""End-to-end verification pipeline combining patch safety, sandbox execution, Pytest, and SonarQube.

Security & correctness invariants:
- Missing, errored, timed-out, or UNVERIFIED checks NEVER count as passing.
- Trusted tests, hidden checks, and `test_reproducer.py` remain immutable and read-only
  across before-and-after executions.
- Candidate A and Candidate B always execute in completely separate snapshots and containers.
- Writes `runs/{run_id}/results.json` conforming to `contracts/results.json`.
- Includes a clearly labeled deterministic development stub (`stage_dev_stub_artifacts`)
  for testing the platform independently of the real AI agent.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.services.patch import (
    PatchApplyResult,
    apply_patch_to_snapshot,
    create_snapshot_from_directory,
    create_snapshot_from_git_commit,
)
from backend.services.runner import (
    PytestRunConfig,
    TestExecutionResult,
    run_pytest_host,
)
from backend.services.sandbox import (
    DEFAULT_RUNNER_IMAGE,
    SandboxLimits,
    SandboxRunConfig,
    run_pytest_in_sandbox,
)
from backend.services.sonar import SonarConfig, SonarScanResult, SonarService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _not_run_outcome() -> dict[str, Any]:
    return {
        "status": "not_run",
        "exit_code": None,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errored": 0,
        "collected": 0,
        "duration_seconds": 0.0,
        "failure_kind": None,
        "failure_summary": None,
        "junit_xml_path": None,
    }


def _unverified_outcome(reason: str) -> dict[str, Any]:
    return {
        "status": "unverified",
        "exit_code": None,
        "passed": 0,
        "failed": 0,
        "skipped": 0,
        "errored": 0,
        "collected": 0,
        "duration_seconds": 0.0,
        "failure_kind": "infrastructure",
        "failure_summary": reason,
        "junit_xml_path": None,
    }


def _relative_or_str(path: str | Path | None, base: Path) -> str | None:
    if path is None:
        return None
    p = Path(path)
    try:
        return p.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(p)


def stage_dev_stub_artifacts(run_dir: Path, benchmark_dir: Path) -> dict[str, str]:
    """DEVELOPMENT STUB (NOT A REAL AI AGENT): Copy dev benchmark artifacts into `runs/{run_id}/`."""
    run_dir.mkdir(parents=True, exist_ok=True)
    mapping = {
        "A.diff": benchmark_dir / "patches" / "valid_candidate.diff",
        "B.diff": benchmark_dir / "patches" / "regression_candidate.diff",
        "test_reproducer.py": benchmark_dir / "reproducer" / "test_reproducer.py",
    }
    copied: dict[str, str] = {}
    for dest_name, src in mapping.items():
        if not src.exists():
            raise FileNotFoundError(f"Development stub artifact missing: {src}")
        dest = run_dir / dest_name
        shutil.copyfile(src, dest)
        copied[dest_name] = str(dest)
    return copied


def evaluate_judge_decision(
    candidates: dict[str, dict[str, Any]],
    *,
    decided_by: str = "dev_stub_judge",
) -> dict[str, Any]:
    """Deterministic implementation of the documented Judge selection rules.

    Rules:
    1. Discard any candidate whose `verification_status != "verified"`.
    2. If both pass, prefer fewer `changed_lines`.
    3. If still tied, prefer lower `execution_duration_seconds`.
    4. If exact tie, prefer candidate `A`.
    5. If neither passes, abstain (`selected_candidate=None`).
    """
    passing = [
        (cid, ev)
        for cid, ev in candidates.items()
        if ev.get("verification_status") == "verified"
    ]
    if not passing:
        return {
            "selected_candidate": None,
            "reason": "Abstained: neither candidate satisfied all mandatory verification gates.",
            "decided_by": decided_by,
            "tie_breaker": "abstain",
        }
    if len(passing) == 1:
        cid, _ = passing[0]
        return {
            "selected_candidate": cid,
            "reason": f"Candidate {cid} is the only candidate passing all mandatory verification gates.",
            "decided_by": decided_by,
            "tie_breaker": "only_passing",
        }

    # Both candidates passed.
    (cid_a, ev_a), (cid_b, ev_b) = sorted(passing, key=lambda item: item[0])
    lines_a = int(ev_a.get("changed_lines", 0))
    lines_b = int(ev_b.get("changed_lines", 0))
    if lines_a != lines_b:
        winner = cid_a if lines_a < lines_b else cid_b
        return {
            "selected_candidate": winner,
            "reason": f"Both passed; candidate {winner} has fewer changed lines ({min(lines_a, lines_b)} vs {max(lines_a, lines_b)}).",
            "decided_by": decided_by,
            "tie_breaker": "fewer_changed_lines",
        }

    dur_a = float(ev_a.get("execution_duration_seconds", 0.0))
    dur_b = float(ev_b.get("execution_duration_seconds", 0.0))
    if dur_a != dur_b:
        winner = cid_a if dur_a < dur_b else cid_b
        return {
            "selected_candidate": winner,
            "reason": f"Both passed with identical changed lines ({lines_a}); candidate {winner} ran faster ({min(dur_a, dur_b):.2f}s vs {max(dur_a, dur_b):.2f}s).",
            "decided_by": decided_by,
            "tie_breaker": "lower_execution_time",
        }

    return {
        "selected_candidate": cid_a,
        "reason": f"Both passed with identical changed lines ({lines_a}) and execution time; selected {cid_a}.",
        "decided_by": decided_by,
        "tie_breaker": "exact_tie_prefer_A",
    }


@dataclass(frozen=True)
class PipelineConfig:
    """Configuration for verifying a run's candidate patches."""

    run_id: str
    case_id: str
    base_sha: str
    seed: int
    run_dir: Path
    base_source_dir: Path
    allowed_source_paths: tuple[str, ...]
    regression_target: str = "tests"
    pythonpath_subdir: str | None = "src"
    hidden_check_path: Path | None = None
    expected_failure_reason: str | None = "AssertionError"
    use_git_archive: bool = False
    execution_mode: str = "docker"  # "docker" (default) | "trusted_host" (dev fixtures only)
    docker_image: str = DEFAULT_RUNNER_IMAGE
    sandbox_limits: SandboxLimits = field(default_factory=SandboxLimits)
    sonar_config: SonarConfig = field(default_factory=SonarConfig)
    max_changed_lines: int = 500
    max_modified_files: int = 10
    candidate_ids: tuple[str, ...] = ("A", "B")


class VerificationPipeline:
    """Executes the 10-step mandatory verification workflow per candidate."""

    def __init__(
        self,
        *,
        sonar_service: SonarService | None = None,
        progress_callback: Callable[[str, str | None], None] | None = None,
    ) -> None:
        self._sonar_service = sonar_service
        self._progress_callback = progress_callback

    def _emit_progress(self, status: str, candidate: str | None = None) -> None:
        if self._progress_callback is not None:
            self._progress_callback(status, candidate)

    def _execute_tests(
        self,
        *,
        cfg: PipelineConfig,
        workspace_dir: Path,
        output_dir: Path,
        label: str,
        target_path: str = "tests",
        test_mount_path: Path | None = None,
    ) -> TestExecutionResult:
        if cfg.execution_mode == "docker":
            return run_pytest_in_sandbox(
                SandboxRunConfig(
                    workspace_dir=workspace_dir,
                    output_dir=output_dir,
                    target_path=target_path,
                    test_mount_path=test_mount_path,
                    pythonpath_subdir=cfg.pythonpath_subdir,
                    label=label,
                    image=cfg.docker_image,
                    limits=cfg.sandbox_limits,
                )
            )
        if cfg.execution_mode == "trusted_host":
            target = test_mount_path if test_mount_path is not None else (workspace_dir / target_path)
            pythonpath = (workspace_dir / cfg.pythonpath_subdir) if cfg.pythonpath_subdir else None
            return run_pytest_host(
                PytestRunConfig(
                    target=target,
                    pythonpath=pythonpath,
                    cwd=workspace_dir,
                    output_dir=output_dir,
                    label=label,
                    timeout_seconds=cfg.sandbox_limits.timeout_seconds,
                    max_output_bytes=cfg.sandbox_limits.max_output_bytes,
                    trusted_host_execution=True,
                )
            )
        raise ValueError(f"Unsupported execution_mode: {cfg.execution_mode!r}")

    @staticmethod
    def _matches_expected_failure(
        orig_result: TestExecutionResult,
        expected_reason: str | None,
    ) -> bool:
        if orig_result.status != "failed" or orig_result.failure_kind != "assertion":
            return False
        if orig_result.collected < 1 or orig_result.failed < 1:
            return False
        if not expected_reason:
            return True
        needle = expected_reason.strip().lower()
        # Pytest with --tb=short formats AssertionError as `assert X == Y` without repeating the class name.
        if needle == "assertionerror":
            return True
        haystack_parts = [orig_result.failure_summary or ""]
        if orig_result.stdout_path and Path(orig_result.stdout_path).exists():
            haystack_parts.append(Path(orig_result.stdout_path).read_text(encoding="utf-8", errors="replace"))
        return needle in "\n".join(haystack_parts).lower()

    def run(self, cfg: PipelineConfig) -> dict[str, Any]:
        run_dir = cfg.run_dir.resolve()
        logs_root = run_dir / "logs"
        work_root = run_dir / "work"
        logs_root.mkdir(parents=True, exist_ok=True)
        work_root.mkdir(parents=True, exist_ok=True)

        reproducer_path = run_dir / "test_reproducer.py"
        sonar = self._sonar_service or SonarService(cfg.sonar_config)
        sources_subdir = cfg.pythonpath_subdir or "src"

        # 0. Prepare immutable base snapshot for baseline reproducer & baseline Sonar scan.
        base_snapshot = work_root / "base"
        base_logs = logs_root / "baseline"
        base_logs.mkdir(parents=True, exist_ok=True)
        self._emit_progress("running", None)

        base_snapshot_error: str | None = None
        try:
            if cfg.use_git_archive:
                create_snapshot_from_git_commit(cfg.base_source_dir, cfg.base_sha, base_snapshot)
            else:
                create_snapshot_from_directory(cfg.base_source_dir, base_snapshot)
        except Exception as exc:
            base_snapshot_error = f"Failed creating base snapshot: {exc}"

        try:
            # 1. Run reproducer on unmodified base revision (once, immutable across A and B).
            orig_repro_result: TestExecutionResult | None = None
            base_sonar: SonarScanResult | None = None
            if base_snapshot_error is None:
                orig_repro_result = self._execute_tests(
                    cfg=cfg,
                    workspace_dir=base_snapshot,
                    output_dir=base_logs,
                    label="original_reproducer",
                    test_mount_path=reproducer_path,
                )
                base_sonar = sonar.scan_and_compare(
                    run_id=cfg.run_id,
                    candidate_id=None,
                    source_dir=base_snapshot,
                    sources_subdir=sources_subdir,
                    log_path=base_logs / "sonar_baseline.log",
                )

            candidates_evidence: dict[str, dict[str, Any]] = {}

            for cid in cfg.candidate_ids:
                self._emit_progress("testing", cid)
                cand_start = time.monotonic()
                cand_logs = logs_root / f"candidate_{cid}"
                cand_logs.mkdir(parents=True, exist_ok=True)
                cand_snapshot = work_root / f"candidate_{cid}"
                diff_path = run_dir / f"{cid}.diff"

                # Base outcomes
                orig_outcome = (
                    orig_repro_result.to_contract_outcome()
                    if orig_repro_result is not None
                    else _unverified_outcome(base_snapshot_error or "Base reproducer not executed")
                )
                orig_failed_expected = (
                    orig_repro_result is not None
                    and self._matches_expected_failure(orig_repro_result, cfg.expected_failure_reason)
                )

                log_paths: dict[str, str | None] = {
                    "original_reproducer_log": _relative_or_str(
                        orig_repro_result.stdout_path if orig_repro_result else None, run_dir
                    ),
                    "patched_reproducer_log": None,
                    "regression_log": None,
                    "hidden_test_log": None,
                    "patch_apply_log": None,
                    "sonar_log": None,
                    "applied_diff_path": None,
                    "original_diff_path": None,
                }

                # 2. Apply patch to a fresh independent snapshot.
                patch_res: PatchApplyResult = apply_patch_to_snapshot(
                    candidate_id=cid,
                    diff_path=diff_path,
                    base_source_dir=cfg.base_source_dir,
                    snapshot_dir=cand_snapshot,
                    artifact_dir=cand_logs,
                    allowed_source_paths=cfg.allowed_source_paths,
                    base_sha=cfg.base_sha,
                    use_git_archive=cfg.use_git_archive,
                    max_changed_lines=cfg.max_changed_lines,
                    max_modified_files=cfg.max_modified_files,
                )
                log_paths["patch_apply_log"] = _relative_or_str(patch_res.patch_apply_log_path, run_dir)
                log_paths["original_diff_path"] = _relative_or_str(patch_res.original_diff_path, run_dir)
                log_paths["applied_diff_path"] = _relative_or_str(patch_res.applied_diff_path, run_dir)

                patched_repro_outcome = _not_run_outcome()
                regression_outcome = _not_run_outcome()
                hidden_outcome = _not_run_outcome()
                regression_count: int | None = None
                sonar_res = SonarScanResult(quality_gate_status="NOT_RUN", reason="Skipped due to earlier failure")
                within_limits = True
                rejection_reasons: list[str] = []

                if not patch_res.success or patch_res.snapshot_dir is None:
                    rejection_reasons.append(patch_res.error_reason or "Patch application failed")
                else:
                    try:
                        # 3. Execute identical reproducer against patched snapshot.
                        patched_repro_res = self._execute_tests(
                            cfg=cfg,
                            workspace_dir=patch_res.snapshot_dir,
                            output_dir=cand_logs,
                            label="patched_reproducer",
                            test_mount_path=reproducer_path,
                        )
                        patched_repro_outcome = patched_repro_res.to_contract_outcome()
                        log_paths["patched_reproducer_log"] = _relative_or_str(
                            patched_repro_res.stdout_path, run_dir
                        )
                        if patched_repro_res.status == "timeout":
                            within_limits = False

                        # 4. Execute full regression suite.
                        reg_res = self._execute_tests(
                            cfg=cfg,
                            workspace_dir=patch_res.snapshot_dir,
                            output_dir=cand_logs,
                            label="regression",
                            target_path=cfg.regression_target,
                        )
                        regression_outcome = reg_res.to_contract_outcome()
                        log_paths["regression_log"] = _relative_or_str(reg_res.stdout_path, run_dir)
                        if reg_res.status == "timeout":
                            within_limits = False
                        if reg_res.collected >= 1 and reg_res.status in ("passed", "failed", "error"):
                            regression_count = reg_res.failed + reg_res.errored
                        else:
                            regression_count = None

                        # 5. Execute hidden expected-behavior check (never expose hidden assertion details).
                        if cfg.hidden_check_path is not None:
                            if cfg.hidden_check_path.exists():
                                hidden_res = self._execute_tests(
                                    cfg=cfg,
                                    workspace_dir=patch_res.snapshot_dir,
                                    output_dir=cand_logs,
                                    label="hidden_check",
                                    test_mount_path=cfg.hidden_check_path,
                                )
                                log_paths["hidden_test_log"] = _relative_or_str(hidden_res.stdout_path, run_dir)
                                if hidden_res.status == "timeout":
                                    within_limits = False
                                hidden_outcome = hidden_res.to_contract_outcome()
                                # Scrub hidden test assertion messages from shared API output.
                                if hidden_outcome["failure_summary"] and hidden_res.status == "failed":
                                    hidden_outcome["failure_summary"] = "Hidden expected-behavior check failed"
                            else:
                                hidden_outcome = _unverified_outcome("Hidden check fixture not found")
                        else:
                            hidden_outcome = _unverified_outcome("Hidden expected-behavior check not configured")

                        # 6. Run SonarQube against exact candidate snapshot.
                        sonar_res = sonar.scan_and_compare(
                            run_id=cfg.run_id,
                            candidate_id=cid,
                            source_dir=patch_res.snapshot_dir,
                            sources_subdir=sources_subdir,
                            log_path=cand_logs / "sonar.log",
                            baseline_project_key=base_sonar.project_key if base_sonar else None,
                            baseline_scan_id=base_sonar.scan_id if base_sonar else None,
                            patch_hash=patch_res.patch_sha256,
                        )
                        log_paths["sonar_log"] = _relative_or_str(sonar_res.log_path, run_dir)
                    finally:
                        shutil.rmtree(cand_snapshot, ignore_errors=True)

                # 7. Evaluate all 8 mandatory gates (missing/unverified NEVER passes).
                gates = {
                    "original_reproducer_failed_as_expected": bool(orig_failed_expected),
                    "patched_reproducer_passed": (
                        patched_repro_outcome["status"] == "passed"
                        and patched_repro_outcome["collected"] >= 1
                    ),
                    "hidden_behavior_passed": (
                        hidden_outcome["status"] == "passed"
                        and hidden_outcome["collected"] >= 1
                    ),
                    "zero_regressions": (
                        regression_outcome["status"] == "passed"
                        and regression_count == 0
                        and regression_outcome["collected"] >= 1
                    ),
                    "authorized_files_only": bool(patch_res.success),
                    "within_execution_limits": bool(within_limits),
                    "sonar_quality_gate_passed": sonar_res.quality_gate_status == "OK",
                    "zero_new_high_severity_issues": sonar_res.new_high_severity_issues == 0,
                }

                if not gates["original_reproducer_failed_as_expected"]:
                    rejection_reasons.append(
                        f"Original reproducer did not fail as expected ({orig_outcome['status']}/{orig_outcome['failure_kind']})"
                    )
                if patch_res.success and not gates["patched_reproducer_passed"]:
                    rejection_reasons.append(
                        f"Patched reproducer did not pass ({patched_repro_outcome['status']})"
                    )
                if patch_res.success and not gates["zero_regressions"]:
                    rejection_reasons.append(
                        f"Regression suite failed or incomplete (status={regression_outcome['status']}, regressions={regression_count})"
                    )
                if patch_res.success and not gates["hidden_behavior_passed"]:
                    rejection_reasons.append(
                        f"Hidden expected-behavior check did not pass ({hidden_outcome['status']})"
                    )
                if not gates["within_execution_limits"]:
                    rejection_reasons.append("Execution exceeded configured timeout/limits")
                if patch_res.success and not gates["sonar_quality_gate_passed"]:
                    rejection_reasons.append(
                        f"SonarQube quality gate did not pass (status={sonar_res.quality_gate_status}; {sonar_res.reason or 'check gate'})"
                    )
                if patch_res.success and not gates["zero_new_high_severity_issues"]:
                    rejection_reasons.append(
                        f"New high-severity SonarQube issues not zero (count={sonar_res.new_high_severity_issues})"
                    )

                all_passed = all(gates.values())
                verification_status = "verified" if all_passed else "rejected"
                duration = time.monotonic() - cand_start

                candidates_evidence[cid] = {
                    "candidate_id": cid,
                    "original_test_outcome": orig_outcome,
                    "patched_test_outcome": patched_repro_outcome,
                    "expected_failure_reason": cfg.expected_failure_reason,
                    "regression_count": regression_count,
                    "regression_test_outcome": regression_outcome,
                    "hidden_test_outcome": hidden_outcome,
                    "sonarqube_quality_gate_status": sonar_res.quality_gate_status,
                    "sonarqube_scan_id": sonar_res.scan_id,
                    "new_high_severity_issues": sonar_res.new_high_severity_issues,
                    "sonarqube": sonar_res.to_contract_evidence(),
                    "changed_lines": patch_res.changed_lines,
                    "modified_files": patch_res.modified_files,
                    "execution_duration_seconds": round(duration, 4),
                    "log_paths": log_paths,
                    "verification_status": verification_status,
                    "rejection_reason": None if all_passed else "; ".join(rejection_reasons),
                    "gates": gates,
                    "patch_sha256": patch_res.patch_sha256,
                }

            # 8. Record Judge decision over evidence.
            judge_decision = evaluate_judge_decision(candidates_evidence)
            if judge_decision["selected_candidate"] is not None:
                terminal_status = "verified"
                terminal_reason = judge_decision["reason"]
            elif base_snapshot_error is not None:
                terminal_status = "error"
                terminal_reason = base_snapshot_error
            else:
                terminal_status = "rejected"
                terminal_reason = judge_decision["reason"]

            results_doc: dict[str, Any] = {
                "schema_version": "1.0.0",
                "run_id": cfg.run_id,
                "case_id": cfg.case_id,
                "base_sha": cfg.base_sha,
                "seed": cfg.seed,
                "status": terminal_status,
                "terminal_reason": terminal_reason,
                "generated_at": _utc_now_iso(),
                "candidates": candidates_evidence,
                "judge_decision": judge_decision,
            }

            results_path = run_dir / "results.json"
            results_path.write_text(json.dumps(results_doc, indent=2), encoding="utf-8")
            self._emit_progress(terminal_status, judge_decision["selected_candidate"])
            return results_doc
        finally:
            shutil.rmtree(base_snapshot, ignore_errors=True)
            shutil.rmtree(work_root, ignore_errors=True)
