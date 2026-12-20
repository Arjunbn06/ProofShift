"""Unit / mocked tests for Phase 10: backend/services/sonar.py."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from backend.services.sonar import SonarConfig, SonarService


def _fake_scanner_ok(ce_task_id: str = "task-123"):
    def _scan(**_kwargs):
        return True, ce_task_id, None
    return _scan


def _make_mock_client(handler) -> httpx.Client:
    return httpx.Client(
        base_url="http://sonar.local",
        transport=httpx.MockTransport(handler),
    )


def test_sonar_disabled_returns_unverified(tmp_path: Path):
    svc = SonarService(SonarConfig(enabled=False))
    res = svc.scan_and_compare(
        run_id="R01",
        candidate_id="A",
        source_dir=tmp_path,
        log_path=tmp_path / "sonar.log",
    )
    assert res.quality_gate_status == "UNVERIFIED"
    assert res.new_high_severity_issues is None
    assert "disabled" in (res.reason or "").lower()


def test_sonar_ok_gate_with_zero_new_high_issues_against_baseline(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid": True})
        if request.url.path == "/api/ce/task":
            return httpx.Response(200, json={"task": {"status": "SUCCESS", "analysisId": "ana-A"}})
        if request.url.path == "/api/qualitygates/project_status":
            assert request.url.params["analysisId"] == "ana-A"
            return httpx.Response(200, json={"projectStatus": {"status": "OK"}})
        if request.url.path == "/api/issues/search":
            proj = request.url.params["componentKeys"]
            # Same pre-existing issue in both base and candidate -> 0 new issues!
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "issues": [
                        {
                            "key": f"{proj}-i1",
                            "rule": "python:S1234",
                            "component": f"{proj}:src/pricing/calculator.py",
                            "line": 10,
                            "message": "Pre-existing note",
                            "severity": "CRITICAL",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        svc = SonarService(
            SonarConfig(enabled=True, base_url="http://sonar.local", token="tok"),
            http_client=client,
            scanner_fn=_fake_scanner_ok("task-cand-a"),
        )
        res = svc.scan_and_compare(
            run_id="R01",
            candidate_id="A",
            source_dir=tmp_path,
            baseline_project_key="proofshift-R01-base",
            baseline_scan_id="task-base",
            patch_hash="abcdef123456",
        )

    assert res.quality_gate_status == "OK"
    assert res.scan_id == "task-cand-a"
    assert res.analysis_id == "ana-A"
    assert res.new_high_severity_issues == 0
    assert res.total_high_severity_issues == 1


def test_sonar_detects_newly_introduced_high_severity_issue(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid": True})
        if request.url.path == "/api/ce/task":
            return httpx.Response(200, json={"task": {"status": "SUCCESS", "analysisId": "ana-B"}})
        if request.url.path == "/api/qualitygates/project_status":
            return httpx.Response(200, json={"projectStatus": {"status": "ERROR"}})
        if request.url.path == "/api/issues/search":
            proj = request.url.params["componentKeys"]
            if "base" in proj:
                return httpx.Response(200, json={"total": 0, "issues": []})
            return httpx.Response(
                200,
                json={
                    "total": 1,
                    "issues": [
                        {
                            "key": "new-1",
                            "rule": "python:S9999",
                            "component": f"{proj}:src/pricing/calculator.py",
                            "line": 70,
                            "message": "New blocker",
                            "severity": "BLOCKER",
                        }
                    ],
                },
            )
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        svc = SonarService(
            SonarConfig(enabled=True, base_url="http://sonar.local", token="tok"),
            http_client=client,
            scanner_fn=_fake_scanner_ok("task-cand-b"),
        )
        res = svc.scan_and_compare(
            run_id="R01",
            candidate_id="B",
            source_dir=tmp_path,
            baseline_project_key="proofshift-R01-base",
            baseline_scan_id="task-base",
        )

    assert res.quality_gate_status == "ERROR"
    assert res.new_high_severity_issues == 1
    assert res.new_issue_keys == ["new-1"]


def test_sonar_auth_error_returns_unverified(tmp_path: Path):
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Unauthorized")

    with _make_mock_client(handler) as client:
        svc = SonarService(
            SonarConfig(enabled=True, base_url="http://sonar.local", token="bad"),
            http_client=client,
            scanner_fn=_fake_scanner_ok("task-401"),
        )
        res = svc.scan_and_compare(run_id="R01", candidate_id="A", source_dir=tmp_path)

    assert res.quality_gate_status == "UNVERIFIED"
    assert res.new_high_severity_issues is None
    assert "401" in (res.reason or "")


def test_sonar_timeout_returns_unverified(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid": True})
        return httpx.Response(200, json={"task": {"status": "IN_PROGRESS"}})

    with _make_mock_client(handler) as client:
        svc = SonarService(
            SonarConfig(
                enabled=True,
                base_url="http://sonar.local",
                token="tok",
                timeout_seconds=0.15,
                poll_interval_seconds=0.05,
            ),
            http_client=client,
            scanner_fn=_fake_scanner_ok("task-slow"),
        )
        res = svc.scan_and_compare(run_id="R01", candidate_id="A", source_dir=tmp_path)

    assert res.quality_gate_status == "UNVERIFIED"
    assert "timed out" in (res.reason or "").lower()


def test_sonar_unreachable_health_check():
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused")

    with _make_mock_client(handler) as client:
        svc = SonarService(SonarConfig(enabled=True, base_url="http://sonar.local", token="tok"), http_client=client)
        ok, msg = svc.check_health()

    assert ok is False
    assert "unreachable" in msg.lower()


def test_sonar_health_check_fails_when_token_invalid():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/system/status":
            return httpx.Response(200, json={"status": "UP"})
        if request.url.path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid": False})
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        svc = SonarService(SonarConfig(enabled=True, base_url="http://sonar.local", token="bad"), http_client=client)
        ok, msg = svc.check_health()

    assert ok is False
    assert "invalid" in msg.lower() or "authentication" in msg.lower()


def test_sonar_scan_fails_fast_when_token_invalid(tmp_path: Path):
    scanner_called = False

    def _should_not_run(**_kwargs):
        nonlocal scanner_called
        scanner_called = True
        return True, "never", None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid": False})
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        svc = SonarService(
            SonarConfig(enabled=True, base_url="http://sonar.local", token="revoked"),
            http_client=client,
            scanner_fn=_should_not_run,
        )
        res = svc.scan_and_compare(run_id="R03", candidate_id="A", source_dir=tmp_path)

    assert res.quality_gate_status == "UNVERIFIED"
    assert "invalid" in (res.reason or "").lower()
    assert scanner_called is False
