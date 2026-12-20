"""Reusable, structured Pytest execution service for ProofShift.

Architecture note:
- Direct host execution (`run_pytest_host`) is strictly gated behind
  `trusted_host_execution=True` so untrusted AI-generated code cannot
  accidentally execute on the developer host. Phase 6's Docker sandbox reuses
  `build_pytest_command`, `parse_junit_xml`, and `classify_outcome` directly.
- Subprocesses receive a minimal allowlisted environment so host credentials
  (GitHub tokens, SonarQube tokens, etc.) are never exposed to test code.
- Always passes explicit `--rootdir`, `--confcutdir`, and `-p no:cacheprovider`
  to prevent pytest from walking parent directories when target and cwd differ
  (verified issue on Windows when running against temp snapshots).
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Default caps to protect local Windows/WSL2 host resources.
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_OUTPUT_BYTES = 2 * 1024 * 1024  # 2 MiB per stream

# Only safe OS/runtime environment variables are forwarded to host pytest runs.
_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "LOCALAPPDATA",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "VIRTUAL_ENV",
    }
)

# Exit code constants defined by pytest.
PYTEST_EXIT_OK = 0
PYTEST_EXIT_TESTS_FAILED = 1
PYTEST_EXIT_INTERRUPTED = 2
PYTEST_EXIT_INTERNAL_ERROR = 3
PYTEST_EXIT_USAGE_ERROR = 4
PYTEST_EXIT_NO_TESTS_COLLECTED = 5

_ASSERTION_RE = re.compile(
    r"\b(AssertionError|assert\s+.+|pytest\.fail|Failed:\s+DID NOT RAISE)\b"
)
_COLLECTION_RE = re.compile(
    r"(ERROR collecting|SyntaxError|IndentationError|ModuleNotFoundError|ImportError|collected\s+0\s+items\s*/\s*\d+\s+error)"
)


class UntrustedHostExecutionError(PermissionError):
    """Raised when attempting host pytest execution without explicit trust opt-in."""


@dataclass(frozen=True)
class PytestRunConfig:
    """Configuration for a single pytest execution."""

    target: Path
    output_dir: Path
    label: str = "pytest"
    pythonpath: Path | None = None
    cwd: Path | None = None
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    extra_args: tuple[str, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict)
    trusted_host_execution: bool = False


@dataclass
class ParsedJUnit:
    """Counts and failing test identifiers extracted from a JUnit XML report."""

    available: bool = False
    parse_error: str | None = None
    passed: int = 0
    failed: int = 0
    skipped: int = 0
    errored: int = 0
    collected: int = 0
    failed_tests: list[str] = field(default_factory=list)
    error_tests: list[str] = field(default_factory=list)
    failure_messages: list[str] = field(default_factory=list)
    error_messages: list[str] = field(default_factory=list)


@dataclass
class TestExecutionResult:
    """Structured execution result compatible with contracts/results.json."""

    label: str
    status: str
    exit_code: int | None
    passed: int
    failed: int
    skipped: int
    errored: int
    collected: int
    duration_seconds: float
    failure_kind: str | None
    failure_summary: str | None
    junit_xml_path: str | None
    stdout_path: str | None = None
    stderr_path: str | None = None
    result_json_path: str | None = None
    failed_tests: list[str] = field(default_factory=list)
    error_tests: list[str] = field(default_factory=list)
    output_truncated: bool = False
    command: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def to_contract_outcome(self) -> dict[str, Any]:
        """Return a dict matching `TestOutcome` in contracts/results.json."""
        return {
            "status": self.status,
            "exit_code": self.exit_code,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "errored": self.errored,
            "collected": self.collected,
            "duration_seconds": round(self.duration_seconds, 4),
            "failure_kind": self.failure_kind,
            "failure_summary": self.failure_summary,
            "junit_xml_path": self.junit_xml_path,
        }

    def to_dict(self) -> dict[str, Any]:
        """Return the complete structured execution record persisted to JSON."""
        data = self.to_contract_outcome()
        data.update(
            {
                "label": self.label,
                "stdout_path": self.stdout_path,
                "stderr_path": self.stderr_path,
                "result_json_path": self.result_json_path,
                "failed_tests": self.failed_tests,
                "error_tests": self.error_tests,
                "output_truncated": self.output_truncated,
                "command": self.command,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
            }
        )
        return data


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_label(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", label.strip())
    return cleaned or "pytest"


def _build_sanitized_env(
    pythonpath: Path | None,
    env_overrides: dict[str, str],
) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key.upper() in _SAFE_ENV_KEYS:
            env[key] = value
    env.setdefault("PYTHONNOUSERSITE", "1")
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    env.setdefault("PYTHONUNBUFFERED", "1")
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    else:
        env.pop("PYTHONPATH", None)
    for key, value in env_overrides.items():
        env[key] = value
    return env


def build_pytest_command(
    target: str | Path,
    junit_xml_path: str | Path,
    *,
    python_executable: str | None = None,
    rootdir: str | Path | None = None,
    confcutdir: str | Path | None = None,
    extra_args: tuple[str, ...] = (),
) -> list[str]:
    """Build a deterministic pytest invocation suitable for host or container runs."""
    target_str = str(target)
    target_path = Path(target_str)
    default_root = str(rootdir) if rootdir is not None else (
        str(target_path) if target_path.suffix != ".py" else str(target_path.parent)
    )
    default_confcut = str(confcutdir) if confcutdir is not None else default_root
    exe = python_executable or sys.executable
    return [
        exe,
        "-m",
        "pytest",
        target_str,
        "-v",
        "--tb=short",
        "-p",
        "no:cacheprovider",
        "-o",
        "junit_family=xunit2",
        f"--rootdir={default_root}",
        f"--confcutdir={default_confcut}",
        f"--junitxml={junit_xml_path}",
        *extra_args,
    ]


def parse_junit_xml(xml_path: Path) -> ParsedJUnit:
    """Parse a pytest JUnit XML report into structured counts and failure summaries."""
    if not xml_path.exists():
        return ParsedJUnit(available=False, parse_error=f"JUnit XML not found: {xml_path}")

    try:
        tree = ET.parse(xml_path)
    except (ET.ParseError, OSError) as exc:
        return ParsedJUnit(available=False, parse_error=f"Failed to parse JUnit XML: {exc}")

    root = tree.getroot()
    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = list(root.findall("testsuite"))
    else:
        return ParsedJUnit(available=False, parse_error=f"Unexpected JUnit root element: {root.tag}")

    parsed = ParsedJUnit(available=True)
    total_cases = 0

    for suite in suites:
        for case in suite.findall(".//testcase"):
            total_cases += 1
            classname = case.attrib.get("classname", "")
            name = case.attrib.get("name", "")
            node_label = f"{classname}::{name}" if classname else name

            failure = case.find("failure")
            error = case.find("error")
            skipped = case.find("skipped")

            if error is not None:
                parsed.errored += 1
                parsed.error_tests.append(node_label)
                msg = (error.attrib.get("message") or error.text or "").strip()
                if msg:
                    parsed.error_messages.append(msg.splitlines()[0][:300])
            elif failure is not None:
                parsed.failed += 1
                parsed.failed_tests.append(node_label)
                msg = (failure.attrib.get("message") or failure.text or "").strip()
                if msg:
                    parsed.failure_messages.append(msg.splitlines()[0][:300])
            elif skipped is not None:
                parsed.skipped += 1
            else:
                parsed.passed += 1

    # Fall back to suite attributes only if no testcase nodes were emitted (e.g. collection error).
    if total_cases == 0 and suites:
        attr_tests = sum(int(s.attrib.get("tests", 0)) for s in suites)
        attr_errors = sum(int(s.attrib.get("errors", 0)) for s in suites)
        attr_failures = sum(int(s.attrib.get("failures", 0)) for s in suites)
        attr_skipped = sum(int(s.attrib.get("skipped", 0)) for s in suites)
        parsed.collected = attr_tests
        parsed.errored = attr_errors
        parsed.failed = attr_failures
        parsed.skipped = attr_skipped
        parsed.passed = max(0, attr_tests - attr_errors - attr_failures - attr_skipped)
    else:
        parsed.collected = total_cases

    return parsed


def _is_assertion_failure(parsed: ParsedJUnit, combined_output: str) -> bool:
    if parsed.failure_messages:
        return any(_ASSERTION_RE.search(msg) for msg in parsed.failure_messages)
    return bool(_ASSERTION_RE.search(combined_output))


def _first_nonempty_line(text: str, limit: int = 300) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:limit]
    return None


def classify_outcome(
    *,
    exit_code: int | None,
    parsed: ParsedJUnit,
    stdout: str,
    stderr: str,
    timed_out: bool,
) -> tuple[str, str, str | None]:
    """Classify a pytest run into (status, failure_kind, failure_summary).

    Strictly enforces:
    - Timeouts are never treated as passing.
    - Zero collected tests are never treated as passing.
    - Collection/import/internal/usage errors are distinguished from assertion failures.
    """
    combined = f"{stdout}\n{stderr}"

    if timed_out:
        return ("timeout", "timeout", "Pytest execution exceeded configured timeout")

    if exit_code is None:
        return ("error", "infrastructure", "Pytest did not produce an exit code")

    if exit_code == PYTEST_EXIT_NO_TESTS_COLLECTED:
        return ("no_tests_collected", "collection", "Pytest collected zero tests")

    if exit_code == PYTEST_EXIT_INTERRUPTED:
        # Pytest exits with code 2 for collection errors as well as user interruption.
        if parsed.errored > 0 or _COLLECTION_RE.search(combined):
            summary = (
                parsed.error_messages[0]
                if parsed.error_messages
                else (_first_nonempty_line(stderr) or "Test collection error prevented tests from running")
            )
            return ("error", "collection", summary)
        summary = _first_nonempty_line(stderr) or _first_nonempty_line(stdout) or "Pytest run was interrupted"
        return ("error", "infrastructure", summary)

    if exit_code in (PYTEST_EXIT_INTERNAL_ERROR, PYTEST_EXIT_USAGE_ERROR):
        summary = _first_nonempty_line(stderr) or _first_nonempty_line(stdout) or f"Pytest exited with code {exit_code}"
        return ("error", "infrastructure", summary)

    if not parsed.available:
        summary = parsed.parse_error or f"Missing JUnit report (exit code {exit_code})"
        return ("error", "infrastructure", summary)

    # Never treat zero collected tests as success, regardless of exit code.
    if parsed.collected == 0:
        if parsed.errored > 0 or _COLLECTION_RE.search(combined):
            summary = (
                parsed.error_messages[0]
                if parsed.error_messages
                else "Test collection error prevented tests from running"
            )
            return ("error", "collection", summary)
        return ("no_tests_collected", "collection", "Pytest collected zero tests")

    # Collection or fixture/setup errors are recorded as errored testcases.
    if parsed.errored > 0:
        if _COLLECTION_RE.search(combined) or any("collecting" in t for t in parsed.error_tests):
            kind = "collection"
        else:
            kind = "infrastructure"
        summary = parsed.error_messages[0] if parsed.error_messages else f"{parsed.errored} test error(s)"
        return ("error", kind, summary)

    if parsed.failed > 0:
        if _is_assertion_failure(parsed, combined):
            summary = parsed.failure_messages[0] if parsed.failure_messages else f"{parsed.failed} assertion failure(s)"
            return ("failed", "assertion", summary)
        summary = parsed.failure_messages[0] if parsed.failure_messages else f"{parsed.failed} non-assertion failure(s)"
        return ("error", "infrastructure", summary)

    if exit_code == PYTEST_EXIT_OK:
        if parsed.passed == 0 and parsed.skipped == parsed.collected:
            # All collected tests were skipped; still distinguish via summary.
            return ("no_tests_collected", "collection", "All collected tests were skipped; zero tests passed")
        return ("passed", "none", None)

    summary = _first_nonempty_line(stderr) or _first_nonempty_line(stdout) or f"Pytest exited with code {exit_code}"
    return ("error", "infrastructure", summary)


class _BoundedStreamReader:
    """Reads a subprocess pipe on a background thread while capping stored bytes."""

    def __init__(self, stream: Any, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max(0, max_bytes)
        self._chunks: list[bytes] = []
        self._stored = 0
        self.truncated = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        try:
            while True:
                chunk = self._stream.read(8192)
                if not chunk:
                    break
                remaining = self._max_bytes - self._stored
                if remaining > 0:
                    if len(chunk) > remaining:
                        self._chunks.append(chunk[:remaining])
                        self._stored += remaining
                        self.truncated = True
                    else:
                        self._chunks.append(chunk)
                        self._stored += len(chunk)
                else:
                    self.truncated = True
        finally:
            try:
                self._stream.close()
            except OSError:
                pass

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout=timeout)

    def get_text(self) -> str:
        return b"".join(self._chunks).decode("utf-8", errors="replace")


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a timed-out subprocess and its children without hanging."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            # Avoid `taskkill /T`, which can hang in restricted Windows environments.
            # Terminate the runner directly, and clean up children if psutil is available.
            try:
                import psutil  # type: ignore[import-untyped]

                parent = psutil.Process(proc.pid)
                for child in parent.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
            except Exception:
                pass
            proc.kill()
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _persist_result(
    output_dir: Path,
    label: str,
    result: TestExecutionResult,
    stdout_text: str,
    stderr_text: str,
) -> TestExecutionResult:
    stdout_path = output_dir / f"{label}.stdout.log"
    stderr_path = output_dir / f"{label}.stderr.log"
    result_path = output_dir / f"{label}.result.json"

    stdout_path.write_text(stdout_text, encoding="utf-8", errors="replace")
    stderr_path.write_text(stderr_text, encoding="utf-8", errors="replace")

    result.stdout_path = str(stdout_path)
    result.stderr_path = str(stderr_path)
    result.result_json_path = str(result_path)

    result_path.write_text(json.dumps(result.to_dict(), indent=2), encoding="utf-8")
    return result


def run_pytest_host(config: PytestRunConfig) -> TestExecutionResult:
    """Execute pytest directly on the host for explicitly trusted development fixtures.

    Raises UntrustedHostExecutionError unless `config.trusted_host_execution` is True.
    """
    if not config.trusted_host_execution:
        raise UntrustedHostExecutionError(
            "Direct host pytest execution requires trusted_host_execution=True. "
            "Use the Docker sandbox for untrusted or AI-generated candidate code."
        )

    if config.timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if config.max_output_bytes < 0:
        raise ValueError("max_output_bytes must be non-negative")

    safe_label = _sanitize_label(config.label)
    output_dir = config.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    junit_path = output_dir / f"{safe_label}.junit.xml"
    if junit_path.exists():
        junit_path.unlink()

    started_at = _utc_now_iso()
    start_monotonic = time.monotonic()

    target = config.target.resolve()
    if not target.exists():
        duration = time.monotonic() - start_monotonic
        result = TestExecutionResult(
            label=safe_label,
            status="error",
            exit_code=None,
            passed=0,
            failed=0,
            skipped=0,
            errored=0,
            collected=0,
            duration_seconds=duration,
            failure_kind="infrastructure",
            failure_summary=f"Test target does not exist: {target}",
            junit_xml_path=None,
            started_at=started_at,
            finished_at=_utc_now_iso(),
        )
        return _persist_result(output_dir, safe_label, result, "", result.failure_summary or "")

    rootdir = target if target.is_dir() else target.parent
    cwd = (config.cwd.resolve() if config.cwd is not None else rootdir)
    if not cwd.exists():
        duration = time.monotonic() - start_monotonic
        result = TestExecutionResult(
            label=safe_label,
            status="error",
            exit_code=None,
            passed=0,
            failed=0,
            skipped=0,
            errored=0,
            collected=0,
            duration_seconds=duration,
            failure_kind="infrastructure",
            failure_summary=f"Working directory does not exist: {cwd}",
            junit_xml_path=None,
            started_at=started_at,
            finished_at=_utc_now_iso(),
        )
        return _persist_result(output_dir, safe_label, result, "", result.failure_summary or "")

    command = build_pytest_command(
        target=target,
        junit_xml_path=junit_path,
        python_executable=sys.executable,
        rootdir=rootdir,
        confcutdir=rootdir,
        extra_args=config.extra_args,
    )
    env = _build_sanitized_env(
        config.pythonpath.resolve() if config.pythonpath is not None else None,
        config.env_overrides,
    )

    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    timed_out = False
    exit_code: int | None = None
    stdout_text = ""
    stderr_text = ""
    output_truncated = False

    try:
        proc = subprocess.Popen(command, **popen_kwargs)
    except OSError as exc:
        duration = time.monotonic() - start_monotonic
        result = TestExecutionResult(
            label=safe_label,
            status="error",
            exit_code=None,
            passed=0,
            failed=0,
            skipped=0,
            errored=0,
            collected=0,
            duration_seconds=duration,
            failure_kind="infrastructure",
            failure_summary=f"Failed to launch pytest process: {exc}",
            junit_xml_path=None,
            command=command,
            started_at=started_at,
            finished_at=_utc_now_iso(),
        )
        return _persist_result(output_dir, safe_label, result, "", str(exc))

    assert proc.stdout is not None and proc.stderr is not None
    stdout_reader = _BoundedStreamReader(proc.stdout, config.max_output_bytes)
    stderr_reader = _BoundedStreamReader(proc.stderr, config.max_output_bytes)
    stdout_reader.start()
    stderr_reader.start()

    try:
        exit_code = proc.wait(timeout=config.timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process_tree(proc)
        exit_code = None
    finally:
        stdout_reader.join(timeout=5.0)
        stderr_reader.join(timeout=5.0)
        stdout_text = stdout_reader.get_text()
        stderr_text = stderr_reader.get_text()
        output_truncated = stdout_reader.truncated or stderr_reader.truncated

    duration = time.monotonic() - start_monotonic
    parsed = parse_junit_xml(junit_path) if not timed_out else ParsedJUnit(available=False)
    status, failure_kind, failure_summary = classify_outcome(
        exit_code=exit_code,
        parsed=parsed,
        stdout=stdout_text,
        stderr=stderr_text,
        timed_out=timed_out,
    )

    if output_truncated:
        truncation_note = f"\n[ProofShift: output truncated at {config.max_output_bytes} bytes]\n"
        if stdout_reader.truncated:
            stdout_text += truncation_note
        if stderr_reader.truncated:
            stderr_text += truncation_note

    result = TestExecutionResult(
        label=safe_label,
        status=status,
        exit_code=exit_code,
        passed=parsed.passed,
        failed=parsed.failed,
        skipped=parsed.skipped,
        errored=parsed.errored,
        collected=parsed.collected,
        duration_seconds=duration,
        failure_kind=failure_kind,
        failure_summary=failure_summary,
        junit_xml_path=(str(junit_path) if (not timed_out and junit_path.exists()) else None),
        failed_tests=parsed.failed_tests,
        error_tests=parsed.error_tests,
        output_truncated=output_truncated,
        command=command,
        started_at=started_at,
        finished_at=_utc_now_iso(),
    )
    return _persist_result(output_dir, safe_label, result, stdout_text, stderr_text)
