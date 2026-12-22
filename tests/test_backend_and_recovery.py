"""Backend API, persistence, restart recovery, and simulated-agent E2E tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.config import Settings
from backend.main import create_app
from backend.models import PullRequest, Run
from backend.services.sonar import SonarConfig, SonarScanResult, SonarService
from backend.services.verifier import evaluate_judge_decision, stage_dev_stub_artifacts

ROOT = Path(__file__).resolve().parent.parent
DEV_BENCH = ROOT / "benchmark" / "development"


class _StubSonarOK(SonarService):
    """Clearly labeled mocked SonarQube stub for unit/API testing only."""

    def __init__(self) -> None:
        super().__init__(SonarConfig(enabled=True, token="stub"))

    def check_health(self) -> tuple[bool, str]:
        return True, "MOCKED UP"

    def scan_and_compare(self, *, run_id: str, candidate_id: str | None, **_kwargs) -> SonarScanResult:
        return SonarScanResult(
            quality_gate_status="OK",
            scan_id=f"mock-scan-{run_id}-{candidate_id or 'base'}",
            analysis_id=f"mock-ana-{run_id}-{candidate_id or 'base'}",
            project_key=f"mock-{run_id}-{candidate_id or 'base'}",
            new_high_severity_issues=0,
        )


def _make_settings(tmp_path: Path, *, execution_mode: str = "trusted_host") -> Settings:
    runs_dir = tmp_path / "runs"
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'proofshift.db'}",
        runs_dir=runs_dir,
        events_log_path=runs_dir / "events.jsonl",
        target_repo_dir=DEV_BENCH / "buggy",
        allowed_source_paths_csv="src/pricing/",
        regression_target="tests",
        pythonpath_subdir="src",
        dev_hidden_check_path=DEV_BENCH / "hidden_checks" / "test_dev_hidden.py",
        expected_failure_reason="AssertionError",
        execution_mode=execution_mode,
        benchmark_mode=True, enable_dev_stub_agent=True,
        worker_enabled=False,
        github_publish_enabled=False,
    )


def test_post_runs_idempotency_and_core_contract(tmp_path: Path):
    app = create_app(_make_settings(tmp_path), sonar_service=_StubSonarOK())
    with TestClient(app) as client:
        r1 = client.post("/runs", json={"case_id": "C04", "base_sha": "abc123", "seed": 7})
        assert r1.status_code == 201
        d1 = r1.json()
        assert d1["run_id"] == "R01"
        assert d1["status"] == "queued"
        assert d1["idempotent_replay"] is False

        # Duplicate (case_id, base_sha, seed) returns exact same run_id.
        r2 = client.post("/runs", json={"case_id": "C04", "base_sha": "abc123", "seed": 7})
        assert r2.status_code == 201
        d2 = r2.json()
        assert d2["run_id"] == "R01"
        assert d2["idempotent_replay"] is True

        # Different seed creates a new run.
        r3 = client.post("/runs", json={"case_id": "C04", "base_sha": "abc123", "seed": 8})
        assert r3.status_code == 201
        assert r3.json()["run_id"] == "R02"

        status = client.get("/runs/R01")
        assert status.status_code == 200
        s = status.json()
        assert s["status"] == "queued"
        assert s["attempt"] == 0
        assert s["candidate"] is None

        assert client.get("/health").status_code == 200
        assert client.get("/runs/R99").status_code == 404


def test_end_to_end_stub_pipeline_verifies_a_and_dry_runs_pr(tmp_path: Path):
    settings = _make_settings(tmp_path, execution_mode="trusted_host")
    app = create_app(settings, sonar_service=_StubSonarOK())
    with TestClient(app) as client:
        created = client.post("/runs", json={"case_id": "DEV01", "base_sha": "abc1234", "seed": 1}).json()
        run_id = created["run_id"]

        stub_resp = client.post(f"/runs/{run_id}/stub-artifacts")
        assert stub_resp.status_code == 200
        assert stub_resp.json()["stub"] is True

        # Drive worker synchronously for deterministic testing.
        processed = app.state.worker.process_one()
        assert processed == run_id

        run_info = client.get(f"/runs/{run_id}").json()
        assert run_info["status"] == "verified"
        assert run_info["winning_candidate"] == "A"
        assert run_info["pr_status"] == "dry_run"

        results = client.get(f"/runs/{run_id}/results").json()
        assert results["status"] == "verified"
        assert results["candidates"]["A"]["verification_status"] == "verified"
        assert results["candidates"]["A"]["regression_count"] == 0
        assert results["candidates"]["A"]["sonarqube_quality_gate_status"] == "OK"


        # Verify hidden check raw log is NOT leaked via /logs endpoint.
        logs = client.get(f"/runs/{run_id}/logs").json()
        assert all("hidden" not in k.lower() for k in logs["logs"].keys())
        assert set(logs["diffs"]) == {"A"}

        summary = client.get("/metrics/summary").json()
        assert summary["total_runs"] == 1
        assert summary["verified_fixes"] == 1
        assert summary["actual_additional_cost_inr"] is None

        report = client.get("/reports/morning").json()
        assert report["verified_repairs"] == 1
        assert (settings.runs_dir / "morning_report.json").exists()


def test_unverified_sonar_blocks_verification_gate(tmp_path: Path):
    """When SonarQube is disabled/unavailable, neither candidate may be marked verified."""
    settings = _make_settings(tmp_path, execution_mode="trusted_host")
    settings.sonar_enabled = False
    app = create_app(settings)  # real SonarService with enabled=False -> UNVERIFIED
    with TestClient(app) as client:
        run_id = client.post("/runs", json={"case_id": "DEV02", "base_sha": "abc1234", "seed": 2}).json()["run_id"]
        client.post(f"/runs/{run_id}/stub-artifacts")
        app.state.worker.process_one()

        results = client.get(f"/runs/{run_id}/results").json()
        assert results["status"] == "rejected"
        assert results["candidates"]["A"]["sonarqube_quality_gate_status"] == "UNVERIFIED"
        assert results["candidates"]["A"]["gates"]["sonar_quality_gate_passed"] is False
        assert results["candidates"]["A"]["verification_status"] == "rejected"
        assert results["judge_decision"]["selected_candidate"] is None


def test_restart_recovery_preserves_completed_results_and_requeues_in_flight(tmp_path: Path):
    settings = _make_settings(tmp_path, execution_mode="trusted_host")
    app = create_app(settings, sonar_service=_StubSonarOK())

    with app.state.session_factory() as session:
        r_done = Run(
            run_id="R01",
            case_id="C01",
            base_sha="abc1234",
            seed=1,
            status="testing",
            attempt=1,
        )
        r_interrupted = Run(
            run_id="R02",
            case_id="C02",
            base_sha="abc1234",
            seed=2,
            status="running",
            attempt=1,
        )
        r_exhausted = Run(
            run_id="R03",
            case_id="C03",
            base_sha="abc1234",
            seed=3,
            status="testing",
            attempt=2,
        )
        session.add_all([r_done, r_interrupted, r_exhausted])
        session.commit()

    # Simulate completed results.json written right before crash for R01.
    r1_dir = settings.runs_dir / "R01"
    r1_dir.mkdir(parents=True, exist_ok=True)
    saved_results = {
        "schema_version": "1.0.0",
        "run_id": "R01",
        "case_id": "C01",
        "base_sha": "abc1234",
        "seed": 1,
        "status": "verified",
        "terminal_reason": "Recovered evidence",
        "candidates": {"A": {"verification_status": "verified", "sonarqube_quality_gate_status": "OK",
                              "gates": {"sonar_quality_gate_passed": True,
                                        "original_reproducer_failed_as_expected": True,
                                        "patched_reproducer_passed": True,
                                        "hidden_behavior_passed": True,
                                        "zero_regressions": True,
                                        "authorized_files_only": True,
                                        "within_execution_limits": True,
                                        "zero_new_high_severity_issues": True}}},
        "judge_decision": {"selected_candidate": "A", "reason": "ok", "decided_by": "test"},
    }
    (r1_dir / "results.json").write_text(json.dumps(saved_results), encoding="utf-8")

    recovered = app.state.worker.recover_interrupted_runs()
    assert recovered == 3

    with app.state.session_factory() as session:
        assert session.execute(select(Run).where(Run.run_id == "R01")).scalar_one().status == "verified"
        assert session.execute(select(Run).where(Run.run_id == "R02")).scalar_one().status == "queued"
        assert session.execute(select(Run).where(Run.run_id == "R03")).scalar_one().status == "error"


def test_judge_ignores_unrecognized_candidates():
    assert evaluate_judge_decision({"other": {"verification_status": "verified"}})["selected_candidate"] is None


def test_correct_control_remains_untouched_and_rejected(tmp_path: Path):
    """When base revision is the correct control, reproducer does not fail -> rejected."""
    settings = _make_settings(tmp_path, execution_mode="trusted_host")
    settings.target_repo_dir = DEV_BENCH / "correct"
    app = create_app(settings, sonar_service=_StubSonarOK())

    with TestClient(app) as client:
        run_id = client.post("/runs", json={"case_id": "CTRL01", "base_sha": "abc1234", "seed": 9}).json()["run_id"]
        stage_dev_stub_artifacts(settings.runs_dir / run_id, DEV_BENCH)
        app.state.worker.process_one()

        results = client.get(f"/runs/{run_id}/results").json()
        assert results["status"] == "rejected"
        assert results["judge_decision"]["selected_candidate"] is None
        assert results["candidates"]["A"]["gates"]["original_reproducer_failed_as_expected"] is False
        with app.state.session_factory() as s:
            assert s.execute(select(PullRequest)).all() == []


@pytest.mark.docker_integration
def test_live_docker_end_to_end_stub_run(tmp_path: Path):
    """LIVE Docker E2E test executing candidate A inside fresh proofshift-runner containers."""
    settings = _make_settings(tmp_path, execution_mode="docker")
    app = create_app(settings, sonar_service=_StubSonarOK())
    with TestClient(app) as client:
        run_id = client.post("/runs", json={"case_id": "LIVE01", "base_sha": "abc1234", "seed": 42}).json()["run_id"]
        client.post(f"/runs/{run_id}/stub-artifacts")
        app.state.worker.process_one()

        results = client.get(f"/runs/{run_id}/results").json()
        assert results["status"] == "verified"
        assert results["judge_decision"]["selected_candidate"] == "A"
        assert results["candidates"]["A"]["verification_status"] == "verified"


@pytest.mark.parametrize("change",["wrong_id","incomplete","string","failed_gate","wrong_candidate","bad_sonar","corrupt"])
def test_recovery_requeues_untrustworthy_evidence(tmp_path, change):
    settings=_make_settings(tmp_path)
    app=create_app(settings)
    with app.state.session_factory() as session:
        session.add(Run(run_id="R01",case_id="C01",base_sha="abc1234",seed=1,status="testing",attempt=1))
        session.commit()
    folder=settings.runs_dir/"R01"
    folder.mkdir(parents=True,exist_ok=True)
    gates={key:True for key in ("sonar_quality_gate_passed","original_reproducer_failed_as_expected",
        "patched_reproducer_passed","hidden_behavior_passed","zero_regressions","authorized_files_only",
        "within_execution_limits","zero_new_high_severity_issues")}
    if change=="incomplete":
        del gates["hidden_behavior_passed"]
    if change in ("string","failed_gate"):
        gates["zero_regressions"]="false" if change=="string" else False
    record={"run_id":"R02" if change=="wrong_id" else "R01","case_id":"C01","seed":1,
            "base_sha":"abc1234","status":"verified",
            "judge_decision":{"selected_candidate":"B" if change=="wrong_candidate" else "A"},
            "candidates":{"A":{"verification_status":"verified","gates":gates,
                              "sonarqube_quality_gate_status":"ERROR" if change=="bad_sonar" else "OK"}}}
    (folder/"results.json").write_text("{" if change=="corrupt" else json.dumps(record))
    assert app.state.worker.recover_interrupted_runs()==1
    with app.state.session_factory() as session:
        assert session.execute(select(Run)).scalar_one().status=="queued"


def test_coverage_requires_fresh_regular_report_and_maps_container_source(tmp_path):
    from backend.services.verifier import _copy_coverage
    import pytest
    workspace=tmp_path/"candidate"
    workspace.mkdir()
    report=tmp_path/"coverage.xml"
    for bad in ("missing","empty","link"):
        if bad=="empty":
            report.touch()
        if bad=="link":
            report.unlink()
            report.symlink_to(__file__)
        with pytest.raises(ValueError):
            _copy_coverage(tmp_path,workspace)
    report.unlink()
    report.write_text("<coverage><sources><source>/workspace/src</source></sources></coverage>")
    _copy_coverage(tmp_path,workspace)
    assert "<source>src</source>" in (workspace/"coverage.xml").read_text()
