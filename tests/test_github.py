"""Unit / mocked tests for Phase 11: backend/services/github.py."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from backend.services.github import (
    GitHubConfig,
    GitHubPublisher,
    build_repair_branch_name,
)
from backend.services.patch import compute_sha256


def _sample_evidence(sha: str) -> dict:
    return {
        "original_test_outcome": {"status": "failed", "failed": 1, "failure_kind": "assertion"},
        "patched_test_outcome": {"status": "passed", "passed": 1, "collected": 1},
        "hidden_test_outcome": {"status": "passed"},
        "regression_count": 0,
        "sonarqube_quality_gate_status": "OK",
        "sonarqube_scan_id": "scan-123",
        "new_high_severity_issues": 0,
        "changed_lines": 3,
        "execution_duration_seconds": 4.2,
        "patch_sha256": sha,
        "log_paths": {"applied_diff_path": "logs/candidate_A/applied.diff"},
    }


def test_dry_run_default_does_not_call_github(tmp_path: Path):
    patch_file = tmp_path / "applied.diff"
    patch_file.write_text("--- a/x.py\n+++ b/x.py\n", encoding="utf-8")
    sha = compute_sha256(patch_file.read_text(encoding="utf-8"))

    pub = GitHubPublisher(GitHubConfig(publish_enabled=False))
    res = pub.publish_draft_pr(
        run_id="R01",
        case_id="C04",
        base_sha="abc1234",
        candidate_id="A",
        patch_path=patch_file,
        expected_patch_sha256=sha,
        candidate_evidence=_sample_evidence(sha),
        judge_reason="Only passing candidate",
    )

    assert res.status == "dry_run"
    assert res.branch_name == "proofshift/fix-c04-r01-a"
    assert res.patch_sha256 == sha
    assert "scan-123" in res.body
    assert "must not" in res.body.lower()


def test_tampered_patch_rejected_before_publishing(tmp_path: Path):
    patch_file = tmp_path / "applied.diff"
    patch_file.write_text("tampered content", encoding="utf-8")

    pub = GitHubPublisher(GitHubConfig(publish_enabled=True, token="tok", repo="org/repo"))
    res = pub.publish_draft_pr(
        run_id="R01",
        case_id="C04",
        base_sha="abc1234",
        candidate_id="A",
        patch_path=patch_file,
        expected_patch_sha256="0" * 64,
        candidate_evidence=_sample_evidence("0" * 64),
        judge_reason="Only passing candidate",
        push_branch=False,
    )

    assert res.status == "error"
    assert "mismatch" in (res.error or "").lower()


def test_creates_draft_pr_and_deduplicates_on_retry(tmp_path: Path):
    patch_file = tmp_path / "applied.diff"
    patch_file.write_text("--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-a\n+b\n", encoding="utf-8")
    sha = compute_sha256(patch_file.read_text(encoding="utf-8"))

    created_prs: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/org/repo/pulls":
            return httpx.Response(200, json=created_prs)
        if request.method == "POST" and request.url.path == "/repos/org/repo/pulls":
            body = json.loads(request.content.decode("utf-8"))
            assert body["draft"] is True
            pr = {
                "number": 42,
                "html_url": "https://github.com/org/repo/pull/42",
                "title": body["title"],
                "body": body["body"],
            }
            created_prs.append(pr)
            return httpx.Response(201, json=pr)
        return httpx.Response(404)

    with httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler)) as client:
        pub = GitHubPublisher(
            GitHubConfig(publish_enabled=True, token="tok", repo="org/repo", base_branch="main"),
            http_client=client,
        )
        first = pub.publish_draft_pr(
            run_id="R04",
            case_id="C04",
            base_sha="abc1234",
            candidate_id="A",
            patch_path=patch_file,
            expected_patch_sha256=sha,
            candidate_evidence=_sample_evidence(sha),
            judge_reason="Only passing candidate",
            push_branch=False,
        )
        # Simulate restart before saving DB record: second call MUST return existing PR.
        second = pub.publish_draft_pr(
            run_id="R04",
            case_id="C04",
            base_sha="abc1234",
            candidate_id="A",
            patch_path=patch_file,
            expected_patch_sha256=sha,
            candidate_evidence=_sample_evidence(sha),
            judge_reason="Only passing candidate",
            push_branch=False,
        )

    assert first.status == "created"
    assert first.pr_number == 42
    assert first.deduplicated is False

    assert second.status == "existing"
    assert second.pr_number == 42
    assert second.deduplicated is True
    assert len(created_prs) == 1
    assert build_repair_branch_name("C04", "R04", "A") == "proofshift/fix-c04-r04-a"
