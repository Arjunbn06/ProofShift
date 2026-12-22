"""SonarQube Community Build integration with baseline fingerprint comparison.

Free Community Build does not include paid branch/PR analysis features. To detect
*newly introduced* high-severity issues cleanly without reusing stale results:
1. Scan the exact base revision once under a unique project key (`...-{run_id}-base`).
2. Scan each candidate snapshot under its own unique project key
   (`...-{run_id}-cand-{A|B}-{sha[:8]}`).
3. Read `report-task.txt` produced by the scanner to obtain the exact `ceTaskId`.
4. Poll `/api/ce/task?id={ceTaskId}` until analysis completes (bounded timeout).
5. Query `/api/qualitygates/project_status?analysisId={analysisId}` for THAT exact scan.
6. Diff open BLOCKER/CRITICAL (and HIGH impact) issue fingerprints between the
   candidate project and the base project.

If SonarQube is disabled, unreachable, unauthenticated, or times out, returns
`quality_gate_status="UNVERIFIED"` and `new_high_severity_issues=None`. Never
treats an unavailable or failed scan as passing.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

_HIGH_SEVERITIES = frozenset({"BLOCKER", "CRITICAL", "HIGH"})


@dataclass
class SonarScanResult:
    """Structured SonarQube evidence matching contracts/results.json."""

    quality_gate_status: str  # OK | ERROR | WARN | UNVERIFIED | NOT_RUN
    scan_id: str | None = None
    analysis_id: str | None = None
    project_key: str | None = None
    baseline_scan_id: str | None = None
    new_high_severity_issues: int | None = None
    total_high_severity_issues: int | None = None
    new_issue_keys: list[str] = field(default_factory=list)
    reason: str | None = None
    log_path: str | None = None

    def to_contract_evidence(self) -> dict[str, Any]:
        return {
            "quality_gate_status": self.quality_gate_status,
            "scan_id": self.scan_id,
            "analysis_id": self.analysis_id,
            "project_key": self.project_key,
            "new_high_severity_issues": self.new_high_severity_issues,
            "baseline_scan_id": self.baseline_scan_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SonarConfig:
    enabled: bool = False
    base_url: str = "http://localhost:9000"
    token: str = ""
    scanner_image: str = "sonarsource/sonar-scanner-cli:latest"
    organization: str = ""
    base_key: str = ""
    candidate_key: str = ""
    project_prefix: str = "proofshift"
    timeout_seconds: float = 180.0
    poll_interval_seconds: float = 2.0
    docker_binary: str = "docker"


def _sanitize_key(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9._:-]+", "-", raw.strip()).strip("-") or "proj"


def _parse_report_task(report_path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not report_path.exists():
        return data
    for line in report_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def _issue_fingerprint(issue: dict[str, Any]) -> str:
    """Stable fingerprint for comparing issues across two separate project keys."""
    rule = str(issue.get("rule", ""))
    component = str(issue.get("component", ""))
    # Strip leading `<projectKey>:` prefix so base and candidate paths match identically.
    rel_path = component.split(":", 1)[1] if ":" in component else component
    line = str(issue.get("line", ""))
    message = str(issue.get("message", "")).strip()
    return f"{rule}|{rel_path}|{line}|{message}"


def _is_high_severity(issue: dict[str, Any]) -> bool:
    sev = str(issue.get("severity", "")).upper()
    if sev in _HIGH_SEVERITIES:
        return True
    for impact in issue.get("impacts") or []:
        if str(impact.get("severity", "")).upper() in _HIGH_SEVERITIES:
            return True
    return False


def _run_docker_sonar_scanner(
    *,
    config: SonarConfig,
    source_dir: Path,
    project_key: str,
    sources_subdir: str,
    report_dir: Path,
    log_lines: list[str],
) -> tuple[bool, str | None, str | None]:
    """Run SonarScanner CLI inside a disposable container against `source_dir:ro`."""
    scanner_url = config.base_url.rstrip("/")
    # On Windows Docker Desktop, localhost refers to the container itself unless mapped.
    if "://localhost" in scanner_url:
        scanner_url = scanner_url.replace("://localhost", "://host.docker.internal", 1)
    elif "://127.0.0.1" in scanner_url:
        scanner_url = scanner_url.replace("://127.0.0.1", "://host.docker.internal", 1)

    src_arg = sources_subdir.strip("/") or "."
    container_name = _sanitize_key(f"proofshift-sonar-{project_key}")[:100]
    cmd = [
        config.docker_binary,
        "run",
        "--rm",
        "--name",
        container_name,
        "--add-host=host.docker.internal:host-gateway",
        "-e",
        f"SONAR_HOST_URL={scanner_url}",
        "-e",
        "SONAR_TOKEN",
        "-v",
        f"{source_dir.resolve()}:/usr/src:ro",
        "-v",
        f"{report_dir.resolve()}:/tmp/scannerwork:rw",
        config.scanner_image,
        f"-Dsonar.projectKey={project_key}",
        f"-Dsonar.projectName={project_key}",
        f"-Dsonar.sources={src_arg}",
        "-Dsonar.python.version=3.13",
        "-Dsonar.working.directory=/tmp/scannerwork",
        "-Dsonar.scm.disabled=true",
    ]
    if config.organization and (source_dir / "coverage.xml").is_file() and not (source_dir / "coverage.xml").is_symlink():
        cmd.append("-Dsonar.python.coverage.reportPaths=coverage.xml")
    if config.organization:
        cmd += [f"-Dsonar.organization={config.organization}"]
    # Redact token before writing to logs.
    redacted_cmd = [
        "SONAR_TOKEN=***" if tok.startswith("SONAR_TOKEN=") else tok for tok in cmd
    ]
    log_lines.append("Scanner command: " + " ".join(redacted_cmd))

    def _redact_text(text: str) -> str:
        return text.replace(config.token, "***") if config.token else text

    try:
        proc = subprocess.run(
            cmd,
            env={**os.environ, "SONAR_TOKEN": config.token},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=config.timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        return False, None, "Docker CLI not found for sonar-scanner execution"
    except subprocess.TimeoutExpired:
        subprocess.run(
            [config.docker_binary, "rm", "-f", container_name],
            capture_output=True,
            timeout=15,
            check=False,
        )
        return False, None, f"sonar-scanner timed out after {config.timeout_seconds}s"
    except OSError as exc:
        return False, None, f"Failed to launch sonar-scanner: {exc}"

    log_lines.append(f"sonar-scanner rc={proc.returncode}")
    if proc.stdout.strip():
        log_lines.append(_redact_text(proc.stdout[-8000:]))
    if proc.stderr.strip():
        log_lines.append(_redact_text(proc.stderr[-4000:]))

    if proc.returncode != 0:
        return False, None, f"sonar-scanner exited with code {proc.returncode}"

    report_task = _parse_report_task(report_dir / "report-task.txt")
    ce_task_id = report_task.get("ceTaskId")
    if not ce_task_id:
        return False, None, "sonar-scanner completed without emitting ceTaskId in report-task.txt"
    return True, ce_task_id, None


class SonarService:
    """Client for SonarQube Community Build analysis and baseline comparison."""

    def __init__(
        self,
        config: SonarConfig,
        *,
        http_client: httpx.Client | None = None,
        scanner_fn: Callable[..., tuple[bool, str | None, str | None]] | None = None,
    ) -> None:
        self.config = config
        self._http_client = http_client
        self._scanner_fn = scanner_fn or _run_docker_sonar_scanner

    def _client(self) -> httpx.Client:
        if self._http_client is not None:
            return self._http_client
        auth = (self.config.token, "") if self.config.token else None
        return httpx.Client(
            base_url=self.config.base_url.rstrip("/"),
            auth=auth,
            timeout=httpx.Timeout(15.0),
        )

    def _close_if_owned(self, client: httpx.Client) -> None:
        if self._http_client is None:
            client.close()

    def check_health(self) -> tuple[bool, str]:
        """Check whether SonarQube Community Build is reachable, UP, and authenticated."""
        if not self.config.enabled:
            return False, "SonarQube integration is disabled (SONAR_ENABLED=false)"
        if not self.config.token:
            return False, "SONAR_TOKEN is not configured"
        client = self._client()
        try:
            if self.config.base_url.rstrip("/") == "https://sonarcloud.io":
                auth = client.get("/api/authentication/validate")
                if auth.status_code == 200 and auth.json().get("valid") is True:
                    return True, "SonarQube Cloud authenticated"
                return False, "Cloud authentication could not be verified"
            resp = client.get("/api/system/status")
            if resp.status_code in (401, 403):
                return False, f"SonarQube authentication failed (HTTP {resp.status_code})"
            if resp.status_code != 200:
                return False, f"SonarQube returned HTTP {resp.status_code}"
            status = resp.json().get("status", "UNKNOWN")
            if status != "UP":
                return False, f"SonarQube status: {status}"

            auth_resp = client.get("/api/authentication/validate")
            if auth_resp.status_code in (401, 403):
                return False, f"SonarQube token rejected (HTTP {auth_resp.status_code})"
            if auth_resp.status_code == 200:
                is_valid = bool(auth_resp.json().get("valid", False))
                if not is_valid:
                    return False, "SonarQube authentication failed (SONAR_TOKEN is invalid or revoked)"
            return True, "SonarQube status: UP (authenticated)"
        except httpx.HTTPError as exc:
            return False, f"SonarQube unreachable: {exc}"
        finally:
            self._close_if_owned(client)

    def _wait_for_ce_task(
        self,
        client: httpx.Client,
        ce_task_id: str,
        deadline: float,
    ) -> tuple[str | None, str | None]:
        """Poll Compute Engine until the scan finishes and return (analysis_id, error)."""
        while time.monotonic() < deadline:
            try:
                resp = client.get("/api/ce/task", params={"id": ce_task_id})
            except httpx.HTTPError as exc:
                return None, f"Failed polling SonarQube CE task {ce_task_id}: {exc}"

            if resp.status_code in (401, 403):
                return None, f"SonarQube authentication error polling CE task (HTTP {resp.status_code})"
            if resp.status_code != 200:
                return None, f"SonarQube CE task endpoint returned HTTP {resp.status_code}"

            task = resp.json().get("task", {})
            state = str(task.get("status", "")).upper()
            if state == "SUCCESS":
                analysis_id = task.get("analysisId")
                if not analysis_id:
                    return None, f"CE task {ce_task_id} succeeded without analysisId"
                return str(analysis_id), None
            if state in ("FAILED", "CANCELED"):
                err_msg = task.get("errorMessage") or f"CE task {ce_task_id} ended in {state}"
                return None, str(err_msg)

            time.sleep(min(self.config.poll_interval_seconds, max(0.05, deadline - time.monotonic())))

        return None, f"Timed out waiting for SonarQube CE task {ce_task_id}"

    def _fetch_quality_gate(
        self,
        client: httpx.Client,
        analysis_id: str,
    ) -> tuple[str | None, str | None]:
        try:
            resp = client.get("/api/qualitygates/project_status", params={"analysisId": analysis_id})
        except httpx.HTTPError as exc:
            return None, f"Failed fetching quality gate for {analysis_id}: {exc}"
        if resp.status_code in (401, 403):
            return None, f"SonarQube authentication error fetching quality gate (HTTP {resp.status_code})"
        if resp.status_code != 200:
            return None, f"Quality gate endpoint returned HTTP {resp.status_code}"
        status = str(resp.json().get("projectStatus", {}).get("status", "")).upper()
        if status not in ("OK", "WARN", "ERROR"):
            return None, f"Unexpected quality gate status: {status!r}"
        failed = [f"{c.get('metricKey')}={c.get('actualValue')} ({c.get('comparator')} {c.get('errorThreshold')})"
                  for c in resp.json()["projectStatus"].get("conditions", []) if c.get("status") == "ERROR"]
        return status, ", ".join(failed) or None

    def _fetch_high_issues(
        self,
        client: httpx.Client,
        project_key: str,
    ) -> tuple[list[dict[str, Any]] | None, str | None]:
        issues: list[dict[str, Any]] = []
        page = 1
        try:
            while True:
                resp = client.get(
                    "/api/issues/search",
                    params={
                        "componentKeys": project_key,
                        "resolved": "false",
                        "ps": 100,
                        "p": page,
                    },
                )
                if resp.status_code in (401, 403):
                    return None, f"SonarQube authentication error fetching issues (HTTP {resp.status_code})"
                if resp.status_code != 200:
                    return None, f"Issues endpoint returned HTTP {resp.status_code}"
                payload = resp.json()
                batch = payload.get("issues")
                if not isinstance(batch, list):
                    return None, "Missing issues in Sonar response"
                issues.extend(i for i in batch if _is_high_severity(i))
                total = int(payload.get("total", payload.get("paging", {}).get("total", len(batch))))
                if not batch and (page - 1) * 100 < total:
                    return None, "Incomplete Sonar issue response"
                if page * 100 >= total:
                    break
                page += 1
        except httpx.HTTPError as exc:
            return None, f"Failed fetching issues for {project_key}: {exc}"
        return issues, None

    def scan_and_compare(
        self,
        *,
        run_id: str,
        candidate_id: str | None,
        source_dir: Path,
        sources_subdir: str = "src",
        log_path: Path | None = None,
        baseline_project_key: str | None = None,
        baseline_scan_id: str | None = None,
        patch_hash: str | None = None,
    ) -> SonarScanResult:
        """Scan `source_dir` and optionally compare high-severity issues against baseline."""
        if not self.config.enabled:
            res = SonarScanResult(
                quality_gate_status="UNVERIFIED",
                reason="SonarQube is disabled (SONAR_ENABLED=false)",
                log_path=str(log_path) if log_path else None,
            )
            if log_path:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(res.reason + "\n", encoding="utf-8")
            return res

        if not self.config.token:
            res = SonarScanResult(
                quality_gate_status="UNVERIFIED",
                reason="SONAR_TOKEN is not configured",
                log_path=str(log_path) if log_path else None,
            )
            if log_path:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(res.reason + "\n", encoding="utf-8")
            return res

        suffix = "base" if candidate_id is None else f"cand-{candidate_id}"
        if patch_hash:
            suffix = f"{suffix}-{patch_hash[:8]}"
        project_key = _sanitize_key(f"{self.config.project_prefix}-{run_id}-{suffix}")

        if self.config.organization or "sonarcloud.io" in self.config.base_url:
            keys = (self.config.base_key, self.config.candidate_key)
            if (self.config.base_url.rstrip("/") != "https://sonarcloud.io"
                    or not self.config.organization or not all(keys) or keys[0] == keys[1]):
                return SonarScanResult("UNVERIFIED", reason="Cloud needs organization and two distinct project keys")
            if candidate_id and (not baseline_scan_id or baseline_project_key != keys[0]):
                return SonarScanResult("UNVERIFIED", reason="Missing Cloud baseline")
            project_key = keys[int(candidate_id is not None)]

        log_lines = [
            f"SonarQube scan project_key={project_key}",
            f"Source dir={source_dir}",
            f"Baseline project_key={baseline_project_key}",
        ]
        deadline = time.monotonic() + self.config.timeout_seconds

        report_dir = Path(tempfile.mkdtemp(prefix="proofshift_sonar_"))
        client = self._client()
        try:
            # Fail fast if SonarQube authentication is invalid instead of launching a slow container.
            try:
                auth_resp = client.get("/api/authentication/validate")
                if auth_resp.status_code != 200:
                    return self._finalize(
                        SonarScanResult(
                            quality_gate_status="UNVERIFIED",
                            project_key=project_key,
                            baseline_scan_id=baseline_scan_id,
                            reason=f"SonarQube authentication failed (HTTP {auth_resp.status_code})",
                        ),
                        log_path,
                        log_lines,
                    )
                if auth_resp.status_code == 200 and not bool(auth_resp.json().get("valid", False)):
                    return self._finalize(
                        SonarScanResult(
                            quality_gate_status="UNVERIFIED",
                            project_key=project_key,
                            baseline_scan_id=baseline_scan_id,
                            reason="SonarQube authentication failed (SONAR_TOKEN is invalid or revoked)",
                        ),
                        log_path,
                        log_lines,
                    )
            except httpx.HTTPError as exc:
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status="UNVERIFIED",
                        project_key=project_key,
                        baseline_scan_id=baseline_scan_id,
                        reason=f"SonarQube unreachable before scan: {exc}",
                    ),
                    log_path,
                    log_lines,
                )

            ok, ce_task_id, scan_err = self._scanner_fn(
                config=self.config,
                source_dir=source_dir,
                project_key=project_key,
                sources_subdir=sources_subdir,
                report_dir=report_dir,
                log_lines=log_lines,
            )
            if not ok or not ce_task_id:
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status="UNVERIFIED",
                        project_key=project_key,
                        baseline_scan_id=baseline_scan_id,
                        reason=scan_err or "SonarQube scanner failed",
                    ),
                    log_path,
                    log_lines,
                )

            analysis_id, ce_err = self._wait_for_ce_task(client, ce_task_id, deadline)
            if not analysis_id:
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status="UNVERIFIED",
                        scan_id=ce_task_id,
                        project_key=project_key,
                        baseline_scan_id=baseline_scan_id,
                        reason=ce_err or "CE task failed",
                    ),
                    log_path,
                    log_lines,
                )

            gate_status, gate_err = self._fetch_quality_gate(client, analysis_id)
            if not gate_status:
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status="UNVERIFIED",
                        scan_id=ce_task_id,
                        analysis_id=analysis_id,
                        project_key=project_key,
                        baseline_scan_id=baseline_scan_id,
                        reason=gate_err or "Failed to retrieve quality gate",
                    ),
                    log_path,
                    log_lines,
                )

            cand_issues, iss_err = self._fetch_high_issues(client, project_key)
            if cand_issues is None:
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status=gate_status,
                        scan_id=ce_task_id,
                        analysis_id=analysis_id,
                        project_key=project_key,
                        baseline_scan_id=baseline_scan_id,
                        new_high_severity_issues=None,
                        reason=iss_err or "Failed to fetch candidate issues",
                    ),
                    log_path,
                    log_lines,
                )

            new_issue_keys: list[str] = []
            new_count: int | None
            if baseline_project_key:
                base_issues, base_err = self._fetch_high_issues(client, baseline_project_key)
                if base_issues is None:
                    return self._finalize(
                        SonarScanResult(
                            quality_gate_status="UNVERIFIED",
                            scan_id=ce_task_id,
                            analysis_id=analysis_id,
                            project_key=project_key,
                            baseline_scan_id=baseline_scan_id,
                            total_high_severity_issues=len(cand_issues),
                            new_high_severity_issues=None,
                            reason=f"Baseline issue fetch failed: {base_err}",
                        ),
                        log_path,
                        log_lines,
                    )
                base_fps = {_issue_fingerprint(i) for i in base_issues}
                newly_added = [i for i in cand_issues if _issue_fingerprint(i) not in base_fps]
                new_count = len(newly_added)
                new_issue_keys = [str(i.get("key", "")) for i in newly_added if i.get("key")]
            elif candidate_id is None:
                # Baseline scan itself has 0 "newly introduced" issues relative to itself.
                new_count = 0
            else:
                # Candidate scan without baseline comparison cannot prove zero new issues.
                return self._finalize(
                    SonarScanResult(
                        quality_gate_status="UNVERIFIED",
                        scan_id=ce_task_id,
                        analysis_id=analysis_id,
                        project_key=project_key,
                        total_high_severity_issues=len(cand_issues),
                        new_high_severity_issues=None,
                        reason="Missing baseline scan; cannot compute newly introduced issues",
                    ),
                    log_path,
                    log_lines,
                )

            log_lines.append(
                f"DONE: analysis_id={analysis_id} gate={gate_status} "
                f"total_high={len(cand_issues)} new_high={new_count}"
            )
            return self._finalize(
                SonarScanResult(
                    quality_gate_status=gate_status,
                    scan_id=ce_task_id,
                    analysis_id=analysis_id,
                    project_key=project_key,
                    baseline_scan_id=baseline_scan_id,
                    total_high_severity_issues=len(cand_issues),
                    new_high_severity_issues=new_count,
                    new_issue_keys=new_issue_keys,
                    reason=gate_err,
                ),
                log_path,
                log_lines,
            )
        finally:
            self._close_if_owned(client)
            shutil.rmtree(report_dir, ignore_errors=True)

    @staticmethod
    def _finalize(
        result: SonarScanResult,
        log_path: Path | None,
        log_lines: list[str],
    ) -> SonarScanResult:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_lines.append(f"RESULT: status={result.quality_gate_status} reason={result.reason}")
            log_path.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
            result.log_path = str(log_path)
        return result
