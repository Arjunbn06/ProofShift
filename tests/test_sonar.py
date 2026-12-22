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


def test_cloud_requires_verified_baseline_and_complete_issue_pages(tmp_path):
    calls = []
    def handler(request):
        path = request.url.path
        if path == "/api/authentication/validate":
            return httpx.Response(200, json={"valid":True})
        if path == "/api/ce/task":
            return httpx.Response(200, json={"task":{"status":"SUCCESS","analysisId":"analysis"}})
        if path == "/api/qualitygates/project_status":
            return httpx.Response(200, json={"projectStatus":{"status":"OK"}})
        assert path == "/api/issues/search"
        page = int(request.url.params["p"])
        calls.append((request.url.params["componentKeys"], page))
        batch = [{"severity":"MINOR"}] * (100 if page == 1 else 1)
        return httpx.Response(200, json={"paging":{"total":101},"issues":batch})
    cfg = SonarConfig(enabled=True, base_url="https://sonarcloud.io", organization="org",
                      token="test",base_key="base",candidate_key="candidate")
    with _make_mock_client(handler) as client:
        service = SonarService(cfg,http_client=client,scanner_fn=_fake_scanner_ok())
        assert service.check_health()[0]
        def scan(candidate, **kwargs):
            return service.scan_and_compare(run_id="R01",candidate_id=candidate,source_dir=tmp_path,**kwargs)
        assert scan("A").quality_gate_status == "UNVERIFIED"
        assert scan("A",baseline_scan_id="id",baseline_project_key="wrong").quality_gate_status == "UNVERIFIED"
        base = scan(None)
        assert base.project_key == "base"
        result = scan("A",baseline_scan_id=base.scan_id,baseline_project_key=base.project_key)
        assert result.quality_gate_status == "OK"
        assert result.new_high_severity_issues == 0
        assert ("candidate",2) in calls and ("base",2) in calls


def test_cloud_rejects_bad_auth_and_incomplete_issue_data():
    cfg=SonarConfig(enabled=True,base_url="https://sonarcloud.io",token="test")
    for status,body in [(403,{}),(200,{"valid":False}),(200,{"issues":[],"total":1}),(200,{"issues":None})]:
        with _make_mock_client(lambda req:httpx.Response(status,json=body)) as client:
            service=SonarService(cfg,http_client=client)
            assert not service.check_health()[0]
            issues,reason=service._fetch_high_issues(client,"base")
            assert issues is None and reason


def test_exact_gate_diagnostics_preserve_failed_metric_and_threshold():
    payload={"projectStatus":{"status":"ERROR","conditions":[
        {"metricKey":"new_coverage","status":"ERROR","actualValue":"61","errorThreshold":"80","comparator":"LT"},
        {"metricKey":"new_security_rating","status":"OK"}]}}
    with _make_mock_client(lambda request:httpx.Response(200,json=payload)) as client:
        service=SonarService(SonarConfig(enabled=True),http_client=client)
        assert service._fetch_quality_gate(client,"analysis")==("ERROR","new_coverage=61 (LT 80)")
