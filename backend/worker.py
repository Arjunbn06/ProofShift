"""Persistent background worker coordinating run execution, crash recovery, and PR publishing."""

from __future__ import annotations

import argparse
import json
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from backend.config import Settings, get_settings
from backend.database import create_db_engine, init_db
from backend.models import Candidate, Event, PullRequest, Run, TestResult
from backend.services.github import GitHubConfig, GitHubPublisher
from backend.services.monitor import EventLogger, ResourceHeartbeatMonitor
from backend.services.sandbox import SandboxLimits
from backend.services.sonar import SonarConfig, SonarService
from backend.services.verifier import PipelineConfig, VerificationPipeline


def _complete_gates(gates, benchmark):
    required = {"original_reproducer_failed_as_expected", "patched_reproducer_passed",
                "zero_regressions", "authorized_files_only", "within_execution_limits",
                "sonar_quality_gate_passed", "zero_new_high_severity_issues"}
    if benchmark:
        required.add("hidden_behavior_passed")
    return (isinstance(gates, dict) and required.issubset(gates)
            and all(value is True for value in gates.values()))


def _required_artifacts_present(run_dir: Path) -> bool:
    return (
        (run_dir / "test_reproducer.py").is_file()
        and (run_dir / "A.diff").is_file()
    )


def _record_event(
    session: Session,
    event_logger: EventLogger,
    *,
    run: Run | None,
    stage: str,
    outcome: str,
    attempt: int | None = None,
    candidate: str | None = None,
    duration_seconds: float | None = None,
    error: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    db_event = Event(
        run_pk=run.id if run else None,
        run_id=run.run_id if run else None,
        stage=stage,
        outcome=outcome,
        attempt=attempt,
        candidate=candidate,
        duration_seconds=duration_seconds,
        error=error,
    )
    session.add(db_event)
    event_logger.log_event(
        run_id=run.run_id if run else None,
        case_id=run.case_id if run else None,
        stage=stage,
        outcome=outcome,
        attempt=attempt,
        candidate=candidate,
        duration_seconds=duration_seconds,
        error=error,
        details=details,
    )


def persist_results_to_db(
    session: Session,
    run: Run,
    results_doc: dict[str, Any],
    results_path: Path,
    *,
    total_duration: float | None = None,
) -> None:
    """Persist structured verification evidence from `results.json` into SQLite idempotently."""
    run.status = str(results_doc.get("status", "error"))
    run.reason = results_doc.get("terminal_reason")
    judge = results_doc.get("judge_decision") or {}
    winner = judge.get("selected_candidate")
    run.winning_candidate = winner
    run.candidate = winner
    run.results_json_path = str(results_path)
    run.results_json = json.dumps(results_doc)
    if total_duration is not None:
        run.duration_seconds = round(total_duration, 4)

    # Clear previous candidate/test rows on replay before inserting fresh authoritative rows.
    session.query(TestResult).filter(TestResult.run_pk == run.id).delete()
    session.query(Candidate).filter(Candidate.run_pk == run.id).delete()

    candidates = results_doc.get("candidates") or {}
    for cid, ev in candidates.items():
        session.add(
            Candidate(
                run_pk=run.id,
                candidate_id=cid,
                verification_status=str(ev.get("verification_status", "error")),
                rejection_reason=ev.get("rejection_reason"),
                changed_lines=int(ev.get("changed_lines", 0)),
                execution_duration_seconds=float(ev.get("execution_duration_seconds", 0.0)),
                regression_count=ev.get("regression_count"),
                sonarqube_quality_gate_status=str(ev.get("sonarqube_quality_gate_status", "UNVERIFIED")),
                sonarqube_scan_id=ev.get("sonarqube_scan_id"),
                new_high_severity_issues=ev.get("new_high_severity_issues"),
                patch_sha256=ev.get("patch_sha256"),
                evidence_json=json.dumps(ev),
            )
        )
        phase_map = {
            "original": ev.get("original_test_outcome"),
            "patched": ev.get("patched_test_outcome"),
            "regression": ev.get("regression_test_outcome"),
            "hidden": ev.get("hidden_test_outcome"),
        }
        for phase, outcome in phase_map.items():
            if not isinstance(outcome, dict):
                continue
            session.add(
                TestResult(
                    run_pk=run.id,
                    candidate_id=cid,
                    phase=phase,
                    status=str(outcome.get("status", "not_run")),
                    exit_code=outcome.get("exit_code"),
                    passed=int(outcome.get("passed", 0)),
                    failed=int(outcome.get("failed", 0)),
                    skipped=int(outcome.get("skipped", 0)),
                    errored=int(outcome.get("errored", 0)),
                    collected=int(outcome.get("collected", 0)),
                    duration_seconds=float(outcome.get("duration_seconds", 0.0)),
                    failure_kind=outcome.get("failure_kind"),
                    failure_summary=outcome.get("failure_summary"),
                )
            )


class RunWorker:
    """Simple, restart-safe persistent worker thread for local hackathon execution."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        settings: Settings,
        event_logger: EventLogger,
        *,
        sonar_service: SonarService | None = None,
        github_publisher: GitHubPublisher | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.settings = settings
        self.event_logger = event_logger
        self._sonar_service = sonar_service
        self._github_publisher = github_publisher or GitHubPublisher(
            GitHubConfig(
                publish_enabled=settings.github_publish_enabled,
                api_url=settings.github_api_url,
                token=settings.github_token,
                repo=settings.github_repo,
                base_branch=settings.github_base_branch,
            )
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._claim_lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def recover_interrupted_runs(self) -> int:
        """Recover runs left in `running` or `testing` after an unexpected stop/restart."""
        recovered = 0
        with self.session_factory() as session:
            in_flight = (
                session.execute(
                    select(Run).where(Run.status.in_(["running", "testing"]))
                )
                .scalars()
                .all()
            )
            for run in in_flight:
                results_path = self.settings.runs_dir / run.run_id / "results.json"
                if results_path.is_file():
                    try:
                        results_doc = json.loads(results_path.read_text(encoding="utf-8"))
                        if not isinstance(results_doc, dict) or any(
                            results_doc.get(k) != getattr(run, k) for k in ("run_id", "case_id", "base_sha", "seed")
                        ) or results_doc.get("status") not in {"verified", "rejected", "error"}:
                            raise ValueError("Mismatched recovery record")
                        if results_doc["status"] == "verified":
                            evidence = results_doc["candidates"]["A"]
                            if (results_doc["judge_decision"]["selected_candidate"] != "A"
                                    or evidence["verification_status"] != "verified"
                                    or evidence["sonarqube_quality_gate_status"] != "OK"
                                    or not _complete_gates(evidence["gates"], self.settings.benchmark_mode)):
                                raise ValueError("Incomplete verification evidence")
                        with session.begin_nested():
                            persist_results_to_db(session, run, results_doc, results_path)
                        _record_event(
                            session,
                            self.event_logger,
                            run=run,
                            stage="worker_restart",
                            outcome="recovered_existing_results",
                            attempt=run.attempt,
                            candidate=run.winning_candidate,
                        )
                        recovered += 1
                        continue
                    except (ValueError, KeyError, TypeError, AttributeError, OSError):
                        pass

                if run.attempt < self.settings.max_run_attempts:
                    run.status = "queued"
                    run.candidate = None
                    run.reason = "Re-queued after worker restart"
                    _record_event(
                        session,
                        self.event_logger,
                        run=run,
                        stage="worker_restart",
                        outcome="requeued",
                        attempt=run.attempt,
                    )
                else:
                    run.status = "error"
                    run.reason = "Worker restarted after reaching max attempts without completed results"
                    _record_event(
                        session,
                        self.event_logger,
                        run=run,
                        stage="worker_restart",
                        outcome="max_attempts_exceeded",
                        attempt=run.attempt,
                        error=run.reason,
                    )
                recovered += 1
            session.commit()
        return recovered

    def start(self) -> None:
        if self.is_running:
            return
        self.recover_interrupted_runs()
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="proofshift-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _claim_next_run_id(self, requested: str | None = None) -> str | None:
        with self._claim_lock, self.session_factory() as session:
            queued = (
                session.execute(
                    select(Run)
                    .where(Run.status == "queued")
                    .order_by(Run.created_at.asc(), Run.id.asc())
                )
                .scalars()
                .all()
            )
            for run in queued:
                if requested and run.run_id != requested:
                    continue
                run_dir = self.settings.runs_dir / run.run_id
                if not _required_artifacts_present(run_dir):
                    continue
                claim = session.execute(update(Run).where(
                    Run.id == run.id, Run.status == "queued"
                ).values(status="running", attempt=Run.attempt + 1, candidate=None, reason=None))
                if claim.rowcount != 1:
                    session.rollback()
                    return None
                _record_event(
                    session,
                    self.event_logger,
                    run=run,
                    stage="claimed",
                    outcome="running",
                    attempt=run.attempt,
                )
                session.commit()
                return run.run_id
        return None

    def process_one(self, requested: str | None = None) -> str | None:
        """Claim and execute a single ready queued run. Returns its run_id or None."""
        run_id = self._claim_next_run_id(requested)
        if run_id is None:
            return None
        self.execute_run(run_id)
        return run_id

    def execute_run(self, run_id: str) -> dict[str, Any]:
        """Execute verification for a claimed run and persist results + optional draft PR."""
        t0 = time.monotonic()
        with self.session_factory() as session:
            run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one()
            case_id = run.case_id
            base_sha = run.base_sha
            seed = run.seed
            attempt = run.attempt

        run_dir = self.settings.runs_dir / run_id

        def _progress(status: str, candidate: str | None) -> None:
            with self.session_factory() as s:
                r = s.execute(select(Run).where(Run.run_id == run_id)).scalar_one_or_none()
                if r is not None:
                    r.status = status
                    r.candidate = candidate
                    _record_event(
                        s,
                        self.event_logger,
                        run=r,
                        stage="status_transition",
                        outcome=status,
                        attempt=r.attempt,
                        candidate=candidate,
                    )
                    s.commit()

        pipeline = VerificationPipeline(
            sonar_service=self._sonar_service,
            progress_callback=_progress,
        )
        cfg = PipelineConfig(
            run_id=run_id,
            case_id=case_id,
            base_sha=base_sha,
            seed=seed,
            run_dir=run_dir,
            base_source_dir=self.settings.target_repo_dir,
            allowed_source_paths=tuple(self.settings.allowed_source_paths),
            regression_target=self.settings.regression_target,
            pythonpath_subdir=self.settings.pythonpath_subdir or None,
            benchmark_mode=self.settings.benchmark_mode,
            hidden_check_path=self.settings.dev_hidden_check_path,
            expected_failure_reason=self.settings.expected_failure_reason or None,
            use_git_archive=self.settings.use_git_archive,
            execution_mode=self.settings.execution_mode,
            docker_image=self.settings.docker_image,
            sandbox_limits=SandboxLimits(
                cpus=self.settings.sandbox_cpus,
                memory=self.settings.sandbox_memory,
                pids_limit=self.settings.sandbox_pids_limit,
                timeout_seconds=self.settings.sandbox_timeout_seconds,
                max_output_bytes=self.settings.sandbox_max_output_bytes,
            ),
            sonar_config=SonarConfig(
                enabled=self.settings.sonar_enabled,
                base_url=self.settings.sonar_url,
                token=self.settings.sonar_token,
                scanner_image=self.settings.sonar_scanner_image,
                organization=self.settings.sonar_organization,
                base_key=self.settings.sonar_base_key,
                candidate_key=self.settings.sonar_candidate_key,
                project_prefix=self.settings.sonar_project_prefix,
                timeout_seconds=self.settings.sonar_timeout_seconds,
                poll_interval_seconds=self.settings.sonar_poll_interval_seconds,
            ),
            max_changed_lines=self.settings.max_changed_lines,
            max_modified_files=self.settings.max_modified_files,
        )

        try:
            results_doc = pipeline.run(cfg)
        except Exception as exc:
            duration = time.monotonic() - t0
            with self.session_factory() as s:
                r = s.execute(select(Run).where(Run.run_id == run_id)).scalar_one()
                r.status = "error"
                r.reason = f"Unhandled worker error: {exc}"
                r.duration_seconds = round(duration, 4)
                _record_event(
                    s,
                    self.event_logger,
                    run=r,
                    stage="error",
                    outcome="error",
                    attempt=attempt,
                    duration_seconds=duration,
                    error=str(exc),
                )
                s.commit()
            raise

        duration = time.monotonic() - t0
        results_path = run_dir / "results.json"

        with self.session_factory() as session:
            run = session.execute(select(Run).where(Run.run_id == run_id)).scalar_one()
            persist_results_to_db(session, run, results_doc, results_path, total_duration=duration)
            _record_event(
                session,
                self.event_logger,
                run=run,
                stage="completed",
                outcome=run.status,
                attempt=run.attempt,
                candidate=run.winning_candidate,
                duration_seconds=duration,
                error=None if run.status == "verified" else run.reason,
            )

            winner = run.winning_candidate
            if run.status == "verified" and winner is not None:
                cand_ev = (results_doc.get("candidates") or {}).get(winner) or {}
                patch_path = run_dir / "logs" / f"candidate_{winner}" / "applied.diff"
                expected_sha = str(cand_ev.get("patch_sha256") or "")
                pr_res = self._github_publisher.publish_draft_pr(
                    run_id=run_id,
                    case_id=case_id,
                    base_sha=base_sha,
                    candidate_id=winner,
                    patch_path=patch_path,
                    expected_patch_sha256=expected_sha,
                    candidate_evidence=cand_ev,
                    judge_reason=str((results_doc.get("judge_decision") or {}).get("reason", "")),
                    repo_dir=self.settings.target_repo_dir if self.settings.use_git_archive else None,
                    push_branch=self.settings.use_git_archive,
                )
                existing_pr = session.execute(
                    select(PullRequest).where(PullRequest.branch_name == pr_res.branch_name)
                ).scalar_one_or_none()
                if existing_pr is None:
                    session.add(
                        PullRequest(
                            run_pk=run.id,
                            run_id=run_id,
                            candidate_id=winner,
                            branch_name=pr_res.branch_name,
                            pr_number=pr_res.pr_number,
                            pr_url=pr_res.pr_url,
                            status=pr_res.status,
                            deduplicated=pr_res.deduplicated,
                            patch_sha256=pr_res.patch_sha256,
                            error=pr_res.error,
                        )
                    )
                else:
                    existing_pr.status = pr_res.status
                    existing_pr.pr_number = pr_res.pr_number or existing_pr.pr_number
                    existing_pr.pr_url = pr_res.pr_url or existing_pr.pr_url
                    existing_pr.deduplicated = pr_res.deduplicated
                    existing_pr.error = pr_res.error

                _record_event(
                    session,
                    self.event_logger,
                    run=run,
                    stage="pr_publish",
                    outcome=pr_res.status,
                    attempt=run.attempt,
                    candidate=winner,
                    error=pr_res.error,
                    details={"branch_name": pr_res.branch_name, "pr_url": pr_res.pr_url},
                )

            session.commit()
        return results_doc

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            processed = self.process_one()
            if processed is None:
                self._stop_event.wait(self.settings.worker_poll_interval_seconds)


def main() -> None:
    parser = argparse.ArgumentParser(description="ProofShift autonomous verification worker")
    parser.add_argument("--once", action="store_true", help="Process available queued runs and exit")
    parser.add_argument("--max-hours", type=float, default=6.0, help="Maximum continuous runtime in hours")
    args = parser.parse_args()

    settings = get_settings()
    engine = create_db_engine(settings.database_url)
    session_factory = init_db(engine)
    event_logger = EventLogger(settings.events_log_path)
    worker = RunWorker(session_factory, settings, event_logger)

    def _queue_depth() -> int:
        with session_factory() as s:
            return len(s.execute(select(Run.id).where(Run.status == "queued")).all())

    monitor = ResourceHeartbeatMonitor(
        event_logger,
        interval_seconds=settings.monitor_interval_seconds,
        queue_depth_fn=_queue_depth,
    )

    recovered = worker.recover_interrupted_runs()
    event_logger.log_event(
        stage="worker_start",
        outcome="started",
        details={"recovered_runs": recovered, "max_hours": args.max_hours},
    )

    if args.once:
        while worker.process_one() is not None:
            pass
        monitor.emit_once()
        return

    monitor.start()
    deadline = time.monotonic() + max(0.01, args.max_hours) * 3600.0
    idle_seconds = 0.0
    try:
        while time.monotonic() < deadline:
            processed = worker.process_one()
            if processed is None:
                time.sleep(settings.worker_poll_interval_seconds)
                idle_seconds += settings.worker_poll_interval_seconds
    except KeyboardInterrupt:
        event_logger.log_event(stage="interruption", outcome="keyboard_interrupt")
    finally:
        monitor.stop()
        event_logger.log_event(
            stage="worker_stop",
            outcome="stopped",
            details={"idle_seconds": round(idle_seconds, 2)},
        )


if __name__ == "__main__":
    main()
