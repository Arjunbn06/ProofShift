"""Idempotent GitHub draft Pull Request publisher (dry-run by default).

Security & safety guarantees:
- Credentials are read solely from environment/settings inside the backend process;
  never exposed to the Docker sandbox or agent code.
- Defaults strictly to `publish_enabled=False` (dry-run mode) until explicitly enabled.
- Verifies that the patch SHA-256 digest matches the exact patch that passed verification.
- Uses deterministic repair branch names (`proofshift/fix-{case_id}-{run_id}-{candidate}`).
- Checks GitHub for an existing PR on that branch *before* creating a new one so
  restarts after a crash never create duplicate PRs.
- Always creates **draft** pull requests (`draft=True`). Never auto-merges.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from backend.services.patch import compute_sha256


class PatchIntegrityError(ValueError):
    """Raised when the patch being published differs from the verified patch digest."""


@dataclass(frozen=True)
class GitHubConfig:
    publish_enabled: bool = False
    api_url: str = "https://api.github.com"
    token: str = ""
    repo: str = ""  # "owner/repo"
    base_branch: str = "main"


@dataclass
class DraftPRResult:
    status: str  # "dry_run" | "created" | "existing" | "error"
    branch_name: str
    pr_number: int | None = None
    pr_url: str | None = None
    title: str = ""
    body: str = ""
    deduplicated: bool = False
    patch_sha256: str = ""
    error: str | None = None


def build_repair_branch_name(case_id: str, run_id: str, candidate_id: str) -> str:
    """Create a deterministic, Git-safe repair branch name."""
    def _clean(val: str) -> str:
        return re.sub(r"[^A-Za-z0-9._-]+", "-", val.strip()).strip("-.").lower() or "x"
    return f"proofshift/fix-{_clean(case_id)}-{_clean(run_id)}-{_clean(candidate_id)}"


def build_pr_title(case_id: str, run_id: str, candidate_id: str) -> str:
    return f"[ProofShift] Fix {case_id} (run {run_id}, candidate {candidate_id})"


def build_pr_body(
    *,
    run_id: str,
    case_id: str,
    base_sha: str,
    candidate_id: str,
    candidate_evidence: dict[str, Any],
    judge_reason: str,
) -> str:
    """Format verification evidence into a clear draft PR description (no hidden answers)."""
    orig = candidate_evidence.get("original_test_outcome") or {}
    patched = candidate_evidence.get("patched_test_outcome") or {}
    hidden = candidate_evidence.get("hidden_test_outcome") or {}
    sonar_gate = candidate_evidence.get("sonarqube_quality_gate_status", "UNVERIFIED")
    sonar_scan_id = candidate_evidence.get("sonarqube_scan_id") or "N/A"
    new_high = candidate_evidence.get("new_high_severity_issues")
    reg_count = candidate_evidence.get("regression_count")
    changed_lines = candidate_evidence.get("changed_lines", 0)
    duration = candidate_evidence.get("execution_duration_seconds", 0.0)
    patch_sha = candidate_evidence.get("patch_sha256") or "N/A"
    log_paths = candidate_evidence.get("log_paths") or {}

    return "\n".join(
        [
            "## ProofShift Automated Repair (Draft — Review Required)",
            "",
            "> This draft pull request was generated automatically and **must not** be auto-merged.",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| Run ID | `{run_id}` |",
            f"| Case ID | `{case_id}` |",
            f"| Base Commit | `{base_sha}` |",
            f"| Winning Candidate | `{candidate_id}` |",
            f"| Judge Decision | {judge_reason} |",
            f"| Verified Patch SHA-256 | `{patch_sha}` |",
            f"| Changed Lines | `{changed_lines}` |",
            f"| Verification Duration | `{duration:.2f}s` |",
            "",
            "### Verification Evidence",
            "",
            f"- **Original reproducer (before patch)**: `{orig.get('status')}` (failed={orig.get('failed')}, kind={orig.get('failure_kind')})",
            f"- **Identical reproducer (after patch)**: `{patched.get('status')}` (passed={patched.get('passed')}, collected={patched.get('collected')})",
            f"- **New regression failures**: `{reg_count}`",
            f"- **Hidden expected-behavior check**: `{hidden.get('status')}`",
            f"- **SonarQube quality gate**: `{sonar_gate}` (scan ID: `{sonar_scan_id}`)",
            f"- **New high-severity SonarQube issues**: `{new_high}`",
            "",
            "### Evidence References",
            "",
            f"- Applied diff: `{log_paths.get('applied_diff_path') or 'N/A'}`",
            f"- Original reproducer log: `{log_paths.get('original_reproducer_log') or 'N/A'}`",
            f"- Patched reproducer log: `{log_paths.get('patched_reproducer_log') or 'N/A'}`",
            f"- Regression log: `{log_paths.get('regression_log') or 'N/A'}`",
            f"- SonarQube log: `{log_paths.get('sonar_log') or 'N/A'}`",
        ]
    )


def verify_patch_integrity(patch_path: Path, expected_sha256: str) -> str:
    """Confirm the exact patch bytes match the SHA-256 digest recorded during verification."""
    if not patch_path.exists() or not patch_path.is_file():
        raise PatchIntegrityError(f"Verified patch file missing: {patch_path}")
    actual = compute_sha256(patch_path.read_text(encoding="utf-8", errors="replace"))
    if not expected_sha256 or actual != expected_sha256:
        raise PatchIntegrityError(
            f"Patch digest mismatch! expected={expected_sha256!r} actual={actual!r}"
        )
    return actual


class GitHubPublisher:
    """Publishes verified winning patches as idempotent draft pull requests."""

    def __init__(
        self,
        config: GitHubConfig,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.config = config
        self._http_client = http_client

    def _client(self) -> httpx.Client:
        if self._http_client is not None:
            return self._http_client
        return httpx.Client(
            base_url=self.config.api_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {self.config.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=httpx.Timeout(20.0),
        )

    def _close_if_owned(self, client: httpx.Client) -> None:
        if self._http_client is None:
            client.close()

    def _find_existing_pr(self, client: httpx.Client, branch_name: str) -> dict[str, Any] | None:
        owner = self.config.repo.split("/", 1)[0]
        resp = client.get(
            f"/repos/{self.config.repo}/pulls",
            params={"state": "all", "head": f"{owner}:{branch_name}"},
        )
        resp.raise_for_status()
        pulls = resp.json()
        if isinstance(pulls, list) and pulls:
            return pulls[0]
        return None

    def _prepare_and_push_branch(
        self,
        *,
        repo_dir: Path,
        base_sha: str,
        branch_name: str,
        patch_path: Path,
        commit_message: str,
    ) -> None:
        """Create an isolated temporary worktree, commit ONLY the verified patch, and push."""
        tmp_worktree = Path(tempfile.mkdtemp(prefix="proofshift_pr_"))
        try:
            shutil.rmtree(tmp_worktree, ignore_errors=True)
            add_wt = subprocess.run(
                ["git", "worktree", "add", "--detach", str(tmp_worktree), base_sha],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if add_wt.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {add_wt.stderr.strip()}")

            checkout = subprocess.run(
                ["git", "checkout", "-B", branch_name],
                cwd=str(tmp_worktree),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if checkout.returncode != 0:
                raise RuntimeError(f"git checkout -B failed: {checkout.stderr.strip()}")

            apply_proc = subprocess.run(
                ["git", "apply", "--index", str(patch_path.resolve())],
                cwd=str(tmp_worktree),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if apply_proc.returncode != 0:
                raise RuntimeError(f"git apply --index failed: {apply_proc.stderr.strip()}")

            commit = subprocess.run(
                ["git", "commit", "-m", commit_message],
                cwd=str(tmp_worktree),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {commit.stderr.strip()}")

            push = subprocess.run(
                ["git", "push", "origin", branch_name],
                cwd=str(tmp_worktree),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if push.returncode != 0:
                raise RuntimeError(f"git push failed: {push.stderr.strip()}")
        finally:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(tmp_worktree)],
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            shutil.rmtree(tmp_worktree, ignore_errors=True)

    def publish_draft_pr(
        self,
        *,
        run_id: str,
        case_id: str,
        base_sha: str,
        candidate_id: str,
        patch_path: Path,
        expected_patch_sha256: str,
        candidate_evidence: dict[str, Any],
        judge_reason: str,
        repo_dir: Path | None = None,
        push_branch: bool = True,
    ) -> DraftPRResult:
        """Publish an idempotent draft PR for a verified winning patch (dry-run by default)."""
        branch_name = build_repair_branch_name(case_id, run_id, candidate_id)
        title = build_pr_title(case_id, run_id, candidate_id)
        body = build_pr_body(
            run_id=run_id,
            case_id=case_id,
            base_sha=base_sha,
            candidate_id=candidate_id,
            candidate_evidence=candidate_evidence,
            judge_reason=judge_reason,
        )

        # Always verify patch integrity even in dry-run mode.
        try:
            verified_sha = verify_patch_integrity(patch_path, expected_patch_sha256)
        except PatchIntegrityError as exc:
            return DraftPRResult(
                status="error",
                branch_name=branch_name,
                title=title,
                body=body,
                error=str(exc),
            )

        if not self.config.publish_enabled:
            return DraftPRResult(
                status="dry_run",
                branch_name=branch_name,
                title=title,
                body=body,
                patch_sha256=verified_sha,
            )

        if not self.config.token or "/" not in self.config.repo:
            return DraftPRResult(
                status="error",
                branch_name=branch_name,
                title=title,
                body=body,
                patch_sha256=verified_sha,
                error="GitHub publishing requires GITHUB_TOKEN and GITHUB_REPO (owner/repo)",
            )

        client = self._client()
        try:
            # 1. Crash-recovery deduplication check BEFORE pushing or creating.
            existing = self._find_existing_pr(client, branch_name)
            if existing is not None:
                return DraftPRResult(
                    status="existing",
                    branch_name=branch_name,
                    pr_number=int(existing["number"]),
                    pr_url=str(existing["html_url"]),
                    title=str(existing.get("title", title)),
                    body=str(existing.get("body", body)),
                    deduplicated=True,
                    patch_sha256=verified_sha,
                )

            # 2. Push deterministic repair branch if requested.
            if push_branch and repo_dir is not None:
                self._prepare_and_push_branch(
                    repo_dir=repo_dir,
                    base_sha=base_sha,
                    branch_name=branch_name,
                    patch_path=patch_path,
                    commit_message=title,
                )

            # 3. Create DRAFT pull request (never auto-merged).
            create_resp = client.post(
                f"/repos/{self.config.repo}/pulls",
                json={
                    "title": title,
                    "head": branch_name,
                    "base": self.config.base_branch,
                    "body": body,
                    "draft": True,
                },
            )
            if create_resp.status_code == 422:
                # Handle race / crash where PR was created between check and POST.
                existing_after = self._find_existing_pr(client, branch_name)
                if existing_after is not None:
                    return DraftPRResult(
                        status="existing",
                        branch_name=branch_name,
                        pr_number=int(existing_after["number"]),
                        pr_url=str(existing_after["html_url"]),
                        title=str(existing_after.get("title", title)),
                        body=str(existing_after.get("body", body)),
                        deduplicated=True,
                        patch_sha256=verified_sha,
                    )
            create_resp.raise_for_status()
            created = create_resp.json()
            return DraftPRResult(
                status="created",
                branch_name=branch_name,
                pr_number=int(created["number"]),
                pr_url=str(created["html_url"]),
                title=title,
                body=body,
                deduplicated=False,
                patch_sha256=verified_sha,
            )
        except (httpx.HTTPError, RuntimeError, OSError) as exc:
            return DraftPRResult(
                status="error",
                branch_name=branch_name,
                title=title,
                body=body,
                patch_sha256=verified_sha,
                error=str(exc),
            )
        finally:
            self._close_if_owned(client)
