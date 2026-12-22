"""Disposable Docker-based execution sandbox for untrusted candidate code.

Security controls applied to every container run:
- `--network none`: disables all network egress/ingress during execution.
- `--user 10001:10001`: executes as an unprivileged non-root user.
- `--read-only`: mounts the container root filesystem read-only.
- `--tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m`: bounded, non-executable scratch space.
- `--cap-drop ALL`: drops all Linux capabilities.
- `--security-opt no-new-privileges:true`: blocks privilege escalation via setuid/file caps.
- `--cpus`, `--memory`, `--memory-swap`, `--pids-limit`: enforces resource bounds.
- `--ipc private` and `--init`: isolates IPC and reaps child processes.
- Read-only bind mounts for `/workspace` and optional `/tests`; dedicated temporary
  writable `/reports` directory isolated from host verification metadata.
- Never mounts the Docker socket, host credentials, or unrelated host directories.
- Never uses `--privileged`.
- Rejects path traversal, unsafe symlinks, and forbidden mount paths before launch.
- Bounded stdout/stderr capture, strict timeout enforcement, and forced container removal.

Limitations of Docker isolation (DO NOT treat containers as absolute security):
- Containers share the host Linux kernel (inside WSL2's utility VM on Windows 11).
  A kernel exploit could potentially escape the container into the WSL2 VM.
- `--memory` / `--cpus` / `--pids-limit` mitigate most runaway loops and fork bombs,
  but cannot fully eliminate noisy-neighbor I/O or host CPU cache side-channel effects.
- On Windows Docker Desktop, bind-mount performance and file-permission semantics go
  through WSL2/9p/VirtioFS; treat mounted directories strictly as untrusted data.
- For high-risk adversaries beyond a hackathon/local evaluation, use microVMs
  (e.g., Firecracker/Kata) or dedicated disposable virtual machines.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from backend.services.runner import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    ParsedJUnit,
    TestExecutionResult,
    _BoundedStreamReader,
    _persist_result,
    _sanitize_label,
    _utc_now_iso,
    build_pytest_command,
    classify_outcome,
    parse_junit_xml,
)

DEFAULT_RUNNER_IMAGE = "proofshift-runner:latest"
DEFAULT_SANDBOX_USER = "10001:10001"
DEFAULT_CPUS = "1.0"
DEFAULT_MEMORY = "512m"
DEFAULT_PIDS_LIMIT = 128
DEFAULT_TMPFS_SPEC = "/tmp:rw,noexec,nosuid,nodev,size=64m"
DEFAULT_MAX_JUNIT_BYTES = 5 * 1024 * 1024  # 5 MiB

CONTAINER_LABEL_KEY = "proofshift.sandbox"
CONTAINER_LABEL_VALUE = "true"
CONTAINER_NAME_PREFIX = "proofshift-sbx-"

_CONTAINER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
_CPU_RE = re.compile(r"^\d+(\.\d+)?$")
_MEMORY_RE = re.compile(r"^\d+[bBkKmMgG]?$")
_USER_RE = re.compile(r"^\d+:\d+$")

_FORBIDDEN_PATH_TOKENS = (
    "docker.sock",
    "docker_engine",
)


class SandboxSecurityError(ValueError):
    """Raised when a sandbox request violates filesystem or container security rules."""


@dataclass(frozen=True)
class SandboxLimits:
    """Resource and execution limits applied to a disposable container."""

    cpus: str = DEFAULT_CPUS
    memory: str = DEFAULT_MEMORY
    memory_swap: str | None = None  # Defaults to `memory` (disables swap)
    pids_limit: int = DEFAULT_PIDS_LIMIT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    max_junit_bytes: int = DEFAULT_MAX_JUNIT_BYTES
    tmpfs_spec: str = DEFAULT_TMPFS_SPEC
    user: str = DEFAULT_SANDBOX_USER

    def validate(self) -> None:
        if not _CPU_RE.match(self.cpus) or float(self.cpus) <= 0:
            raise SandboxSecurityError(f"Invalid CPU limit: {self.cpus!r}")
        if not _MEMORY_RE.match(self.memory):
            raise SandboxSecurityError(f"Invalid memory limit: {self.memory!r}")
        swap = self.memory_swap if self.memory_swap is not None else self.memory
        if not _MEMORY_RE.match(swap):
            raise SandboxSecurityError(f"Invalid memory-swap limit: {swap!r}")
        if self.pids_limit <= 0:
            raise SandboxSecurityError(f"pids_limit must be positive, got {self.pids_limit}")
        if self.timeout_seconds <= 0:
            raise SandboxSecurityError(f"timeout_seconds must be positive, got {self.timeout_seconds}")
        if self.max_output_bytes < 0:
            raise SandboxSecurityError("max_output_bytes must be non-negative")
        if self.max_junit_bytes <= 0:
            raise SandboxSecurityError("max_junit_bytes must be positive")
        if not _USER_RE.match(self.user) or self.user.startswith("0:"):
            raise SandboxSecurityError(f"Sandbox user must be non-root numeric uid:gid, got {self.user!r}")
        if "noexec" not in self.tmpfs_spec or "nosuid" not in self.tmpfs_spec:
            raise SandboxSecurityError("tmpfs_spec must include noexec and nosuid")

    @property
    def effective_memory_swap(self) -> str:
        return self.memory_swap if self.memory_swap is not None else self.memory


@dataclass(frozen=True)
class SandboxRunConfig:
    """Configuration for executing pytest inside a fresh Docker container."""

    workspace_dir: Path
    output_dir: Path
    target_path: str = "tests"
    test_mount_path: Path | None = None
    pythonpath_subdir: str | None = "src"
    label: str = "sandbox"
    image: str = DEFAULT_RUNNER_IMAGE
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    extra_args: tuple[str, ...] = ()
    container_name: str | None = None
    reject_symlinks: bool = True
    docker_binary: str = "docker"
    measure_coverage: bool = False


@dataclass(frozen=True)
class DockerStatus:
    """Availability status of the local Docker daemon and runner image."""

    available: bool
    image_present: bool
    server_version: str | None = None
    error: str | None = None


def validate_safe_relative_path(rel_path: str) -> PurePosixPath:
    """Validate a relative path intended for inside-container resolution."""
    if not rel_path or "\x00" in rel_path:
        raise SandboxSecurityError(f"Invalid relative path: {rel_path!r}")
    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise SandboxSecurityError(f"Absolute paths are not allowed: {rel_path!r}")
    pure = PurePosixPath(normalized)
    if any(part == ".." for part in pure.parts):
        raise SandboxSecurityError(f"Path traversal is not allowed: {rel_path!r}")
    if str(pure) == ".":
        return PurePosixPath(".")
    return pure


def validate_mount_path(path: Path, *, expect_dir: bool | None = None) -> Path:
    """Validate a host path before bind-mounting it into a container."""
    raw = str(path)
    lowered = raw.lower().replace("\\", "/")
    for token in _FORBIDDEN_PATH_TOKENS:
        if token in lowered:
            raise SandboxSecurityError(f"Forbidden Docker socket path in mount: {path}")

    resolved = path.resolve()
    resolved_lower = str(resolved).lower().replace("\\", "/")
    for token in _FORBIDDEN_PATH_TOKENS:
        if token in resolved_lower:
            raise SandboxSecurityError(f"Forbidden Docker socket path in resolved mount: {resolved}")

    # Refuse mounting filesystem roots (e.g. "/" or "C:\").
    if resolved == resolved.parent:
        raise SandboxSecurityError(f"Refusing to mount filesystem root: {resolved}")

    if not resolved.exists():
        raise SandboxSecurityError(f"Mount path does not exist: {resolved}")

    if expect_dir is True and not resolved.is_dir():
        raise SandboxSecurityError(f"Expected directory for mount: {resolved}")
    if expect_dir is False and not resolved.is_file():
        raise SandboxSecurityError(f"Expected file for mount: {resolved}")

    return resolved


def validate_no_unsafe_symlinks(root: Path, *, reject_symlinks: bool = True) -> None:
    """Scan a file or directory tree for symlinks that could escape the sandbox mount."""
    if root.is_symlink():
        raise SandboxSecurityError(f"Refusing to mount symlink directly: {root}")
    if root.is_file():
        return

    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in (*dirnames, *filenames):
            entry = current / name
            if entry.is_symlink():
                if reject_symlinks:
                    raise SandboxSecurityError(f"Unsafe symlink detected in mount tree: {entry}")
                target = entry.resolve(strict=False)
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise SandboxSecurityError(
                        f"Symlink escapes sandbox mount root ({resolved_root}): {entry} -> {target}"
                    ) from exc


def generate_container_name(label: str) -> str:
    """Generate a unique, valid container name scoped to ProofShift."""
    safe = _sanitize_label(label)[:40]
    short_id = uuid.uuid4().hex[:12]
    name = f"{CONTAINER_NAME_PREFIX}{safe}-{short_id}"
    if not _CONTAINER_NAME_RE.match(name):
        raise SandboxSecurityError(f"Generated invalid container name: {name!r}")
    return name


def check_docker_available(
    image: str | None = DEFAULT_RUNNER_IMAGE,
    *,
    docker_binary: str = "docker",
    timeout_seconds: float = 10.0,
) -> DockerStatus:
    """Check whether Docker CLI can reach the daemon and whether the runner image exists."""
    try:
        info = subprocess.run(
            [docker_binary, "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except FileNotFoundError:
        return DockerStatus(available=False, image_present=False, error="Docker CLI not found on PATH")
    except subprocess.TimeoutExpired:
        return DockerStatus(available=False, image_present=False, error="Docker daemon check timed out")
    except OSError as exc:
        return DockerStatus(available=False, image_present=False, error=f"Docker check failed: {exc}")

    if info.returncode != 0:
        err = (info.stderr or info.stdout or "Docker daemon unavailable").strip()
        return DockerStatus(available=False, image_present=False, error=err)

    version = info.stdout.strip() or None
    if image is None:
        return DockerStatus(available=True, image_present=False, server_version=version)

    try:
        inspect = subprocess.run(
            [docker_binary, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DockerStatus(
            available=True,
            image_present=False,
            server_version=version,
            error=f"Failed to inspect runner image {image!r}: {exc}",
        )

    if inspect.returncode != 0:
        return DockerStatus(
            available=True,
            image_present=False,
            server_version=version,
            error=f"Runner image not found: {image}. Build it with Dockerfile.runner.",
        )

    return DockerStatus(available=True, image_present=True, server_version=version)


def force_remove_container(
    container_name: str,
    *,
    docker_binary: str = "docker",
    timeout_seconds: float = 15.0,
) -> bool:
    """Force-stop and remove a container by name. Safe to call if already removed."""
    if not _CONTAINER_NAME_RE.match(container_name):
        return False
    try:
        res = subprocess.run(
            [docker_binary, "rm", "-f", container_name],
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _format_mount_spec(host_path: Path, container_path: str, mode: str) -> str:
    # Docker Desktop on Windows accepts forward-slash drive paths cleanly inside -v.
    return f"{host_path.resolve()}:{container_path}:{mode}"


def build_docker_run_command(
    config: SandboxRunConfig,
    *,
    container_name: str,
    reports_dir: Path,
    junit_filename: str,
) -> list[str]:
    """Construct the hardened `docker run` command for a single candidate test execution."""
    config.limits.validate()
    if not _CONTAINER_NAME_RE.match(container_name):
        raise SandboxSecurityError(f"Invalid container name: {container_name!r}")

    workspace = validate_mount_path(config.workspace_dir, expect_dir=True)
    validate_no_unsafe_symlinks(workspace, reject_symlinks=config.reject_symlinks)

    reports = validate_mount_path(reports_dir, expect_dir=True)
    if reports == workspace:
        raise SandboxSecurityError("Reports directory must be separate from workspace")

    if config.test_mount_path is not None:
        test_mount = validate_mount_path(config.test_mount_path)
        validate_no_unsafe_symlinks(test_mount, reject_symlinks=config.reject_symlinks)
        if test_mount.is_dir():
            test_container_target = "/tests"
            test_rootdir = "/tests"
        else:
            safe_name = _sanitize_label(test_mount.name)
            if not safe_name.endswith(".py"):
                safe_name = f"{safe_name}.py"
            test_container_target = f"/tests/{safe_name}"
            test_rootdir = "/tests"
    else:
        rel_target = validate_safe_relative_path(config.target_path)
        if str(rel_target) == ".":
            test_container_target = "/workspace"
            test_rootdir = "/workspace"
        else:
            test_container_target = f"/workspace/{rel_target.as_posix()}"
            host_target = (workspace / Path(*rel_target.parts)).resolve()
            try:
                host_target.relative_to(workspace)
            except ValueError as exc:
                raise SandboxSecurityError(f"Target path escapes workspace: {config.target_path!r}") from exc
            test_rootdir = (
                test_container_target
                if host_target.is_dir()
                else str(PurePosixPath(test_container_target).parent)
            )

    pythonpath_val = "/workspace"
    if config.pythonpath_subdir:
        rel_py = validate_safe_relative_path(config.pythonpath_subdir)
        pythonpath_val = "/workspace" if str(rel_py) == "." else f"/workspace/{rel_py.as_posix()}"

    junit_container_path = f"/reports/{junit_filename}"
    pytest_cmd = build_pytest_command(
        target=test_container_target,
        junit_xml_path=junit_container_path,
        python_executable="python",
        rootdir=test_rootdir,
        confcutdir=test_rootdir,
        extra_args=config.extra_args,
    )

    cmd: list[str] = [
        config.docker_binary,
        "run",
        "--rm",
        "--init",
        "--name",
        container_name,
        "--label",
        f"{CONTAINER_LABEL_KEY}={CONTAINER_LABEL_VALUE}",
        "--network",
        "none",
        "--read-only",
        "--ipc",
        "private",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--user",
        config.limits.user,
        "--cpus",
        config.limits.cpus,
        "--memory",
        config.limits.memory,
        "--memory-swap",
        config.limits.effective_memory_swap,
        "--pids-limit",
        str(config.limits.pids_limit),
        "--tmpfs",
        config.limits.tmpfs_spec,
        "-e",
        f"PYTHONPATH={pythonpath_val}",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONUNBUFFERED=1",
        "-e",
        "PYTHONNOUSERSITE=1",
        "-e",
        "HOME=/tmp",
        "-w",
        "/workspace",
        "-v",
        _format_mount_spec(workspace, "/workspace", "ro"),
    ]

    if config.test_mount_path is not None:
        mount_dest = "/tests" if test_mount.is_dir() else test_container_target
        cmd.extend(["-v", _format_mount_spec(test_mount, mount_dest, "ro")])

    cmd.extend(["--group-add", str(reports.stat().st_gid)])
    cmd.extend(["-v", _format_mount_spec(reports, "/reports", "rw")])
    if config.measure_coverage:
        cmd.extend(["-e", "COVERAGE_FILE=/tmp/.coverage"])
        pytest_cmd.extend([f"--cov={pythonpath_val}", "--cov-config=/dev/null", "--cov-branch",
                           "--cov-report=xml:/reports/coverage.xml"])
    cmd.append(config.image)
    cmd.extend(pytest_cmd)
    return cmd


def _extract_verified_junit(
    temp_junit_path: Path,
    dest_junit_path: Path,
    max_bytes: int,
) -> Path | None:
    """Safely copy JUnit XML from the disposable reports dir if it is a regular bounded file."""
    if not temp_junit_path.exists() or temp_junit_path.is_symlink() or not temp_junit_path.is_file():
        return None
    size = temp_junit_path.stat().st_size
    if size <= 0 or size > max_bytes:
        return None
    shutil.copyfile(temp_junit_path, dest_junit_path)
    return dest_junit_path


def _error_result(
    *,
    label: str,
    started_at: str,
    start_monotonic: float,
    failure_kind: str,
    summary: str,
    output_dir: Path,
    command: list[str] | None = None,
) -> TestExecutionResult:
    result = TestExecutionResult(
        label=label,
        status="error",
        exit_code=None,
        passed=0,
        failed=0,
        skipped=0,
        errored=0,
        collected=0,
        duration_seconds=time.monotonic() - start_monotonic,
        failure_kind=failure_kind,
        failure_summary=summary,
        junit_xml_path=None,
        command=command or [],
        started_at=started_at,
        finished_at=_utc_now_iso(),
    )
    return _persist_result(output_dir, label, result, "", summary)


def run_pytest_in_sandbox(config: SandboxRunConfig) -> TestExecutionResult:
    """Execute pytest against `config.workspace_dir` inside a fresh disposable Docker container.

    Never falls back to host execution when Docker is unavailable.
    """
    safe_label = _sanitize_label(config.label)
    output_dir = config.output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    started_at = _utc_now_iso()
    start_monotonic = time.monotonic()

    # Validate security constraints before even invoking Docker.
    try:
        config.limits.validate()
        container_name = config.container_name or generate_container_name(safe_label)
        if not _CONTAINER_NAME_RE.match(container_name):
            raise SandboxSecurityError(f"Invalid container name: {container_name!r}")
    except SandboxSecurityError as exc:
        return _error_result(
            label=safe_label,
            started_at=started_at,
            start_monotonic=start_monotonic,
            failure_kind="infrastructure",
            summary=f"Sandbox security check failed: {exc}",
            output_dir=output_dir,
        )

    docker_status = check_docker_available(config.image, docker_binary=config.docker_binary)
    if not docker_status.available:
        return _error_result(
            label=safe_label,
            started_at=started_at,
            start_monotonic=start_monotonic,
            failure_kind="infrastructure",
            summary=f"Docker sandbox unavailable: {docker_status.error}",
            output_dir=output_dir,
        )
    if not docker_status.image_present:
        return _error_result(
            label=safe_label,
            started_at=started_at,
            start_monotonic=start_monotonic,
            failure_kind="infrastructure",
            summary=f"Docker runner image unavailable: {docker_status.error}",
            output_dir=output_dir,
        )

    junit_filename = f"{safe_label}.junit.xml"
    dest_junit_path = output_dir / junit_filename
    if dest_junit_path.exists():
        dest_junit_path.unlink()

    private_dir = Path(tempfile.mkdtemp(prefix="proofshift_reports_"))
    try:
        # Only the child is mounted. The host parent remains owner-only.
        reports_tmp_dir = private_dir / "reports"
        reports_tmp_dir.mkdir(mode=0o700)
        reports_tmp_dir.chmod(0o770)

        try:
            command = build_docker_run_command(
                config,
                container_name=container_name,
                reports_dir=reports_tmp_dir,
                junit_filename=junit_filename,
            )
        except SandboxSecurityError as exc:
            return _error_result(
                label=safe_label,
                started_at=started_at,
                start_monotonic=start_monotonic,
                failure_kind="infrastructure",
                summary=f"Sandbox security check failed: {exc}",
                output_dir=output_dir,
            )

        timed_out = False
        exit_code: int | None = None
        stdout_text = ""
        stderr_text = ""
        output_truncated = False

        try:
            proc = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            return _error_result(
                label=safe_label,
                started_at=started_at,
                start_monotonic=start_monotonic,
                failure_kind="infrastructure",
                summary=f"Failed to launch docker process: {exc}",
                output_dir=output_dir,
                command=command,
            )

        assert proc.stdout is not None and proc.stderr is not None
        stdout_reader = _BoundedStreamReader(proc.stdout, config.limits.max_output_bytes)
        stderr_reader = _BoundedStreamReader(proc.stderr, config.limits.max_output_bytes)
        stdout_reader.start()
        stderr_reader.start()

        try:
            exit_code = proc.wait(timeout=config.limits.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            force_remove_container(container_name, docker_binary=config.docker_binary)
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            exit_code = None
        finally:
            stdout_reader.join(timeout=5.0)
            stderr_reader.join(timeout=5.0)
            stdout_text = stdout_reader.get_text()
            stderr_text = stderr_reader.get_text()
            output_truncated = stdout_reader.truncated or stderr_reader.truncated
            # Always guarantee container removal even if `--rm` was skipped or interrupted.
            force_remove_container(container_name, docker_binary=config.docker_binary)

        duration = time.monotonic() - start_monotonic

        extracted_junit: Path | None = None
        if not timed_out:
            extracted_junit = _extract_verified_junit(
                reports_tmp_dir / junit_filename,
                dest_junit_path,
                config.limits.max_junit_bytes,
            )

        if config.measure_coverage:
            report = output_dir / "coverage.xml"
            if report.is_symlink() or (report.exists() and not report.is_file()):
                raise SandboxSecurityError("Refusing stale coverage report")
            if report.exists():
                report.rename(output_dir / f"coverage-{uuid.uuid4().hex}.xml")
            if not timed_out:
                _extract_verified_junit(reports_tmp_dir / "coverage.xml", report, config.limits.max_junit_bytes)
        # Detect OOM kill (exit code 137) before generic classification.
        if not timed_out and exit_code == 137:
            status = "error"
            failure_kind = "infrastructure"
            failure_summary: str | None = (
                "Container terminated with SIGKILL (exit code 137; likely memory limit exceeded)"
            )
            parsed = ParsedJUnit(available=False)
        else:
            parsed = parse_junit_xml(extracted_junit) if extracted_junit is not None else ParsedJUnit(available=False)
            status, failure_kind, failure_summary = classify_outcome(
                exit_code=exit_code,
                parsed=parsed,
                stdout=stdout_text,
                stderr=stderr_text,
                timed_out=timed_out,
            )
            if timed_out:
                failure_summary = f"Sandbox container execution exceeded {config.limits.timeout_seconds}s timeout"

        if output_truncated:
            note = f"\n[ProofShift: output truncated at {config.limits.max_output_bytes} bytes]\n"
            if stdout_reader.truncated:
                stdout_text += note
            if stderr_reader.truncated:
                stderr_text += note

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
            junit_xml_path=str(extracted_junit) if extracted_junit is not None else None,
            failed_tests=parsed.failed_tests,
            error_tests=parsed.error_tests,
            output_truncated=output_truncated,
            command=command,
            started_at=started_at,
            finished_at=_utc_now_iso(),
        )
        return _persist_result(output_dir, safe_label, result, stdout_text, stderr_text)
    finally:
        shutil.rmtree(private_dir, ignore_errors=True)
